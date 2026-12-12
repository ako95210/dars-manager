"""Non-destructive audio editing with explicit source/output time mapping.

Decoding is streamed twice (measure, then encode); no full-course PCM buffer or
scratch file is needed. All edit coordinates refer to the selected audio, not
the original course. Subtitles are mapped after the existing course selection.
"""
from __future__ import annotations

import math
import wave
from pathlib import Path
from typing import Callable, Iterator

import av
import numpy as np
from av.audio.resampler import AudioResampler


Control = Callable[[], None]
MAX_RANGES = 200
MAX_SILENCES = 2000
PEAK_TARGET = 10 ** (-1 / 20)


def _noop() -> None:
    pass


def _number(value: object, label: str, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} doit être un nombre.")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} doit être un nombre.") from None
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError(f"{label} doit être compris entre {low:g} et {high:g}.")
    return result


def _info(path: Path, control: Control) -> tuple[int, int, float]:
    with av.open(str(path)) as container:
        stream = next(iter(container.streams.audio), None)
        if stream is None:
            raise ValueError("Aucune piste audio trouvée.")
        rate = int(stream.rate or 48000)
        channels = 1 if len(stream.layout.channels) == 1 else 2
        if stream.duration is not None and stream.time_base is not None:
            duration = float(stream.duration * stream.time_base)
        else:
            duration = 0.0
            for frame in container.decode(stream):
                control()
                duration += frame.samples / frame.sample_rate
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Le fichier audio est vide ou sa durée est invalide.")
        return min(48000, max(8000, rate)), channels, duration


def _decoded(path: Path, rate: int, channels: int, control: Control) -> Iterator[np.ndarray]:
    with av.open(str(path)) as container:
        stream = next(iter(container.streams.audio), None)
        if stream is None:
            raise ValueError("Aucune piste audio trouvée.")
        resampler = AudioResampler(format="fltp", layout="mono" if channels == 1 else "stereo", rate=rate)
        duration = float(stream.duration * stream.time_base) if stream.duration is not None and stream.time_base is not None else None
        limit = round(duration * rate) if duration is not None and math.isfinite(duration) and duration > 0 else None
        decoded_samples = 0

        def samples(converted: av.AudioFrame) -> np.ndarray:
            nonlocal decoded_samples
            values = converted.to_ndarray().T
            # AAC decoders may expose the padded final frame even though the
            # container declares the exact audible duration. Do not accumulate
            # that padding on archive/reimport/edit cycles.
            if limit is not None:
                values = values[:max(0, limit - decoded_samples)]
            if not np.isfinite(values).all():
                raise ValueError("Le fichier audio contient des échantillons invalides.")
            decoded_samples += len(values)
            return values

        for frame in container.decode(stream):
            control()
            for converted in resampler.resample(frame):
                values = samples(converted)
                if len(values):
                    yield values
                if limit is not None and decoded_samples >= limit:
                    return
        for converted in resampler.resample(None):
            control()
            values = samples(converted)
            if len(values):
                yield values


def validate_keep_ranges(values: object, duration: float) -> list[list[float]]:
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_RANGES:
        raise ValueError(f"Conservez entre 1 et {MAX_RANGES} plages audio.")
    result: list[list[float]] = []
    previous_end = 0.0
    for item in values:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("Chaque plage doit contenir un début et une fin.")
        start = _number(item[0], "Début", 0, duration)
        # A small tolerance accommodates container duration rounding, never a
        # silently truncated edit: the decoder also verifies every sample.
        end = min(duration, _number(item[1], "Fin", 0, duration + 0.002))
        if end - start < 0.02 - 1e-9 or start < previous_end - 1e-9:
            raise ValueError("Les plages doivent être ordonnées, sans chevauchement, et durer au moins 0,02 s.")
        result.append([start, end])
        previous_end = end
    return result


