from __future__ import annotations

import hashlib
import json
import math
import zipfile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any

import av
from av.audio.resampler import AudioResampler


ARCHIVE_SCHEMA = 2
AUDIO_EDIT_ARCHIVE_SCHEMA = 3
SUPPORTED_ARCHIVE_SCHEMAS = {1, ARCHIVE_SCHEMA, AUDIO_EDIT_ARCHIVE_SCHEMA}
MAX_ARCHIVE_ENTRIES = 12
MAX_UNCOMPRESSED_BYTES = 2_000_000_000
MAX_MANIFEST_BYTES = 1_000_000
MAX_ANALYSIS_BYTES = 50_000_000
LEGACY_ARCHIVE_FILES = {
    "analysis": ("analysis.json", "application/json"),
    "audio": ("audio.wav", "audio/wav"),
    "selection_audio": ("selection-audio.wav", "audio/wav"),
    "cover": ("cover.png", "image/png"),
    "video": ("video.mp4", "video/mp4"),
}
COMPRESSED_ARCHIVE_FILES = {
    **LEGACY_ARCHIVE_FILES,
    "audio": ("audio.m4a", "audio/mp4"),
    "selection_audio": ("selection-audio.m4a", "audio/mp4"),
}
# Working names used while collecting the current WAV artifacts before encoding.
ALLOWED_FILES = {
    **LEGACY_ARCHIVE_FILES,
    "base_selection_audio": ("base-selection-audio.wav", "audio/wav"),
    "voice_audio": ("voice-audio.wav", "audio/wav"),
}
AUDIO_EDIT_ARCHIVE_FILES = {
    **COMPRESSED_ARCHIVE_FILES,
    "base_selection_audio": ("base-selection-audio.m4a", "audio/mp4"),
    "voice_audio": ("voice-audio.m4a", "audio/mp4"),
}


class InvalidArchive(ValueError):
    pass


def archive_files_for_schema(schema: int) -> dict[str, tuple[str, str]]:
    if schema == 1:
        return LEGACY_ARCHIVE_FILES
    if schema == ARCHIVE_SCHEMA:
        return COMPRESSED_ARCHIVE_FILES
    if schema == AUDIO_EDIT_ARCHIVE_SCHEMA:
        return AUDIO_EDIT_ARCHIVE_FILES
    raise InvalidArchive("Version d'archive non prise en charge.")


