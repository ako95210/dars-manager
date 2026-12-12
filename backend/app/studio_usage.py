"""Bind Studio provider calls to the accepted price and spending envelope."""

from __future__ import annotations

import math
import hashlib
import json
from datetime import timedelta
from sqlalchemy import select
from drsm_core import audio_duration
from .database import SessionLocal
from .models import Artifact, JobRecord, UsageEvent, utc_now
from .costs import reconcile_job_estimates
from .studio_models import StudioQuote


class StudioUsage:
    def __init__(self, job, session_factory=None):
        self.job = job
        self.sessions = session_factory or SessionLocal
        with self.sessions() as db:
            quote = db.get(StudioQuote, job.options.get("quote_id"))
            if quote is None or quote.user_id != job.user_id or not quote.accepted_at:
                raise ValueError("Le devis accepté de ce traitement est introuvable.")
            row = next(
                (
                    item
                    for item in quote.manifest["rows"]
                    if item["row_id"] == job.options.get("studio_row_id")
                ),
                None,
            )
            if row is None:
                raise ValueError("Ce projet ne figure pas dans le devis accepté.")
            operation = next(
                (
                    item
                    for item in row["operations"]
                    if item["step"] == job.options["step"]
                ),
                None,
            )
            if operation is None:
                raise ValueError("Cette opération n'a pas été acceptée.")
            self.charges = {c["unit"]: c for c in operation.get("charges", [])}
            self.quote_id = quote.id

    def reserve(self, quantities: dict[str, int]) -> None:
        """Reserve worst-case units before a request, surviving worker interruption."""
        with self.sessions() as db:
            record = db.scalar(
                select(JobRecord).where(JobRecord.id == self.job.id).with_for_update()
            )
            if record is None or record.worker_id != self.job.worker_id:
                raise ValueError("Ce traitement n'appartient plus au worker.")
            payload = dict(record.payload)
            metrics = dict(payload.get("metrics", {}))
            reserved = dict(metrics.get("studio_reserved_units", {}))
            for unit, count in quantities.items():
                charge = self.charges.get(unit)
                if (
                    charge is None
                    or count < 0
                    or reserved.get(unit, 0) + count > charge["quantity"]
                ):
                    raise ValueError(
                        "L'appel nécessaire dépasse le plafond accepté. Aucun nouvel appel payant n'a été lancé ; préparez un nouveau devis."
                    )
                reserved[unit] = reserved.get(unit, 0) + count
            metrics["studio_reserved_units"] = reserved
            payload["metrics"] = metrics
            record.payload = payload
            db.commit()
            self.job.metrics.update(metrics)

    def before_semantic(self, method: str, input_bound: int, output_bound: int):
        self.reserve({"input_token": input_bound, "output_token": output_bound})

    def record(
        self,
        *,
        provider,
        model,
        service,
        unit,
        quantity,
        key,
        request_id=None,
        details=None,
    ):
        charge = self.charges.get(unit)
        if (
            charge is None
            or charge["provider"] != provider
            or charge["model"] != model
            or charge["service"] != service
        ):
            raise ValueError(
                "Le fournisseur ou son modèle ne correspond pas au devis accepté."
            )
        with self.sessions() as db:
            if db.scalar(
                select(UsageEvent.id).where(UsageEvent.idempotency_key == key)
            ):
                return
            db.add(
                UsageEvent(
                    user_id=self.job.user_id,
                    project_id=self.job.project_id,
                    project_title=str(
                        self.job.options.get("options", {}).get("title", "")
                    ),
                    job_id=self.job.id,
                    provider=provider,
                    service=service,
                    model=model,
                    quantity=quantity,
                    unit=unit,
                    currency=charge["currency"],
                    amount_nanos=quantity * charge["unit_amount_nanos"],
                    status="confirmed",
                    price_rate_id=charge["price_rate_id"],
                    idempotency_key=key,
                    provider_request_id=request_id,
                    details={"quote_id": self.quote_id, **(details or {})},
                )
            )
            reconcile_job_estimates(db, self.job.id, service)
            db.commit()

    def transcription(self, call):
        self.record(
            provider=call.provider,
            model=call.model,
            service="transcription",
            unit="audio_second",
            quantity=math.ceil(call.duration_seconds),
            key=f"studio-transcription:{self.job.id}:{call.chunk_index}:{call.checksum_sha256}",
            request_id=call.request_id,
            details={"checkpoint_reused": call.reused},
        )

    def semantic(self, call):
        if not call.request_id:
            raise ValueError("L'appel IA n'a pas d'identifiant de rapprochement.")
        for unit, quantity in (
            ("input_token", call.input_tokens),
            ("output_token", call.output_tokens),
        ):
            self.record(
                provider=call.provider,
                model=call.model,
                service="content_analysis",
                unit=unit,
                quantity=quantity,
                key=f"studio-semantic:{self.job.id}:{call.request_id}:{unit}",
                request_id=call.request_id,
            )


class ReservedTranscriptionProvider:
    """The outer checkpoint calls this only on a genuine cache miss."""

    def __init__(self, provider, usage, storage, retention_seconds):
        self.provider, self.model = provider.provider, provider.model
        self.delegate, self.usage = provider, usage
        self.storage, self.retention = storage, retention_seconds

    def transcribe(self, path, language, *, prompt=None):
        from .studio_package import digest

        job = self.usage.job
        fingerprint = hashlib.sha256(
            f"{digest(path)}\0{language}\0{prompt or ''}\0{self.provider}\0{self.model}".encode()
        ).hexdigest()
        key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/transcription/intent-{fingerprint}.json"
        with self.usage.sessions() as db:
            if db.scalar(
                select(Artifact.id).where(
                    Artifact.job_id == job.id, Artifact.storage_key == key
                )
            ):
                raise ValueError(
                    "La réponse de la transcription précédente n'est pas disponible. Son état doit être vérifié avant de répéter un appel payant."
                )
        quantity = math.ceil(audio_duration(path))
        self.usage.reserve({"audio_second": quantity})
        marker = path.with_name(f"intent-{fingerprint}.json")
        marker.write_text(
            json.dumps({"state": "pending", "quantity": quantity}), encoding="utf-8"
        )
        try:
            self.storage.upload_file(key, marker, "application/json")
            with self.usage.sessions() as db:
                db.add(
                    Artifact(
                        user_id=job.user_id,
                        project_id=job.project_id,
                        job_id=job.id,
                        kind="transcription_checkpoint_guard",
                        mime_type="application/json",
                        storage_key=key,
                        size_bytes=marker.stat().st_size,
                        checksum_sha256=digest(marker),
                        storage_metered_at=utc_now(),
                        expires_at=utc_now() + timedelta(seconds=self.retention),
                    )
                )
                db.commit()
        finally:
            marker.unlink(missing_ok=True)
        return self.delegate.transcribe(path, language, prompt=prompt)
