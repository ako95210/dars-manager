"""Server-owned studio orchestration; human review never occupies a worker."""

from __future__ import annotations
import copy
import hashlib
import json
import time
from datetime import timedelta, timezone
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session
from .config import settings
from .database import SessionLocal
from .jobs import Job
from .models import Asset, Artifact, JobRecord, UsageEvent, new_id, utc_now
from .runtime import job_queue, storage
from .studio_models import StudioRow, StudioStep, StudioQuote

TERMINAL = {"completed", "failed", "cancelled", "expired"}


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def asset_spec(asset: Asset) -> dict:
    return {
        "asset_id": asset.id,
        "storage_key": asset.storage_key,
        "checksum_sha256": asset.checksum_sha256,
        "filename": asset.original_name,
        "content_type": asset.content_type,
        "expires_at": aware(asset.expires_at).isoformat(),
    }


def artifact_spec(artifact: Artifact) -> dict:
    return {
        "artifact_id": artifact.id,
        "job_id": artifact.job_id,
        "storage_key": artifact.storage_key,
        "checksum_sha256": artifact.checksum_sha256,
        "filename": Path(artifact.storage_key or artifact.kind).name,
        "content_type": artifact.mime_type,
        "expires_at": aware(artifact.expires_at).isoformat(),
    }


def step_kinds(row: StudioRow) -> list[str]:
    o = row.options
    supplied = bool(row.media.get("transcript"))
    needs_text = (
        o.get("transcribe")
        or o.get("subtitles")
        or o.get("shorts")
        or o.get("ai_correction")
    )
    kinds = ["prepare"]
    if needs_text and not supplied:
        kinds.append("transcribe")
    if o.get("subtitles") or supplied:
        kinds.append("subtitles")
    if o.get("ai_correction"):
        kinds.append("proofread")
    review_text = o.get("subtitles") or supplied or o.get("ai_correction")
    if o.get("shorts"):
        kinds.append("clips")
        if o.get("audio_review"):
            kinds.append("review_audio")
        # Validate source-timeline text before deriving each clip's own cues and
        # bundles. Reviewing afterwards would leave videos/ZIPs with old text.
        if review_text:
            kinds.append("review_subtitles")
        kinds.append("clips_export")
    else:
        if o.get("audio_review"):
            kinds.extend(["review_audio", "audio_edit"])
        if review_text:
            kinds.append("review_subtitles")
    if o.get("montage") or (
        o.get("subtitles") and row.media.get("source", {}).get("has_video")
    ):
        kinds.append("render")
    kinds.append("export")
    return kinds


def row_signature(db: Session, row: StudioRow) -> str:
    sources = {}
    for role, ref in row.media.items():
        asset = db.get(Asset, ref.get("asset_id"))
        sources[role] = {
            "asset_id": ref.get("asset_id"),
            "checksum": asset.checksum_sha256 if asset else None,
            "duration": ref.get("duration_seconds"),
        }
    value = {
        "row_id": row.id,
        "revision": row.revision,
        "title": row.title,
        "options": row.options,
        "sources": sources,
    }
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def previous_artifacts(db: Session, row: StudioRow) -> dict:
    result = {}
    steps = db.scalars(
        select(StudioStep)
        .where(StudioStep.row_id == row.id, StudioStep.state == "completed")
        .order_by(StudioStep.position)
    ).all()
    for step in steps:
        if not step.job_id:
            continue
        for item in db.scalars(
            select(Artifact).where(
                Artifact.job_id == step.job_id, Artifact.user_id == row.user_id
            )
        ).all():
            if "checkpoint" not in item.kind:
                result[item.kind] = artifact_spec(item)
    return result


def _source_refs(db: Session, row: StudioRow) -> dict:
    result = {}
    for role, ref in row.media.items():
        item = db.get(Asset, ref.get("asset_id"))
        if (
            item is None
            or item.user_id != row.user_id
            or item.project_id != row.project_id
            or not item.storage_key
            or aware(item.expires_at) <= utc_now()
        ):
            raise ValueError(
                "Un média a expiré. Remettez-le à disposition dans un nouveau projet ; aucun traitement payant n'a été relancé."
            )
        result[role] = asset_spec(item)
    return result


