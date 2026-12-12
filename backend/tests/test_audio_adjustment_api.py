from __future__ import annotations

import hashlib
import copy
import json
import tempfile
import threading
import unittest
import uuid
import wave
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from PIL import Image

from backend.app import archives, audio_adjustment_api, audio_edit_archive, editor
from backend.app.archive_format import InvalidArchive, compress_audio_for_archive, extract_archive
from backend.app.auth import require_client
from backend.app.config import settings
from backend.app.database import Base, get_db
from backend.app.job_state import DatabaseJobStateStore
from backend.app.jobs import JobManager
from backend.app.media_storage import LocalMediaStorage
from backend.app.models import Artifact, Asset, BrandKit, BrandTemplate, BrandTemplateFile, Project, User, utc_now
from backend.app.storage import TemporaryStorage


class AudioAdjustmentApiTests(unittest.TestCase):
    """Exercise the Lab API with real ownership records and isolated media."""

    def setUp(self) -> None:
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.engine = create_engine(
            f"sqlite+pysqlite:///{self.root / 'api.db'}",
            connect_args={"check_same_thread": False},
        )
        self.stack.callback(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.storage = TemporaryStorage(self.root / "work", 3600)
        self.media = LocalMediaStorage(self.root / "media")
        self.manager = JobManager(
            self.storage, DatabaseJobStateStore(3600, self.sessions)
        )
        self.queue = SimpleNamespace(enqueue=Mock())
        self.test_settings = replace(
            settings,
            workspace_root=self.storage.root,
            media_root=self.media.root,
            execution_backend="worker",
        )
        for module in (audio_adjustment_api, audio_edit_archive, archives, editor):
            for name, value in (
                ("manager", self.manager),
                ("media_storage", self.media),
                ("settings", self.test_settings),
            ):
                if hasattr(module, name):
                    self.stack.enter_context(patch.object(module, name, value))
            if hasattr(module, "job_queue"):
                self.stack.enter_context(patch.object(module, "job_queue", self.queue))
        self.stack.enter_context(patch.object(audio_edit_archive, "SessionLocal", self.sessions))
        with self.sessions() as db:
            self.owner = User(
                id=uuid.uuid4().hex,
                email="audio-owner@example.com",
                display_name="Owner",
                password_hash="unused-in-dependency-override",
                email_verified_at=utc_now(),
            )
            self.other = User(
                id=uuid.uuid4().hex,
                email="audio-other@example.com",
                display_name="Other",
                password_hash="unused-in-dependency-override",
                email_verified_at=utc_now(),
            )
            db.add_all([self.owner, self.other])
            db.flush()
            self.project = Project(
                id=uuid.uuid4().hex, user_id=self.owner.id, title="Cours"
            )
            self.other_project = Project(
                id=uuid.uuid4().hex, user_id=self.other.id, title="Autre cours"
            )
            self.same_owner_project = Project(
                id=uuid.uuid4().hex, user_id=self.owner.id, title="Autre projet"
            )
            db.add_all([self.project, self.other_project, self.same_owner_project])
            db.commit()

        self.source, self.selection, self.analysis = self.make_course(
            self.owner.id, self.project.id
        )
        self.app = FastAPI()
        self.app.include_router(audio_adjustment_api.router)
        self.app.include_router(editor.router)
        self.app.include_router(archives.router)
        self.app.dependency_overrides[require_client] = lambda: self.owner

        def database_session():
            with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = database_session
        self.client = TestClient(self.app)
        self.stack.callback(self.client.close)
        self.url = f"/api/jobs/{self.source.id}/audio-adjustments"

    def artifact(self, job, kind: str, content: bytes, mime_type: str):
        key = f"users/{job.user_id}/projects/{job.project_id}/jobs/{job.id}/{kind}"
        local = self.root / f"{uuid.uuid4().hex}.bin"
        local.write_bytes(content)
        self.media.upload_file(key, local, mime_type)
        item = Artifact(
            id=uuid.uuid4().hex,
            user_id=job.user_id,
            project_id=job.project_id,
            job_id=job.id,
            kind=kind,
            mime_type=mime_type,
            storage_key=key,
            size_bytes=len(content),
            checksum_sha256=hashlib.sha256(content).hexdigest(),
            expires_at=utc_now() + timedelta(hours=1),
        )
        with self.sessions() as db:
            db.add(item)
            db.commit()
        job.artifacts[kind] = key
        self.manager.state_store.save(job.record())
        return item

    def wav_bytes(self, seconds: float, sample_rate: int = 8000, channels: int = 1) -> bytes:
        path = self.root / f"{uuid.uuid4().hex}.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setnchannels(channels)
            stream.setsampwidth(2)
            stream.setframerate(sample_rate)
            stream.writeframes(b"\x00\x00" * round(seconds * sample_rate) * channels)
        return path.read_bytes()

    def make_course(self, user_id: str, project_id: str, sample_rate: int = 8000, channels: int = 1):
        course = self.manager.create(
            user_id, project_id, "course.wav", "", "fr", 1,
            execution_backend="worker", allocate_workspace=False,
        )
        course.state = "completed"
        course.metrics = {"duration_seconds": 10.0}
        self.manager.state_store.save(course.record())
        selection = self.manager.create(
            user_id, project_id, "selection.wav", "", "fr", 1,
            execution_backend="worker", allocate_workspace=False,
            tool="audio_selection",
            options={
                "source_job_id": course.id,
                "ranges": [[2.0, 8.0]],
                "part_indices": [1],
                "title": "Passage relu",
                "audio_export_version": 2,
            },
        )
        selection.state = "completed"
        selection.metrics = {"duration_seconds": 6.0}
        self.manager.state_store.save(selection.record())
        self.artifact(course, "audio", self.wav_bytes(10, sample_rate, channels), "audio/wav")
        self.artifact(selection, "selection_audio", self.wav_bytes(6, sample_rate, channels), "audio/wav")
        payload = {
            "schema": 3,
            "audio_name": "cours.wav",
            "segments": [{"start": 2.0, "end": 8.0, "text": "Texte corrigé."}],
            "parts": [{"index": 1, "start": 2.0, "end": 8.0, "title": "Passage"}],
            "subtitle_tracks": [{
                "id": uuid.uuid4().hex,
                "audio_export_job_id": selection.id,
                "name": "Français relu",
                "language": "fr",
                "font": "sans",
                "color": "#ffffff",
                "cues": [{"start": 2.0, "end": 8.0, "text": "Texte corrigé."}],
            }],
        }
        analysis = self.artifact(
            course, "analysis", json.dumps(payload).encode(), "application/json"
        )
        return course, selection, analysis

    def request_payload(self, **changes):
        return {
            "checksum_sha256": self.analysis.checksum_sha256,
            "audio_export_job_id": self.selection.id,
            "title": "Version raccourcie",
            "keep_ranges": [[0.0, 1.0], [2.0, 6.0]],
            "gain_db": -3.0,
            "normalize": False,
            "fade_in_seconds": 0.05,
            "fade_out_seconds": 0.05,
            **changes,
        }

    def voice_asset(self, *, user_id=None, project_id=None, **changes):
        identifier = uuid.uuid4().hex
        key = f"voices/{identifier}.wav"
        content = self.wav_bytes(0.25)
        local = self.root / f"{identifier}.wav"
        local.write_bytes(content)
        self.media.upload_file(key, local, "audio/wav")
        item = Asset(
            id=identifier,
            user_id=user_id or self.owner.id,
            project_id=project_id or self.project.id,
            kind="source_audio",
            original_name="introduction.wav",
            content_type="audio/wav",
            size_bytes=len(content),
            storage_key=key,
            checksum_sha256=hashlib.sha256(content).hexdigest(),
            status="ready",
            expires_at=utc_now() + timedelta(hours=1),
        )
        for name, value in changes.items():
            setattr(item, name, value)
        with self.sessions() as db:
            db.add(item)
            db.commit()
        return item

    def run_queued(self, job_id: str):
        from backend import worker as worker_module

        worker = worker_module.Worker.__new__(worker_module.Worker)
        worker.worker_id = "audio-lab-test-worker"
        worker.state = self.manager.state_store
        worker.stop_requested = threading.Event()
        with ExitStack() as stack:
            for name, value in (
                ("SessionLocal", self.sessions),
                ("manager", self.manager),
                ("storage", self.storage),
                ("media_storage", self.media),
                ("settings", self.test_settings),
                ("queue_auto_archive", Mock()),
            ):
                stack.enter_context(patch.object(worker_module, name, value))
            self.assertTrue(worker.process(job_id))
        return self.manager.get(self.owner.id, job_id)

    def adjusted_with_intro(self):
        voice = self.voice_asset()
        requested = self.client.post(
            self.url, json=self.request_payload(
                voice_asset_id=voice.id, voice_position="intro", voice_text="Bienvenue."
            ),
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        adjusted = self.run_queued(requested.json()["id"])
        self.assertEqual(adjusted.state, "completed", adjusted.error)
        return adjusted

    def exported_archive(self, adjusted):
        requested = self.client.post(
            f"/api/jobs/{self.source.id}/exports/archive",
            json={
                "checksum_sha256": self.analysis.checksum_sha256,
                "audio_export_job_id": self.selection.id,
                "audio_adjustment_job_id": adjusted.id,
            },
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        archive = self.run_queued(requested.json()["id"])
        self.assertEqual(archive.state, "completed", archive.error)
        return archive

    def video_template(self):
        image = self.root / "template.png"
        Image.new("RGB", (320, 180), "#172941").save(image)
        template_key = f"templates/{uuid.uuid4().hex}.png"
        self.media.upload_file(template_key, image, "image/png")
        with self.sessions() as db:
            kit = BrandKit(user_id=self.owner.id)
            db.add(kit)
            db.flush()
            template = BrandTemplate(
                brand_kit_id=kit.id,
                user_id=self.owner.id,
                name="Template vidéo",
                original_name="template.png",
                source_kind="image",
                usage_mode="static_frame",
                status="ready",
                width=320,
                height=180,
                version=1,
                settings={},
            )
            db.add(template)
            db.flush()
            db.add(BrandTemplateFile(
                template_id=template.id,
                user_id=self.owner.id,
                kind="source",
                content_type="image/png",
                size_bytes=image.stat().st_size,
                storage_key=template_key,
                checksum_sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
            ))
            db.commit()
        return template

    def test_adjustment_is_separate_and_duplicate_request_reuses_job(self):
        original = self.media.path_for(self.analysis.storage_key).read_bytes()
        source_record = self.manager.get(self.owner.id, self.selection.id).record()
        response = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(response.status_code, 202, response.text)
        created = response.json()
        self.assertEqual(created["tool"], "audio_adjustment")
        self.assertEqual(created["parent_job_id"], self.source.id)
        self.assertEqual(created["content"]["audio_export_job_id"], self.selection.id)
        self.assertNotEqual(created["id"], self.selection.id)
        repeated = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json()["id"], created["id"])
        self.assertEqual(self.queue.enqueue.call_count, 1)
        self.assertEqual(self.media.path_for(self.analysis.storage_key).read_bytes(), original)
        self.assertEqual(self.manager.get(self.owner.id, self.selection.id).record(), source_record)

    def test_inspection_uses_selected_export_and_reuses_same_parameters(self):
        payload = {
            "audio_export_job_id": self.selection.id,
            "threshold_db": -40,
            "min_silence_seconds": 0.6,
        }
        response = self.client.post(self.url + "/inspect", json=payload)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["tool"], "audio_inspection")
        repeated = self.client.post(self.url + "/inspect", json=payload)
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json()["id"], response.json()["id"])
        inspection = self.manager.get(self.owner.id, response.json()["id"])
        self.assertEqual(inspection.options["audio_export_job_id"], self.selection.id)

    def test_stale_analysis_is_rejected_before_creating_job(self):
        before = len(self.manager.list_for_user(self.owner.id))
        response = self.client.post(
            self.url, json=self.request_payload(checksum_sha256="0" * 64)
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(len(self.manager.list_for_user(self.owner.id)), before)

    def test_export_from_another_course_or_account_is_rejected(self):
        for user_id, project_id in (
            (self.owner.id, self.project.id),
            (self.owner.id, self.same_owner_project.id),
            (self.other.id, self.other_project.id),
        ):
            _, selection, _ = self.make_course(user_id, project_id)
            with self.subTest(user=user_id, project=project_id):
                response = self.client.post(
                    self.url,
                    json=self.request_payload(audio_export_job_id=selection.id),
                )
                self.assertEqual(response.status_code, 404, response.text)
                inspected = self.client.post(
                    self.url + "/inspect",
                    json={"audio_export_job_id": selection.id},
                )
                self.assertEqual(inspected.status_code, 404, inspected.text)

    def test_incomplete_selection_cannot_be_adjusted_or_inspected(self):
        self.selection.state = "running"
        self.manager.state_store.save(self.selection.record())
        response = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(response.status_code, 409, response.text)
        inspected = self.client.post(
            self.url + "/inspect", json={"audio_export_job_id": self.selection.id}
        )
        self.assertEqual(inspected.status_code, 409, inspected.text)

    def test_expired_selection_cannot_be_adjusted_or_inspected(self):
        with self.sessions() as db:
            artifact = db.scalar(select(Artifact).where(
                Artifact.job_id == self.selection.id,
                Artifact.kind == "selection_audio",
            ))
            artifact.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        response = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(response.status_code, 410, response.text)
        inspected = self.client.post(
            self.url + "/inspect", json={"audio_export_job_id": self.selection.id}
        )
        self.assertEqual(inspected.status_code, 410, inspected.text)
        self.queue.enqueue.assert_not_called()

    def test_anonymous_requests_cannot_access_adjustment_endpoints(self):
        self.app.dependency_overrides.pop(require_client)
        response = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(response.status_code, 401, response.text)
        inspected = self.client.post(
            self.url + "/inspect", json={"audio_export_job_id": self.selection.id}
        )
        self.assertEqual(inspected.status_code, 401, inspected.text)
        self.queue.enqueue.assert_not_called()

    def test_invalid_keep_ranges_are_rejected(self):
        invalid = (
            [],
            [[-0.1, 1.0]],
            [[0.0, 6.2]],
            [[2.0, 1.0]],
            [[0.0, 0.019]],
            [[0.0, 3.0], [2.0, 5.0]],
            [[3.0, 4.0], [0.0, 1.0]],
            [[0.0, 0.025]] * 201,
        )
        for ranges in invalid:
            with self.subTest(ranges=ranges[:3]):
                response = self.client.post(
                    self.url, json=self.request_payload(keep_ranges=ranges)
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_nonfinite_range_and_out_of_range_controls_are_rejected(self):
        for change in (
            {"gain_db": 12.01},
            {"gain_db": -24.01},
            {"fade_in_seconds": -0.1},
            {"fade_out_seconds": 5.1},
            {"keep_ranges": [[0.0, float("inf")]]},
            {"keep_ranges": [[float("nan"), 1.0]]},
        ):
            with self.subTest(change=change):
                response = self.client.post(
                    self.url,
                    content=json.dumps(self.request_payload(**change)),
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_voice_must_be_ready_unexpired_and_owned_by_same_project(self):
        invalid = (
            {"user_id": self.other.id, "project_id": self.other_project.id},
            {"project_id": self.same_owner_project.id},
            {"status": "pending"},
            {"expires_at": utc_now() - timedelta(seconds=1)},
            {"checksum_sha256": None},
        )
        for attributes in invalid:
            voice = self.voice_asset(**attributes)
            with self.subTest(attributes=attributes):
                response = self.client.post(
                    self.url,
                    json=self.request_payload(
                        voice_asset_id=voice.id,
                        voice_position="intro",
                        voice_text="Bienvenue.",
                    ),
                )
                self.assertIn(response.status_code, (404, 409, 410, 422), response.text)

    def test_valid_voice_introduction_is_recorded_without_mutating_original(self):
        voice = self.voice_asset()
        response = self.client.post(
            self.url,
            json=self.request_payload(
                voice_asset_id=voice.id,
                voice_position="intro",
                voice_text="Bienvenue dans ce cours.",
            ),
        )
        self.assertEqual(response.status_code, 202, response.text)
        job = self.manager.get(self.owner.id, response.json()["id"])
        saved_settings = response.json()["content"]["settings"]
        self.assertEqual(saved_settings["voice_asset_id"], voice.id)
        self.assertEqual(saved_settings["voice_position"], "intro")
        self.assertEqual(saved_settings["voice_text"], "Bienvenue dans ce cours.")
        self.assertEqual(job.options["source_job_id"], self.source.id)
        self.assertEqual(job.options["audio_export_job_id"], self.selection.id)

    def test_worker_inspects_selected_audio_and_renders_cuts_with_voice(self):
        original_analysis = self.media.path_for(self.analysis.storage_key).read_bytes()
        selected_key = self.selection.artifacts["selection_audio"]
        original_audio = self.media.path_for(selected_key).read_bytes()
        requested = self.client.post(
            self.url + "/inspect", json={"audio_export_job_id": self.selection.id}
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        inspection = self.run_queued(requested.json()["id"])
        self.assertEqual(inspection.state, "completed", inspection.error)
        report = json.loads(self.media.path_for(
            inspection.artifacts["audio_inspection"]
        ).read_text())
        self.assertAlmostEqual(report["duration_seconds"], 6.0, places=2)
        self.assertTrue(report["waveform"])
        self.assertTrue(report["silences"])

        voice = self.voice_asset()
        requested = self.client.post(
            self.url, json=self.request_payload(
                voice_asset_id=voice.id,
                voice_position="intro",
                voice_text="Bienvenue.",
            ),
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        adjusted = self.run_queued(requested.json()["id"])
        self.assertEqual(adjusted.state, "completed", adjusted.error)
        self.assertAlmostEqual(adjusted.metrics["duration_seconds"], 5.25, places=2)
        self.assertEqual(len(adjusted.options["timeline"]), 2)
        self.assertAlmostEqual(adjusted.options["timeline"][0]["output_start"], 0.25, places=2)
        self.assertEqual(adjusted.options["voice_ranges"][0]["text"], "Bienvenue.")
        self.assertIn("selection_audio", adjusted.artifacts)
        self.assertIn("voice_audio", adjusted.artifacts)
        self.assertNotEqual(adjusted.artifacts["selection_audio"], selected_key)
        self.assertEqual(self.media.path_for(selected_key).read_bytes(), original_audio)
        self.assertEqual(self.media.path_for(self.analysis.storage_key).read_bytes(), original_analysis)

    def test_worker_rejects_source_audio_changed_after_queueing(self):
        requested = self.client.post(self.url, json=self.request_payload())
        self.assertEqual(requested.status_code, 202, requested.text)
        source = self.media.path_for(self.selection.artifacts["selection_audio"])
        source.write_bytes(source.read_bytes() + b"tampered-after-queueing")
        adjusted = self.run_queued(requested.json()["id"])
        self.assertEqual(adjusted.state, "failed")
        self.assertNotIn("selection_audio", adjusted.artifacts)

    def test_worker_rechecks_voice_expiration_after_queueing(self):
        voice = self.voice_asset()
        requested = self.client.post(
            self.url,
            json=self.request_payload(voice_asset_id=voice.id, voice_position="outro"),
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        with self.sessions() as db:
            persisted = db.get(Asset, voice.id)
            persisted.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        adjusted = self.run_queued(requested.json()["id"])
        self.assertEqual(adjusted.state, "failed")
        self.assertNotIn("selection_audio", adjusted.artifacts)

    def test_video_uses_adjusted_audio_and_moves_corrected_cues_after_intro(self):
        adjusted = self.adjusted_with_intro()
        template = self.video_template()
        analysis = json.loads(self.media.path_for(self.analysis.storage_key).read_text())
        corrected_track = analysis["subtitle_tracks"][0]
        requested = self.client.post(
            f"/api/jobs/{self.source.id}/exports/video",
            json={
                "checksum_sha256": self.analysis.checksum_sha256,
                "part_indices": [1],
                "audio_export_job_id": self.selection.id,
                "audio_adjustment_job_id": adjusted.id,
                "include_subtitles": True,
                "subtitle_track_id": corrected_track["id"],
                "template_id": template.id,
                "template_version": 1,
                "output_format": "16:9",
            },
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        expected_audio = self.media.path_for(adjusted.artifacts["selection_audio"]).read_bytes()

        def compose(_source, output, **_kwargs):
            output.write_bytes(b"cover")

        def render(_cover, source_audio, output, *, subtitles):
            self.assertEqual(source_audio.read_bytes(), expected_audio)
            self.assertEqual([item["text"] for item in subtitles["cues"]], [
                "Bienvenue.", "Texte corrigé.", "Texte corrigé.",
            ])
            self.assertEqual(
                [(cue["start"], cue["end"]) for cue in subtitles["cues"]],
                [(0.0, 0.25), (0.25, 1.25), (1.25, 5.25)],
            )
            output.write_bytes(b"video")

        with patch("backend.worker.compose_cover", side_effect=compose), patch(
            "backend.worker.render_static_video", side_effect=render
        ) as render_call:
            video = self.run_queued(requested.json()["id"])
        self.assertEqual(video.state, "completed", video.error)
        render_call.assert_called_once()

    def test_archive_restores_editable_audio_voice_and_corrected_subtitle_links(self):
        adjusted = self.adjusted_with_intro()
        archive = self.exported_archive(adjusted)
        archive_path = self.media.path_for(archive.artifacts["archive"])
        manifest, files = extract_archive(archive_path, self.root / "verify-archive")
        self.assertEqual(manifest["schema"], 3)
        self.assertTrue({"audio", "analysis", "base_selection_audio", "selection_audio", "voice_audio"}.issubset(files))
        original_payload = json.loads(files["analysis"].read_text())
        original_track = original_payload["subtitle_tracks"][0]
        archive_asset = Asset(
            id=uuid.uuid4().hex,
            user_id=self.owner.id,
            project_id=self.same_owner_project.id,
            kind="dars_archive",
            original_name="cours.dars",
            content_type="application/vnd.dars-manager.archive",
            size_bytes=archive_path.stat().st_size,
            storage_key=f"imports/{uuid.uuid4().hex}.dars",
            checksum_sha256=hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            status="ready",
            expires_at=utc_now() + timedelta(hours=1),
        )
        self.media.upload_file(archive_asset.storage_key, archive_path, archive_asset.content_type)
        with self.sessions() as db:
            db.add(archive_asset)
            db.commit()
        requested = self.client.post(f"/api/archives/{archive_asset.id}/import")
        self.assertEqual(requested.status_code, 202, requested.text)
        restored = self.run_queued(requested.json()["id"])
        self.assertEqual(restored.state, "completed", restored.error)
        self.assertEqual(restored.metrics["transcription_calls"], 0)
        self.assertEqual(restored.project_id, self.same_owner_project.id)
        children = [job for job in self.manager.list_for_user(self.owner.id, restored.project_id)
                    if job.options.get("source_job_id") == restored.id]
        base = next(job for job in children if job.tool == "audio_selection")
        revised = next(job for job in children if job.tool == "audio_adjustment")
        self.assertNotEqual(base.id, self.selection.id)
        self.assertNotEqual(revised.id, adjusted.id)
        self.assertEqual(revised.options["audio_export_job_id"], base.id)
        self.assertNotEqual(revised.options["settings"]["voice_asset_id"], adjusted.options["settings"]["voice_asset_id"])
        response = self.client.get(f"/api/jobs/{restored.id}/analysis")
        self.assertEqual(response.status_code, 200, response.text)
        restored_track = response.json()["subtitle_tracks"][0]
        self.assertEqual(restored_track["audio_export_job_id"], base.id)
        self.assertNotEqual(restored_track["id"], original_track["id"])
        self.assertEqual(restored_track["cues"], original_track["cues"])

        # The imported voice is a fresh owned asset, so a new edit still works.
        request_again = self.client.post(
            f"/api/jobs/{restored.id}/audio-adjustments",
            json={
                **revised.options["settings"],
                "title": "Version reprise après import",
                "audio_export_job_id": base.id,
                "checksum_sha256": response.json()["checksum_sha256"],
            },
        )
        self.assertEqual(request_again.status_code, 202, request_again.text)
        regenerated = self.run_queued(request_again.json()["id"])
        self.assertEqual(regenerated.state, "completed", regenerated.error)
        self.assertAlmostEqual(regenerated.metrics["duration_seconds"], 5.25, delta=0.06)

    def test_automatic_adjustment_archive_can_be_recovered_with_sqlite_dates(self):
        archive = self.exported_archive(self.adjusted_with_intro())
        archive.options["automatic"] = True
        self.manager.state_store.save(archive.record())
        response = self.client.get(f"/api/jobs/{self.source.id}/exports/recovery")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["id"], archive.id)
        with self.sessions() as db:
            item = db.scalar(select(Artifact).where(Artifact.job_id == archive.id, Artifact.kind == "archive"))
            item.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        response = self.client.get(f"/api/jobs/{self.source.id}/exports/recovery")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json())

    def test_archive_rejects_invalid_edit_bounds_and_rebuilds_untrusted_timeline(self):
        adjusted = self.adjusted_with_intro()
        archive = self.exported_archive(adjusted)
        manifest, files = extract_archive(
            self.media.path_for(archive.artifacts["archive"]), self.root / "snapshot-validation"
        )
        payload = json.loads(files["analysis"].read_text())
        snapshot = manifest["audio_edit"]
        invalid = copy.deepcopy(snapshot)
        invalid["selection"]["ranges"] = [[0.0, 1000.0]]
        with self.assertRaises(InvalidArchive):
            audio_edit_archive.validate_audio_edit_snapshot(invalid, files, payload, 10.0)
        invalid = copy.deepcopy(snapshot)
        invalid["adjustment"]["settings"]["keep_ranges"] = [[0.0, 1000.0]]
        with self.assertRaises(InvalidArchive):
            audio_edit_archive.validate_audio_edit_snapshot(invalid, files, payload, 10.0)
        invalid = copy.deepcopy(snapshot)
        invalid["selection"]["id"] = "../../another-user"
        with self.assertRaises(InvalidArchive):
            audio_edit_archive.validate_audio_edit_snapshot(invalid, files, payload, 10.0)
        with self.assertRaises(InvalidArchive):
            audio_edit_archive.validate_audio_edit_snapshot(
                snapshot, {name: path for name, path in files.items() if name != "voice_audio"}, payload, 10.0
            )
        manipulated = copy.deepcopy(snapshot)
        manipulated["adjustment"]["timeline"] = [{"output_start": 123456}]
        validated = audio_edit_archive.validate_audio_edit_snapshot(manipulated, files, payload, 10.0)
        self.assertAlmostEqual(validated["adjustment"]["timeline"][0]["output_start"], 0.25, delta=0.06)

    def test_aac_intro_boundary_stays_stable_after_archive_restore_and_reedit(self):
        """AAC's padded final frame must not lengthen an intro at each save."""
        self.source, self.selection, self.analysis = self.make_course(
            self.owner.id, self.project.id, sample_rate=48000, channels=2
        )
        self.url = f"/api/jobs/{self.source.id}/audio-adjustments"
        intro_seconds = 1.2345
        raw_voice = self.root / "precise-intro.wav"
        raw_voice.write_bytes(self.wav_bytes(intro_seconds, 48000, 2))
        compressed_voice = self.root / "precise-intro.m4a"
        compress_audio_for_archive(raw_voice, compressed_voice)
        voice = Asset(
            id=uuid.uuid4().hex,
            user_id=self.owner.id,
            project_id=self.project.id,
            kind="source_audio",
            original_name="introduction.m4a",
            content_type="audio/mp4",
            size_bytes=compressed_voice.stat().st_size,
            storage_key=f"voices/{uuid.uuid4().hex}.m4a",
            checksum_sha256=hashlib.sha256(compressed_voice.read_bytes()).hexdigest(),
            status="ready",
            expires_at=utc_now() + timedelta(hours=1),
        )
        self.media.upload_file(voice.storage_key, compressed_voice, voice.content_type)
        with self.sessions() as db:
            db.add(voice)
            db.commit()
        requested = self.client.post(
            self.url,
            json=self.request_payload(
                voice_asset_id=voice.id, voice_position="intro", voice_text="Bienvenue."
            ),
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        initial = self.run_queued(requested.json()["id"])
        self.assertEqual(initial.state, "completed", initial.error)
        archive = self.exported_archive(initial)
        archive_path = self.media.path_for(archive.artifacts["archive"])
        archive_asset = Asset(
            id=uuid.uuid4().hex,
            user_id=self.owner.id,
            project_id=self.same_owner_project.id,
            kind="dars_archive",
            original_name="cours-stereo.dars",
            content_type="application/vnd.dars-manager.archive",
            size_bytes=archive_path.stat().st_size,
            storage_key=f"imports/{uuid.uuid4().hex}.dars",
            checksum_sha256=hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            status="ready",
            expires_at=utc_now() + timedelta(hours=1),
        )
        self.media.upload_file(archive_asset.storage_key, archive_path, archive_asset.content_type)
        with self.sessions() as db:
            db.add(archive_asset)
            db.commit()
        requested = self.client.post(f"/api/archives/{archive_asset.id}/import")
        self.assertEqual(requested.status_code, 202, requested.text)
        restored = self.run_queued(requested.json()["id"])
        self.assertEqual(restored.state, "completed", restored.error)
        children = [job for job in self.manager.list_for_user(self.owner.id, restored.project_id)
                    if job.options.get("source_job_id") == restored.id]
        base = next(job for job in children if job.tool == "audio_selection")
        revised = next(job for job in children if job.tool == "audio_adjustment")
        analysis_response = self.client.get(f"/api/jobs/{restored.id}/analysis")
        self.assertEqual(analysis_response.status_code, 200, analysis_response.text)
        requested = self.client.post(
            f"/api/jobs/{restored.id}/audio-adjustments",
            json={
                **revised.options["settings"],
                "title": "Montage repris après AAC",
                "audio_export_job_id": base.id,
                "checksum_sha256": analysis_response.json()["checksum_sha256"],
            },
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        regenerated = self.run_queued(requested.json()["id"])
        self.assertEqual(regenerated.state, "completed", regenerated.error)

        # MP4 may round its declared duration to a millisecond. It must never
        # add an AAC frame (~21 ms), nor repeat that delay after restoration.
        for job in (initial, revised, regenerated):
            with self.subTest(tool=job.tool, job=job.id):
                self.assertAlmostEqual(job.options["voice_ranges"][0]["end"], intro_seconds, delta=0.001)
                self.assertAlmostEqual(job.options["timeline"][0]["output_start"], intro_seconds, delta=0.001)
                self.assertAlmostEqual(job.metrics["duration_seconds"], 5 + intro_seconds, delta=0.001)
        self.assertAlmostEqual(
            regenerated.options["timeline"][0]["output_start"],
            initial.options["timeline"][0]["output_start"],
            delta=1 / 48000,
        )
        for job in (initial, regenerated):
            with wave.open(str(self.media.path_for(job.artifacts["selection_audio"])), "rb") as audio:
                self.assertEqual(audio.getframerate(), 48000)
                self.assertEqual(audio.getnchannels(), 2)


if __name__ == "__main__":
    unittest.main()
