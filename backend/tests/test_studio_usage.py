from __future__ import annotations
import unittest
from unittest.mock import Mock
from sqlalchemy import select
from backend.app.jobs import Job
from backend.app.models import JobRecord, PriceRate, UsageEvent
from backend.app.studio_models import StudioStep
from backend.app.studio_usage import StudioUsage, ReservedTranscriptionProvider
from backend.tests import test_studio_api as api_tests


class StudioUsageTests(unittest.TestCase):
    setUp = api_tests.StudioApiTests.setUp
    row = api_tests.StudioApiTests.row
    quote = api_tests.StudioApiTests.quote
    launch = api_tests.StudioApiTests.launch
    complete = api_tests.StudioApiTests.complete

    def paid_job(self):
        row = self.row(transcription_mode="cloud")
        self.launch(self.quote([row]))
        self.complete(row["id"])
        with self.sessions() as db:
            step = db.scalar(
                select(StudioStep).where(
                    StudioStep.row_id == row["id"], StudioStep.kind == "transcribe"
                )
            )
            record = db.get(JobRecord, step.job_id)
            record.worker_id = "test-worker"
            record.payload = {
                **record.payload,
                "worker_id": "test-worker",
                "state": "running",
            }
            db.commit()
            job = Job.from_record(record.payload)
        job.workspace.mkdir(parents=True, exist_ok=True)
        return job, StudioUsage(job, self.sessions)

    def test_budget_is_persistent_and_stops_before_exceeding_consent(self):
        job, usage = self.paid_job()
        limit = usage.charges["audio_second"]["quantity"]
        usage.reserve({"audio_second": limit})
        with self.assertRaisesRegex(ValueError, "plafond"):
            StudioUsage(job, self.sessions).reserve({"audio_second": 1})
        with self.sessions() as db:
            saved = db.get(JobRecord, job.id).payload["metrics"][
                "studio_reserved_units"
            ]
            self.assertEqual(saved["audio_second"], limit)

    def test_confirmed_usage_uses_accepted_rate_and_is_idempotent(self):
        job, usage = self.paid_job()
        charge = usage.charges["audio_second"]
        with self.sessions() as db:
            rate = db.get(PriceRate, charge["price_rate_id"])
            rate.unit_amount_nanos *= 10
            db.commit()
        kwargs = dict(
            provider=charge["provider"],
            model=charge["model"],
            service="transcription",
            unit="audio_second",
            quantity=2,
            key="one-call",
            request_id="provider-request",
        )
        usage.record(**kwargs)
        usage.record(**kwargs)
        with self.sessions() as db:
            confirmed = db.scalars(
                select(UsageEvent).where(
                    UsageEvent.job_id == job.id, UsageEvent.status == "confirmed"
                )
            ).all()
            self.assertEqual(len(confirmed), 1)
            self.assertEqual(confirmed[0].amount_nanos, 2 * charge["unit_amount_nanos"])

    def test_unknown_provider_result_does_not_trigger_second_paid_call(self):
        job, usage = self.paid_job()
        path = job.workspace / "input.wav"
        path.write_bytes(self.wav)
        delegate = Mock(provider="openai", model=usage.charges["audio_second"]["model"])
        delegate.transcribe.side_effect = TimeoutError("provider outcome unknown")
        provider = ReservedTranscriptionProvider(delegate, usage, self.media, 3600)
        with self.assertRaises(TimeoutError):
            provider.transcribe(path, "fr")
        with self.assertRaisesRegex(ValueError, "état doit être vérifié"):
            provider.transcribe(path, "fr")
        self.assertEqual(delegate.transcribe.call_count, 1)

    def test_worker_lease_is_required_to_reserve_cost(self):
        job, usage = self.paid_job()
        with self.sessions() as db:
            db.get(JobRecord, job.id).worker_id = "different-worker"
            db.commit()
        with self.assertRaisesRegex(ValueError, "worker"):
            usage.reserve({"audio_second": 1})

    def test_studio_transcription_can_disable_unquoted_repair_requests(self):
        from types import SimpleNamespace
        from backend.app.transcription import OpenAIWhisperProvider

        client = Mock()
        client.audio.transcriptions.create.return_value = SimpleNamespace(
            duration=3.0,
            segments=[
                {"start": i, "end": i + 0.9, "text": "Phrase répétée"} for i in range(3)
            ],
            _request_id="test-repetitions",
        )
        path = self.root / "repetitions.wav"
        path.write_bytes(self.wav)
        provider = OpenAIWhisperProvider(
            api_key="", client=client, repair_repetitions=False
        )
        result = provider.transcribe(path, "fr")
        self.assertEqual(client.audio.transcriptions.create.call_count, 1)
        self.assertEqual(result.retry_count, 0)


if __name__ == "__main__":
    unittest.main()
