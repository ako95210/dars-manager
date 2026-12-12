from __future__ import annotations

import math
from datetime import timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import require_client
from .config import settings
from .database import get_db
from .editor import analysis_artifact, child_artifact, owned_completed_job
from .jobs import Job, TERMINAL_STATES
from .models import Artifact, Asset, User, utc_now
from .runtime import job_queue, manager


router = APIRouter(prefix="/api/jobs", tags=["audio-adjustments"])
AUDIO_ADJUSTMENT_VERSION = 1


class FiniteAudioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def reject_nonfinite(cls, data: Any) -> Any:
        def check(value: Any) -> None:
            if isinstance(value, float) and not math.isfinite(value):
                raise HTTPException(status_code=422, detail="Les réglages audio doivent contenir des nombres finis.")
            if isinstance(value, dict):
                for child in value.values():
                    check(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    check(child)
        check(data)
        return data


class AudioInspectionRequest(FiniteAudioRequest):
    audio_export_job_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    threshold_db: float = Field(default=-40, ge=-70, le=-15)
    min_silence_seconds: float = Field(default=0.6, ge=0.2, le=10)


class AudioAdjustmentSettings(FiniteAudioRequest):
    keep_ranges: list[tuple[float, float]] = Field(min_length=1, max_length=200)
    gain_db: float = Field(default=0, ge=-24, le=12)
    normalize: bool = False
    fade_in_seconds: float = Field(default=0, ge=0, le=5)
    fade_out_seconds: float = Field(default=0, ge=0, le=5)
    voice_asset_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    voice_position: Literal["intro", "outro"] = "intro"
    voice_text: str = Field(default="", max_length=2000)

    @field_validator("voice_text", mode="before")
    @classmethod
    def clean_voice_text(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_ranges(self) -> AudioAdjustmentSettings:
        previous_end = 0.0
        for start, end in self.keep_ranges:
            if not math.isfinite(start) or not math.isfinite(end) or start < previous_end or end - start < 0.02 - 1e-9:
                raise ValueError("Les plages doivent être ordonnées, sans chevauchement et durer au moins 0,02 seconde.")
            previous_end = end
        if self.voice_text and not self.voice_asset_id:
            raise ValueError("Le texte de voix nécessite un fichier vocal.")
        return self


class AudioAdjustmentRequest(AudioAdjustmentSettings):
    checksum_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    audio_export_job_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    title: str = Field(default="Audio ajusté", min_length=1, max_length=180)

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


def media_available(artifact: Artifact | Asset) -> bool:
    expires = artifact.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return bool(artifact.storage_key and (expires is None or expires > utc_now()))


def selected_source(db: Session, user_id: str, source_id: str, audio_id: str) -> tuple[Job, Job, Artifact]:
    source = owned_completed_job(user_id, source_id)
    if source.tool != "audio_pipeline" or source.execution_backend != "worker":
        raise HTTPException(status_code=409, detail="Ce cours ne permet pas les ajustements audio.")
    audio, artifact = child_artifact(db, source, user_id, audio_id, "audio_selection", "selection_audio")
    if not media_available(artifact):
        raise HTTPException(status_code=410, detail="Cet extrait audio a expiré.")
    return source, audio, artifact


def linked_adjustment(db: Session, source: Job, user_id: str, adjustment_id: str, audio_id: str | None) -> tuple[Job, Artifact]:
    if not audio_id:
        raise HTTPException(status_code=422, detail="Choisissez l'extrait source de cet ajustement.")
    adjustment, artifact = child_artifact(db, source, user_id, adjustment_id, "audio_adjustment", "selection_audio")
    if adjustment.options.get("audio_export_job_id") != audio_id:
        raise HTTPException(status_code=422, detail="Cet ajustement appartient à un autre extrait audio.")
    if not media_available(artifact):
        raise HTTPException(status_code=410, detail="Cet ajustement audio a expiré.")
    return adjustment, artifact


def enqueue_unique(db: Session, source: Job, tool: str, signature: dict[str, Any]) -> dict[str, Any]:
    previous = [item for item in manager.list_for_user(source.user_id, source.project_id)
                if item.tool == tool and item.options.get("source_job_id") == source.id]
    for item in previous:
        if item.state not in {"failed", "cancelled", "expired"} and all(item.options.get(key) == value for key, value in signature.items()):
            if item.state == "completed":
                kind = "audio_inspection" if tool == "audio_inspection" else "selection_audio"
                artifact = db.scalar(select(Artifact).where(Artifact.job_id == item.id, Artifact.user_id == source.user_id,
                                     Artifact.project_id == source.project_id, Artifact.kind == kind))
                if artifact is None or not media_available(artifact):
                    continue
            return item.public()
    if any(item.state not in TERMINAL_STATES for item in previous):
        raise HTTPException(status_code=409, detail="Un ajustement ou une analyse audio est déjà en cours pour ce cours.")
    job = manager.create(source.user_id, source.project_id,
                         "audio-inspection.json" if tool == "audio_inspection" else "audio-ajuste.wav",
                         "", source.language, settings.whisper_cpu_threads,
                         execution_backend="worker", allocate_workspace=False, tool=tool,
                         options={"source_job_id": source.id, **signature})
    try:
        job_queue.enqueue(job.id)
    except Exception:
        pass  # The database polling worker also finds queued jobs.
    return job.public()


@router.post("/{job_id}/audio-adjustments/inspect", status_code=202)
def inspect_selection(job_id: str, request: AudioInspectionRequest,
                      user: User = Depends(require_client), db: Session = Depends(get_db)) -> dict[str, Any]:
    source, audio, artifact = selected_source(db, user.id, job_id, request.audio_export_job_id)
    return enqueue_unique(db, source, "audio_inspection", {
        "audio_export_job_id": audio.id,
        "source_audio_checksum": artifact.checksum_sha256,
        "threshold_db": request.threshold_db,
        "min_silence_seconds": request.min_silence_seconds,
        "adjustment_version": AUDIO_ADJUSTMENT_VERSION,
    })


@router.post("/{job_id}/audio-adjustments", status_code=202)
def create_adjustment(job_id: str, request: AudioAdjustmentRequest,
                      user: User = Depends(require_client), db: Session = Depends(get_db)) -> dict[str, Any]:
    source, audio, artifact = selected_source(db, user.id, job_id, request.audio_export_job_id)
    analysis = analysis_artifact(db, source, user.id, for_update=True)
    if analysis.checksum_sha256 != request.checksum_sha256:
        raise HTTPException(status_code=409, detail="L'analyse a changé. Enregistrez ou rechargez vos corrections.")
    duration = float(audio.metrics.get("duration_seconds", 0) or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise HTTPException(status_code=422, detail="La durée de l'extrait audio est inconnue.")
    if any(end > duration + 0.001 for _, end in request.keep_ranges):
        raise HTTPException(status_code=422, detail="Une plage dépasse la durée de l'extrait audio.")
    kept_duration = sum(end - start for start, end in request.keep_ranges)
    if request.fade_in_seconds + request.fade_out_seconds > kept_duration:
        raise HTTPException(status_code=422, detail="Les fondus dépassent la durée des passages conservés.")
    voice_checksum = None
    if request.voice_asset_id:
        voice = db.scalar(select(Asset).where(Asset.id == request.voice_asset_id,
                          Asset.user_id == user.id, Asset.project_id == source.project_id,
                          Asset.kind == "source_audio", Asset.status == "ready"))
        if voice is None:
            raise HTTPException(status_code=404, detail="Fichier vocal introuvable dans ce projet.")
        if not media_available(voice):
            raise HTTPException(status_code=410, detail="Le fichier vocal a expiré. Importez-le à nouveau.")
        if not voice.checksum_sha256:
            raise HTTPException(status_code=409, detail="L'import du fichier vocal n'est pas terminé.")
        voice_checksum = voice.checksum_sha256
    edit_settings = request.model_dump(mode="json", exclude={"checksum_sha256", "audio_export_job_id", "title"})
    return enqueue_unique(db, source, "audio_adjustment", {
        "audio_export_job_id": audio.id,
        "analysis_checksum": request.checksum_sha256,
        "source_audio_checksum": artifact.checksum_sha256,
        "voice_checksum": voice_checksum,
        "title": request.title,
        "settings": edit_settings,
        "adjustment_version": AUDIO_ADJUSTMENT_VERSION,
    })
