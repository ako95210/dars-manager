from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import av
import numpy as np
from PIL import Image

from drsm_core import AnalysisCancelled, TranscriptSegment, audio_duration
from backend.app.semantic_analysis import (
    SemanticAnalysisCall,
    TranscriptProofreadingResult,
)
from backend.app.studio_media import (
    burn_video_subtitles,
    extract_audio,
    propose_short_clips,
    render_montage,
    run_studio_step,
)
from backend.app.studio_subtitles import (
    align_supplied_text,
    parse_timed_subtitles,
    serialize_subtitles,
)
from backend.app.transcription import ProviderTranscription


class StudioMediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "speech.wav"
        rate, seconds = 8000, 2.4
        values = (
            np.sin(np.arange(round(seconds * rate)) * 2 * np.pi * 440 / rate) * 8000
        ).astype("<i2")
        with wave.open(str(self.source), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(values.tobytes())
        self.background = self.root / "fond.png"
        Image.new("RGB", (64, 48), "#187a6c").save(self.background)
        self.addCleanup(patch.stopall)
        patch("backend.app.studio_media.FORMAT_SIZES", {"16:9": (64, 48)}).start()

    def document(self, data):
        target = self.root / "input-document.json"
        target.write_text(json.dumps(data, ensure_ascii=False))
        return target

    def test_montage_has_no_transcription_and_preserves_original(self):
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        provider = Mock()
        result = run_studio_step(
            "prepare", self.root / "prepare", inputs={"source": self.source}, options={}
        )
        result = run_studio_step(
            "render",
            self.root / "render",
            inputs={
                "source": self.source,
                "audio": result.artifacts["audio"][0],
                "background": self.background,
                "document": result.artifacts["document"][0],
            },
            options={"montage": True, "format": "16:9"},
            transcription_provider=provider,
        )
        provider.transcribe.assert_not_called()
        with av.open(str(result.artifacts["video"][0])) as video:
            self.assertEqual(len(video.streams.audio), 1)
            self.assertEqual(
                (video.streams.video[0].width, video.streams.video[0].height), (64, 48)
            )
        self.assertEqual(before, hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_video_subtitling_preserves_frames_geometry_and_rate(self):
        mounted = self.root / "video.mp4"
        render_montage(
            self.background,
            self.source,
            mounted,
            output_format="16:9",
            cues=[{"start": 0.2, "end": 1.8, "text": "Bonjour"}],
        )
        wav = self.root / "extracted.wav"
        extract_audio(mounted, wav)
        target = self.root / "subtitled.mp4"
        burn_video_subtitles(
            mounted, wav, target, [{"start": 0.3, "end": 2, "text": "Salam"}]
        )

        def info(path):
            with av.open(str(path)) as media:
                track = media.streams.video[0]
                return (
                    track.width,
                    track.height,
                    track.average_rate,
                    [round(float(frame.time), 4) for frame in media.decode(track)],
                )

        self.assertEqual(info(mounted), info(target))
        self.assertAlmostEqual(audio_duration(wav), 2.4, places=2)

    def test_cloud_transcription_is_explicit_and_reports_usage(self):
        provider = SimpleNamespace(
            provider="openai",
            model="test-model",
            transcribe=Mock(
                return_value=ProviderTranscription(
                    (TranscriptSegment(0, 2.4, "Bonjour tout le monde."),),
                    2.4,
                    request_id="req-1",
                )
            ),
        )
        usage = Mock()
        result = run_studio_step(
            "transcribe",
            self.root / "transcribe",
            inputs={"audio": self.source},
            options={"transcription_mode": "cloud", "chunk_overlap_seconds": 0},
            transcription_provider=provider,
            on_transcription_usage=usage,
        )
        provider.transcribe.assert_called_once()
        usage.assert_called_once()
        self.assertIn("Bonjour", result.artifacts["transcript"][0].read_text())
        self.assertIn("00:00:02,400", result.artifacts["subtitles_srt"][0].read_text())

    def test_supplied_srt_never_invokes_recognition(self):
        transcript = self.root / "provided.srt"
        transcript.write_text(
            "1\n00:00:00,300 --> 00:00:01,850\nTexte fourni\n", encoding="utf-8"
        )
        with patch("backend.app.studio_media.recognize_words") as recognizer:
            result = run_studio_step(
                "subtitles",
                self.root / "subtitles",
                inputs={"audio": self.source, "transcript": transcript},
                options={"subtitle_format": "srt"},
            )
        recognizer.assert_not_called()
        self.assertEqual(result.data["cues"][0]["start"], 0.3)
        self.assertEqual(result.data["cues"][0]["end"], 1.85)
        self.assertFalse(result.data["review_required"])

    def test_reused_json_preserves_timestamps_without_recognition(self):
        transcript = self.root / "transcript.json"
        transcript.write_text(
            json.dumps(
                {
                    "duration_seconds": 2.4,
                    "cues": [{"start": 0.3, "end": 2.1, "text": "Texte déjà validé"}],
                    "original_text": "Texte déjà validé",
                    "words": [],
                    "review_required": False,
                }
            ),
            encoding="utf-8",
        )
        with patch("backend.app.studio_media.recognize_words") as recognizer:
            result = run_studio_step(
                "subtitles",
                self.root / "reuse",
                inputs={"audio": self.source, "transcript": transcript},
                options={"subtitles": True},
            )
        recognizer.assert_not_called()
        self.assertEqual(result.data["alignment_method"], "reused_timestamps")
        self.assertEqual(result.data["cues"][0]["start"], 0.3)
        self.assertEqual(
            result.artifacts["transcript"][0].read_text(), "Texte déjà validé"
        )
        transcript.write_text(json.dumps({"duration_seconds": 40, "cues": []}))
        with self.assertRaisesRegex(ValueError, "durée"):
            run_studio_step(
                "subtitles",
                self.root / "bad-reuse",
                inputs={"audio": self.source, "transcript": transcript},
                options={"subtitles": True},
            )

    def test_french_arabic_and_mixed_acoustic_anchors(self):
        for text, words in [
            ("Bonjour à tous.", ["Bonjour", "a", "tous"]),
            ("السَّلَام عليكم.", ["السلام", "عليكم"]),
            ("Bonjour السلام عليكم.", ["Bonjour", "السلام", "عليكم"]),
        ]:
            with self.subTest(text=text):
                result = align_supplied_text(
                    text,
                    [
                        {"word": value, "start": i + 0.2, "end": i + 0.7}
                        for i, value in enumerate(words)
                    ],
                    8,
                )
                self.assertEqual(result["original_text"], text)
                self.assertEqual(result["alignment_match_ratio"], 1)
                self.assertFalse(result["review_required"])
                self.assertEqual(result["cues"][0]["start"], 0.2)

    def test_unmatched_text_requires_review_and_is_preserved(self):
        text = "Ce passage est une correction complète."
        result = align_supplied_text(
            text, [{"word": "bonjour", "start": 3, "end": 4}], 10
        )
        self.assertTrue(result["review_required"])
        self.assertEqual(result["original_text"], text)
        self.assertEqual(result["alignment_match_ratio"], 0)
        self.assertTrue(all(cue.get("uncertain") for cue in result["cues"]))

    def test_timed_subtitle_roundtrip_and_reject_outside_duration(self):
        cues = [{"start": 0.2, "end": 1.8, "text": "Une ligne\net une autre"}]
        for vtt in (False, True):
            parsed = parse_timed_subtitles(serialize_subtitles(cues, vtt=vtt), 2.4)
            self.assertEqual(parsed[0]["text"], cues[0]["text"])
            self.assertEqual(parsed[0]["start"], 0.2)
        with self.assertRaises(ValueError):
            parse_timed_subtitles("1\n00:00:00,000 --> 00:00:20,000\nTrop loin", 2.4)

    def test_short_clips_split_at_speech_boundaries(self):
        segments = [
            {
                "start": index * 20.0,
                "end": (index + 1) * 20.0,
                "text": f"Phrase {index}.",
            }
            for index in range(25)
        ]
        clips = propose_short_clips(segments, 500)
        self.assertEqual(clips[0]["start"], 0)
        self.assertEqual(clips[-1]["end"], 500)
        self.assertTrue(all(clip["end"] - clip["start"] < 180 for clip in clips))
        self.assertTrue(all(clip["title"] for clip in clips))
        with self.assertRaises(ValueError):
            propose_short_clips([{"start": 0, "end": 200, "text": "Pas de borne"}], 200)

    def test_clip_export_applies_cuts_and_produces_bundle(self):
        document = self.document(
            {
                "duration_seconds": 2.4,
                "clips": [
                    {
                        "id": "clip_001",
                        "start": 0.2,
                        "end": 2.2,
                        "title": "Extrait",
                        "selected": True,
                        "audio_settings": {
                            "keep_ranges": [[0.1, 1.6]],
                            "fade_out_seconds": 0.1,
                        },
                    }
                ],
                "cues": [{"start": 0.5, "end": 1.5, "text": "Bonjour"}],
            }
        )
        result = run_studio_step(
            "clips_export",
            self.root / "clips",
            inputs={"audio": self.source, "document": document},
            options={},
        )
        self.assertAlmostEqual(
            audio_duration(result.artifacts["clip_001"][0]), 1.5, places=3
        )
        self.assertAlmostEqual(
            result.data["clips"][0]["cues"][0]["start"], 0.2, places=3
        )
        self.assertTrue(result.artifacts["clips_zip"][0].exists())

    def test_audio_edit_preserves_source_and_remaps_subtitles(self):
        document = self.document(
            {
                "duration_seconds": 2.4,
                "audio_settings": {"keep_ranges": [[0.4, 2.0]]},
                "cues": [{"start": 0.8, "end": 1.2, "text": "Bonjour"}],
                "words": [{"word": "Bonjour"}],
            }
        )
        result = run_studio_step(
            "audio_edit",
            self.root / "edit",
            inputs={"audio": self.source, "document": document},
            options={},
        )
        self.assertAlmostEqual(
            audio_duration(result.artifacts["audio"][0]), 1.6, places=3
        )
        self.assertEqual(result.data["cues"][0]["start"], 0.4)
        self.assertEqual(result.data["words"], [])
        self.assertAlmostEqual(audio_duration(self.source), 2.4, places=3)

    def test_ai_suggestions_do_not_overwrite_human_text(self):
        document = self.document(
            {
                "duration_seconds": 2.4,
                "cues": [{"start": 0, "end": 2, "text": "Texte humain"}],
            }
        )
        call = SemanticAnalysisCall("openai", "test", 20, 10, "request-1")
        analyzer = SimpleNamespace(
            proofread_transcript=Mock(
                return_value=TranscriptProofreadingResult(("Texte proposé",), (), call)
            )
        )
        usage = Mock()
        result = run_studio_step(
            "proofread",
            self.root / "proofread",
            inputs={"audio": self.source, "document": document},
            options={},
            semantic_analyzer=analyzer,
            on_semantic_usage=usage,
        )
        self.assertEqual(result.data["cues"][0]["text"], "Texte humain")
        self.assertEqual(result.data["cues"][0]["suggested_text"], "Texte proposé")
        self.assertTrue(result.data["review_required"])
        usage.assert_called_once_with(call)

    def test_final_export_uses_reviewed_text(self):
        document = self.document(
            {
                "duration_seconds": 2.4,
                "original_text": "Ancien texte",
                "review_confirmed": True,
                "cues": [{"start": 0.1, "end": 1, "text": "Texte validé"}],
            }
        )
        result = run_studio_step(
            "export",
            self.root / "export",
            inputs={"audio": self.source, "document": document},
            options={},
        )
        self.assertEqual(result.artifacts["transcript"][0].read_text(), "Texte validé")
        self.assertIn("Texte validé", result.artifacts["subtitles_srt"][0].read_text())
        self.assertEqual(result.data["supplied_text_original"], "Ancien texte")

    def test_cancelled_render_does_not_leave_partial_video(self):
        destination = self.root / "cancelled.mp4"

        def cancel():
            raise AnalysisCancelled("Annulé")

        with self.assertRaises(AnalysisCancelled):
            render_montage(
                self.background,
                self.source,
                destination,
                output_format="16:9",
                control=cancel,
            )
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
