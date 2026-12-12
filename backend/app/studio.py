"""Independent media tools, batch preparation and explicit cost consent."""

from __future__ import annotations
import copy
import hashlib
import json
import math
import mimetypes
import os
import tempfile
import time
import zipfile
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
import av
from PIL import Image
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from .audio_adjustment_api import AudioAdjustmentSettings
from .audio_adjustments import validate_keep_ranges
from .auth import require_client
from .config import settings
from .costs import money_string, quote_usage, cost_control
from .database import get_db
from .media_lifecycle import meter_media
from .models import (
    Asset,
    Artifact,
    JobRecord,
    Project,
    User,
    UsageEvent,
    new_id,
    utc_now,
)
from .runtime import media_storage
from .semantic_analysis import estimate_semantic_tokens
from .transcription import estimated_transcription_billed_seconds
from .uploads import ALLOWED_AUDIO_EXTENSIONS
from .studio_models import StudioBatch, StudioRow, StudioStep, StudioQuote
from .studio_subtitles import validate_cues
from .studio_orchestration import (
    aware,
    asset_spec,
    previous_artifacts,
    row_signature,
    step_kinds,
    advance_row,
    notify_jobs,
)

router = APIRouter(prefix="/api/studio", tags=["studio"])
MAX_ROWS = max(1, min(20, int(os.environ.get("DARSM_STUDIO_MAX_ROWS", "20"))))
MAX_UPLOAD_BYTES = min(
    settings.max_upload_bytes,
    max(
        1,
        int(
            os.environ.get(
                "DARSM_STUDIO_MAX_UPLOAD_BYTES", str(settings.max_upload_bytes)
            )
        ),
    ),
)
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
TEXT_EXTENSIONS = {".txt", ".srt", ".vtt", ".json"}


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    montage: bool = False
    transcribe: bool = True
    subtitles: bool = False
    shorts: bool = False
    audio_review: bool = False
    subtitle_review: bool = True
    ai_correction: bool = False
    transcription_mode: Literal["local", "cloud"] = "local"
    shorts_mode: Literal["local", "ai"] = "local"
    language: str = Field(default="fr", pattern=r"^[a-z]{2,3}(-[A-Za-z]{2,8})?$")
    format: Literal["16:9", "9:16", "1:1"] = "16:9"
    title: str = Field(default="", max_length=180)
    glossary_terms: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=100
    )


class BatchBody(BaseModel):
    title: str = Field(default="Nouveau lot", min_length=1, max_length=180)


class RowPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=180)
    options: dict[str, Any] | None = None
    remove_media: list[Literal["background", "transcript", "voice"]] = Field(
        default_factory=list
    )


class QuoteBody(BaseModel):
    row_ids: list[str] = Field(min_length=1, max_length=100)


class LaunchBody(BaseModel):
    quote_id: str
    cost_confirmed: bool = False


class ContinueBody(BaseModel):
    document: dict[str, Any]


class RetryBody(BaseModel):
    cost_confirmed: bool = False


class ReuseBody(BaseModel):
    row_id: str
    kind: str = Field(default="video", max_length=40)
    options: dict[str, Any] = Field(default_factory=dict)


def normalize_options(raw: dict) -> dict:
    try:
        return Options.model_validate(raw).model_dump()
    except ValidationError as exc:
        raise HTTPException(422, detail="Options invalides : " + str(exc)) from exc


def owned_batch(
    db: Session, user_id: str, batch_id: str, lock: bool = False
) -> StudioBatch:
    query = select(StudioBatch).where(
        StudioBatch.id == batch_id, StudioBatch.user_id == user_id
    )
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, detail="Lot introuvable")
    return row


def owned_row(db: Session, user_id: str, row_id: str, lock: bool = False) -> StudioRow:
    query = select(StudioRow).where(
        StudioRow.id == row_id, StudioRow.user_id == user_id
    )
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, detail="Projet introuvable")
    return row


def _draft(row: StudioRow) -> None:
    if row.state != "draft":
        raise HTTPException(
            409,
            detail="Ce projet a déjà été lancé. Réutilisez ses résultats dans un nouveau projet.",
        )


