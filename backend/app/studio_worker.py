"""Bridge the durable worker to Studio's independent, checkpointed steps."""

from __future__ import annotations

import logging
import re
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select, update

from drsm_core import AnalysisCancelled
from .config import settings
from .database import SessionLocal
from .media_lifecycle import aware, meter_media
from .models import Artifact, Asset, JobRecord, utc_now
from .runtime import media_storage, storage
from .studio_package import digest
from .transcription_checkpoint import CheckpointingTranscriptionProvider

logger = logging.getLogger("dars.studio.worker")
SAFE_KIND = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def materialize(job, spec: dict, label: str, index: int) -> Path:
    """Resolve an immutable reference against ownership records, then verify bytes."""
    if not isinstance(spec, dict):
        raise ValueError("Référence média invalide.")
    with SessionLocal() as db:
        if spec.get("asset_id"):
            record = db.get(Asset, spec["asset_id"])
            if record is not None and record.status != "ready":
                record = None
        elif spec.get("artifact_id"):
            record = db.get(Artifact, spec["artifact_id"])
        else:
            record = None
        if (
            record is None
            or record.user_id != job.user_id
            or record.project_id != job.project_id
        ):
            raise ValueError("Média indisponible pour ce projet.")
        if aware(record.expires_at) <= utc_now():
            raise ValueError(
                "Média expiré. Remettez les fichiers à disposition avant de reprendre."
            )
        if not record.storage_key or record.storage_key != spec.get("storage_key"):
            raise ValueError("La référence média a changé depuis le lancement.")
        if not record.checksum_sha256 or record.checksum_sha256 != spec.get(
            "checksum_sha256"
        ):
            raise ValueError("L'empreinte du média a changé depuis le lancement.")
        key, checksum = record.storage_key, record.checksum_sha256
        filename = str(spec.get("filename") or key.rsplit("/", 1)[-1])
    suffix = Path(filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".bin"
    target = job.workspace / f"input-{index}-{label}{suffix}"
    media_storage.download_file(key, target)
    if digest(target) != checksum:
        raise ValueError("Le média téléchargé est endommagé ou a été modifié.")
    return target


def store_results(job, result) -> None:
    expiration = utc_now() + timedelta(seconds=settings.media_retention_seconds)
    outputs = {}
    rows = []
    for kind, (path, mime_type) in result.artifacts.items():
        if not SAFE_KIND.fullmatch(kind):
            raise ValueError("Type de résultat non pris en charge.")
        path = Path(path)
        if not path.is_file() or not path.resolve().is_relative_to(
            job.workspace.resolve()
        ):
            raise ValueError("Un résultat n'appartient pas au traitement.")
        key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/{kind}{path.suffix}"
        checksum = digest(path)
        media_storage.upload_file(key, path, mime_type)
        rows.append(
            Artifact(
                user_id=job.user_id,
                project_id=job.project_id,
                job_id=job.id,
                kind=kind,
                mime_type=mime_type,
                size_bytes=path.stat().st_size,
                storage_key=key,
                checksum_sha256=checksum,
                storage_metered_at=utc_now(),
                expires_at=expiration,
            )
        )
        outputs[kind] = key
    with SessionLocal() as db:
        for previous in db.scalars(
            select(Artifact).where(
                Artifact.job_id == job.id, Artifact.kind.in_(outputs)
            )
        ):
            meter_media(db, previous)
            db.delete(previous)
        db.add_all(rows)
        db.commit()
    job.artifacts = outputs


def process_studio_step(worker, job, heartbeat_stopped, heartbeat) -> bool:
    from .studio_media import run_studio_step
    from .studio_orchestration import job_finished
    from .studio_semantic_checkpoint import CheckpointingSemanticAnalyzer
    from .studio_usage import StudioUsage, ReservedTranscriptionProvider

    try:
        worker._wait_if_paused(job)
        inputs = {}
        references = dict(job.options.get("media", {}))
        for name, reference in job.options.get("previous_artifacts", {}).items():
            # A generated TXT is an output, not a newly supplied transcript.
            references["transcript_output" if name == "transcript" else name] = (
                reference
            )
        if job.options.get("document_override"):
            references["document"] = job.options["document_override"]
        for index, (name, reference) in enumerate(references.items()):
            if not SAFE_KIND.fullmatch(name):
                raise ValueError("Nom de média invalide.")
            worker._wait_if_paused(job)
            inputs[name] = materialize(job, reference, name, index)
        options = dict(job.options.get("options", {}))
        options.update(
            local_model=settings.local_whisper_model,
            alignment_model=settings.local_whisper_model,
            cpu_threads=settings.whisper_cpu_threads,
            chunk_seconds=settings.transcription_chunk_seconds,
            chunk_overlap_seconds=settings.transcription_chunk_overlap_seconds,
            chunk_max_bytes=settings.transcription_chunk_max_bytes,
        )
        step = str(job.options.get("step", ""))
        usage = StudioUsage(job)
        provider = None
        if step == "transcribe" and options.get("transcription_mode") == "cloud":
            if worker.transcription_provider is None:
                raise ValueError("La transcription cloud n'est pas configurée.")
            charge = usage.charges.get("audio_second", {})
            if (
                charge.get("model") != worker.transcription_provider.model
                or charge.get("provider") != worker.transcription_provider.provider
            ):
                raise ValueError(
                    "Le fournisseur de transcription a changé ; un nouveau devis est nécessaire."
                )
            from .transcription import OpenAIWhisperProvider

            delegate = worker.transcription_provider
            if isinstance(delegate, OpenAIWhisperProvider):
                # Extra provider calls to repair repetitions are not part of the
                # user's quote. Preserve legacy behavior outside Studio.
                delegate = OpenAIWhisperProvider(
                    api_key="",
                    model=delegate.model,
                    client=delegate.client,
                    repair_repetitions=False,
                )
            provider = CheckpointingTranscriptionProvider(
                ReservedTranscriptionProvider(
                    delegate, usage, media_storage, settings.media_retention_seconds
                ),
                job,
                storage=media_storage,
                session_factory=SessionLocal,
                retention_seconds=settings.media_retention_seconds,
            )
        analyzer = None
        if step in {"proofread", "clips"} and worker.semantic_analyzer is not None:
            if step == "proofread" or options.get("shorts_mode") == "ai":
                charge = usage.charges.get("input_token", {})
                if (
                    charge.get("model") != worker.semantic_analyzer.model
                    or charge.get("provider") != worker.semantic_analyzer.provider
                ):
                    raise ValueError(
                        "Le service IA a changé ; un nouveau devis est nécessaire."
                    )
            analyzer = CheckpointingSemanticAnalyzer(
                worker.semantic_analyzer,
                job,
                storage=media_storage,
                session_factory=SessionLocal,
                retention_seconds=settings.media_retention_seconds,
                before_request=usage.before_semantic,
            )
        result = run_studio_step(
            step,
            job.workspace,
            inputs=inputs,
            options=options,
            transcription_provider=provider,
            semantic_analyzer=analyzer,
            on_transcription_usage=usage.transcription,
            on_semantic_usage=usage.semantic,
            progress=lambda event: worker._save_progress(job, event),
            control=lambda: worker._wait_if_paused(job),
        )
        worker._wait_if_paused(job)
        store_results(job, result)
        worker._wait_if_paused(job)
        job.metrics = {
            **job.metrics,
            "studio_data": {
                key: value
                for key, value in result.data.items()
                if key
                in {
                    "duration_seconds",
                    "review_required",
                    "source_is_video",
                    "warnings",
                    "alignment_method",
                }
            },
        }
        job.state, job.stage, job.message, job.progress = (
            "completed",
            "done",
            "Étape terminée",
            1.0,
        )
        job.error = None
    except AnalysisCancelled:
        job.state, job.message = "cancelled", "Traitement annulé"
    except Exception as exc:
        job.state, job.stage, job.message = (
            "failed",
            "failed",
            "Le traitement nécessite une intervention.",
        )
        job.error = str(exc)
        logger.exception("Studio step failed: %s", job.id)
    finally:
        heartbeat_stopped.set()
        heartbeat.join(timeout=2)
        with SessionLocal() as db:
            current = db.get(JobRecord, job.id)
            if current is not None and current.worker_id == worker.worker_id:
                if current.state in {"cancelled", "cancelling"}:
                    job.state, job.message = "cancelled", "Traitement annulé"
                job.worker_id = None
                job.lease_expires_at = None
                job.updated_at = time.time()
                db.execute(
                    update(JobRecord)
                    .where(
                        JobRecord.id == job.id, JobRecord.worker_id == worker.worker_id
                    )
                    .values(
                        state=job.state,
                        stage=job.stage,
                        message=job.message,
                        progress=round(job.progress * 100),
                        worker_id=None,
                        lease_expires_at=None,
                        payload=job.record(),
                        updated_at=utc_now(),
                    )
                )
                db.commit()
        storage.remove_workspace(job.workspace)
    try:
        job_finished(job.id)
    except Exception:
        # dispatch_ready reconciles completed jobs on the next worker iteration.
        logger.exception("Studio transition will be retried: %s", job.id)
    return True