def inspect_audio(
    path: Path,
    threshold_db: float = -40,
    min_silence_seconds: float = 0.6,
    control: Control = _noop,
) -> dict:
    threshold_db = _number(threshold_db, "Seuil de silence", -80, -15)
    min_silence_seconds = _number(min_silence_seconds, "Durée du silence", 0.2, 10)
    rate, channels, _ = _info(path, control)
    window = max(1, round(rate * 0.02))
    threshold = 10 ** (threshold_db / 20)
    pending = np.empty((0, channels), dtype=np.float32)
    cursor = 0
    quiet_start: int | None = None
    silences: list[list[float]] = []
    silence_count = 0
    # Weighted peak buckets are compacted as necessary: memory stays bounded
    # even for many hours and anti-phase stereo speech is never called silence.
    buckets: list[tuple[float, int]] = []
    bucket_width = 1
    bucket_peak = 0.0
    bucket_count = 0

    def finish_silence(end: int) -> None:
        nonlocal quiet_start, silence_count
        if quiet_start is not None and (end - quiet_start) / rate >= min_silence_seconds - 1e-9:
            silence_count += 1
            if len(silences) < MAX_SILENCES:
                silences.append([round(quiet_start / rate, 6), round(end / rate, 6)])
        quiet_start = None

    def measure(values: np.ndarray) -> None:
        nonlocal cursor, quiet_start, buckets, bucket_width, bucket_peak, bucket_count
        rms = float(np.sqrt(np.mean(values.astype(np.float64) ** 2)))
        peak = float(np.max(np.abs(values)))
        if rms <= threshold:
            if quiet_start is None:
                quiet_start = cursor
        else:
            finish_silence(cursor)
        cursor += len(values)
        bucket_peak = max(bucket_peak, peak)
        bucket_count += 1
        if bucket_count == bucket_width:
            buckets.append((bucket_peak, bucket_count))
            bucket_peak, bucket_count = 0.0, 0
        if len(buckets) >= 2400:
            buckets = [(max(buckets[i][0], buckets[i + 1][0]), buckets[i][1] + buckets[i + 1][1]) for i in range(0, len(buckets), 2)]
            bucket_width *= 2

    for values in _decoded(path, rate, channels, control):
        pending = np.concatenate((pending, values), axis=0)
        offset = 0
        while offset + window <= len(pending):
            measure(pending[offset:offset + window])
            offset += window
        pending = pending[offset:].copy()
    if len(pending):
        measure(pending)
    if not cursor:
        raise ValueError("Le fichier audio est vide.")
    finish_silence(cursor)
    if bucket_count:
        buckets.append((bucket_peak, bucket_count))
    waveform = [round(min(1.0, max(value[0] for value in chunk)), 5) for chunk in np.array_split(np.asarray(buckets), min(1200, len(buckets)))]
    return {
        "duration_seconds": cursor / rate,
        "waveform": waveform,
        "silences": silences,
        "silences_truncated": silence_count > MAX_SILENCES,
        "threshold_db": threshold_db,
        "min_silence_seconds": min_silence_seconds,
    }


def _selected(
    path: Path, ranges: list[tuple[int, int]], rate: int, channels: int, control: Control,
) -> Iterator[tuple[int, int, np.ndarray]]:
    cursor, index = 0, 0
    counts = [0] * len(ranges)
    for values in _decoded(path, rate, channels, control):
        block_end = cursor + len(values)
        while index < len(ranges) and ranges[index][0] < block_end:
            start, end = ranges[index]
            left, right = max(start, cursor), min(end, block_end)
            if right > left:
                counts[index] += right - left
                yield index, left - start, values[left - cursor:right - cursor]
            if end <= block_end:
                index += 1
            else:
                break
        cursor = block_end
        if index == len(ranges):
            break
    if any(count != end - start for count, (start, end) in zip(counts, ranges)):
        raise ValueError("La durée décodée est plus courte que les plages demandées. Réimportez le fichier audio.")