def _probe(path: Path, filename: str, role: str) -> dict:
    suffix = Path(filename).suffix.lower()
    if role == "transcript":
        if suffix not in TEXT_EXTENSIONS or path.stat().st_size > 2_000_000:
            raise ValueError(
                "La transcription doit être un fichier TXT, SRT ou VTT de moins de 2 Mo."
            )
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise ValueError("Le fichier de transcription est vide.")
        return {"text_format": suffix[1:]}
    if role == "background" and suffix in IMAGE_EXTENSIONS:
        with Image.open(path) as img:
            if img.width * img.height > 40_000_000:
                raise ValueError("Image trop grande (40 mégapixels maximum).")
            result = {
                "width": img.width,
                "height": img.height,
                "has_video": False,
                "has_image": True,
            }
            img.verify()
            return result
    allowed = (
        ALLOWED_AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
        if role == "source"
        else (VIDEO_EXTENSIONS if role == "background" else ALLOWED_AUDIO_EXTENSIONS)
    )
    if suffix not in allowed:
        raise ValueError("Format de média non pris en charge pour cet usage.")
    with av.open(str(path)) as container:
        audios = list(container.streams.audio)
        videos = list(container.streams.video)
        if role in {"source", "voice"} and not audios:
            raise ValueError("Le média ne contient aucune piste audio.")
        if role == "background" and not videos:
            raise ValueError("Le fond doit contenir une piste vidéo.")
        stream = audios[0] if audios and role != "background" else videos[0]
        duration = (
            float(stream.duration * stream.time_base)
            if stream.duration is not None and stream.time_base
            else float(container.duration or 0) / av.time_base
        )
        if not math.isfinite(duration) or not 0 < duration <= 4 * 60 * 60:
            raise ValueError(
                "La durée doit être lisible, positive et inférieure à quatre heures."
            )
        return {
            "duration_seconds": duration,
            "has_video": bool(videos),
            "width": videos[0].width if videos else None,
            "height": videos[0].height if videos else None,
        }


def store_media(
    db: Session,
    row: StudioRow,
    role: str,
    path: Path,
    filename: str,
    content_type: str = "application/octet-stream",
) -> dict:
    """Store a verified owned source. Also used by portable studio restoration."""
    filename = Path(filename.replace("\\", "/")).name[:255]
    metadata = _probe(path, filename, role)
    size = path.stat().st_size
    if size <= 0 or size > MAX_UPLOAD_BYTES:
        raise ValueError("Taille de média non autorisée.")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    asset = Asset(
        id=new_id(),
        user_id=row.user_id,
        project_id=row.project_id,
        kind="studio_" + role,
        original_name=filename,
        content_type=mimetypes.guess_type(filename)[0] or content_type,
        size_bytes=size,
        status="ready",
        uploaded_at=utc_now(),
        storage_metered_at=utc_now(),
        checksum_sha256=digest.hexdigest(),
        expires_at=utc_now() + timedelta(seconds=settings.media_retention_seconds),
    )
    asset.storage_key = (
        f"users/{row.user_id}/projects/{row.project_id}/assets/{asset.id}/{filename}"
    )
    media_storage.upload_file(asset.storage_key, path, asset.content_type)
    db.add(asset)
    db.flush()
    return {"asset_id": asset.id, **metadata}


def _upload(db: Session, row: StudioRow, role: str, file: UploadFile) -> dict:
    with tempfile.TemporaryDirectory(prefix="dars-upload-") as directory:
        path = Path(directory) / "upload"
        total = 0
        with path.open("wb") as out:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413, detail="Le fichier dépasse la taille autorisée."
                    )
                out.write(chunk)
        try:
            return store_media(
                db,
                row,
                role,
                path,
                file.filename or "media",
                file.content_type or "application/octet-stream",
            )
        except (ValueError, UnicodeError, av.error.FFmpegError, OSError) as exc:
            raise HTTPException(422, detail=str(exc)) from exc


def _media_response(db: Session, row: StudioRow, role: str):
    ref = row.media.get(role)
    if not ref:
        return None
    asset = db.get(Asset, ref["asset_id"])
    if not asset:
        return {**ref, "filename": "Média expiré", "expired": True}
    return {
        **ref,
        "id": asset.id,
        "filename": asset.original_name,
        "content_type": asset.content_type,
        "size_bytes": asset.size_bytes,
        "expires_at": aware(asset.expires_at).isoformat(),
        "url": f"/api/studio/rows/{row.id}/media/{role}",
    }


def result_response(db: Session, row: StudioRow) -> list[dict]:
    results = []
    for kind, ref in previous_artifacts(db, row).items():
        if kind == "document":
            continue
        item = db.get(Artifact, ref["artifact_id"])
        if not item or aware(item.expires_at) <= utc_now():
            continue
        results.append(
            {
                "kind": kind,
                "job_id": item.job_id,
                "filename": Path(item.storage_key or kind).name,
                "url": f"/api/jobs/{item.job_id}/artifacts/{kind}",
                "mime_type": item.mime_type,
                "size_bytes": item.size_bytes,
                "expires_at": aware(item.expires_at).isoformat(),
            }
        )
    return results