def _new_job(db: Session, row: StudioRow, step: StudioStep) -> str:
    media = _source_refs(db, row)
    previous = previous_artifacts(db, row)
    for ref in previous.values():
        if (
            aware(__import__("datetime").datetime.fromisoformat(ref["expires_at"]))
            <= utc_now()
        ):
            raise ValueError(
                "Les résultats intermédiaires ont expiré. Créez un nouveau projet avec les médias conservés."
            )
    job_id = new_id()
    workspace = storage.workspace_path(row.user_id, job_id)
    job = Job(
        id=job_id,
        user_id=row.user_id,
        project_id=row.project_id,
        workspace=workspace,
        input_path=workspace
        / ("source" + Path(media["source"]["filename"]).suffix.lower()),
        model_name=(
            settings.transcription_model
            if row.options.get("transcription_mode") == "cloud"
            else settings.local_whisper_model
        ),
        language=row.options.get("language", "fr"),
        cpu_threads=settings.whisper_cpu_threads,
        tool="studio_step",
        execution_backend="worker",
        source_asset_id=media["source"]["asset_id"],
        source_expires_at=media["source"]["expires_at"],
        options={
            "studio_row_id": row.id,
            "studio_step_id": step.id,
            "step": step.kind,
            "media": media,
            "previous_artifacts": previous,
            "document_override": row.review_document,
            "options": {**row.options, "title": row.title},
            "quote_id": row.accepted_quote_id,
        },
        stage=step.kind,
        message="En attente du traitement",
    )
    payload = job.record()
    record = JobRecord(
        id=job_id,
        user_id=row.user_id,
        project_id=row.project_id,
        tool="studio_step",
        model_name=job.model_name,
        language=job.language,
        state="queued",
        stage=step.kind,
        message=job.message,
        progress=0,
        execution_backend="worker",
        payload=payload,
        expires_at=utc_now() + timedelta(seconds=settings.media_retention_seconds),
    )
    db.add(record)
    db.flush()
    step.job_id = job_id
    step.state = "queued"
    row.state = "queued"
    row.message = "En attente du traitement"
    row.updated_at = utc_now()
    # The accepted price snapshot, rather than the mutable current price table,
    # supplies the estimate. Actual provider consumption is recorded by workers.
    quote = (
        db.get(StudioQuote, row.accepted_quote_id) if row.accepted_quote_id else None
    )
    if quote:
        spec = next(
            (x for x in quote.manifest.get("rows", []) if x["row_id"] == row.id), {}
        )
        for i, operation in enumerate(spec.get("operations", [])):
            if operation.get("step") != step.kind:
                continue
            for j, charge in enumerate(operation.get("charges", [])):
                db.add(
                    UsageEvent(
                        user_id=row.user_id,
                        project_id=row.project_id,
                        project_title=row.title,
                        job_id=job_id,
                        provider=charge["provider"],
                        service=charge["service"],
                        model=charge["model"],
                        quantity=charge["quantity"],
                        unit=charge["unit"],
                        currency=charge["currency"],
                        amount_nanos=charge["amount_nanos"],
                        status="estimated",
                        price_rate_id=charge["price_rate_id"],
                        idempotency_key=f"studio:{step.id}:estimate:{i}:{j}",
                        details={
                            "quote_id": quote.id,
                            "accepted_at": aware(quote.accepted_at).isoformat(),
                        },
                    )
                )
    return job_id


def advance_row(db: Session, row: StudioRow) -> list[str]:
    if row.state in TERMINAL or row.state == "draft":
        return []
    steps = db.scalars(
        select(StudioStep)
        .where(StudioStep.row_id == row.id)
        .order_by(StudioStep.position)
    ).all()
    for step in steps:
        if step.state in {"queued", "running"} and step.job_id:
            job = db.get(JobRecord, step.job_id)
            if job is None:
                step.state = "failed"
                step.message = "Traitement introuvable"
            elif job.state in {"completed", "failed", "cancelled", "expired"}:
                step.state = job.state
                step.message = (
                    str(job.payload.get("error") or job.message)
                    if job.state == "failed"
                    else job.message
                )
                step.result = copy.deepcopy(
                    job.payload.get("metrics", {}).get("studio_data", {})
                )
                # A new worker document supersedes the review input once consumed.
                if (
                    job.state == "completed"
                    and row.review_document
                    and step.kind not in {"prepare", "transcribe"}
                ):
                    row.review_document = None
            else:
                row.state = "running" if job.state == "running" else "queued"
                row.message = job.message
                step.state = "running" if job.state == "running" else "queued"
                return []
        if step.state in {"failed", "cancelled", "expired"}:
            row.state = step.state
            row.message = step.message or "Traitement interrompu"
            return []
        if step.state == "completed":
            continue
        if step.kind.startswith("review_"):
            if step.kind == "review_subtitles":
                required = bool(row.options.get("subtitle_review")) or any(
                    s.result.get("review_required")
                    for s in steps
                    if s.state == "completed"
                    and s.kind in {"transcribe", "subtitles", "proofread"}
                )
                if not required:
                    step.state = "completed"
                    continue
            try:
                _source_refs(db, row)
            except ValueError as exc:
                row.state = "expired"
                row.message = str(exc)
                step.state = "expired"
                return []
            step.state = "action_required"
            row.state = "action_required"
            row.message = (
                "Vérifiez les extraits et continuez"
                if row.options.get("shorts") and step.kind == "review_audio"
                else (
                    "Relisez les sous-titres et continuez"
                    if step.kind == "review_subtitles"
                    else "Ajustez l’audio et continuez"
                )
            )
            return []
        try:
            return [_new_job(db, row, step)]
        except ValueError as exc:
            row.state = "expired"
            row.message = str(exc)
            step.state = "expired"
            step.message = str(exc)
            return []
    row.state = "completed"
    row.message = "Résultats prêts"
    row.updated_at = utc_now()
    return []


def notify_jobs(ids: list[str]) -> None:
    for job_id in ids:
        try:
            job_queue.enqueue(job_id)
        except Exception:
            # PostgreSQL queue polling recovers a failed Redis notification.
            pass


def dispatch_ready() -> list[str]:
    ids = []
    with SessionLocal() as db:
        rows = db.scalars(
            select(StudioRow)
            .where(StudioRow.state.in_({"queued", "running", "action_required"}))
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            ids.extend(advance_row(db, row))
        db.commit()
    notify_jobs(ids)
    return ids


def job_finished(job_id: str) -> list[str]:
    ids = []
    with SessionLocal() as db:
        step = db.scalar(select(StudioStep).where(StudioStep.job_id == job_id))
        if not step:
            return []
        row = db.scalar(
            select(StudioRow).where(StudioRow.id == step.row_id).with_for_update()
        )
        if row:
            ids = advance_row(db, row)
        db.commit()
    notify_jobs(ids)
    return ids
