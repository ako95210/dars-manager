from __future__ import annotations

import hashlib
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from backend.app.audio_adjustments import (
    inspect_audio, remap_adjusted_subtitles, render_adjusted_audio, validate_keep_ranges,
)
from drsm_core import AnalysisCancelled


def write_audio(path: Path, values: np.ndarray, rate: int = 16000) -> None:
    if values.ndim == 1:
        values = values[:, None]
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(values.shape[1])
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(np.rint(values * 32767).astype('<i2').tobytes())


def read_audio(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as source:
        rate, channels = source.getframerate(), source.getnchannels()
        return np.frombuffer(source.readframes(source.getnframes()), dtype='<i2').reshape(-1, channels).astype(float) / 32768, rate


class AudioAdjustmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / 'source.wav'
        self.output = self.root / 'adjusted.wav'

    def test_inspection_finds_silence_and_does_not_cancel_stereo_speech(self) -> None:
        signal = np.concatenate([np.full(16000, .3), np.zeros(16000), np.full(16000, .3)])
        write_audio(self.source, np.column_stack((signal, -signal)))
        report = inspect_audio(self.source)
        self.assertEqual(report['duration_seconds'], 3)
        self.assertEqual(report['silences'], [[1.0, 2.0]])
        self.assertLessEqual(len(report['waveform']), 1200)
        self.assertGreater(max(report['waveform']), .29)

    def test_short_pauses_are_preserved_and_trailing_silence_is_reported(self) -> None:
        write_audio(self.source, np.concatenate([np.full(16000, .3), np.zeros(3200), np.full(16000, .3), np.zeros(11200)]))
        report = inspect_audio(self.source, min_silence_seconds=.6)
        self.assertEqual(report['silences'], [[2.2, 2.9]])

    def test_cuts_and_voice_create_exact_timeline_without_changing_source(self) -> None:
        write_audio(self.source, np.concatenate([np.full(16000, .2), np.full(16000, .4), np.full(16000, .6)]))
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        voice = self.root / 'voice.wav'
        write_audio(voice, np.full(8000, .1))
        result = render_adjusted_audio(self.source, self.output, {
            'keep_ranges': [[.25, 1], [2, 2.75]], 'voice_position': 'intro', 'voice_text': 'Introduction',
        }, voice_path=voice)
        audio, rate = read_audio(self.output)
        self.assertEqual(result['duration_seconds'], 2)
        self.assertEqual(len(audio), 2 * rate)
        self.assertEqual(result['timeline'], [
            {'source_start': .25, 'source_end': 1, 'output_start': .5, 'output_end': 1.25},
            {'source_start': 2, 'source_end': 2.75, 'output_start': 1.25, 'output_end': 2},
        ])
        self.assertEqual(result['voice_ranges'], [{'start': 0, 'end': .5, 'text': 'Introduction'}])
        self.assertAlmostEqual(float(audio[rate // 4, 0]), .1, places=4)
        self.assertAlmostEqual(float(audio[rate, 0]), .2, places=4)
        self.assertAlmostEqual(float(audio[round(rate * 1.5), 0]), .6, places=4)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)

    def test_outro_different_sample_rate_and_stereo_are_supported(self) -> None:
        write_audio(self.source, np.full(8000, .2), rate=8000)
        voice = self.root / 'voice.wav'
        write_audio(voice, np.full((24000, 2), .3), rate=48000)
        result = render_adjusted_audio(self.source, self.output, {'keep_ranges': [[0, 1]], 'voice_position': 'outro'}, voice_path=voice)
        audio, rate = read_audio(self.output)
        self.assertEqual(rate, 48000)
        self.assertEqual(audio.shape, (72000, 2))
        self.assertEqual(result['voice_ranges'][0]['start'], 1)
        self.assertEqual(result['timeline'][0]['output_start'], 0)

    def test_adjacent_ranges_do_not_introduce_a_false_audio_cut(self) -> None:
        write_audio(self.source, np.full(96000, .2), rate=48000)
        render_adjusted_audio(self.source, self.output, {'keep_ranges': [[0, 1], [1, 2]]})
        source, _ = read_audio(self.source)
        result, _ = read_audio(self.output)
        np.testing.assert_array_equal(result, source)

    def test_fades_and_peak_protection_prevent_clipping(self) -> None:
        write_audio(self.source, np.full(16000, .8))
        result = render_adjusted_audio(self.source, self.output, {
            'keep_ranges': [[0, 1]], 'gain_db': 12, 'fade_in_seconds': .2, 'fade_out_seconds': .3,
        })
        audio, rate = read_audio(self.output)
        self.assertTrue(result['peak_limited'])
        self.assertLess(np.max(np.abs(audio)), .892)
        self.assertEqual(audio[0, 0], 0)
        self.assertEqual(audio[-1, 0], 0)
        self.assertAlmostEqual(audio[round(rate * .1), 0], audio[rate // 2, 0] / 2, places=4)

    def test_normalization_measures_only_the_kept_audio(self) -> None:
        write_audio(self.source, np.concatenate([np.full(16000, .1), np.full(16000, .9)]))
        result = render_adjusted_audio(self.source, self.output, {'keep_ranges': [[0, 1]], 'normalize': True})
        audio, _ = read_audio(self.output)
        self.assertGreater(result['applied_gain_db'], 18)
        self.assertAlmostEqual(float(audio[8000, 0]), 10 ** (-1 / 20), places=4)

    def test_subtitle_crossing_a_cut_is_split_and_corrected_text_is_retained(self) -> None:
        source = {'font': 'serif', 'cues': [
            {'start': 0, 'end': 3, 'text': 'Texte déjà corrigé.', 'uncertain': True},
            {'start': 3, 'end': 4, 'text': 'Passage supprimé'},
        ]}
        result = remap_adjusted_subtitles(source, [
            {'source_start': .5, 'source_end': 1, 'output_start': 1, 'output_end': 1.5},
            {'source_start': 2, 'source_end': 3, 'output_start': 1.5, 'output_end': 2.5},
        ], [{'start': 0, 'end': 1, 'text': 'Voix ajoutée'}])
        self.assertEqual(result['font'], 'serif')
        self.assertEqual([(c['start'], c['end'], c['text']) for c in result['cues']], [
            (0, 1, 'Voix ajoutée'), (1, 1.5, 'Texte déjà corrigé.'), (1.5, 2.5, 'Texte déjà corrigé.'),
        ])
        self.assertTrue(result['cues'][1]['uncertain'])
        self.assertEqual(source['cues'][0]['start'], 0)
        self.assertIsNone(remap_adjusted_subtitles(None, []))

    def test_invalid_ranges_and_nonfinite_settings_are_rejected(self) -> None:
        for ranges in [[], [[2, 3], [1, 2]], [[0, 2], [1, 3]], [[0, float('nan')]], [[-1, 1]], [[0, 11]], [[0, .001]]]:
            with self.subTest(ranges=ranges), self.assertRaises(ValueError):
                validate_keep_ranges(ranges, 10)
        write_audio(self.source, np.full(16000, .2))
        for settings in [{'gain_db': float('nan')}, {'gain_db': 100}, {'fade_in_seconds': -1}, {'normalize': 'yes'}]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                render_adjusted_audio(self.source, self.output, {'keep_ranges': [[0, 1]], **settings})
        with self.assertRaises(ValueError):
            render_adjusted_audio(self.source, self.source, {'keep_ranges': [[0, 1]]})

    def test_cancellation_leaves_no_partial_result(self) -> None:
        write_audio(self.source, np.full(32000, .2))
        calls = 0
        def cancel() -> None:
            nonlocal calls
            calls += 1
            if self.output.exists():
                raise AnalysisCancelled('Cancelled by user')
        with self.assertRaises(AnalysisCancelled):
            render_adjusted_audio(self.source, self.output, {'keep_ranges': [[0, 2]]}, control=cancel)
        self.assertFalse(self.output.exists())
        self.assertGreater(calls, 1)


if __name__ == '__main__':
    unittest.main()