def row_response(db: Session, row: StudioRow) -> dict:
    steps = db.scalars(
        select(StudioStep)
        .where(StudioStep.row_id == row.id)
        .order_by(StudioStep.position)
    ).all()
    serialized = []
    progress = 0.0
    for step in steps:
        job = db.get(JobRecord, step.job_id) if step.job_id else None
        p = 1.0 if step.state == "completed" else (job.progress / 100 if job else 0)
        progress += p
        serialized.append(
            {
                "id": step.id,
                "kind": step.kind,
                "state": step.state,
                "job_id": step.job_id,
                "progress": p,
                "message": (
                    str(job.payload.get("error") or job.message)
                    if job and job.state == "failed"
                    else (job.message if job else step.message)
                ),
            }
        )
    review = next((s for s in steps if s.state == "action_required"), None)
    expirations = []
    media = {}
    for role in ["source", "background", "transcript", "voice"]:
        media[role] = _media_response(db, row, role)
        if media[role] and media[role].get("expires_at"):
            expirations.append(media[role]["expires_at"])
    job_ids = [s.job_id for s in steps if s.job_id]
    events = (
        db.scalars(
            select(UsageEvent).where(
                UsageEvent.user_id == row.user_id,
                UsageEvent.job_id.in_(job_ids),
                UsageEvent.status == "confirmed",
            )
        ).all()
        if job_ids
        else []
    )
    return {
        "id": row.id,
        "batch_id": row.batch_id,
        "project_id": row.project_id,
        "title": row.title,
        "state": row.state,
        "message": row.message,
        "progress": progress / len(steps) if steps else 0,
        "revision": row.revision,
        "options": row.options,
        **media,
        "steps": serialized,
        "results": result_response(db, row),
        "review_kind": (
            ("clips" if row.options.get("shorts") else "audio")
            if review and review.kind == "review_audio"
            else ("subtitles" if review else None)
        ),
        "expires_at": min(expirations) if expirations else None,
        "estimated_amount": money_string(row.estimated_amount_nanos),
        "confirmed_amount": money_string(sum(e.amount_nanos for e in events)),
        "currency": "USD",
    }


def batch_response(db: Session, batch: StudioBatch) -> dict:
    rows = db.scalars(
        select(StudioRow)
        .where(StudioRow.batch_id == batch.id)
        .order_by(StudioRow.created_at, StudioRow.id)
    ).all()
    states = {r.state for r in rows}
    state = next(
        (
            s
            for s in [
                "running",
                "queued",
                "action_required",
                "failed",
                "expired",
                "draft",
                "completed",
                "cancelled",
            ]
            if s in states
        ),
        "draft",
    )
    return {
        "id": batch.id,
        "title": batch.title,
        "created_at": aware(batch.created_at).isoformat(),
        "updated_at": aware(batch.updated_at).isoformat(),
        "state": state,
        "rows": [row_response(db, r) for r in rows],
    }


@router.get("/capabilities")
def capabilities(user: User = Depends(require_client)):
    return {
        "max_rows": MAX_ROWS,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "formats": ["16:9", "9:16", "1:1"],
        "languages": ["fr", "ar", "en"],
        "tools": ["montage", "transcription", "subtitles", "shorts"],
        "transcription_modes": (
            ["local", "cloud"]
            if settings.transcription_backend == "openai"
            else ["local"]
        ),
        "cloud_available": settings.transcription_backend == "openai",
        "ai_correction_available": settings.semantic_analysis_backend == "openai",
        "shorts_ai_available": settings.semantic_analysis_backend == "openai",
        "retention_seconds": settings.media_retention_seconds,
    }


@router.get("/batches")
def list_batches(user: User = Depends(require_client), db: Session = Depends(get_db)):
    return [
        batch_response(db, b)
        for b in db.scalars(
            select(StudioBatch)
            .where(StudioBatch.user_id == user.id)
            .order_by(StudioBatch.updated_at.desc())
            .limit(100)
        ).all()
    ]