def render_adjusted_audio(
    source_path: Path, output_path: Path, settings: dict,
    voice_path: Path | None = None, control: Control = _noop,
) -> dict:
    source_path, output_path = Path(source_path), Path(output_path)
    if source_path.resolve() == output_path.resolve() or (voice_path and Path(voice_path).resolve() == output_path.resolve()):
        raise ValueError("La version ajustée doit être enregistrée dans un nouveau fichier.")
    rate, channels, duration = _info(source_path, control)
    voice_duration = 0.0
    if voice_path is not None:
        voice_rate, voice_channels, voice_duration = _info(Path(voice_path), control)
        if voice_duration > 1800:
            raise ValueError("Le complément vocal ne doit pas dépasser 30 minutes.")
        rate, channels = max(rate, voice_rate), max(channels, voice_channels)
    keep = validate_keep_ranges(settings.get("keep_ranges"), duration)
    gain_db = _number(settings.get("gain_db", 0), "Volume", -24, 12)
    fade_in = _number(settings.get("fade_in_seconds", 0), "Fondu d’entrée", 0, 5)
    fade_out = _number(settings.get("fade_out_seconds", 0), "Fondu de sortie", 0, 5)
    normalize = settings.get("normalize", False)
    if not isinstance(normalize, bool):
        raise ValueError("Le réglage de normalisation doit être activé ou désactivé.")
    position = settings.get("voice_position", "intro")
    if position not in {"intro", "outro"}:
        raise ValueError("Placez le complément vocal au début ou à la fin.")
    ranges: list[tuple[int, int]] = []
    for start, end in keep:
        first, last = round(start * rate), round(end * rate)
        if ranges and ranges[-1][1] == first:
            ranges[-1] = (ranges[-1][0], last)
        else:
            ranges.append((first, last))
    # Compressed uploads can advertise encoder delay/padding as duration.
    # Count the decoded voice instead, so MP3/AAC introductions do not add
    # a phantom tail or fail an otherwise valid edit.
    voice_samples = 0
    if voice_path:
        for values in _decoded(Path(voice_path), rate, channels, control):
            voice_samples += len(values)
            if voice_samples > 1800 * rate:
                raise ValueError("Le complément vocal ne doit pas dépasser 30 minutes.")
        if not voice_samples:
            raise ValueError("Le complément vocal est vide.")
    source_samples = sum(end - start for start, end in ranges)
    total = source_samples + voice_samples
    if total <= 0 or any(end <= start for start, end in ranges):
        raise ValueError("Aucun passage audio à conserver.")
    timeline, voice_ranges = [], []
    offset = voice_samples if voice_path and position == "intro" else 0
    for start, end in ranges:
        timeline.append({"source_start": start / rate, "source_end": end / rate, "output_start": offset / rate, "output_end": (offset + end - start) / rate})
        offset += end - start
    if voice_path:
        start = 0 if position == "intro" else source_samples
        voice_ranges.append({"start": start / rate, "end": (start + voice_samples) / rate, "text": str(settings.get("voice_text") or "").strip()})

    def pieces() -> Iterator[tuple[int, int, int, np.ndarray]]:
        """Output offset, position in segment, segment size, PCM block."""
        def voice() -> Iterator[tuple[int, int, int, np.ndarray]]:
            if voice_path:
                base = 0 if position == "intro" else source_samples
                for _, local, values in _selected(Path(voice_path), [(0, voice_samples)], rate, channels, control):
                    yield base + local, local, voice_samples, values
        if position == "intro":
            yield from voice()
        for index, local, values in _selected(source_path, ranges, rate, channels, control):
            base = round(timeline[index]["output_start"] * rate)
            yield base + local, local, ranges[index][1] - ranges[index][0], values
        if position == "outro":
            yield from voice()

    peak = 0.0
    for _, _, _, values in pieces():
        peak = max(peak, float(np.max(np.abs(values))))
    normalizer = min(10 ** (24 / 20), PEAK_TARGET / peak) if normalize and peak > 0 else 1.0
    requested_gain = normalizer * 10 ** (gain_db / 20)
    # Manual gain can never cause digital clipping. Report when peak protection
    # reduces the requested boost so the UI can explain the resulting level.
    gain = min(requested_gain, PEAK_TARGET / peak) if peak > 0 else requested_gain
    fade_in_samples = min(round(fade_in * rate), total)
    fade_out_samples = min(round(fade_out * rate), total)
    join_samples = max(1, round(0.004 * rate))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with wave.open(str(output_path), "wb") as output:
            output.setnchannels(channels)
            output.setsampwidth(2)
            output.setframerate(rate)
            for out_offset, local, size, values in pieces():
                control()
                envelope = np.ones(len(values), dtype=np.float64)
                absolute = out_offset + np.arange(len(values))
                if fade_in_samples:
                    envelope *= np.minimum(1, absolute / max(1, fade_in_samples))
                if fade_out_samples:
                    envelope *= np.minimum(1, (total - 1 - absolute) / max(1, fade_out_samples))
                # Short edge ramps at actual internal cuts prevent clicks,
                # without moving speech or changing subtitle time coordinates.
                edge = min(join_samples, max(1, size // 2))
                local_positions = local + np.arange(len(values))
                if out_offset - local > 0:
                    envelope *= np.minimum(1, local_positions / edge)
                if out_offset - local + size < total:
                    envelope *= np.minimum(1, (size - 1 - local_positions) / edge)
                processed = values.astype(np.float64) * (envelope * gain)[:, None]
                output.writeframesraw(np.rint(np.clip(processed, -1, 32767 / 32768) * 32768).astype('<i2').tobytes())
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise
    return {
        "duration_seconds": total / rate,
        "timeline": timeline,
        "voice_ranges": voice_ranges,
        "applied_gain_db": round(20 * math.log10(gain), 4),
        "peak_limited": gain < requested_gain - 1e-9,
        "sample_rate": rate,
        "channels": channels,
    }


def remap_adjusted_subtitles(subtitles: dict | None, timeline: list[dict], voice_ranges: list[dict] | None = None) -> dict | None:
    if subtitles is None:
        return None
    cues = []
    for segment in timeline:
        start, end = float(segment["source_start"]), float(segment["source_end"])
        output_start, output_end = float(segment["output_start"]), float(segment["output_end"])
        if not all(math.isfinite(value) for value in (start, end, output_start, output_end)) or end <= start or output_end <= output_start:
            raise ValueError("La correspondance temporelle du montage est invalide.")
        scale = (output_end - output_start) / (end - start)
        for cue in subtitles.get("cues", []):
            left, right = max(start, float(cue["start"])), min(end, float(cue["end"]))
            if right > left:
                cues.append({**cue, "start": round(output_start + (left - start) * scale, 6), "end": round(output_start + (right - start) * scale, 6)})
    for voice in voice_ranges or []:
        text = str(voice.get("text") or "").strip()
        if text:
            cues.append({"start": float(voice["start"]), "end": float(voice["end"]), "text": text})
    cues.sort(key=lambda cue: (cue["start"], cue["end"]))
    return {**subtitles, "cues": cues}
