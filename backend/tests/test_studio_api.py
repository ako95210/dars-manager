from __future__ import annotations
import copy
import hashlib
import io
import json
import tempfile
import unittest
import uuid
import wave
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from backend.app import studio, studio_orchestration as orchestration
from backend.app.auth import require_client
from backend.app.costs import seed_default_rates
from backend.app.database import Base, get_db
from backend.app.models import User, JobRecord, Artifact, Asset, UsageEvent, utc_now
from backend.app.studio_models import StudioBatch, StudioRow, StudioStep, StudioQuote
from backend.app.media_storage import LocalMediaStorage
from backend.app.storage import TemporaryStorage


class StudioApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.engine = create_engine(
            f"sqlite:///{self.root}/test.db", connect_args={"check_same_thread": False}
        )
        self.stack.callback(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.media = LocalMediaStorage(self.root / "media")
        self.storage = TemporaryStorage(self.root / "work", 3600)
        self.settings = replace(
            studio.settings,
            transcription_backend="openai",
            semantic_analysis_backend="openai",
            media_retention_seconds=604800,
        )
        for module in (studio, orchestration):
            for name, value in [
                ("settings", self.settings),
                ("media_storage", self.media),
                ("storage", self.storage),
                ("SessionLocal", self.sessions),
                ("job_queue", Mock()),
            ]:
                if hasattr(module, name):
                    self.stack.enter_context(patch.object(module, name, value))
        with self.sessions() as db:
            self.owner = User(
                id=uuid.uuid4().hex,
                email="studio@example.com",
                display_name="Studio",
                password_hash="unused",
                email_verified_at=utc_now(),
            )
            self.other = User(
                id=uuid.uuid4().hex,
                email="other@example.com",
                display_name="Other",
                password_hash="unused",
                email_verified_at=utc_now(),
            )
            db.add_all([self.owner, self.other])
            seed_default_rates(db)
            db.commit()
        self.app = FastAPI()
        self.app.include_router(studio.router)
        self.app.dependency_overrides[require_client] = lambda: self.owner

        def db_session():
            with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = db_session
        self.client = TestClient(self.app)
        self.stack.callback(self.client.close)
        self.batch = self.client.post(
            "/api/studio/batches", json={"title": "Lot de test"}
        ).json()
        wav = io.BytesIO()
        with wave.open(wav, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(8000)
            f.writeframes(b"\0\0" * 8000 * 3)
        self.wav = wav.getvalue()

    def row(self, **opts):
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/rows",
            files={"source": ("audio.wav", self.wav, "audio/wav")},
            data={"options": json.dumps(opts)},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def quote(self, rows):
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/quote",
            json={"row_ids": [r["id"] for r in rows]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def launch(self, quote, confirmed=True):
        return self.client.post(
            f"/api/studio/batches/{self.batch['id']}/launch",
            json={"quote_id": quote["id"], "cost_confirmed": confirmed},
        )

    def complete(self, row_id, document=None, data=None):
        with self.sessions() as db:
            step = db.scalar(
                select(StudioStep)
                .where(StudioStep.row_id == row_id, StudioStep.state == "queued")
                .order_by(StudioStep.position)
            )
            self.assertIsNotNone(step)
            job = db.get(JobRecord, step.job_id)
            job.state = "completed"
            job.progress = 100
            job.message = "Prêt"
            job.payload = {
                **job.payload,
                "state": "completed",
                "progress": 1,
                "metrics": {"studio_data": data or {}},
                "artifacts": {},
            }
            if document is not None:
                path = self.root / "doc.json"
                path.write_text(json.dumps(document))
                key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/document.json"
                self.media.upload_file(key, path, "application/json")
                db.add(
                    Artifact(
                        user_id=job.user_id,
                        project_id=job.project_id,
                        job_id=job.id,
                        kind="document",
                        mime_type="application/json",
                        size_bytes=path.stat().st_size,
                        storage_key=key,
                        checksum_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                        expires_at=utc_now() + timedelta(days=7),
                    )
                )
                job.payload = {**job.payload, "artifacts": {"document": key}}
            db.commit()
            job_id = job.id
        orchestration.job_finished(job_id)

    def test_project_routes_identify_studio_batch_without_changing_legacy_projects(
        self,
    ):
        from backend.app.projects import router as project_router

        self.app.include_router(project_router)
        row = self.row()
        with self.sessions() as db:
            project_id = db.get(StudioRow, row["id"]).project_id
        response = self.client.get(f"/api/projects/{project_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["studio_batch_id"], self.batch["id"])
        projects = self.client.get("/api/projects").json()
        listed = next(project for project in projects if project["id"] == project_id)
        self.assertEqual(listed["studio_batch_id"], self.batch["id"])
        legacy = self.client.post("/api/projects", json={"title": "Cours classique"})
        self.assertEqual(legacy.status_code, 201, legacy.text)
        self.assertIsNone(legacy.json()["studio_batch_id"])

    def test_ten_rows_launch_only_four_and_idempotence(self):
        rows = [self.row() for _ in range(10)]
        quote = self.quote(rows[:4])
        response = self.launch(quote)
        self.assertEqual(response.status_code, 200, response.text)
        repeat = self.launch(quote)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 4)
            actual = db.scalars(
                select(StudioRow).where(StudioRow.batch_id == self.batch["id"])
            ).all()
            self.assertEqual(sum(r.state == "draft" for r in actual), 6)
            self.assertEqual(sum(r.state == "queued" for r in actual), 4)

    def test_paid_consent_required_even_without_budget_threshold(self):
        row = self.row(transcription_mode="cloud")
        quote = self.quote([row])
        self.assertTrue(quote["requires_confirmation"])
        self.assertGreater(float(quote["max_amount"]), 0)
        self.assertEqual(self.launch(quote, False).status_code, 409)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 0)
        self.assertEqual(self.launch(quote).status_code, 200)
        self.complete(
            row["id"]
        )  # queues paid transcription and records frozen estimate
        with self.sessions() as db:
            charges = db.scalars(select(UsageEvent)).all()
            self.assertEqual(len(charges), 1)
            self.assertEqual(charges[0].status, "estimated")

    def test_quote_invalidated_when_options_change(self):
        row = self.row()
        quote = self.quote([row])
        result = self.client.patch(
            f"/api/studio/rows/{row['id']}", json={"options": {"language": "ar"}}
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.launch(quote).status_code, 409)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 0)

    def test_expired_quote_rejected(self):
        row = self.row()
        quote = self.quote([row])
        with self.sessions() as db:
            q = db.get(StudioQuote, quote["id"])
            q.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        self.assertEqual(self.launch(quote).status_code, 409)

    def test_owner_isolation_and_mixed_batch_rejected(self):
        row = self.row()
        quote = self.quote([row])
        self.app.dependency_overrides[require_client] = lambda: self.other
        for url in [
            f"/api/studio/batches/{self.batch['id']}",
            f"/api/studio/rows/{row['id']}/results",
            f"/api/studio/rows/{row['id']}/media/source",
        ]:
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.launch(quote).status_code, 404)

    def test_audio_review_is_persistent_and_independent(self):
        first = self.row(transcribe=False, audio_review=True)
        second = self.row()
        self.launch(self.quote([first, second]))
        document = {
            "duration_seconds": 3,
            "segments": [],
            "cues": [],
            "source_is_video": False,
        }
        self.complete(first["id"], document)
        for _ in range(2):
            orchestration.dispatch_ready()
        with self.sessions() as db:
            self.assertEqual(db.get(StudioRow, first["id"]).state, "action_required")
            self.assertEqual(db.get(StudioRow, second["id"]).state, "queued")
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 2)
        response = self.client.get(f"/api/studio/rows/{first['id']}/review")
        self.assertEqual(response.status_code, 200, response.text)
        continued = self.client.post(
            f"/api/studio/rows/{first['id']}/continue",
            json={
                "document": {**document, "audio_settings": {"keep_ranges": [[0, 2]]}}
            },
        )
        self.assertEqual(continued.status_code, 200, continued.text)
        with self.sessions() as db:
            step = db.scalar(
                select(StudioStep).where(
                    StudioStep.row_id == first["id"], StudioStep.state == "queued"
                )
            )
            job = db.get(JobRecord, step.job_id)
            self.assertEqual(step.kind, "audio_edit")
            self.assertIsNotNone(job.payload["options"]["document_override"])

    def test_supplied_transcript_does_not_schedule_cloud_transcription(self):
        row = self.row(subtitles=True, transcription_mode="cloud")
        response = self.client.post(
            f"/api/studio/rows/{row['id']}/media",
            data={"role": "transcript"},
            files={"file": ("texte.txt", b"Bonjour le monde", "text/plain")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        quote = self.quote([row])
        self.assertEqual(float(quote["amount"]), 0)
        self.assertNotIn(
            "transcribe", [o["step"] for o in quote["rows"][0]["operations"]]
        )

    def test_montage_requires_background_before_launch(self):
        row = self.row(montage=True, transcribe=False)
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/quote",
            json={"row_ids": [row["id"]]},
        )
        self.assertEqual(response.status_code, 422)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 0)

    def test_expired_media_in_review_becomes_expired_without_new_job(self):
        row = self.row(transcribe=False, audio_review=True)
        self.launch(self.quote([row]))
        self.complete(row["id"], {"duration_seconds": 3})
        with self.sessions() as db:
            asset = db.get(
                Asset, db.get(StudioRow, row["id"]).media["source"]["asset_id"]
            )
            asset.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        orchestration.dispatch_ready()
        with self.sessions() as db:
            self.assertEqual(db.get(StudioRow, row["id"]).state, "expired")
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 1)

    def test_cancel_does_not_advance_other_stages(self):
        row = self.row()
        self.launch(self.quote([row]))
        self.assertEqual(
            self.client.post(f"/api/studio/rows/{row['id']}/cancel").status_code, 200
        )
        orchestration.dispatch_ready()
        with self.sessions() as db:
            self.assertEqual(db.get(StudioRow, row["id"]).state, "cancelled")
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 1)
            self.assertEqual(db.scalar(select(JobRecord)).state, "cancelled")

    def test_invalid_short_review_refused(self):
        with self.assertRaises(Exception) as caught:
            studio._validate_review(
                {"clips": [{"start": 0, "end": 180, "selected": True}]}, 200
            )
        self.assertEqual(caught.exception.status_code, 422)

    def test_invalid_review_keeps_human_pause_and_can_be_corrected(self):
        row = self.row(transcribe=False, audio_review=True)
        self.launch(self.quote([row]))
        original = {
            "duration_seconds": 3,
            "cues": [{"start": 0, "end": 2, "text": "Bonjour"}],
        }
        self.complete(row["id"], original)
        invalid_documents = [
            {"audio_settings": {"keep_ranges": [[0, 2], [1, 3]]}},
            {"audio_settings": {"keep_ranges": [[0, 0.01]]}},
            {"audio_settings": {"keep_ranges": [[0, 3.01]]}},
            {"audio_settings": {"gain_db": 13}},
            {"audio_settings": {"fade_in_seconds": 6}},
            {"audio_settings": {"fade_in_seconds": 2, "fade_out_seconds": 2}},
            {"audio_settings": {"normalize": "invalid"}},
            {"audio_settings": {"voice_position": "middle"}},
            {"audio_settings": {"voice_text": "x" * 2001}},
            {"audio_settings": {"voice_text": "Texte sans voix importée"}},
            {"audio_settings": {"voice_asset_id": uuid.uuid4().hex}},
            {"audio_settings": []},
            {"cues": [{"start": 0, "end": 2, "text": " "}]},
            {"cues": [{"start": 0, "end": 2, "text": None}]},
            {"cues": [{"start": 0, "end": 2, "text": "x" * 10001}]},
            {
                "cues": [
                    {"start": 1, "end": 2, "text": "Deuxième"},
                    {"start": 0, "end": 1, "text": "Premier"},
                ]
            },
            {"clips": [{"start": 0, "end": 3, "title": " "}]},
            {"clips": [{"start": 0, "end": 3, "title": "x" * 181}]},
            {"clips": [{"start": 0, "end": 3.003, "title": "Extrait"}]},
            {"clips": [{"start": 0, "end": 3, "title": "Extrait", "selected": False}]},
            {
                "clips": [
                    {
                        "start": 0,
                        "end": 3,
                        "title": "Extrait",
                        "audio_settings": {"keep_ranges": [[0, 2], [1, 3]]},
                    }
                ]
            },
        ]
        for document in invalid_documents:
            with self.subTest(document=document):
                response = self.client.post(
                    f"/api/studio/rows/{row['id']}/continue",
                    json={"document": document},
                )
                self.assertEqual(response.status_code, 422, response.text)
                with self.sessions() as db:
                    saved = db.get(StudioRow, row["id"])
                    self.assertEqual(saved.state, "action_required")
                    self.assertIsNone(saved.review_document)
                    self.assertEqual(
                        db.scalar(select(func.count()).select_from(JobRecord)), 1
                    )
                review = self.client.get(f"/api/studio/rows/{row['id']}/review")
                self.assertEqual(review.status_code, 200)
                self.assertEqual(review.json()["document"], original)
        response = self.client.post(
            f"/api/studio/rows/{row['id']}/continue",
            json={
                "document": {
                    "audio_settings": {
                        "keep_ranges": [[0.5, 2]],
                        "gain_db": -3,
                        "fade_out_seconds": 0.2,
                    }
                }
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["state"], "queued")

    def test_review_voice_text_is_normalized_and_owned_voice_is_not_user_selectable(
        self,
    ):
        row = self.row(transcribe=False, audio_review=True)
        upload = self.client.post(
            f"/api/studio/rows/{row['id']}/media",
            data={"role": "voice"},
            files={"file": ("voix.wav", self.wav, "audio/wav")},
        )
        self.assertEqual(upload.status_code, 200, upload.text)
        self.launch(self.quote([row]))
        self.complete(row["id"], {"duration_seconds": 3, "cues": []})
        response = self.client.post(
            f"/api/studio/rows/{row['id']}/continue",
            json={
                "document": {
                    "audio_settings": {
                        "keep_ranges": [[0, 3]],
                        "voice_position": "outro",
                        "voice_text": "  Conclusion  ",
                    }
                }
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.sessions() as db:
            saved = db.get(StudioRow, row["id"])
            document = studio._load_document(db, saved)
        self.assertEqual(document["audio_settings"]["voice_text"], "Conclusion")
        self.assertEqual(document["audio_settings"]["voice_position"], "outro")
        self.assertNotIn("voice_asset_id", document["audio_settings"])

    def test_clip_duration_cap_includes_voice_and_retained_ranges(self):
        voice = {"asset_id": uuid.uuid4().hex, "duration_seconds": 5}
        document = {"clips": [{"start": 0, "end": 175, "title": "Extrait"}]}
        with self.assertRaises(Exception) as caught:
            studio._validate_review(copy.deepcopy(document), 200, voice=voice)
        self.assertEqual(caught.exception.status_code, 422)
        document["clips"][0]["audio_settings"] = {"keep_ranges": [[0, 173]]}
        studio._validate_review(document, 200, voice=voice)
        self.assertTrue(document["review_confirmed"])
        for clips in ([], [{"start": 0, "end": 179.5, "title": "Trop long"}]):
            with self.subTest(clips=clips), self.assertRaises(Exception) as caught:
                studio._validate_review({"clips": clips}, 200, require_clips=True)
            self.assertEqual(caught.exception.status_code, 422)

    def test_reuse_clip_keeps_its_own_timeline_and_skips_transcription(self):
        row = self.row()
        self.launch(self.quote([row]))
        document = {
            "duration_seconds": 3,
            "cues": [{"start": 0, "end": 3, "text": "Le cours entier"}],
            "clips": [
                {
                    "artifact_kind": "clip_001",
                    "title": "Extrait",
                    "duration_seconds": 2,
                    "cues": [{"start": 0, "end": 2, "text": "Seulement cet extrait"}],
                }
            ],
        }
        self.complete(row["id"], document)
        with self.sessions() as db:
            step = db.scalar(
                select(StudioStep).where(
                    StudioStep.row_id == row["id"], StudioStep.state == "completed"
                )
            )
            job = db.get(JobRecord, step.job_id)
            path = self.root / "clip.wav"
            with wave.open(str(path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(8000)
                output.writeframes(b"\0\0" * 16000)
            key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/clip_001.wav"
            self.media.upload_file(key, path, "audio/wav")
            db.add(
                Artifact(
                    user_id=job.user_id,
                    project_id=job.project_id,
                    job_id=job.id,
                    kind="clip_001",
                    mime_type="audio/wav",
                    size_bytes=path.stat().st_size,
                    storage_key=key,
                    checksum_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    expires_at=utc_now() + timedelta(days=7),
                )
            )
            db.commit()
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/reuse",
            json={
                "row_id": row["id"],
                "kind": "clip_001",
                "options": {"subtitles": True, "transcription_mode": "cloud"},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        reused = response.json()
        saved = self.client.get(reused["transcript"]["url"]).json()
        self.assertEqual(saved["duration_seconds"], 2)
        self.assertEqual(saved["cues"][0]["text"], "Seulement cet extrait")
        self.assertNotIn(
            "transcribe",
            [o["step"] for o in self.quote([reused])["rows"][0]["operations"]],
        )

    def test_reuse_without_text_keeps_transcription_required(self):
        row = self.row()
        self.launch(self.quote([row]))
        self.complete(row["id"], {"duration_seconds": 3, "cues": [], "segments": []})
        with self.sessions() as db:
            step = db.scalar(
                select(StudioStep).where(
                    StudioStep.row_id == row["id"], StudioStep.state == "completed"
                )
            )
            job = db.get(JobRecord, step.job_id)
            path = self.root / "reuse.wav"
            path.write_bytes(self.wav)
            key = (
                f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/audio.wav"
            )
            self.media.upload_file(key, path, "audio/wav")
            db.add(
                Artifact(
                    user_id=job.user_id,
                    project_id=job.project_id,
                    job_id=job.id,
                    kind="audio",
                    mime_type="audio/wav",
                    size_bytes=len(self.wav),
                    storage_key=key,
                    checksum_sha256=hashlib.sha256(self.wav).hexdigest(),
                    expires_at=utc_now() + timedelta(days=7),
                )
            )
            db.commit()
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/reuse",
            json={"row_id": row["id"], "kind": "audio", "options": {"subtitles": True}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        reused = response.json()
        self.assertIsNone(reused["transcript"])
        self.assertIn(
            "transcribe",
            [o["step"] for o in self.quote([reused])["rows"][0]["operations"]],
        )

    def test_upload_probe_does_not_trust_claimed_extension(self):
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/rows",
            files={"source": ("audio.wav", b"not an audio", "audio/wav")},
        )
        self.assertEqual(response.status_code, 422, response.text)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudioRow)), 0)


if __name__ == "__main__":
    unittest.main()