@router.post("/batches", status_code=201)
def create_batch(
    body: BatchBody, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    batch = StudioBatch(user_id=user.id, title=body.title.strip() or "Nouveau lot")
    db.add(batch)
    db.commit()
    return batch_response(db, batch)


@router.get("/batches/{batch_id}")
def get_batch(
    batch_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    return batch_response(db, owned_batch(db, user.id, batch_id))


@router.patch("/batches/{batch_id}")
def patch_batch(
    batch_id: str,
    body: BatchBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    batch = owned_batch(db, user.id, batch_id, True)
    batch.title = body.title.strip()
    db.commit()
    return batch_response(db, batch)


@router.post("/batches/{batch_id}/rows", status_code=201)
def create_row(
    batch_id: str,
    source: UploadFile = File(...),
    background: UploadFile | None = File(None),
    transcript: UploadFile | None = File(None),
    options: str = Form("{}"),
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    batch = owned_batch(db, user.id, batch_id, True)
    if (
        len(
            db.scalars(select(StudioRow.id).where(StudioRow.batch_id == batch.id)).all()
        )
        >= MAX_ROWS
    ):
        raise HTTPException(
            422, detail=f"Un lot accepte au maximum {MAX_ROWS} projets."
        )
    try:
        opts = normalize_options(json.loads(options))
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(422, detail="Options JSON invalides") from exc
    title = opts.get("title") or Path(source.filename or "Projet").stem[:180]
    project = Project(id=new_id(), user_id=user.id, title=title)
    db.add(project)
    db.flush()
    row = StudioRow(
        id=new_id(),
        batch_id=batch.id,
        user_id=user.id,
        project_id=project.id,
        title=title,
        options=opts,
        media={},
    )
    db.add(row)
    db.flush()
    keys = []
    try:
        refs = {}
        for role, file in [
            ("source", source),
            ("background", background),
            ("transcript", transcript),
        ]:
            if file:
                refs[role] = _upload(db, row, role, file)
                keys.append(db.get(Asset, refs[role]["asset_id"]).storage_key)
        row.media = refs
        batch.updated_at = utc_now()
        db.commit()
    except Exception:
        db.rollback()
        for key in keys:
            media_storage.delete(key)
        raise
    return row_response(db, row)


@router.patch("/rows/{row_id}")
def patch_row(
    row_id: str,
    body: RowPatch,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    row = owned_row(db, user.id, row_id, True)
    _draft(row)
    if body.options is not None:
        row.options = normalize_options({**row.options, **body.options})
    if body.title is not None:
        row.title = body.title.strip() or row.title
        project = db.get(Project, row.project_id)
        if project:
            project.title = row.title
    refs = dict(row.media)
    for role in body.remove_media:
        refs.pop(role, None)
    row.media = refs
    row.revision += 1
    row.updated_at = utc_now()
    db.commit()
    return row_response(db, row)


@router.post("/rows/{row_id}/media")
def replace_media(
    row_id: str,
    role: Literal["source", "background", "transcript", "voice"] = Form(...),
    file: UploadFile = File(...),
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    row = owned_row(db, user.id, row_id, True)
    _draft(row)
    ref = _upload(db, row, role, file)
    row.media = {**row.media, role: ref}
    row.revision += 1
    row.updated_at = utc_now()
    db.commit()
    return row_response(db, row)


def _download(key: str, filename: str, mime_type: str):
    directory = tempfile.TemporaryDirectory(prefix="dars-download-")
    path = Path(directory.name) / "media"
    try:
        media_storage.download_file(key, path)
    except FileNotFoundError:
        directory.cleanup()
        raise HTTPException(410, detail="Le média a expiré.")
    return FileResponse(
        path,
        filename=filename,
        media_type=mime_type,
        background=BackgroundTask(directory.cleanup),
    )


@router.get("/rows/{row_id}/media/{role}")
def download_media(
    row_id: str,
    role: str,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    row = owned_row(db, user.id, row_id)
    ref = row.media.get(role)
    item = db.get(Asset, ref["asset_id"]) if ref else None
    if not item or item.user_id != user.id or aware(item.expires_at) <= utc_now():
        raise HTTPException(410, detail="Média expiré ou absent")
    return _download(item.storage_key, item.original_name, item.content_type)


def _validate_row(db: Session, row: StudioRow):
    o = row.options
    if not any(
        o.get(key)
        for key in ("montage", "transcribe", "subtitles", "shorts", "audio_review")
    ):
        raise HTTPException(422, detail=f"{row.title} : choisissez au moins un outil.")
    source = row.media.get("source")
    if not source:
        raise HTTPException(422, detail="Ajoutez un média source.")
    for role, ref in row.media.items():
        item = db.get(Asset, ref["asset_id"])
        if (
            not item
            or item.user_id != row.user_id
            or item.project_id != row.project_id
            or not item.storage_key
            or aware(item.expires_at) <= utc_now()
        ):
            raise HTTPException(410, detail=f"{row.title} : un média a expiré.")
        try:
            media_storage.stat(item.storage_key)
        except FileNotFoundError:
            raise HTTPException(410, detail="Un média a été supprimé.")
    if o.get("montage") and not row.media.get("background"):
        raise HTTPException(
            422, detail=f"{row.title} : associez une image ou un fond vidéo au montage."
        )
    if source.get("has_video") and (
        o.get("audio_review") or o.get("shorts") or o.get("montage")
    ):
        raise HTTPException(
            422,
            detail="Les vidéos déjà montées peuvent être transcrites et sous-titrées. Le montage et les retouches nécessitent une source audio.",
        )
    kinds = step_kinds(row)
    if (
        "transcribe" in kinds
        and o.get("transcription_mode") == "cloud"
        and settings.transcription_backend != "openai"
    ):
        raise HTTPException(422, detail="La transcription cloud n’est pas configurée.")
    if (
        o.get("ai_correction") or o.get("shorts") and o.get("shorts_mode") == "ai"
    ) and settings.semantic_analysis_backend != "openai":
        raise HTTPException(
            422, detail="Le service de correction ou d’analyse IA n’est pas configuré."
        )
    if o.get("ai_correction") and not (
        o.get("subtitles") or o.get("transcribe") or o.get("shorts")
    ):
        raise HTTPException(
            422,
            detail="La correction IA nécessite une transcription ou des sous-titres.",
        )


def _quote_row(db: Session, row: StudioRow):
    _validate_row(db, row)
    duration = float(row.media["source"]["duration_seconds"])
    text_asset = (
        db.get(Asset, row.media.get("transcript", {}).get("asset_id"))
        if row.media.get("transcript")
        else None
    )
    # Bounds use uploaded text size, or a deliberately generous speech rate.
    # Provider guards also check the actual request before spending this envelope.
    text_bytes = text_asset.size_bytes if text_asset else math.ceil(duration * 64)
    cue_bound = max(1, text_bytes // 2 if text_asset else math.ceil(duration * 4))
    proofread_calls = math.ceil(cue_bound / 60)
    glossary_bytes = len(
        json.dumps(row.options.get("glossary_terms", []), ensure_ascii=False).encode()
    )
    operations = []
    labels = {
        "prepare": "Préparation des médias",
        "transcribe": "Transcription",
        "subtitles": "Synchronisation des sous-titres",
        "proofread": "Correction IA proposée",
        "clips": "Propositions d’extraits et titres",
        "clips_export": "Export des extraits",
        "audio_edit": "Retouches audio",
        "render": "Montage vidéo",
        "export": "Export des textes et sous-titres",
        "review_audio": "Revue audio",
        "review_subtitles": "Revue des sous-titres",
    }
    for kind in step_kinds(row):
        charges = []
        provider = "local"
        if kind == "transcribe" and row.options["transcription_mode"] == "cloud":
            provider = "openai"
            charges.append(
                asdict(
                    quote_usage(
                        db,
                        provider=provider,
                        service="transcription",
                        model=settings.transcription_model,
                        quantity=estimated_transcription_billed_seconds(
                            duration,
                            settings.transcription_chunk_seconds,
                            settings.transcription_chunk_overlap_seconds,
                        )
                        + math.ceil(duration / settings.transcription_chunk_seconds),
                        unit="audio_second",
                    )
                )
            )
        elif (
            kind == "proofread"
            or kind == "clips"
            and row.options.get("shorts_mode") == "ai"
        ):
            provider = "openai"
            calls = proofread_calls if kind == "proofread" else 1
            quantities = {
                "input_token": text_bytes * 3 + (20000 + glossary_bytes * 3) * calls,
                "output_token": (6000 if kind == "proofread" else 8000) * calls,
            }
            for unit, quantity in quantities.items():
                charges.append(
                    asdict(
                        quote_usage(
                            db,
                            provider=provider,
                            service="content_analysis",
                            model=settings.semantic_analysis_model,
                            quantity=quantity,
                            unit=unit,
                        )
                    )
                )
        amount = sum(c["amount_nanos"] for c in charges)
        operations.append(
            {
                "step": kind,
                "label": labels.get(kind, kind),
                "provider": provider,
                "amount_nanos": amount,
                "amount": money_string(amount),
                "charges": charges,
            }
        )
    amount = sum(o["amount_nanos"] for o in operations)
    return {
        "row_id": row.id,
        "title": row.title,
        "signature": row_signature(db, row),
        "revision": row.revision,
        "options": copy.deepcopy(row.options),
        "amount_nanos": amount,
        "amount": money_string(amount),
        "operations": operations,
    }


def quote_response(quote: StudioQuote):
    return {
        "id": quote.id,
        "batch_id": quote.batch_id,
        "row_ids": [r["row_id"] for r in quote.manifest["rows"]],
        "currency": "USD",
        "amount": money_string(quote.amount_nanos),
        "max_amount": money_string(quote.amount_nanos),
        "pricing_note": "Plafond autorisé ; seuls les appels effectivement réalisés sont comptabilisés.",
        "expires_at": aware(quote.expires_at).isoformat(),
        "requires_confirmation": quote.amount_nanos > 0,
        "rows": [
            {k: v for k, v in r.items() if k not in {"signature", "options"}}
            for r in quote.manifest["rows"]
        ],
    }


@router.post("/batches/{batch_id}/quote")
def create_quote(
    batch_id: str,
    body: QuoteBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    batch = owned_batch(db, user.id, batch_id)
    ids = list(dict.fromkeys(body.row_ids))
    rows = [owned_row(db, user.id, i) for i in ids]
    if any(row.batch_id != batch.id for row in rows):
        raise HTTPException(422, detail="La sélection doit appartenir au même lot.")
    for row in rows:
        _draft(row)
    try:
        items = [_quote_row(db, row) for row in rows]
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    quote = StudioQuote(
        user_id=user.id,
        batch_id=batch.id,
        manifest={"rows": items},
        amount_nanos=sum(r["amount_nanos"] for r in items),
        expires_at=utc_now() + timedelta(minutes=30),
    )
    db.add(quote)
    db.commit()
    return quote_response(quote)


@router.post("/batches/{batch_id}/launch")
def launch(
    batch_id: str,
    body: LaunchBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    batch = owned_batch(db, user.id, batch_id, True)
    quote = db.scalar(
        select(StudioQuote)
        .where(
            StudioQuote.id == body.quote_id,
            StudioQuote.user_id == user.id,
            StudioQuote.batch_id == batch.id,
        )
        .with_for_update()
    )
    if quote is None:
        raise HTTPException(404, detail="Devis introuvable")
    if quote.accepted_at:
        return batch_response(db, batch)
    if aware(quote.expires_at) <= utc_now():
        raise HTTPException(409, detail="Ce devis a expiré. Recalculez-le.")
    if quote.amount_nanos > 0 and not body.cost_confirmed:
        raise HTTPException(
            409, detail="Acceptez le plafond du devis avant le lancement."
        )
    rows = []
    for entry in quote.manifest["rows"]:
        row = owned_row(db, user.id, entry["row_id"], True)
        _draft(row)
        if row.batch_id != batch.id or row_signature(db, row) != entry["signature"]:
            raise HTTPException(
                409, detail="Un projet a changé depuis le devis. Recalculez-le."
            )
        _validate_row(db, row)
        rows.append((row, entry))
    # Atomic compare-and-set also protects SQLite, which ignores FOR UPDATE.
    claimed = db.execute(
        update(StudioQuote)
        .where(StudioQuote.id == quote.id, StudioQuote.accepted_at.is_(None))
        .values(accepted_at=utc_now())
    )
    if claimed.rowcount != 1:
        db.rollback()
        return batch_response(db, owned_batch(db, user.id, batch_id))
    db.refresh(quote)
    queued = []
    for row, entry in rows:
        row.accepted_quote_id = quote.id
        row.estimated_amount_nanos = entry["amount_nanos"]
        row.state = "queued"
        row.message = "Lancement accepté"
        for position, kind in enumerate(step_kinds(row)):
            db.add(
                StudioStep(row_id=row.id, position=position, kind=kind, state="pending")
            )
        db.flush()
        queued.extend(advance_row(db, row))
    batch.updated_at = utc_now()
    db.commit()
    notify_jobs(queued)
    return batch_response(db, batch)


def _review_source(db: Session, row: StudioRow):
    if row.review_document:
        item = db.get(Asset, row.review_document.get("asset_id"))
        if item and item.user_id == row.user_id and aware(item.expires_at) > utc_now():
            return item.storage_key
    ref = previous_artifacts(db, row).get("document")
    if not ref:
        raise HTTPException(
            409, detail="Le document à relire n’est pas encore disponible."
        )
    item = db.get(Artifact, ref["artifact_id"])
    if not item or aware(item.expires_at) <= utc_now():
        raise HTTPException(410, detail="Le document à relire a expiré.")
    return item.storage_key


def _load_document(db: Session, row: StudioRow):
    key = _review_source(db, row)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "document.json"
        try:
            media_storage.download_file(key, path)
        except FileNotFoundError:
            raise HTTPException(410, detail="Le document à relire a expiré.")
        if path.stat().st_size > 10_000_000:
            raise HTTPException(422, detail="Document trop volumineux.")
        return json.loads(path.read_text())


@router.get("/rows/{row_id}/review")
def get_review(
    row_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    row = owned_row(db, user.id, row_id)
    if row.state != "action_required":
        raise HTTPException(409, detail="Ce projet n’attend pas de revue.")
    description = row_response(db, row)
    audio = next((r for r in description["results"] if r["kind"] == "audio"), None)
    return {
        "row_id": row.id,
        "kind": description["review_kind"],
        "document": _load_document(db, row),
        "media_url": audio["url"] if audio else description["source"]["url"],
        "expires_at": description["expires_at"],
    }


def _review_audio_settings(value: object, duration: float, voice: dict | None):
    if not isinstance(value, dict) or "voice_asset_id" in value:
        raise ValueError("Réglages audio invalides.")
    # Use the same limits as the audio laboratory and the renderer. The voice
    # reference comes from the owned row, never from the review document.
    keep = validate_keep_ranges(value.get("keep_ranges", [[0, duration]]), duration)
    parsed = AudioAdjustmentSettings.model_validate(
        {
            **value,
            "keep_ranges": keep,
            "voice_asset_id": voice["asset_id"] if voice else None,
        }
    )
    kept_duration = sum(end - start for start, end in keep)
    if parsed.fade_in_seconds + parsed.fade_out_seconds > kept_duration:
        raise ValueError("Les fondus dépassent la durée des passages conservés.")
    return parsed.model_dump(mode="json", exclude={"voice_asset_id"}), kept_duration


def _validate_review(
    document: dict,
    duration: float,
    *,
    voice: dict | None = None,
    audio_duration: float | None = None,
    require_clips: bool = False,
):
    from .studio_media import MAX_CLIPS, MAX_CLIP_SECONDS

    if len(json.dumps(document, ensure_ascii=False).encode()) > 10_000_000:
        raise HTTPException(413, detail="Document trop volumineux.")
    try:
        voice_duration = float(voice.get("duration_seconds", 0)) if voice else 0
        if voice and (
            not math.isfinite(voice_duration) or not 0 < voice_duration <= 1800
        ):
            raise ValueError("Le complément vocal doit durer au plus 30 minutes.")
        # Validate the actual text and chronology, not just each interval.
        for cue in (
            document.get("cues", [])
            if isinstance(document.get("cues", []), list)
            else []
        ):
            if isinstance(cue, dict) and not isinstance(cue.get("text"), str):
                raise ValueError("Le texte de chaque sous-titre doit être renseigné.")
        document["cues"] = validate_cues(document.get("cues", []), duration)
        if "audio_settings" in document:
            document["audio_settings"], _ = _review_audio_settings(
                document["audio_settings"], audio_duration or duration, voice
            )
        clips = document.get("clips", [])
        if (
            not isinstance(clips, list)
            or len(clips) > MAX_CLIPS
            or (require_clips and not clips)
        ):
            raise ValueError("Sélectionnez entre 1 et 500 extraits.")
        for clip in clips:
            if not isinstance(clip, dict):
                raise ValueError("Élément de revue invalide.")
            start, end = float(clip["start"]), float(clip["end"])
            if not (
                math.isfinite(start)
                and math.isfinite(end)
                and 0 <= start < end <= duration + 0.002
                and 0.02 - 1e-9 <= end - start <= MAX_CLIP_SECONDS
            ):
                raise ValueError(
                    "Chaque extrait doit rester dans le média et durer au plus 179 secondes."
                )
            title = clip.get("title")
            if not isinstance(title, str) or not 1 <= len(title.strip()) <= 180:
                raise ValueError(
                    "Chaque extrait doit avoir un titre de 1 à 180 caractères."
                )
            if not isinstance(clip.get("selected", True), bool):
                raise ValueError(
                    "La sélection d’un extrait doit être activée ou désactivée."
                )
            clip.update(start=start, end=min(end, duration), title=title.strip())
            clip["audio_settings"], kept = _review_audio_settings(
                clip.get("audio_settings", {}), clip["end"] - start, voice
            )
            if (
                clip.get("selected", True)
                and kept + voice_duration > MAX_CLIP_SECONDS + 0.002
            ):
                raise ValueError(
                    "Chaque extrait doit durer au plus 179 secondes, voix ajoutée comprise."
                )
        if clips and not any(clip.get("selected", True) for clip in clips):
            raise ValueError("Sélectionnez au moins un extrait.")
    except ValidationError as exc:
        raise HTTPException(422, detail=exc.errors()[0]["msg"]) from None
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(
            422, detail=str(exc) or "Format de revue invalide."
        ) from None
    document["review_required"] = False
    document["review_confirmed"] = True


@router.post("/rows/{row_id}/continue")
def continue_row(
    row_id: str,
    body: ContinueBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    row = owned_row(db, user.id, row_id, True)
    if row.state != "action_required":
        raise HTTPException(409, detail="Ce projet n’attend pas de revue.")
    step = db.scalar(
        select(StudioStep)
        .where(StudioStep.row_id == row.id, StudioStep.state == "action_required")
        .order_by(StudioStep.position)
    )
    if not step:
        raise HTTPException(409, detail="Étape de revue introuvable.")
    original = _load_document(db, row)
    document = copy.deepcopy(original)
    # Users may edit content and edit parameters, never trusted file paths or
    # provider metadata. Keep all other worker-produced fields server-owned.
    for key in ("cues", "clips", "audio_settings"):
        if key in body.document:
            document[key] = body.document[key]
    duration = float(
        original.get("duration_seconds") or row.media["source"]["duration_seconds"]
    )
    _validate_review(
        document,
        duration,
        voice=row.media.get("voice"),
        # The retained settings still describe the pre-edit source when a later
        # subtitle review follows an audio edit.
        audio_duration=(
            float(row.media["source"]["duration_seconds"])
            if original.get("audio_edit")
            else duration
        ),
        require_clips=bool(row.options.get("shorts")),
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "review.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        ref = store_media(
            db, row, "transcript", path, "review.json", "application/json"
        )
        asset = db.get(Asset, ref["asset_id"])
        row.review_document = asset_spec(asset)
    step.state = "completed"
    step.message = "Revue validée"
    row.state = "queued"
    row.updated_at = utc_now()
    db.flush()
    ids = advance_row(db, row)
    db.commit()
    notify_jobs(ids)
    return row_response(db, row)


@router.post("/rows/{row_id}/cancel")
def cancel_row(
    row_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    row = owned_row(db, user.id, row_id, True)
    if row.state in {"completed", "cancelled", "expired"}:
        return row_response(db, row)
    row.state = "cancelled"
    row.message = "Annulé ; les coûts déjà engagés restent enregistrés."
    for step in db.scalars(
        select(StudioStep).where(
            StudioStep.row_id == row.id, StudioStep.state != "completed"
        )
    ).all():
        step.state = "cancelled"
        if step.job_id:
            job = db.get(JobRecord, step.job_id)
            if job and job.state not in {"completed", "cancelled", "failed"}:
                state = "cancelling" if job.state == "running" else "cancelled"
                job.state = state
                job.message = "Annulation demandée"
                job.payload = {
                    **job.payload,
                    "state": state,
                    "message": job.message,
                    "updated_at": time.time(),
                }
    db.commit()
    return row_response(db, row)


@router.post("/rows/{row_id}/retry")
def retry_row(
    row_id: str,
    body: RetryBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    row = owned_row(db, user.id, row_id, True)
    if row.state != "failed":
        raise HTTPException(409, detail="Seul un traitement en échec peut être repris.")
    _validate_row(db, row)
    step = db.scalar(
        select(StudioStep)
        .where(StudioStep.row_id == row.id, StudioStep.state == "failed")
        .order_by(StudioStep.position)
    )
    if not step or not step.job_id:
        raise HTTPException(409, detail="Aucune étape récupérable.")
    job = db.get(JobRecord, step.job_id)
    if not job:
        raise HTTPException(410, detail="Le traitement a expiré.")
    paid = (
        step.kind == "proofread"
        or step.kind == "transcribe"
        and row.options.get("transcription_mode") == "cloud"
        or step.kind == "clips"
        and row.options.get("shorts_mode") == "ai"
    )
    if paid and not body.cost_confirmed:
        raise HTTPException(
            409,
            detail="La reprise peut nécessiter un appel fournisseur si aucun résultat n’a été sauvegardé. Confirmez son coût.",
        )
    job.state = "queued"
    job.worker_id = None
    job.lease_expires_at = None
    job.message = "Reprise demandée"
    job.payload = {
        **job.payload,
        "state": "queued",
        "worker_id": None,
        "lease_expires_at": None,
        "error": None,
        "message": job.message,
        "updated_at": time.time(),
    }
    step.state = "queued"
    step.message = ""
    row.state = "queued"
    row.message = job.message
    db.commit()
    notify_jobs([job.id])
    return row_response(db, row)


@router.get("/rows/{row_id}/results")
def results(
    row_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    return result_response(db, owned_row(db, user.id, row_id))


@router.get("/batches/{batch_id}/download")
def download_batch(
    batch_id: str, user: User = Depends(require_client), db: Session = Depends(get_db)
):
    batch = owned_batch(db, user.id, batch_id)
    rows = db.scalars(select(StudioRow).where(StudioRow.batch_id == batch.id)).all()
    directory = tempfile.TemporaryDirectory(prefix="dars-results-")
    zip_path = Path(directory.name) / "resultats.zip"
    count = 0
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
            for index, row in enumerate(rows, 1):
                for kind, ref in previous_artifacts(db, row).items():
                    if kind == "document":
                        continue
                    item = db.get(Artifact, ref["artifact_id"])
                    if not item or aware(item.expires_at) <= utc_now():
                        continue
                    local = Path(directory.name) / "current"
                    try:
                        media_storage.download_file(item.storage_key, local)
                    except FileNotFoundError:
                        continue
                    archive.write(
                        local, f"{index:02d}-{row.id[:8]}/{Path(item.storage_key).name}"
                    )
                    local.unlink()
                    count += 1
        if not count:
            raise HTTPException(409, detail="Aucun résultat disponible à télécharger.")
        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename="dars-resultats.zip",
            background=BackgroundTask(directory.cleanup),
        )
    except Exception:
        directory.cleanup()
        raise


@router.post("/batches/{batch_id}/reuse", status_code=201)
def reuse(
    batch_id: str,
    body: ReuseBody,
    user: User = Depends(require_client),
    db: Session = Depends(get_db),
):
    batch = owned_batch(db, user.id, batch_id, True)
    source = owned_row(db, user.id, body.row_id)
    if (
        len(
            db.scalars(select(StudioRow.id).where(StudioRow.batch_id == batch.id)).all()
        )
        >= MAX_ROWS
    ):
        raise HTTPException(422, detail="Ce lot est complet.")
    refs = previous_artifacts(db, source)
    ref = refs.get(body.kind)
    if not ref:
        raise HTTPException(404, detail="Résultat introuvable.")
    item = db.get(Artifact, ref["artifact_id"])
    if not item or aware(item.expires_at) <= utc_now():
        raise HTTPException(410, detail="Résultat expiré.")
    opts = normalize_options(body.options)
    title = source.title + " — suite"
    title = title[:180]
    project = Project(id=new_id(), user_id=user.id, title=title)
    db.add(project)
    db.flush()
    row = StudioRow(
        id=new_id(),
        batch_id=batch.id,
        user_id=user.id,
        project_id=project.id,
        title=title,
        options=opts,
        media={},
    )
    db.add(row)
    db.flush()
    media = {}
    with tempfile.TemporaryDirectory() as directory:
        for role, artifact in [
            ("source", item),
            (
                "transcript",
                (
                    db.get(Artifact, refs["document"]["artifact_id"])
                    if "document" in refs
                    else None
                ),
            ),
        ]:
            if artifact and aware(artifact.expires_at) > utc_now():
                path = Path(directory) / role
                media_storage.download_file(artifact.storage_key, path)
                if role == "transcript":
                    document = json.loads(path.read_text(encoding="utf-8"))
                    clip = next(
                        (
                            c
                            for c in document.get("clips", [])
                            if c.get("artifact_kind") == body.kind
                            or c.get("video_artifact_kind") == body.kind
                        ),
                        None,
                    )
                    if clip:
                        document = {
                            "schema": 1,
                            "duration_seconds": clip["duration_seconds"],
                            "cues": clip.get("cues", []),
                            "segments": clip.get("cues", []),
                            "original_text": "\n".join(
                                c["text"] for c in clip.get("cues", [])
                            ),
                            "clips": [],
                            "words": [],
                            "language": source.options.get("language", "fr"),
                            "title": clip.get("title", source.title),
                        }
                        path.write_text(
                            json.dumps(document, ensure_ascii=False), encoding="utf-8"
                        )
                    if not (document.get("cues") or document.get("segments")):
                        continue
                filename = (
                    Path(artifact.storage_key).name
                    if role == "source"
                    else "transcript.json"
                )
                media[role] = store_media(
                    db, row, role, path, filename, artifact.mime_type
                )
    row.media = media
    batch.updated_at = utc_now()
    db.commit()
    return row_response(db, row)
