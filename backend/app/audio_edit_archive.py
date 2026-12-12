"""Portable snapshots of an audio adjustment; imported IDs are never trusted as references."""
from __future__ import annotations

import math
import re
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from fastapi import HTTPException

from drsm_core import audio_duration
from .archive_format import InvalidArchive, sha256_file
from .config import settings
from .database import SessionLocal
from .jobs import Job
from .models import Artifact, Asset, utc_now
from .media_lifecycle import meter_media
from .runtime import manager, media_storage


def adjustment_archive_snapshot(db: Session, source: Job, audio_id: str | None,
                                adjustment_id: str | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not adjustment_id:
        return {}, None
    from .audio_adjustment_api import linked_adjustment, selected_source
    from .editor import archive_reference
    _, audio, base_file = selected_source(db, source.user_id, source.id, str(audio_id or ""))
    adjustment, adjusted_file = linked_adjustment(db, source, source.user_id, adjustment_id, audio.id)
    references = {"base_selection_audio": archive_reference(base_file), "selection_audio": archive_reference(adjusted_file)}
    voice = db.scalar(select(Artifact).where(Artifact.job_id == adjustment.id, Artifact.user_id == source.user_id,
                     Artifact.project_id == source.project_id, Artifact.kind == "voice_audio"))
    if adjustment.options.get("settings", {}).get("voice_asset_id"):
        from .audio_adjustment_api import media_available
        if voice is None or not media_available(voice):
            raise HTTPException(status_code=410, detail="Le complément vocal nécessaire à la sauvegarde a expiré.")
        references["voice_audio"] = archive_reference(voice)
    return references, {
        "version": 1,
        "selection": {"id": audio.id, "title": audio.options.get("title", "Extrait audio"),
                      "part_indices": audio.options.get("part_indices", []), "ranges": audio.options.get("ranges", [])},
        "adjustment": {"id": adjustment.id, "title": adjustment.options.get("title", "Audio ajusté"),
                       "settings": adjustment.options.get("settings", {}), "timeline": adjustment.options.get("timeline", []),
                       "voice_ranges": adjustment.options.get("voice_ranges", [])},
    }


def validate_audio_edit_snapshot(snapshot: Any, files: dict[str, Path], payload: dict[str, Any],
                                 source_duration: float) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    from .audio_adjustment_api import AudioAdjustmentSettings
    from .audio_adjustments import validate_keep_ranges
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise InvalidArchive("Les réglages audio de l'archive sont invalides.")
    selection, adjustment = snapshot.get("selection"), snapshot.get("adjustment")
    if not isinstance(selection, dict) or not isinstance(adjustment, dict) or not {"base_selection_audio", "selection_audio"}.issubset(files):
        raise InvalidArchive("L'archive ne contient pas les deux versions audio du montage.")
    old_id = selection.get("id")
    if not isinstance(old_id, str) or not re.fullmatch(r"[0-9a-f]{32}", old_id):
        raise InvalidArchive("La référence de l'extrait archivé est invalide.")
    ranges = selection.get("ranges")
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 500:
        raise InvalidArchive("Les plages de l'extrait archivé sont invalides.")
    previous = 0.0
    for pair in ranges:
        if not isinstance(pair, list) or len(pair) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in pair):
            raise InvalidArchive("Les plages de l'extrait archivé sont invalides.")
        start, end = pair
        if start < previous or end <= start or end > source_duration + 1:
            raise InvalidArchive("Une plage de l'extrait dépasse le cours archivé.")
        previous = end
    part_indices = selection.get("part_indices")
    valid_indices = {part.get("index") for part in payload.get("parts", []) if isinstance(part, dict)}
    if not isinstance(part_indices, list) or not part_indices or any(isinstance(index, bool) or not isinstance(index, int) or index not in valid_indices for index in part_indices):
        raise InvalidArchive("Les chapitres de l'extrait archivé sont invalides.")
    measured_base = audio_duration(files["base_selection_audio"])
    if not math.isfinite(measured_base) or measured_base <= 0 or abs(measured_base - sum(end - start for start, end in ranges)) > 1:
        raise InvalidArchive("L'extrait original ne correspond pas aux plages archivées.")
    try:
        edit_settings = AudioAdjustmentSettings.model_validate(adjustment.get("settings")).model_dump(mode="json")
        keep = validate_keep_ranges(edit_settings["keep_ranges"], measured_base)
    except Exception as exc:
        raise InvalidArchive("Les réglages du montage archivé sont invalides.") from exc
    voice_duration = 0.0
    if edit_settings["voice_asset_id"]:
        if "voice_audio" not in files:
            raise InvalidArchive("Le complément vocal de ce montage est absent.")
        voice_duration = audio_duration(files["voice_audio"])
        if not math.isfinite(voice_duration) or not 0 < voice_duration <= 1801:
            raise InvalidArchive("Le complément vocal archivé est invalide.")
    measured_adjusted = audio_duration(files["selection_audio"])
    expected_duration = sum(end - start for start, end in keep) + voice_duration
    if not math.isfinite(measured_adjusted) or abs(measured_adjusted - expected_duration) > 1:
        raise InvalidArchive("La durée du montage ne correspond pas aux réglages archivés.")
    # Derive the mapping from validated cuts. Never accept arbitrary output offsets from the archive.
    offset = voice_duration if edit_settings["voice_position"] == "intro" else 0.0
    timeline = []
    for start, end in keep:
        timeline.append({"source_start": start, "source_end": end, "output_start": offset, "output_end": offset + end - start})
        offset += end - start
    voice_ranges = []
    if voice_duration:
        voice_start = 0.0 if edit_settings["voice_position"] == "intro" else offset
        voice_ranges = [{"start": voice_start, "end": voice_start + voice_duration, "text": edit_settings["voice_text"]}]
    return {"selection": {"old_id": old_id, "title": str(selection.get("title", "Extrait audio"))[:180],
                          "part_indices": part_indices, "ranges": ranges, "duration": measured_base},
            "adjustment": {"title": str(adjustment.get("title", "Audio ajusté"))[:180], "settings": edit_settings,
                           "timeline": timeline, "voice_ranges": voice_ranges, "duration": measured_adjusted}}


