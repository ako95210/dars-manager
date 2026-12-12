"""Real Studio API → durable jobs → PyAV outputs, with isolated storage/DB."""

from __future__ import annotations

import io
import json
import threading
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from sqlalchemy import select

from backend import worker as worker_module
from backend.app import (
    studio,
    studio_orchestration as orchestration,
    studio_worker,
    studio_usage,
)
from backend.app.job_state import DatabaseJobStateStore
from backend.app.models import Artifact, Asset, JobRecord, UsageEvent
from backend.app.studio_models import StudioRow, StudioStep
from backend.app.semantic_analysis import (
    SemanticAnalysisCall,
    TranscriptProofreadingResult,
)
from backend.app.transcription import ProviderTranscription
from drsm_core import TranscriptSegment
from backend.tests import test_studio_api as studio_api_tests


class StudioWorkerTests(unittest.TestCase):
    # Reuse setup/helpers, without rediscovering the API tests in this class.
    row = studio_api_tests.StudioApiTests.row
    quote = studio_api_tests.StudioApiTests.quote
    launch = studio_api_tests.StudioApiTests.launch

    def setUp(self):
        studio_api_tests.StudioApiTests.setUp(self)
        for module in (worker_module, studio_worker, studio_usage):
            for name, value in (
                ("SessionLocal", self.sessions),
                ("settings", self.settings),
                ("storage", self.storage),
                ("media_storage", self.media),
            ):
                if hasattr(module, name):
                    self.stack.enter_context(patch.object(module, name, value))
        self.stack.enter_context(
            patch("backend.app.studio_media.FORMAT_SIZES", {"16:9": (64, 48)})
        )
        self.worker = worker_module.Worker.__new__(worker_module.Worker)
        self.worker.worker_id = "studio-integration-test"
        self.worker.state = DatabaseJobStateStore(604800, self.sessions)
        self.worker.stop_requested = threading.Event()
        self.worker.transcription_provider = SimpleNamespace(
            transcribe=Mock(side_effect=AssertionError("Unexpected ASR"))
        )
        self.worker.semantic_analyzer = None
        image = io.BytesIO()
        Image.new("RGB", (64, 48), "#326ba8").save(image, format="PNG")
        self.png = image.getvalue()

    def add_media(self, row_id, role, name, contents, mime):
        result = self.client.post(
            f"/api/studio/rows/{row_id}/media",
            data={"role": role},
            files={"file": (name, contents, mime)},
        )
        self.assertEqual(result.status_code, 200, result.text)

    def drain(self, maximum=30):
        # No API polling is needed to make progress. This represents independent
        # worker iterations after the user has closed their browser.
        count = 0
        while count < maximum:
            orchestration.dispatch_ready()
            with self.sessions() as db:
                job_id = db.scalar(
                    select(JobRecord.id)
                    .where(JobRecord.state == "queued")
                    .order_by(JobRecord.created_at)
                )
            if job_id is None:
                return count
            self.assertTrue(self.worker.process(job_id))
            count += 1
        self.fail("Studio did not settle within the expected number of steps")

    def row_state(self, row_id):
        with self.sessions() as db:
            return db.get(StudioRow, row_id).state

    def artifact_bytes(self, row_id, kind):
        with self.sessions() as db:
            refs = orchestration.previous_artifacts(db, db.get(StudioRow, row_id))
        self.assertIn(kind, refs)
        target = self.root / f"download-{kind}"
        self.media.download_file(refs[kind]["storage_key"], target)
        return target.read_bytes()

    def test_montage_completes_without_browser_or_any_asr(self):
        row = self.row(montage=True, transcribe=False)
        self.add_media(row["id"], "background", "fond.png", self.png, "image/png")
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        self.assertEqual(self.drain(), 3)  # prepare, render, final exports
        self.assertEqual(self.row_state(row["id"]), "completed")
        self.assertGreater(len(self.artifact_bytes(row["id"], "video")), 100)
        self.worker.transcription_provider.transcribe.assert_not_called()
        with self.sessions() as db:
            self.assertEqual(len(db.scalars(select(UsageEvent)).all()), 0)
        # A replacement worker sees completion; no browser-side scheduler exists.
        self.assertEqual(self.drain(), 0)

    def test_srt_review_rewrites_final_exports_without_transcription(self):
        row = self.row(transcribe=False, subtitles=True, subtitle_review=True)
        self.add_media(
            row["id"],
            "transcript",
            "fourni.srt",
            b"1\n00:00:00,500 --> 00:00:02,500\nAncien texte\n",
            "application/x-subrip",
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        self.assertEqual(self.drain(), 2)  # prepare + supplied subtitles
        self.assertEqual(self.row_state(row["id"]), "action_required")
        response = self.client.get(f"/api/studio/rows/{row['id']}/review")
        self.assertEqual(response.status_code, 200, response.text)
        document = response.json()["document"]
        document["cues"][0]["text"] = "Texte validé"
        continued = self.client.post(
            f"/api/studio/rows/{row['id']}/continue", json={"document": document}
        )
        self.assertEqual(continued.status_code, 200, continued.text)
        self.assertEqual(self.drain(), 1)
        self.assertEqual(self.row_state(row["id"]), "completed")
        self.assertEqual(
            self.artifact_bytes(row["id"], "transcript").decode(), "Texte validé"
        )
        self.assertIn(
            "Texte validé", self.artifact_bytes(row["id"], "subtitles_srt").decode()
        )
        self.worker.transcription_provider.transcribe.assert_not_called()

    def test_short_clips_with_timed_text_can_skip_optional_reviews(self):
        row = self.row(
            transcribe=False,
            shorts=True,
            audio_review=False,
            subtitle_review=False,
        )
        self.add_media(
            row["id"],
            "transcript",
            "fourni.srt",
            b"1\n00:00:00,500 --> 00:00:02,500\nTexte fourni\n",
            "application/x-subrip",
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        self.assertGreater(len(self.artifact_bytes(row["id"], "clip_001")), 100)
        self.worker.transcription_provider.transcribe.assert_not_called()

    def test_human_audio_pause_does_not_hold_another_project(self):
        waiting = self.row(transcribe=False, audio_review=True)
        automatic = self.row(montage=True, transcribe=False)
        self.add_media(automatic["id"], "background", "fond.png", self.png, "image/png")
        self.assertEqual(self.launch(self.quote([waiting, automatic])).status_code, 200)
        self.drain()
        self.assertEqual(self.row_state(waiting["id"]), "action_required")
        self.assertEqual(self.row_state(automatic["id"]), "completed")
        document = self.client.get(f"/api/studio/rows/{waiting['id']}/review").json()[
            "document"
        ]
        document["audio_settings"] = {
            "keep_ranges": [[0.5, 2.0]],
            "gain_db": -3,
            "fade_out_seconds": 0.2,
        }
        response = self.client.post(
            f"/api/studio/rows/{waiting['id']}/continue", json={"document": document}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.drain()
        document = json.loads(self.artifact_bytes(waiting["id"], "document"))
        self.assertAlmostEqual(document["duration_seconds"], 1.5)
        self.assertEqual(self.row_state(waiting["id"]), "completed")

    def test_corrupt_media_fails_only_its_row(self):
        broken, good = self.row(transcribe=False, audio_review=True), self.row(
            transcribe=False, audio_review=True
        )
        self.assertEqual(self.launch(self.quote([broken, good])).status_code, 200)
        with self.sessions() as db:
            row = db.get(StudioRow, broken["id"])
            asset = db.get(Asset, row.media["source"]["asset_id"])
            key = asset.storage_key
        corrupt = self.root / "corrupted.wav"
        corrupt.write_bytes(b"corrupted after upload")
        self.media.upload_file(key, corrupt, "audio/wav")
        with self.assertLogs("dars.studio.worker", level="ERROR"):
            self.drain()
        self.assertEqual(self.row_state(broken["id"]), "failed")
        self.assertEqual(self.row_state(good["id"]), "action_required")
        self.worker.transcription_provider.transcribe.assert_not_called()

    def test_worker_rejects_source_reference_from_another_project(self):
        attacked, legitimate = self.row(transcribe=False, audio_review=True), self.row(
            transcribe=False, audio_review=True
        )
        self.assertEqual(
            self.launch(self.quote([attacked, legitimate])).status_code, 200
        )
        with self.sessions() as db:
            other = db.get(StudioRow, legitimate["id"])
            other_asset = db.get(Asset, other.media["source"]["asset_id"])
            step = db.scalar(
                select(StudioStep).where(
                    StudioStep.row_id == attacked["id"], StudioStep.state == "queued"
                )
            )
            record = db.get(JobRecord, step.job_id)
            payload = dict(record.payload)
            options = dict(payload["options"])
            options["media"] = {
                **options["media"],
                "source": orchestration.asset_spec(other_asset),
            }
            payload["options"] = options
            record.payload = payload
            db.commit()
        with self.assertLogs("dars.studio.worker", level="ERROR"):
            self.drain()
        self.assertEqual(self.row_state(attacked["id"]), "failed")
        self.assertEqual(self.row_state(legitimate["id"]), "action_required")

    def test_cloud_transcription_subtitles_reuses_timing_without_local_asr(self):
        self.worker.transcription_provider = SimpleNamespace(
            provider="openai",
            model=self.settings.transcription_model,
            transcribe=Mock(
                return_value=ProviderTranscription(
                    (TranscriptSegment(0.1, 2.8, "Texte transcrit"),),
                    3.0,
                    request_id="cloud-transcription-1",
                )
            ),
        )
        row = self.row(
            transcribe=True,
            subtitles=True,
            subtitle_review=False,
            transcription_mode="cloud",
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        with patch(
            "backend.app.studio_media.recognize_words",
            side_effect=AssertionError("Second ASR must not run"),
        ) as recognizer:
            self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        recognizer.assert_not_called()
        self.worker.transcription_provider.transcribe.assert_called_once()
        self.assertIn(
            "00:00:00,100", self.artifact_bytes(row["id"], "subtitles_srt").decode()
        )

    def test_ai_correction_alone_stops_for_review_and_exports_accepted_text(self):
        self.worker.semantic_analyzer = SimpleNamespace(
            provider="openai",
            model=self.settings.semantic_analysis_model,
            proofread_transcript=Mock(
                return_value=TranscriptProofreadingResult(
                    ("Proposition IA",),
                    (),
                    SemanticAnalysisCall(
                        "openai",
                        self.settings.semantic_analysis_model,
                        20,
                        10,
                        "proofread-1",
                    ),
                )
            ),
        )
        row = self.row(
            transcribe=True,
            subtitles=False,
            ai_correction=True,
            subtitle_review=False,
            glossary_terms=["Dars Manager", "al-hamdulillah"],
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        recognized = {
            "segments": [{"start": 0.2, "end": 2.6, "text": "Texte humain"}],
            "words": [],
        }
        with patch("backend.app.studio_media.recognize_words", return_value=recognized):
            self.drain()
        self.assertEqual(
            self.worker.semantic_analyzer.proofread_transcript.call_args.kwargs["glossary_terms"],
            ["Dars Manager", "al-hamdulillah"],
        )
        self.assertEqual(self.row_state(row["id"]), "action_required")
        response = self.client.get(f"/api/studio/rows/{row['id']}/review")
        self.assertEqual(response.json()["kind"], "subtitles")
        document = response.json()["document"]
        self.assertEqual(document["cues"][0]["text"], "Texte humain")
        self.assertEqual(document["cues"][0]["suggested_text"], "Proposition IA")
        document["cues"][0]["text"] = "Texte approuvé"
        self.assertEqual(
            self.client.post(
                f"/api/studio/rows/{row['id']}/continue", json={"document": document}
            ).status_code,
            200,
        )
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        self.assertEqual(
            self.artifact_bytes(row["id"], "transcript").decode(), "Texte approuvé"
        )

    def test_short_video_and_zip_use_human_correction_before_clip_export(self):
        from backend.app.studio_media import render_montage

        row = self.row(
            transcribe=False,
            subtitles=True,
            shorts=True,
            montage=True,
            audio_review=False,
        )
        self.add_media(row["id"], "background", "fond.png", self.png, "image/png")
        self.add_media(
            row["id"],
            "transcript",
            "fourni.srt",
            b"1\n00:00:00,100 --> 00:00:02,800\nAncien texte\n",
            "application/x-subrip",
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "action_required")
        response = self.client.get(f"/api/studio/rows/{row['id']}/review")
        self.assertEqual(response.json()["kind"], "subtitles")
        document = response.json()["document"]
        document["cues"][0]["text"] = "Correction à conserver"
        continued = self.client.post(
            f"/api/studio/rows/{row['id']}/continue", json={"document": document}
        )
        self.assertEqual(continued.status_code, 200, continued.text)
        with patch(
            "backend.app.studio_media.render_montage", wraps=render_montage
        ) as render:
            self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        self.assertEqual(
            render.call_args.kwargs["cues"][0]["text"], "Correction à conserver"
        )
        with zipfile.ZipFile(
            io.BytesIO(self.artifact_bytes(row["id"], "clips_zip"))
        ) as archive:
            self.assertIn(
                "Correction à conserver", archive.read("clip_001.srt").decode()
            )
            self.assertNotIn("Ancien texte", archive.read("clip_001.srt").decode())

    def test_reusing_generated_video_keeps_document_and_skips_cloud_transcription(self):
        row = self.row(
            transcribe=False, subtitles=True, montage=True, subtitle_review=False
        )
        self.add_media(row["id"], "background", "fond.png", self.png, "image/png")
        self.add_media(
            row["id"],
            "transcript",
            "fourni.srt",
            b"1\n00:00:00,200 --> 00:00:02,800\nTexte conserve\n",
            "application/x-subrip",
        )
        self.assertEqual(self.launch(self.quote([row])).status_code, 200)
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        response = self.client.post(
            f"/api/studio/batches/{self.batch['id']}/reuse",
            json={
                "row_id": row["id"],
                "kind": "video",
                "options": {
                    "transcribe": True,
                    "subtitles": False,
                    "subtitle_review": False,
                    "transcription_mode": "cloud",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        reused = response.json()
        quote = self.quote([reused])
        self.assertEqual(float(quote["amount"]), 0)
        self.assertEqual(self.launch(quote).status_code, 200)
        with patch(
            "backend.app.studio_media.recognize_words",
            side_effect=AssertionError("Reuse must not retranscribe"),
        ) as recognize:
            self.drain()
        self.assertEqual(self.row_state(reused["id"]), "completed")
        self.assertEqual(
            self.artifact_bytes(reused["id"], "transcript").decode(), "Texte conserve"
        )
        recognize.assert_not_called()
        self.worker.transcription_provider.transcribe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
