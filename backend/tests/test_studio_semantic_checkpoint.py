from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from drsm_core import CoursePart, TranscriptSegment
from backend.app.database import Base
from backend.app.media_storage import LocalMediaStorage
from backend.app.models import Artifact, JobRecord, Project, User, utc_now
from backend.app.semantic_analysis import (
    SemanticAnalysisCall,
    SemanticAnalysisResult,
    TranscriptProofreadingResult,
)
from backend.app.studio_semantic_checkpoint import CheckpointingSemanticAnalyzer


class StudioSemanticCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        engine = create_engine(f"sqlite+pysqlite:///{self.root / 'db.sqlite'}")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with self.sessions() as db:
            db.add(
                User(
                    id="user",
                    email="test@example.test",
                    display_name="Test",
                    password_hash="unused",
                )
            )
            db.flush()
            db.add(Project(id="project", user_id="user", title="Studio"))
            db.flush()
            db.add(
                JobRecord(
                    id="job",
                    user_id="user",
                    project_id="project",
                    tool="studio_step",
                    payload={},
                    expires_at=utc_now() + timedelta(hours=1),
                )
            )
            db.commit()
        self.job = SimpleNamespace(
            id="job", user_id="user", project_id="project", workspace=self.root / "job"
        )
        self.media = LocalMediaStorage(self.root / "media")
        call = SemanticAnalysisCall("openai", "test", 5, 4, None)
        self.analyzer = SimpleNamespace(
            provider="openai",
            model="test",
            analyze=Mock(
                return_value=SemanticAnalysisResult(
                    (CoursePart(1, 0, 2, "Titre", "Description", "Texte"),), call
                )
            ),
            proofread_transcript=Mock(
                return_value=TranscriptProofreadingResult(("Texte corrigé",), (), call)
            ),
        )
        self.guard = Mock()

    def provider(self):
        return CheckpointingSemanticAnalyzer(
            self.analyzer,
            self.job,
            storage=self.media,
            session_factory=self.sessions,
            retention_seconds=3600,
            before_request=self.guard,
        )

    def test_cache_survives_a_new_worker_and_deduplicates_usage_id(self):
        first = self.provider().proofread_transcript(["Texte"], "fr")
        second = self.provider().proofread_transcript(["Texte"], "fr")
        self.analyzer.proofread_transcript.assert_called_once()
        self.guard.assert_called_once()
        self.assertEqual(first, second)
        self.assertTrue(first.call.request_id.startswith("studio-"))
        self.assertEqual(self.guard.call_args.args[2], 6000)
        with self.sessions() as db:
            self.assertEqual(len(db.scalars(select(Artifact)).all()), 1)

    def test_unknown_request_is_not_repeated(self):
        self.analyzer.analyze.side_effect = TimeoutError("Lost response")
        segments = [TranscriptSegment(0, 2, "Texte")]
        with self.assertRaises(TimeoutError):
            self.provider().analyze(segments, "fr")
        with self.assertRaisesRegex(ValueError, "incertain"):
            self.provider().analyze(segments, "fr")
        self.analyzer.analyze.assert_called_once()
        self.assertEqual(self.guard.call_args.args[2], 8000)

    def test_budget_guard_blocks_before_any_provider_call(self):
        self.guard.side_effect = ValueError("Devis à renouveler")
        with self.assertRaisesRegex(ValueError, "Devis"):
            self.provider().analyze([TranscriptSegment(0, 2, "Texte")], "fr")
        self.analyzer.analyze.assert_not_called()
        with self.sessions() as db:
            self.assertFalse(db.scalars(select(Artifact)).all())

    def test_corrupt_checkpoint_does_not_silently_rebill(self):
        self.provider().proofread_transcript(["Texte"], "fr")
        with self.sessions() as db:
            key = db.scalar(select(Artifact)).storage_key
        broken = self.root / "broken.json"
        broken.write_text("{}")
        self.media.upload_file(key, broken, "application/json")
        with self.assertRaisesRegex(ValueError, "illisible"):
            self.provider().proofread_transcript(["Texte"], "fr")
        self.analyzer.proofread_transcript.assert_called_once()


if __name__ == "__main__":
    unittest.main()