def restore_audio_edit(source: Job, snapshot: dict[str, Any], files: dict[str, Path],
                      payload: dict[str, Any], expiration: Any) -> dict[str, str]:
    """Create fresh owned child jobs and rewrite only subtitle links belonging to the saved selection."""
    from .editor import CURRENT_AUDIO_EXPORT_VERSION
    selection, adjustment = snapshot["selection"], snapshot["adjustment"]
    # Stable IDs make a worker retry replace its own interrupted restore instead of creating duplicate versions.
    restored_ids = {tool: uuid.uuid5(uuid.NAMESPACE_URL, f"dars-archive:{source.id}:{tool}").hex
                    for tool in ("audio_selection", "audio_adjustment", "voice")}
    with SessionLocal() as db:
        for row in db.scalars(select(Artifact).where(Artifact.user_id == source.user_id,
                              Artifact.project_id == source.project_id,
                              Artifact.job_id.in_([restored_ids["audio_selection"], restored_ids["audio_adjustment"]]))).all():
            meter_media(db, row)
            db.delete(row)
        old_voice = db.scalar(select(Asset).where(Asset.id == restored_ids["voice"], Asset.user_id == source.user_id,
                              Asset.project_id == source.project_id))
        if old_voice:
            meter_media(db, old_voice)
            db.delete(old_voice)
        db.commit()
    def restored_child(tool: str, options: dict[str, Any]) -> Job:
        # Imported renders must never enter the worker queue, even briefly.
        child_id = restored_ids[tool]
        workspace = manager.storage.workspace_path(source.user_id, child_id)
        child = Job(id=child_id, user_id=source.user_id, project_id=source.project_id, workspace=workspace,
                    input_path=workspace / "input.m4a", model_name="", language=source.language,
                    cpu_threads=settings.whisper_cpu_threads, execution_backend="worker", tool=tool,
                    options={**options, "archive_import_job_id": source.id}, state="paused", stage="archive_restore")
        manager.state_store.save(child.record())
        return child
    base = restored_child("audio_selection", {"source_job_id": source.id, "title": selection["title"],
                          "part_indices": selection["part_indices"], "ranges": selection["ranges"],
                          "audio_export_version": CURRENT_AUDIO_EXPORT_VERSION, "imported_archive": True})
    revised = restored_child("audio_adjustment", {"source_job_id": source.id, "audio_export_job_id": base.id,
                             "title": adjustment["title"], "settings": adjustment["settings"],
                             "timeline": adjustment["timeline"], "voice_ranges": adjustment["voice_ranges"],
                             "adjustment_version": 1, "imported_archive": True})
    with SessionLocal() as db:
        for child, path, duration in [(base, files["base_selection_audio"], selection["duration"]), (revised, files["selection_audio"], adjustment["duration"])]:
            key = f"users/{source.user_id}/projects/{source.project_id}/jobs/{child.id}/selection-audio.m4a"
            media_storage.upload_file(key, path, "audio/mp4")
            db.add(Artifact(user_id=source.user_id, project_id=source.project_id, job_id=child.id, kind="selection_audio",
                            mime_type="audio/mp4", size_bytes=path.stat().st_size, storage_key=key, checksum_sha256=sha256_file(path),
                            storage_metered_at=utc_now(), expires_at=expiration))
            child.artifacts = {"selection_audio": key}
            child.metrics = {"duration_seconds": duration, "imported_archive": True}
            child.state, child.stage, child.progress = "completed", "done", 1.0
            child.message = "Audio restauré depuis l'archive"
            child.updated_at = time.time()
        if adjustment["settings"].get("voice_asset_id"):
            path = files["voice_audio"]
            voice_id = restored_ids["voice"]
            key = f"users/{source.user_id}/projects/{source.project_id}/assets/{voice_id}/voice.m4a"
            media_storage.upload_file(key, path, "audio/mp4")
            checksum = sha256_file(path)
            db.add(Asset(id=voice_id, user_id=source.user_id, project_id=source.project_id, kind="source_audio",
                         original_name="voix-restauree.m4a", content_type="audio/mp4", size_bytes=path.stat().st_size,
                         storage_key=key, checksum_sha256=checksum, status="ready", uploaded_at=utc_now(),
                         storage_metered_at=utc_now(), expires_at=expiration))
            voice_artifact_key = f"users/{source.user_id}/projects/{source.project_id}/jobs/{revised.id}/voice-audio.m4a"
            media_storage.upload_file(voice_artifact_key, path, "audio/mp4")
            db.add(Artifact(user_id=source.user_id, project_id=source.project_id, job_id=revised.id, kind="voice_audio",
                            mime_type="audio/mp4", size_bytes=path.stat().st_size, storage_key=voice_artifact_key,
                            checksum_sha256=checksum, storage_metered_at=utc_now(), expires_at=expiration))
            revised.artifacts["voice_audio"] = voice_artifact_key
            revised.options["settings"]["voice_asset_id"] = voice_id
            revised.options["voice_checksum"] = checksum
        db.commit()
    for track in payload.get("subtitle_tracks", []):
        if isinstance(track, dict) and track.get("audio_export_job_id") == selection["old_id"]:
            track["audio_export_job_id"] = base.id
            track["id"] = uuid.uuid4().hex
    revised.options["source_audio_checksum"] = sha256_file(files["base_selection_audio"])
    for child in (base, revised):
        manager.state_store.save(child.record())
    return {"audio_export_job_id": base.id, "audio_adjustment_job_id": revised.id}


def fail_restored_audio(source: Job, *, cancelled: bool = False) -> None:
    """Keep partially restored child versions out of the usable audio library."""
    for tool in ("audio_selection", "audio_adjustment"):
        child_id = uuid.uuid5(uuid.NAMESPACE_URL, f"dars-archive:{source.id}:{tool}").hex
        child = manager.get(source.user_id, child_id)
        if child is None or child.options.get("archive_import_job_id") != source.id:
            continue
        child.state = "cancelled" if cancelled else "failed"
        child.stage = child.state
        child.message = "La restauration du cours n'a pas abouti. Relancez l'import de l'archive."
        child.updated_at = time.time()
        manager.state_store.save(child.record())
