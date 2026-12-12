"""Durable responses for paid Studio proofreading and editorial analysis."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from drsm_core import CoursePart
from .models import Artifact, utc_now
from .semantic_analysis import (
    SemanticAnalysisCall,
    SemanticAnalysisResult,
    TranscriptProofreadingResult,
    TranscriptUncertainty,
)


class CheckpointingSemanticAnalyzer:
    def __init__(
        self,
        analyzer,
        job,
        *,
        storage,
        session_factory,
        retention_seconds: int,
        before_request=None,
    ):
        self.provider, self.model = analyzer.provider, analyzer.model
        self._analyzer, self._job, self._storage = analyzer, job, storage
        self._sessions, self._retention = session_factory, retention_seconds
        self._before_request = before_request

    def _load(self, key: str, path: Path):
        with self._sessions() as db:
            row = db.scalar(
                select(Artifact).where(
                    Artifact.job_id == self._job.id,
                    Artifact.user_id == self._job.user_id,
                    Artifact.kind == "semantic_checkpoint",
                    Artifact.storage_key == key,
                )
            )
            if row is None:
                return None
            expected = row.checksum_sha256
        self._storage.download_file(key, path)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(
                "Le résultat IA sauvegardé est illisible. Aucun nouvel appel payant n'a été lancé."
            )
        payload = json.loads(raw)
        if payload.get("state") != "completed":
            raise ValueError(
                "L'état de la requête IA précédente est incertain. Vérifiez son coût avant une nouvelle demande ; aucun appel payant n'a été répété."
            )
        return payload["result"]

    def _save(self, key: str, path: Path, payload: dict) -> None:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        self._storage.upload_file(key, path, "application/json")
        with self._sessions() as db:
            row = db.scalar(
                select(Artifact).where(
                    Artifact.job_id == self._job.id,
                    Artifact.user_id == self._job.user_id,
                    Artifact.kind == "semantic_checkpoint",
                    Artifact.storage_key == key,
                )
            )
            if row is None:
                row = Artifact(
                    user_id=self._job.user_id,
                    project_id=self._job.project_id,
                    job_id=self._job.id,
                    kind="semantic_checkpoint",
                    mime_type="application/json",
                    storage_key=key,
                    storage_metered_at=utc_now(),
                    expires_at=utc_now() + timedelta(seconds=self._retention),
                )
                db.add(row)
            row.size_bytes, row.checksum_sha256 = path.stat().st_size, checksum
            db.commit()

    def _call(self, method: str, request: dict, invoke):
        serialized = json.dumps(
            {
                "schema": 1,
                "provider": self.provider,
                "model": self.model,
                "method": method,
                "request": request,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        job = self._job
        key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/semantic/{digest}.json"
        path = job.workspace / f"semantic-{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            cached = self._load(key, path)
            if cached is not None:
                return cached
            if self._before_request:
                self._before_request(
                    method,
                    2 * len(serialized.encode("utf-8")) + 10_000,
                    6_000 if method == "proofread_transcript" else 8_000,
                )
            # A durable intent makes an interrupted/unknown call fail closed on
            # retry rather than asking the provider to charge it a second time.
            self._save(key, path, {"schema": 1, "state": "pending", "method": method})
            result = invoke()
            if not result.call.request_id:
                result = replace(
                    result, call=replace(result.call, request_id=f"studio-{digest}")
                )
            payload = asdict(result)
            self._save(
                key,
                path,
                {
                    "schema": 1,
                    "state": "completed",
                    "method": method,
                    "result": payload,
                },
            )
            return payload
        finally:
            path.unlink(missing_ok=True)

    def analyze(self, segments, language):
        value = self._call(
            "analyze",
            {"segments": [asdict(item) for item in segments], "language": language},
            lambda: self._analyzer.analyze(segments, language),
        )
        return SemanticAnalysisResult(
            parts=tuple(CoursePart(**item) for item in value["parts"]),
            call=SemanticAnalysisCall(**value["call"]),
        )

    def proofread_transcript(
        self,
        texts,
        language,
        *,
        glossary_terms=None,
        context_before="",
        context_after="",
    ):
        kwargs = {
            "glossary_terms": glossary_terms or [],
            "context_before": context_before,
            "context_after": context_after,
        }
        value = self._call(
            "proofread_transcript",
            {"texts": texts, "language": language, **kwargs},
            lambda: self._analyzer.proofread_transcript(texts, language, **kwargs),
        )
        return TranscriptProofreadingResult(
            texts=tuple(value["texts"]),
            uncertainties=tuple(
                TranscriptUncertainty(**item) for item in value["uncertainties"]
            ),
            call=SemanticAnalysisCall(**value["call"]),
            learned_glossary_terms=tuple(value.get("learned_glossary_terms", [])),
        )