def compress_audio_for_archive(
    source_path: Path,
    output_path: Path,
    *,
    bit_rate: int = 64_000,
) -> None:
    """Encode compact AAC without adding encoder priming or terminal padding to the timeline."""
    source = av.open(str(source_path))
    source_audio = next((stream for stream in source.streams if stream.type == "audio"), None)
    if source_audio is None:
        source.close()
        raise ValueError("L'audio à archiver ne contient aucune piste audio.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output = av.open(str(output_path), mode="w", options={"movflags": "+faststart", "movie_timescale": "48000"})
    layout = "mono" if len(source_audio.layout.channels) == 1 else "stereo"
    channels = 1 if layout == "mono" else 2
    encoded_audio = output.add_stream("aac", rate=48_000)
    encoded_audio.layout = layout
    encoded_audio.bit_rate = bit_rate * channels
    encoded_audio.time_base = Fraction(1, 48_000)
    resampler = AudioResampler(format="fltp", layout=layout, rate=48_000)
    declared_samples = None
    if source_audio.duration is not None and source_audio.time_base is not None:
        declared_duration = float(source_audio.duration * source_audio.time_base)
        if math.isfinite(declared_duration) and declared_duration > 0:
            declared_samples = round(declared_duration * 48_000)
    written_samples = 0

    def encode_frame(converted: av.AudioFrame) -> None:
        nonlocal written_samples
        count = converted.samples
        if declared_samples is not None:
            count = min(count, max(0, declared_samples - written_samples))
        if not count:
            return
        if count != converted.samples:
            converted = av.AudioFrame.from_ndarray(converted.to_ndarray()[:, :count].copy(), format="fltp", layout=layout)
            converted.sample_rate = 48_000
        # Explicit timestamps let the MP4 muxer signal AAC's priming samples
        # through its edit list. Unset PTS made every archive gain 1024 samples.
        converted.time_base = Fraction(1, 48_000)
        converted.pts = written_samples
        written_samples += count
        for packet in encoded_audio.encode(converted):
            output.mux(packet)

    try:
        for frame in source.decode(source_audio):
            for converted in resampler.resample(frame):
                encode_frame(converted)
            if declared_samples is not None and written_samples >= declared_samples:
                break
        for converted in resampler.resample(None):
            encode_frame(converted)
        for packet in encoded_audio.encode(None):
            output.mux(packet)
    finally:
        source.close()
        output.close()


def validate_analysis_duration(payload: dict[str, Any], audio_seconds: float) -> None:
    """Reject archives whose transcript or chapters refer to missing source audio."""
    if not math.isfinite(audio_seconds) or audio_seconds <= 0:
        raise InvalidArchive("L'audio archivé est vide ou illisible.")
    for kind in ("segments", "parts"):
        entries = payload.get(kind)
        if not isinstance(entries, list):
            raise InvalidArchive("Le format de l'analyse archivée est invalide.")
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidArchive("Le format de l'analyse archivée est invalide.")
            start, end = entry.get("start"), entry.get("end")
            if (
                isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, (int, float))
                or not isinstance(end, (int, float))
                or not math.isfinite(start) or not math.isfinite(end)
                or start < 0 or end <= start
            ):
                raise InvalidArchive("Les timestamps de l'analyse archivée sont invalides.")
            if end > audio_seconds + 1.0:
                raise InvalidArchive(
                    "La transcription ou le chapitrage dépasse la durée de l'audio archivé. "
                    "Cette archive contient probablement un extrait à la place de l'audio complet."
                )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def build_archive(
    output_path: Path,
    files: dict[str, Path],
    *,
    project_title: str,
    source_job_id: str,
    analysis_checksum: str,
    render_snapshot: dict[str, Any] | None = None,
    audio_edit_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if "analysis" not in files or "audio" not in files:
        raise ValueError("An archive requires analysis and audio files")
    compressed_audio = files["audio"].suffix.lower() == ".m4a"
    schema = AUDIO_EDIT_ARCHIVE_SCHEMA if compressed_audio and audio_edit_snapshot else ARCHIVE_SCHEMA if compressed_audio else 1
    archive_files = archive_files_for_schema(schema)
    if compressed_audio and any(
        path.suffix.lower() != ".m4a"
        for kind, path in files.items()
        if kind in {"audio", "selection_audio", "base_selection_audio", "voice_audio"}
    ):
        raise ValueError("Compressed archive audio files must use the M4A format")
    entries: list[dict[str, Any]] = []
    for kind, path in files.items():
        if kind not in archive_files or not path.is_file():
            continue
        archive_name, mime_type = archive_files[kind]
        entries.append({
            "kind": kind,
            "path": archive_name,
            "mime_type": mime_type,
            "size_bytes": path.stat().st_size,
            "checksum_sha256": sha256_file(path),
        })
    if not {"analysis", "audio"}.issubset({entry["kind"] for entry in entries}):
        raise ValueError("An archive requires readable analysis and audio files")
    analysis_entry = next(entry for entry in entries if entry["kind"] == "analysis")
    if analysis_entry["checksum_sha256"] != analysis_checksum:
        raise ValueError("The analysis checksum does not match the archived file")
    manifest = {
        "schema": schema,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": "Dars Manager",
        "project_title": project_title,
        "source_job_id": source_job_id,
        "analysis_checksum_sha256": analysis_checksum,
        "files": entries,
        "render": render_snapshot or None,
        **({"audio_edit": audio_edit_snapshot} if audio_edit_snapshot else {}),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
        for entry in entries:
            archive.write(files[entry["kind"]], entry["path"])
    return manifest


def extract_archive(archive_path: Path, destination: Path) -> tuple[dict[str, Any], dict[str, Path]]:
    try:
        archive = zipfile.ZipFile(archive_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise InvalidArchive("Le fichier .dars est invalide.") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise InvalidArchive("L'archive contient trop de fichiers.")
        names = [info.filename for info in infos]
        if len(names) != len(set(names)):
            raise InvalidArchive("L'archive contient des fichiers dupliqués.")
        if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_BYTES:
            raise InvalidArchive("L'archive décompressée est trop volumineuse.")
        for info in infos:
            logical = PurePosixPath(info.filename)
            if logical.is_absolute() or any(part in {"", ".", ".."} for part in logical.parts):
                raise InvalidArchive("L'archive contient un chemin non autorisé.")
        try:
            manifest_info = archive.getinfo("manifest.json")
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                raise InvalidArchive("Le manifeste de l'archive est trop volumineux.")
            manifest = json.loads(archive.read(manifest_info))
        except (KeyError, json.JSONDecodeError, UnicodeError) as exc:
            raise InvalidArchive("Le manifeste de l'archive est invalide.") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") not in SUPPORTED_ARCHIVE_SCHEMAS:
            raise InvalidArchive("Version d'archive non prise en charge.")
        archive_files = archive_files_for_schema(int(manifest["schema"]))
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise InvalidArchive("La liste des fichiers est invalide.")
        if len(entries) > len(archive_files):
            raise InvalidArchive("Le manifeste contient trop de fichiers.")
        declared_paths = {
            str(entry.get("path", "")) for entry in entries if isinstance(entry, dict)
        }
        if set(names) != {"manifest.json", *declared_paths}:
            raise InvalidArchive("L'archive contient un fichier non déclaré.")

        destination.mkdir(parents=True, exist_ok=True)
        extracted: dict[str, Path] = {}
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidArchive("Une entrée du manifeste est invalide.")
            kind = str(entry.get("kind", ""))
            expected = archive_files.get(kind)
            if expected is None or kind in seen or entry.get("path") != expected[0]:
                raise InvalidArchive("Le manifeste contient un fichier non autorisé.")
            seen.add(kind)
            try:
                info = archive.getinfo(expected[0])
            except KeyError as exc:
                raise InvalidArchive(f"Le fichier {expected[0]} est manquant.") from exc
            try:
                declared_size = int(entry.get("size_bytes", -1))
            except (TypeError, ValueError) as exc:
                raise InvalidArchive(f"La taille de {expected[0]} est invalide.") from exc
            if info.file_size != declared_size:
                raise InvalidArchive(f"La taille de {expected[0]} est incorrecte.")
            if kind == "analysis" and info.file_size > MAX_ANALYSIS_BYTES:
                raise InvalidArchive("Le fichier d'analyse est trop volumineux.")
            target = destination / expected[0]
            with archive.open(info) as source, target.open("wb") as output:
                digest = hashlib.sha256()
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    output.write(chunk)
            if digest.hexdigest() != entry.get("checksum_sha256"):
                raise InvalidArchive(f"L'empreinte de {expected[0]} est incorrecte.")
            extracted[kind] = target
        if "analysis" not in extracted or "audio" not in extracted:
            raise InvalidArchive("L'archive doit contenir l'analyse et l'audio.")
        return manifest, extracted
