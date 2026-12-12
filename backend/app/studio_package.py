"""Portable Studio archives. Schema 4 is separate from legacy course archives."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_format import InvalidArchive, MAX_UNCOMPRESSED_BYTES

STUDIO_SCHEMA = 4
MAX_FILES = 400
MAX_DOCUMENT_BYTES = 8_000_000
FILE_KEY = re.compile(r"^[a-f0-9]{32}$")
ALLOWED_SUFFIXES = {
    ".wav",
    ".mp3",
    ".aac",
    ".m4a",
    ".ogg",
    ".opus",
    ".flac",
    ".mpeg",
    ".mpga",
    ".mp4",
    ".mov",
    ".m4v",
    ".webm",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".txt",
    ".srt",
    ".vtt",
    ".json",
    ".zip",
}


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def validate_snapshot(snapshot: Any, keys: set[str]) -> dict:
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("rows"), list):
        raise InvalidArchive("Le contenu du lot archivé est invalide.")
    if not 1 <= len(snapshot["rows"]) <= 20:
        raise InvalidArchive("Une archive Studio contient de 1 à 20 projets.")
    if not isinstance(snapshot.get("title"), str) or len(snapshot["title"]) > 180:
        raise InvalidArchive("Le titre du lot est invalide.")
    for row in snapshot["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("options"), dict):
            raise InvalidArchive("Les paramètres d'un projet sont invalides.")
        if not isinstance(row.get("title"), str) or len(row["title"]) > 180:
            raise InvalidArchive("Le titre d'un projet est invalide.")
        media = row.get("media")
        if not isinstance(media, dict) or not media.get("source"):
            raise InvalidArchive("Un projet archivé doit contenir son média source.")
        if set(media) - {"source", "background", "transcript", "voice"}:
            raise InvalidArchive("Un rôle de média est inconnu.")
        results = row.get("results", [])
        if not isinstance(results, list) or len(results) > 100:
            raise InvalidArchive("La liste des résultats est invalide.")
        for entry in [*media.values(), *results]:
            if not isinstance(entry, dict) or entry.get("file") not in keys:
                raise InvalidArchive("Un fichier déclaré par le projet est manquant.")
            filename = entry.get("filename", "")
            if not isinstance(filename, str) or not filename or len(filename) > 255:
                raise InvalidArchive("Un nom de fichier est invalide.")
            if Path(filename.replace("\\", "/")).name != filename:
                raise InvalidArchive("Un nom de fichier contient un chemin.")
            if not isinstance(entry.get("mime_type", ""), str):
                raise InvalidArchive("Un type de fichier est invalide.")
        result_kinds = set()
        for entry in results:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(entry.get("kind", ""))):
                raise InvalidArchive("Un type de résultat est invalide.")
            if entry["kind"] in result_kinds:
                raise InvalidArchive("L'archive contient un type de résultat dupliqué.")
            result_kinds.add(entry["kind"])
    return snapshot


def build_studio_package(output: Path, snapshot: dict, files: dict[str, Path]) -> dict:
    if not files or len(files) > MAX_FILES:
        raise InvalidArchive("Le nombre de fichiers du lot est invalide.")
    validate_snapshot(snapshot, set(files))
    entries = []
    total = 0
    for key, path in files.items():
        if not FILE_KEY.fullmatch(key) or path.suffix.lower() not in ALLOWED_SUFFIXES:
            raise InvalidArchive("Un fichier du lot ne peut pas être archivé.")
        total += path.stat().st_size
        if total > MAX_UNCOMPRESSED_BYTES:
            raise InvalidArchive("Le lot dépasse la taille maximale d'une archive.")
        entries.append(
            {
                "id": key,
                "path": f"media/{key}{path.suffix.lower()}",
                "size_bytes": path.stat().st_size,
                "sha256": digest(path),
            }
        )
    manifest = {
        "schema": STUDIO_SCHEMA,
        "type": "studio_batch",
        "generator": "Dars Manager V3",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": snapshot,
        "files": entries,
    }
    encoded = json.dumps(manifest, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise InvalidArchive("Le manifeste du lot est trop volumineux.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", encoded)
        for entry in entries:
            archive.write(files[entry["id"]], entry["path"])
    return manifest


def extract_studio_package(
    source: Path, destination: Path
) -> tuple[dict, dict[str, Path]]:
    try:
        archive = zipfile.ZipFile(source)
    except (OSError, zipfile.BadZipFile) as exc:
        raise InvalidArchive("Le fichier .dars est invalide.") from exc
    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if len(infos) > MAX_FILES + 1 or len(names) != len(set(names)):
            raise InvalidArchive("L'archive contient trop de fichiers ou des doublons.")
        if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_BYTES:
            raise InvalidArchive("L'archive décompressée est trop volumineuse.")
        if any(
            stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1
            for info in infos
        ):
            raise InvalidArchive("Les liens et fichiers chiffrés ne sont pas acceptés.")
        try:
            info = archive.getinfo("manifest.json")
            if info.file_size > MAX_DOCUMENT_BYTES:
                raise InvalidArchive("Le manifeste est trop volumineux.")
            manifest = json.loads(
                archive.read(info),
                parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
            )
        except (KeyError, ValueError, UnicodeError, zipfile.BadZipFile) as exc:
            raise InvalidArchive("Le manifeste du lot est invalide.") from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema") != STUDIO_SCHEMA
            or manifest.get("type") != "studio_batch"
        ):
            raise InvalidArchive(
                "Cette archive n'est pas un lot V3. Importez les anciens cours depuis Mes projets."
            )
        entries = manifest.get("files")
        if not isinstance(entries, list) or not entries or len(entries) > MAX_FILES:
            raise InvalidArchive("La liste des fichiers est invalide.")
        expected_paths = {"manifest.json"}
        keys: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidArchive("Un fichier est mal déclaré.")
            key = entry.get("id", "")
            path = entry.get("path", "")
            if (
                not isinstance(key, str)
                or not FILE_KEY.fullmatch(key)
                or key in keys
                or not isinstance(path, str)
            ):
                raise InvalidArchive(
                    "Un identifiant de fichier est invalide ou dupliqué."
                )
            suffix = Path(path).suffix.lower()
            if suffix not in ALLOWED_SUFFIXES or path != f"media/{key}{suffix}":
                raise InvalidArchive("L'archive contient un chemin non autorisé.")
            if (
                not isinstance(entry.get("size_bytes"), int)
                or isinstance(entry["size_bytes"], bool)
                or entry["size_bytes"] < 0
            ):
                raise InvalidArchive("Une taille de fichier est invalide.")
            if not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("sha256", ""))):
                raise InvalidArchive("Une empreinte de fichier est invalide.")
            keys.add(key)
            expected_paths.add(path)
        if set(names) != expected_paths:
            raise InvalidArchive(
                "L'archive contient des fichiers manquants ou non déclarés."
            )
        snapshot = validate_snapshot(manifest.get("snapshot"), keys)
        destination.mkdir(parents=True, exist_ok=True)
        files: dict[str, Path] = {}
        for entry in entries:
            info = archive.getinfo(entry["path"])
            if info.file_size != entry["size_bytes"]:
                raise InvalidArchive(
                    "La taille d'un fichier ne correspond pas au manifeste."
                )
            target = destination / Path(entry["path"]).name
            try:
                with archive.open(info) as stream, target.open("xb") as output:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        output.write(block)
            except (zipfile.BadZipFile, RuntimeError) as exc:
                raise InvalidArchive("Un fichier de l'archive est endommagé.") from exc
            if digest(target) != entry["sha256"]:
                raise InvalidArchive(
                    "L'empreinte d'un fichier ne correspond pas au manifeste."
                )
            files[entry["id"]] = target
        return snapshot, files
