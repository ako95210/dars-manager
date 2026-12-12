from __future__ import annotations
import io
import json
import zipfile
from unittest.mock import patch
import unittest
from sqlalchemy import select, func
from backend.tests import test_studio_api as fixtures
from backend.app import studio_archives
from backend.app.models import JobRecord, UsageEvent
from backend.app.studio_models import StudioBatch, StudioRow


class StudioArchivesApiTests(unittest.TestCase):
    row = fixtures.StudioApiTests.row
    quote = fixtures.StudioApiTests.quote
    launch = fixtures.StudioApiTests.launch
    complete = fixtures.StudioApiTests.complete

    def setUp(self):
        fixtures.StudioApiTests.setUp(self)
        self.app.include_router(studio_archives.router)
        self.stack.enter_context(
            patch.object(studio_archives, "media_storage", self.media)
        )
        self.stack.enter_context(patch.object(studio_archives, "storage", self.storage))
        self.stack.enter_context(
            patch.object(studio_archives, "settings", self.settings)
        )

    def export(self):
        response = self.client.get(f"/api/studio/batches/{self.batch['id']}/archive")
        self.assertEqual(
            response.status_code,
            200,
            response.text if response.status_code != 200 else "",
        )
        return response.content

    def restore(self, content):
        return self.client.post(
            "/api/studio/archives/import",
            files={
                "file": (
                    "sauvegarde.dars",
                    content,
                    "application/vnd.dars-manager.archive",
                )
            },
        )

    def test_draft_restore_private_sources_new_ids_and_no_jobs(self):
        original = self.row()
        response = self.restore(self.export())
        self.assertEqual(response.status_code, 201, response.text)
        restored = response.json()
        self.assertNotEqual(restored["id"], self.batch["id"])
        row = restored["rows"][0]
        self.assertNotEqual(row["id"], original["id"])
        self.assertNotEqual(row["project_id"], original["project_id"])
        self.assertEqual(row["state"], "draft")
        self.assertEqual(row["source"]["duration_seconds"], 3)
        self.assertEqual(self.client.get(row["source"]["url"]).content, self.wav)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JobRecord)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(UsageEvent)), 0)
            self.assertIsNone(db.get(StudioRow, row["id"]).accepted_quote_id)

    def test_completed_restore_uses_completed_jobs_without_consent_or_cost(self):
        row = self.row()
        self.launch(self.quote([row]))
        document = {
            "duration_seconds": 3,
            "cues": [{"start": 0, "end": 2, "text": "Bonjour"}],
            "segments": [{"start": 0, "end": 2, "text": "Bonjour"}],
        }
        self.complete(row["id"], document)
        self.complete(row["id"], document)
        self.complete(row["id"], document)
        with self.sessions() as db:
            self.assertEqual(db.get(StudioRow, row["id"]).state, "completed")
        result = self.restore(self.export())
        self.assertEqual(result.status_code, 201, result.text)
        restored = result.json()["rows"][0]
        self.assertEqual(restored["state"], "completed")
        self.assertEqual(restored["steps"][0]["kind"], "restored")
        with self.sessions() as db:
            self.assertEqual(
                db.scalar(
                    select(func.count())
                    .select_from(JobRecord)
                    .where(JobRecord.state == "queued")
                ),
                0,
            )
            self.assertEqual(db.scalar(select(func.count()).select_from(UsageEvent)), 0)
            self.assertIsNone(db.get(StudioRow, restored["id"]).accepted_quote_id)

    def test_intermediate_archive_restores_text_without_repaying_transcription(self):
        row = self.row(subtitles=True, subtitle_review=True, transcription_mode="cloud")
        self.launch(self.quote([row]))
        document = {
            "duration_seconds": 3,
            "cues": [{"start": 0, "end": 2, "text": "Bonjour"}],
            "segments": [{"start": 0, "end": 2, "text": "Bonjour"}],
        }
        self.complete(row["id"], document)
        self.complete(row["id"], document)
        self.complete(row["id"], document)
        exported = self.export()
        result = self.restore(exported)
        self.assertEqual(result.status_code, 201, result.text)
        restored = result.json()
        new_row = restored["rows"][0]
        self.assertEqual(new_row["state"], "draft")
        self.assertIsNotNone(new_row["transcript"])
        response = self.client.post(
            f"/api/studio/batches/{restored['id']}/quote",
            json={"row_ids": [new_row["id"]]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(
            "transcribe", [o["step"] for o in response.json()["rows"][0]["operations"]]
        )
        self.assertEqual(float(response.json()["amount"]), 0)

    def test_corrupt_archive_rolls_back_entire_import(self):
        self.row()
        content = self.export()
        buffer = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(
            buffer, "w"
        ) as target:
            for name in source.namelist():
                data = source.read(name)
                if name.startswith("media/"):
                    data = b"corrupted"
                target.writestr(name, data)
        result = self.restore(buffer.getvalue())
        self.assertEqual(result.status_code, 422, result.text)
        with self.sessions() as db:
            self.assertEqual(
                db.scalar(select(func.count()).select_from(StudioBatch)), 1
            )
            self.assertEqual(db.scalar(select(func.count()).select_from(StudioRow)), 1)

    def test_archive_export_ownership(self):
        self.row()
        self.app.dependency_overrides[studio_archives.require_client] = (
            lambda: self.other
        )
        self.assertEqual(
            self.client.get(
                f"/api/studio/batches/{self.batch['id']}/archive"
            ).status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()


class StudioEditedArchiveTests(unittest.TestCase):
    """An intermediate archive resumes from the actual edited audio timeline."""

    from backend.tests import test_studio_worker as _worker_fixtures

    row = _worker_fixtures.StudioWorkerTests.row
    quote = _worker_fixtures.StudioWorkerTests.quote
    launch = _worker_fixtures.StudioWorkerTests.launch
    add_media = _worker_fixtures.StudioWorkerTests.add_media
    drain = _worker_fixtures.StudioWorkerTests.drain
    row_state = _worker_fixtures.StudioWorkerTests.row_state
    artifact_bytes = _worker_fixtures.StudioWorkerTests.artifact_bytes

    def setUp(self):
        self._worker_fixtures.StudioWorkerTests.setUp(self)
        self.app.include_router(studio_archives.router)
        for name, value in (
            ("media_storage", self.media),
            ("storage", self.storage),
            ("settings", self.settings),
        ):
            self.stack.enter_context(patch.object(studio_archives, name, value))

    def assert_edited_archive_resumes(self, audio_settings, expected_duration):
        original = self.row(
            transcribe=False, subtitles=True, audio_review=True, subtitle_review=True
        )
        self.add_media(
            original["id"],
            "transcript",
            "fourni.srt",
            b"1\n00:00:00,500 --> 00:00:02,000\nBonjour\n",
            "application/x-subrip",
        )
        self.launch(self.quote([original]))
        self.drain()
        document = self.client.get(f"/api/studio/rows/{original['id']}/review").json()[
            "document"
        ]
        document["audio_settings"] = audio_settings
        response = self.client.post(
            f"/api/studio/rows/{original['id']}/continue", json={"document": document}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.drain()
        self.assertEqual(self.row_state(original["id"]), "action_required")
        archive = self.client.get(f"/api/studio/batches/{self.batch['id']}/archive")
        self.assertEqual(archive.status_code, 200)
        response = self.client.post(
            "/api/studio/archives/import",
            files={
                "file": (
                    "edited.dars",
                    archive.content,
                    "application/vnd.dars-manager.archive",
                )
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        batch = response.json()
        row = batch["rows"][0]
        self.assertAlmostEqual(row["source"]["duration_seconds"], expected_duration)
        self.assertFalse(row["options"]["audio_review"])
        self.assertIn("original_source", [result["kind"] for result in row["results"]])
        self.assertEqual(self.artifact_bytes(row["id"], "original_source"), self.wav)
        transcript = self.client.get(row["transcript"]["url"]).json()
        self.assertNotIn("audio_settings", transcript)
        self.assertNotIn("audio_edit", transcript)
        response = self.client.post(
            f"/api/studio/batches/{batch['id']}/quote", json={"row_ids": [row["id"]]}
        )
        self.assertEqual(response.status_code, 200, response.text)
        quote = response.json()
        self.assertEqual(float(quote["amount"]), 0)
        response = self.client.post(
            f"/api/studio/batches/{batch['id']}/launch",
            json={"quote_id": quote["id"], "cost_confirmed": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "action_required")
        review = self.client.get(f"/api/studio/rows/{row['id']}/review").json()
        self.assertEqual(review["kind"], "subtitles")
        response = self.client.post(
            f"/api/studio/rows/{row['id']}/continue",
            json={"document": review["document"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.drain()
        self.assertEqual(self.row_state(row["id"]), "completed")
        output = json.loads(self.artifact_bytes(row["id"], "document"))
        self.assertAlmostEqual(output["duration_seconds"], expected_duration)
        self.worker.transcription_provider.transcribe.assert_not_called()

    def test_trimmed_audio_archive_resumes_without_duration_mismatch_or_duplicate_edit(
        self,
    ):
        self.assert_edited_archive_resumes({"keep_ranges": [[0.5, 2.0]]}, 1.5)

    def test_gain_only_archive_uses_edited_audio_even_when_duration_is_unchanged(self):
        self.assert_edited_archive_resumes(
            {"keep_ranges": [[0, 3]], "gain_db": -6, "fade_out_seconds": 0.2}, 3
        )
