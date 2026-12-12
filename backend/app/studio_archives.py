"""Save and restore Studio media without importing accounts, costs or consent."""

from __future__ import annotations

import json
import math
import shutil
import zipfile
import tempfile
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from .auth import require_client
from .config import settings
from .database import get_db
from .jobs import Job
from .models import Artifact, Asset, JobRecord, Project, User, new_id, utc_now
from .runtime import media_storage, storage
from .studio import batch_response, normalize_options, owned_batch, store_media
from .studio_models import StudioBatch, StudioRow, StudioStep
from .studio_orchestration import aware, previous_artifacts
from .studio_package import (
    InvalidArchive,
    build_studio_package,
    digest,
    extract_studio_package,
)

router = APIRouter(prefix="/api/studio", tags=["studio archives"])


@router.get("/batches/{batch_id}/archive")
def export_archive(
    batch_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    batch = owned_batch(db, user.id, batch_id)
    rows = db.scalars(
        select(StudioRow)
        .where(StudioRow.batch_id == batch.id, StudioRow.user_id == user.id)
        .order_by(StudioRow.created_at)
    ).all()
    if not rows:
        raise HTTPException(
            409, "Ajoutez au moins un projet avant de sauvegarder le lot."
        )
    temp = tempfile.TemporaryDirectory(prefix="dars-studio-archive-")
    root = Path(temp.name)
    files = {}
    collected_bytes = 0
    available_bytes = shutil.disk_usage(root).free
    snapshot = {"title": batch.title, "rows": []}

    def collect(record, filename: str, mime: str) -> dict:
        nonlocal collected_bytes
        if (
            record is None
            or record.user_id != user.id
            or not record.storage_key
            or aware(record.expires_at) <= utc_now()
        ):
            raise HTTPException(
                409,
                "Un fichier a expiré ; cette archive ne pourrait pas restaurer tout le lot.",
            )
        collected_bytes += record.size_bytes
        if collected_bytes * 2 + 64 * 1024 * 1024 > available_bytes:
            raise HTTPException(
                413,
                "Le lot est trop volumineux pour être archivé en une fois. Sauvegardez des lots plus petits.",
            )
        key = new_id()
        path = root / (key + Path(filename).suffix.lower())
        media_storage.download_file(record.storage_key, path)
        if not record.checksum_sha256 or digest(path) != record.checksum_sha256:
            raise HTTPException(
                409, "L'intégrité d'un fichier ne peut pas être vérifiée."
            )
        files[key] = path
        return {"file": key, "filename": filename, "mime_type": mime}

    try:
        for row in rows:
            entry = {
                "title": row.title,
                "options": row.options,
                "state": row.state,
                "media": {},
                "results": [],
            }
            for role, ref in row.media.items():
                asset = db.get(Asset, ref.get("asset_id"))
                if asset is None or asset.project_id != row.project_id:
                    raise HTTPException(
                        409, "Un média source du lot n'est plus disponible."
                    )
                entry["media"][role] = collect(
                    asset, asset.original_name, asset.content_type
                )
            for kind, ref in previous_artifacts(db, row).items():
                # Internal cost checkpoints are neither user results nor portable credentials.
                if "checkpoint" in kind:
                    continue
                artifact = db.get(Artifact, ref["artifact_id"])
                if artifact is None or artifact.project_id != row.project_id:
                    raise HTTPException(
                        409, "Un résultat du lot n'est plus disponible."
                    )
                entry["results"].append(
                    {
                        "kind": kind,
                        **collect(
                            artifact,
                            Path(artifact.storage_key).name,
                            artifact.mime_type,
                        ),
                    }
                )
            if row.review_document:
                asset = db.get(Asset, row.review_document.get("asset_id"))
                if asset is not None:
                    entry["results"] = [
                        r for r in entry["results"] if r["kind"] != "document"
                    ]
                    entry["results"].append(
                        {
                            "kind": "document",
                            **collect(asset, "document.json", "application/json"),
                        }
                    )
            snapshot["rows"].append(entry)
        output = root / "lot-v3.dars"
        build_studio_package(output, snapshot, files)
        return FileResponse(
            output,
            media_type="application/vnd.dars-manager.archive",
            filename="dars-manager-v3.dars",
            background=BackgroundTask(temp.cleanup),
        )
    except InvalidArchive as exc:
        temp.cleanup()
        raise HTTPException(422, str(exc)) from exc
    except Exception:
        temp.cleanup()
        raise


@router.post("/archives/import", status_code=201)
def restore_archive(
    file: UploadFile = File(...),
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    if Path(file.filename or "").suffix.lower() != ".dars":
        raise HTTPException(422, "Sélectionnez une archive .dars de lot V3.")
    uploaded_keys = []
    with tempfile.TemporaryDirectory(prefix="dars-studio-restore-") as directory:
        root = Path(directory)
        source = root / "source.dars"
        total = 0
        with source.open("wb") as target:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise HTTPException(
                        413, "L'archive dépasse la taille d'envoi autorisée."
                    )
                target.write(chunk)
        try:
            try:
                with zipfile.ZipFile(source) as archive:
                    uncompressed = sum(info.file_size for info in archive.infolist())
                if uncompressed + 64 * 1024 * 1024 > shutil.disk_usage(root).free:
                    raise InvalidArchive(
                        "L’archive dépasse l’espace temporaire disponible. Restaurez un lot plus petit."
                    )
            except zipfile.BadZipFile as exc:
                raise InvalidArchive("Le fichier .dars est invalide.") from exc
            snapshot, files = extract_studio_package(source, root / "extracted")
            batch = StudioBatch(id=new_id(), user_id=user.id, title=snapshot["title"])
            db.add(batch)
            db.flush()
            for saved in snapshot["rows"]:
                project = Project(
                    id=new_id(),
                    user_id=user.id,
                    title=saved["title"],
                    description="Lot V3 restauré",
                )
                db.add(project)
                db.flush()
                row = StudioRow(
                    id=new_id(),
                    batch_id=batch.id,
                    user_id=user.id,
                    project_id=project.id,
                    title=saved["title"],
                    options=normalize_options(saved["options"]),
                    media={},
                    state="draft",
                    message="Archive restaurée. Vérifiez les opérations avant un nouveau lancement.",
                )
                db.add(row)
                db.flush()
                media = {}
                for role, entry in saved["media"].items():
                    media[role] = store_media(
                        db,
                        row,
                        role,
                        files[entry["file"]],
                        entry["filename"],
                        entry["mime_type"],
                    )
                    uploaded_keys.append(
                        db.get(Asset, media[role]["asset_id"]).storage_key
                    )
                row.media = media
                results = saved.get("results", [])
                if results:
                    job_id = new_id()
                    job = Job(
                        id=job_id,
                        user_id=user.id,
                        project_id=project.id,
                        workspace=storage.workspace_path(user.id, job_id),
                        input_path=Path("restored"),
                        model_name="",
                        language=row.options["language"],
                        cpu_threads=1,
                        tool="studio_step",
                        state="completed",
                        stage="restored",
                        message="Résultats restaurés sans appel IA",
                        progress=1.0,
                        execution_backend="worker",
                        options={"studio_row_id": row.id, "step": "restored"},
                    )
                    record = JobRecord(
                        id=job_id,
                        user_id=user.id,
                        project_id=project.id,
                        tool="studio_step",
                        state="completed",
                        stage="restored",
                        progress=100,
                        execution_backend="worker",
                        message=job.message,
                        payload={},
                        expires_at=utc_now()
                        + timedelta(seconds=settings.media_retention_seconds),
                    )
                    db.add(record)
                    db.flush()
                    for result in results:
                        path = files[result["file"]]
                        kind = result["kind"]
                        if "checkpoint" in kind:
                            raise InvalidArchive(
                                "L'archive contient un résultat réservé au serveur."
                            )
                        key = f"users/{user.id}/projects/{project.id}/jobs/{job_id}/{kind}{path.suffix}"
                        media_storage.upload_file(key, path, result["mime_type"])
                        uploaded_keys.append(key)
                        artifact = Artifact(
                            user_id=user.id,
                            project_id=project.id,
                            job_id=job_id,
                            kind=kind,
                            mime_type=result["mime_type"],
                            size_bytes=path.stat().st_size,
                            storage_key=key,
                            checksum_sha256=digest(path),
                            storage_metered_at=utc_now(),
                            expires_at=utc_now()
                            + timedelta(seconds=settings.media_retention_seconds),
                        )
                        db.add(artifact)
                        job.artifacts[kind] = key
                    record.payload = job.record()
                    db.add(
                        StudioStep(
                            row_id=row.id,
                            position=-1,
                            kind="restored",
                            state="completed",
                            job_id=job_id,
                        )
                    )
                    if saved.get("state") == "completed":
                        row.state, row.message = (
                            "completed",
                            "Résultats restaurés sans nouveau traitement ni coût IA",
                        )
                    else:
                        # Resume as an editable draft with already recognized text, never
                        # restore a previous owner's spending consent or execute on import.
                        document = next(
                            (r for r in results if r["kind"] == "document"), None
                        )
                        if document:
                            path = files[document["file"]]
                            if path.stat().st_size <= 2_000_000:
                                content = json.loads(path.read_text(encoding="utf-8"))
                                if isinstance(content, dict) and (
                                    content.get("cues") or content.get("segments")
                                ):
                                    original_duration = media["source"][
                                        "duration_seconds"
                                    ]
                                    document_duration = float(
                                        content.get(
                                            "duration_seconds", original_duration
                                        )
                                    )
                                    transformed = (
                                        bool(content.get("audio_edit"))
                                        or abs(document_duration - original_duration)
                                        > 0.25
                                    )
                                    if transformed:
                                        audio = next(
                                            (
                                                r
                                                for r in results
                                                if r["kind"] == "audio"
                                            ),
                                            None,
                                        )
                                        if (
                                            media["source"].get("has_video")
                                            or audio is None
                                            or not math.isfinite(document_duration)
                                        ):
                                            raise InvalidArchive(
                                                "L’archive ne contient pas l’audio correspondant à la transcription retouchée."
                                            )
                                        adjusted = store_media(
                                            db,
                                            row,
                                            "source",
                                            files[audio["file"]],
                                            audio["filename"],
                                            audio["mime_type"],
                                        )
                                        uploaded_keys.append(
                                            db.get(
                                                Asset, adjusted["asset_id"]
                                            ).storage_key
                                        )
                                        if (
                                            abs(
                                                adjusted["duration_seconds"]
                                                - document_duration
                                            )
                                            > 0.25
                                        ):
                                            raise InvalidArchive(
                                                "L’audio retouché et sa transcription ont des durées différentes."
                                            )
                                        # Preserve the original as a downloadable result, without
                                        # making it the input of a fresh processing chain again.
                                        for role, kind in (
                                            ("source", "original_source"),
                                            ("voice", "original_voice"),
                                        ):
                                            original = saved["media"].get(role)
                                            if (
                                                original is None
                                                or kind in job.artifacts
                                            ):
                                                continue
                                            original_path = files[original["file"]]
                                            original_key = f"users/{user.id}/projects/{project.id}/jobs/{job_id}/{kind}{original_path.suffix}"
                                            media_storage.upload_file(
                                                original_key,
                                                original_path,
                                                original["mime_type"],
                                            )
                                            uploaded_keys.append(original_key)
                                            db.add(
                                                Artifact(
                                                    user_id=user.id,
                                                    project_id=project.id,
                                                    job_id=job_id,
                                                    kind=kind,
                                                    mime_type=original["mime_type"],
                                                    size_bytes=original_path.stat().st_size,
                                                    storage_key=original_key,
                                                    checksum_sha256=digest(
                                                        original_path
                                                    ),
                                                    storage_metered_at=utc_now(),
                                                    expires_at=utc_now()
                                                    + timedelta(
                                                        seconds=settings.media_retention_seconds
                                                    ),
                                                )
                                            )
                                            job.artifacts[kind] = original_key
                                        record.payload = job.record()
                                        media = {
                                            key: value
                                            for key, value in media.items()
                                            if key != "voice"
                                        }
                                        media["source"] = adjusted
                                        row.options = {
                                            **row.options,
                                            "audio_review": False,
                                        }
                                        for key in (
                                            "audio_settings",
                                            "audio_edit",
                                            "audio_inspection",
                                            "source_sha256",
                                            "transcription_source_sha256",
                                        ):
                                            content.pop(key, None)
                                    if any(
                                        isinstance(cue, dict)
                                        and "suggested_text" in cue
                                        for cue in content.get("cues", [])
                                    ):
                                        # Existing proposals remain available for review. A new
                                        # proofreading request should be a deliberate choice.
                                        row.options = {
                                            **row.options,
                                            "ai_correction": False,
                                        }
                                    path = root / f"{row.id}-restored-transcript.json"
                                    path.write_text(
                                        json.dumps(content, ensure_ascii=False),
                                        encoding="utf-8",
                                    )
                                    media = {
                                        **media,
                                        "transcript": store_media(
                                            db,
                                            row,
                                            "transcript",
                                            path,
                                            "transcription-restauree.json",
                                            "application/json",
                                        ),
                                    }
                                    uploaded_keys.append(
                                        db.get(
                                            Asset, media["transcript"]["asset_id"]
                                        ).storage_key
                                    )
                                    row.media = dict(media)
                db.flush()
            db.commit()
            return batch_response(db, batch)
        except (InvalidArchive, ValueError, OSError) as exc:
            db.rollback()
            for key in uploaded_keys:
                media_storage.delete(key)
            raise HTTPException(422, str(exc)) from exc
        except Exception:
            db.rollback()
            for key in uploaded_keys:
                try:
                    media_storage.delete(key)
                except Exception:
                    pass
            raise
