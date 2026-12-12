"""Reusable media operations for the V3 Studio's durable job orchestrator.

Only materialized, checksum-verified paths enter this module. Storage,
ownership, quote acceptance, durable scheduling and checkpoints are owned by
the API/worker. No cloud provider is constructed implicitly here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
import wave
import zipfile
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

import av
import numpy as np
from PIL import Image, ImageOps

from drsm_core import (
    TranscriptSegment,
    audio_duration,
    best_title,
    description_for,
    load_whisper_model,
)
from .audio_adjustments import (
    _decoded,
    _info,
    inspect_audio,
    render_adjusted_audio,
    remap_adjusted_subtitles,
)
from .rendering import FORMAT_SIZES, prepare_subtitles, subtitle_frame
from .studio_subtitles import (
    MAX_TEXT_CHARACTERS,
    align_supplied_text,
    parse_timed_subtitles,
    serialize_subtitles,
    validate_cues,
)
from .transcription import transcribe_in_chunks

Control = Callable[[], None]
MAX_CLIP_SECONDS = 179.0  # leaves headroom for a final encoded frame/AAC padding
MAX_CLIPS = 500


@dataclass(frozen=True)
class StudioMediaResult:
    artifacts: dict[str, tuple[Path, str]]
    data: dict[str, Any]


def _noop() -> None:
    pass


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_media(path: Path) -> dict[str, Any]:
    with av.open(str(path)) as container:
        audio = next(iter(container.streams.audio), None)
        video = next(iter(container.streams.video), None)
        if audio is None:
            raise ValueError("Le média source doit contenir une piste audio.")
        duration = audio_duration(path)
        if not math.isfinite(duration) or not 0 < duration <= 24 * 3600:
            raise ValueError("La durée audio est invalide ou dépasse 24 heures.")
        return {
            "duration_seconds": duration,
            "source_is_video": video is not None,
            "width": video.width if video else None,
            "height": video.height if video else None,
            "frame_rate": float(video.average_rate or 25) if video else None,
        }


def extract_audio(source: Path, destination: Path, control: Control = _noop) -> float:
    rate, channels, _ = _info(source, control)
    destination.parent.mkdir(parents=True, exist_ok=True)
    samples = 0
    try:
        with wave.open(str(destination), "wb") as output:
            output.setnchannels(channels)
            output.setsampwidth(2)
            output.setframerate(rate)
            for values in _decoded(source, rate, channels, control):
                control()
                output.writeframesraw(
                    np.rint(np.clip(values, -1, 32767 / 32768) * 32768)
                    .astype("<i2")
                    .tobytes()
                )
                samples += len(values)
        if samples == 0:
            raise ValueError("Aucun échantillon audio décodable.")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return samples / rate


def _mux_audio(output, source: Path, stream, control: Control) -> None:
    # Reuse the audio Lab's duration-aware decoder to avoid AAC encoder padding
    # growing at every processing step.
    position = 0
    for values in _decoded(source, 48000, 2, control):
        control()
        frame = av.AudioFrame.from_ndarray(
            np.ascontiguousarray(values.T), format="fltp", layout="stereo"
        )
        frame.sample_rate = 48000
        frame.pts = position
        frame.time_base = Fraction(1, 48000)
        position += frame.samples
        for packet in stream.encode(frame):
            output.mux(packet)
    for packet in stream.encode(None):
        output.mux(packet)


def render_montage(
    background: Path,
    audio: Path,
    destination: Path,
    *,
    output_format: str,
    cues: list[dict] | None = None,
    control: Control = _noop,
    progress: Callable[[float], None] | None = None,
) -> None:
    """Loop a background without its sound and mux exactly the supplied audio."""
    if output_format not in FORMAT_SIZES:
        raise ValueError("Format vidéo inconnu.")
    size = FORMAT_SIZES[output_format]
    duration = audio_duration(audio)
    try:
        with Image.open(background) as image:
            fixed = ImageOps.fit(image.convert("RGB"), size)
        is_video = False
    except (OSError, ValueError):
        fixed, is_video = None, True
    rate = 10 if cues or is_video else 1
    subtitles = (
        prepare_subtitles({"cues": cues or [], "enabled": True}, size) if cues else None
    )
    source = decoder = current = None
    source_duration = 0.0

    def reset():
        nonlocal source, decoder, current, source_duration
        if source is not None:
            source.close()
        source = av.open(str(background))
        track = next(iter(source.streams.video), None)
        if track is None:
            raise ValueError("Le fond ne contient aucune image ou vidéo lisible.")
        decoder = iter(source.decode(track))
        current = None
        source_duration = (
            float(track.duration * track.time_base)
            if track.duration and track.time_base
            else float(source.duration or 0) / av.time_base
        )
        if source_duration <= 0:
            raise ValueError("La durée du fond vidéo est illisible.")

    try:
        if is_video:
            reset()
        with av.open(
            str(destination), "w", options={"movflags": "+faststart"}
        ) as output:
            video = output.add_stream("libx264", rate=rate)
            video.width, video.height = size
            video.pix_fmt = "yuv420p"
            video.options = {"preset": "veryfast", "crf": "28"}
            soundtrack = output.add_stream("aac", rate=48000)
            soundtrack.layout, soundtrack.bit_rate = "stereo", 128_000
            count = max(1, math.ceil(duration * rate))
            previous = -1.0
            for index in range(count):
                control()
                if is_video:
                    position = (index / rate) % source_duration
                    if position < previous:
                        reset()
                    previous = position
                    while current is None or (
                        current.time is not None and current.time < position
                    ):
                        try:
                            current = next(decoder)
                        except StopIteration:
                            break
                    if current is None:
                        raise ValueError(
                            "Le fond vidéo ne contient aucune image décodable."
                        )
                    picture = ImageOps.fit(
                        current.to_image(), size, method=Image.Resampling.BILINEAR
                    )
                else:
                    picture = fixed
                frame = av.VideoFrame.from_image(
                    subtitle_frame(picture, index / rate, subtitles).convert("RGB")
                )
                frame.pts = index
                for packet in video.encode(frame):
                    output.mux(packet)
                if progress and index % rate == 0:
                    progress(index / count)
            for packet in video.encode(None):
                output.mux(packet)
            _mux_audio(output, audio, soundtrack, control)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    finally:
        if source is not None:
            source.close()


def burn_video_subtitles(
    source: Path,
    audio: Path,
    destination: Path,
    cues: list[dict],
    control: Control = _noop,
) -> None:
    """Preserve an imported video's frame timestamps and geometry; never loop it."""
    try:
        with av.open(str(source)) as original, av.open(
            str(destination), "w", options={"movflags": "+faststart"}
        ) as output:
            track = next(iter(original.streams.video), None)
            if track is None:
                raise ValueError("Le fichier importé ne contient aucune piste vidéo.")
            rate = track.average_rate or Fraction(25, 1)
            video = output.add_stream("libx264", rate=rate)
            video.width, video.height = track.width, track.height
            video.pix_fmt = (
                "yuv420p"
                if track.width % 2 == 0 and track.height % 2 == 0
                else "yuv444p"
            )
            video.time_base = track.time_base
            video.options = {"preset": "veryfast", "crf": "22"}
            soundtrack = output.add_stream("aac", rate=48000)
            soundtrack.layout, soundtrack.bit_rate = "stereo", 128_000
            subtitles = prepare_subtitles(
                {"cues": cues, "enabled": True}, (track.width, track.height)
            )
            origin = track.start_time or 0
            decoded = 0
            for decoded, original_frame in enumerate(original.decode(track), 1):
                control()
                seconds = (
                    float((original_frame.pts - origin) * track.time_base)
                    if original_frame.pts is not None
                    else (decoded - 1) / float(rate)
                )
                picture = subtitle_frame(
                    original_frame.to_image(), max(0, seconds), subtitles
                )
                frame = av.VideoFrame.from_image(picture.convert("RGB"))
                frame.pts = (
                    original_frame.pts - origin
                    if original_frame.pts is not None
                    else round(seconds / track.time_base)
                )
                frame.time_base = track.time_base
                for packet in video.encode(frame):
                    output.mux(packet)
            if not decoded:
                raise ValueError("La vidéo ne contient aucune image décodable.")
            for packet in video.encode(None):
                output.mux(packet)
            _mux_audio(output, audio, soundtrack, control)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def recognize_words(
    path: Path,
    *,
    language: str,
    model_name: str,
    cpu_threads: int,
    control: Control,
    progress: Callable[[float], None] | None = None,
) -> dict:
    model = load_whisper_model(model_name, cpu_threads)
    iterator, info = model.transcribe(
        str(path),
        language=language or None,
        vad_filter=True,
        beam_size=5,
        word_timestamps=True,
        condition_on_previous_text=False,
    )
    segments, words = [], []
    for segment in iterator:
        control()
        if segment.text.strip():
            segments.append(
                {
                    "start": segment.start,
                    "end": segment.end,
                    "text": segment.text.strip(),
                }
            )
        for word in segment.words or []:
            words.append(
                {
                    "start": word.start,
                    "end": word.end,
                    "word": word.word,
                    "probability": word.probability,
                }
            )
        if progress:
            progress(min(1, segment.end / max(info.duration, 0.001)))
    return {
        "segments": segments,
        "words": words,
        "language": info.language,
        "word_alignment_model": model_name,
    }


def propose_short_clips(
    segments: list[dict], duration: float, semantic_parts: list[dict] | None = None
) -> list[dict]:
    segments = validate_cues(segments, duration)
    if not segments:
        raise ValueError("Une transcription est nécessaire pour proposer les extraits.")
    if any(cue["end"] - cue["start"] > MAX_CLIP_SECONDS for cue in segments):
        raise ValueError(
            "Un passage dépasse trois minutes sans borne de parole fiable. Divisez ce passage avant de demander des extraits."
        )
    boundaries = sorted({float(part["end"]) for part in semantic_parts or []})
    groups: list[list[dict]] = []
    current: list[dict] = []
    for cue in segments:
        crossing_topic = current and any(
            current[-1]["end"] <= end < cue["end"] for end in boundaries
        )
        if current and (
            cue["end"] - current[0]["start"] > MAX_CLIP_SECONDS or crossing_topic
        ):
            groups.append(current)
            current = []
        current.append(cue)
    if current:
        groups.append(current)
    if len(groups) > MAX_CLIPS:
        raise ValueError(
            "Ce média produit trop d'extraits. Traitez-le en plusieurs parties."
        )
    result = []
    for index, group in enumerate(groups, 1):
        text = " ".join(cue["text"] for cue in group)
        parent = next(
            (
                part
                for part in semantic_parts or []
                if part["start"] <= group[0]["start"] < part["end"]
            ),
            None,
        )
        result.append(
            {
                "id": f"clip_{index:03d}",
                "start": group[0]["start"],
                "end": group[-1]["end"],
                "title": str(parent["title"]) if parent else best_title(text, index),
                "description": description_for(text),
                "selected": True,
            }
        )
    return result


def _document(inputs: dict[str, Path]) -> dict:
    if "document" not in inputs:
        return {}
    path = inputs["document"]
    if path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("Le document de travail est trop volumineux.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Document de travail invalide.")
    return copy.deepcopy(value)


def _subtitle_exports(workspace: Path, data: dict, artifacts: dict) -> None:
    cues = data.get("cues", data.get("segments", []))
    if not cues:
        return
    # A supplied transcript is kept verbatim, independently of cue line breaks.
    text = str(data.get("original_text") or "\n".join(cue["text"] for cue in cues))
    for kind, suffix, mime, content in (
        ("transcript", "txt", "text/plain; charset=utf-8", text),
        ("subtitles_srt", "srt", "application/x-subrip", serialize_subtitles(cues)),
        ("subtitles_vtt", "vtt", "text/vtt", serialize_subtitles(cues, vtt=True)),
    ):
        path = workspace / f"transcription.{suffix}"
        path.write_text(content, encoding="utf-8")
        artifacts[kind] = (path, mime)


def run_studio_step(
    step: str,
    workspace: Path,
    *,
    inputs: dict[str, Path],
    options: dict,
    transcription_provider=None,
    semantic_analyzer=None,
    on_transcription_usage=None,
    on_semantic_usage=None,
    progress: Callable[[dict], None] | None = None,
    control: Control | None = None,
) -> StudioMediaResult:
    """Run one bounded Studio operation; does not mutate its inputs."""
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    control = control or _noop
    inputs = {key: Path(path) for key, path in inputs.items()}
    data = _document(inputs)
    artifacts: dict[str, tuple[Path, str]] = {}
    language = str(options.get("language", "fr"))
    started = time.monotonic()

    def report(message: str, fraction: float) -> None:
        control()
        if progress:
            progress({"stage": step, "message": message, "progress": fraction})

    def audio_source() -> Path:
        path = inputs.get("audio", inputs.get("source"))
        if path is None:
            raise ValueError("Le fichier audio de cette étape est indisponible.")
        return path

    report("Préparation du traitement", 0)
    if step == "prepare":
        source = inputs.get("source")
        if source is None:
            raise ValueError("Le média source est manquant.")
        data = {
            "schema": 1,
            **probe_media(source),
            "language": language,
            "source_sha256": _hash_file(source),
            "title": str(options.get("title", source.stem)),
            "warnings": [],
        }
        path = workspace / "audio.wav"
        data["duration_seconds"] = extract_audio(source, path, control)
        data["audio_sha256"] = _hash_file(path)
        artifacts["audio"] = (path, "audio/wav")
        if options.get("audio_review"):
            data["audio_inspection"] = inspect_audio(path, control=control)

    elif step == "transcribe":
        source = audio_source()
        duration = audio_duration(source)
        if options.get("transcription_mode", "local") == "cloud":
            if transcription_provider is None:
                raise ValueError(
                    "Le fournisseur de transcription accepté est indisponible."
                )
            segments = transcribe_in_chunks(
                source,
                workspace,
                transcription_provider,
                language,
                chunk_seconds=int(options.get("chunk_seconds", 540)),
                overlap_seconds=float(options.get("chunk_overlap_seconds", 5)),
                max_bytes=int(options.get("chunk_max_bytes", 24_000_000)),
                progress=lambda message, value: report(message, value),
                control_point=control,
                on_usage=on_transcription_usage,
                glossary_terms=options.get("glossary_terms", []),
            )
            recognized = {
                "segments": [asdict(segment) for segment in segments],
                "words": [],
            }
        else:
            recognized = recognize_words(
                source,
                language=language,
                model_name=str(options.get("local_model", "base")),
                cpu_threads=int(options.get("cpu_threads", 2)),
                control=control,
                progress=lambda value: report("Transcription locale", value),
            )
        data.update(recognized)
        data["duration_seconds"] = duration
        data["transcription_source_sha256"] = _hash_file(source)
        data["cues"] = validate_cues(data["segments"], duration)
        if not data["cues"]:
            raise ValueError("Aucune parole détectée dans le média.")
        _subtitle_exports(workspace, data, artifacts)

    elif step == "subtitles":
        source = audio_source()
        duration = audio_duration(source)
        provided = inputs.get("transcript")
        if provided:
            if provided.stat().st_size > MAX_TEXT_CHARACTERS * 4:
                raise ValueError("La transcription fournie est trop volumineuse.")
            text = provided.read_text(encoding="utf-8-sig")
            subtitle_format = options.get(
                "subtitle_format", provided.suffix.lstrip(".").lower()
            )
            if subtitle_format == "json":
                imported = json.loads(text)
                if not isinstance(imported, dict):
                    raise ValueError(
                        "Le document de transcription réutilisé est invalide."
                    )
                supplied_duration = float(imported.get("duration_seconds", duration))
                if (
                    not math.isfinite(supplied_duration)
                    or abs(supplied_duration - duration) > 0.25
                ):
                    raise ValueError(
                        "La durée de la transcription réutilisée ne correspond pas au média. Fournissez les sous-titres de cette version."
                    )
                cues = validate_cues(
                    imported.get("cues", imported.get("segments", [])), duration
                )
                segments = validate_cues(imported.get("segments", cues), duration)
                if not cues and (
                    options.get("subtitles")
                    or options.get("shorts")
                    or options.get("ai_correction")
                ):
                    raise ValueError(
                        "Le document réutilisé ne contient aucune transcription."
                    )
                data.update(
                    cues=cues,
                    segments=segments,
                    words=[],
                    original_text=str(
                        imported.get("original_text")
                        or "\n".join(cue["text"] for cue in cues)
                    ),
                    alignment_method="reused_timestamps",
                    review_required=bool(imported.get("review_required")),
                )
            elif subtitle_format in {"srt", "vtt"}:
                data.update(
                    cues=parse_timed_subtitles(text, duration),
                    review_required=False,
                    alignment_method="provided_timestamps",
                )
                # original_text must mean plain transcription, not an SRT file.
                data["original_text"] = "\n".join(cue["text"] for cue in data["cues"])
                data["provided_subtitles_original"] = text
            else:
                source_hash = _hash_file(source)
                words = (
                    data.get("words", [])
                    if data.get("transcription_source_sha256") == source_hash
                    else []
                )
                if not words:
                    recognized = recognize_words(
                        source,
                        language=language,
                        model_name=str(
                            options.get(
                                "alignment_model", options.get("local_model", "base")
                            )
                        ),
                        cpu_threads=int(options.get("cpu_threads", 2)),
                        control=control,
                        progress=lambda value: report(
                            "Recherche locale des repères de parole", value * 0.85
                        ),
                    )
                    words = recognized["words"]
                    data["words"] = words
                data.update(align_supplied_text(text, words, duration))
                data["segments"] = copy.deepcopy(data["cues"])
                data["transcription_source_sha256"] = source_hash
        else:
            data["cues"] = validate_cues(
                data.get("cues", data.get("segments", [])), duration
            )
            if not data["cues"]:
                raise ValueError(
                    "Fournissez une transcription ou sélectionnez la transcription du média."
                )
        data["duration_seconds"] = duration
        _subtitle_exports(workspace, data, artifacts)

    elif step == "proofread":
        if semantic_analyzer is None:
            raise ValueError("Le service de correction IA accepté est indisponible.")
        cues = validate_cues(data.get("cues", []), audio_duration(audio_source()))
        if not cues:
            raise ValueError("Aucun sous-titre à corriger.")
        if any(len(cue["text"]) > 1000 for cue in cues):
            raise ValueError(
                "Divisez les sous-titres de plus de 1 000 caractères avant la correction IA ; aucun appel payant n'a été lancé."
            )
        for offset in range(0, len(cues), 60):
            control()
            group = cues[offset : offset + 60]
            result = semantic_analyzer.proofread_transcript(
                [cue["text"] for cue in group],
                language,
                glossary_terms=options.get("glossary_terms", []),
                context_before=" ".join(
                    cue["text"] for cue in cues[max(0, offset - 5) : offset]
                ),
                context_after=" ".join(
                    cue["text"] for cue in cues[offset + 60 : offset + 65]
                ),
            )
            if on_semantic_usage:
                on_semantic_usage(result.call)
            if len(result.texts) != len(group):
                raise ValueError(
                    "La correction IA ne couvre pas les sous-titres demandés."
                )
            uncertainties = {item.index: item.reason for item in result.uncertainties}
            for index, (cue, suggestion) in enumerate(zip(group, result.texts)):
                cue["original_text"] = cue["text"]
                cue["suggested_text"] = suggestion
                if index in uncertainties:
                    cue.update(uncertain=True, uncertainty_reason=uncertainties[index])
            report(
                "Propositions de correction des sous-titres",
                (offset + len(group)) / len(cues),
            )
        data.update(cues=cues, review_required=True, review_reason="proofreading")

    elif step == "clips":
        segments = data.get("segments", data.get("cues", []))
        duration = audio_duration(audio_source())
        semantic_parts = None
        if options.get("shorts_mode", "local") == "ai":
            if semantic_analyzer is None:
                raise ValueError("Le service de titrage IA accepté est indisponible.")
            result = semantic_analyzer.analyze(
                [
                    TranscriptSegment(
                        float(cue["start"]), float(cue["end"]), str(cue["text"])
                    )
                    for cue in segments
                ],
                language,
            )
            if on_semantic_usage:
                on_semantic_usage(result.call)
            semantic_parts = [asdict(part) for part in result.parts]
        data["clips"] = propose_short_clips(segments, duration, semantic_parts)
        data.update(
            review_required=True,
            review_reason="clips",
            max_clip_seconds=MAX_CLIP_SECONDS,
        )

    elif step == "clips_export":
        source = audio_source()
        source_duration = audio_duration(source)
        clips = data.get("clips", [])
        if not isinstance(clips, list) or not 1 <= len(clips) <= MAX_CLIPS:
            raise ValueError("Sélectionnez au moins un extrait à exporter.")
        selected = [clip for clip in clips if clip.get("selected", True)]
        if not selected:
            raise ValueError("Sélectionnez au moins un extrait à exporter.")
        for index, clip in enumerate(selected, 1):
            control()
            start, end = float(clip["start"]), float(clip["end"])
            if (
                not all(math.isfinite(v) for v in (start, end))
                or not 0 <= start < end <= source_duration + 0.002
                or end - start > MAX_CLIP_SECONDS
            ):
                raise ValueError(
                    "Chaque extrait doit être compris dans le média et durer au plus 179 secondes."
                )
            kind = f"clip_{index:03d}"
            selection = workspace / f"{kind}-source.wav"
            render_adjusted_audio(
                source, selection, {"keep_ranges": [[start, end]]}, control=control
            )
            target = workspace / f"{kind}.wav"
            settings = dict(clip.get("audio_settings") or {})
            settings.setdefault("keep_ranges", [[0, audio_duration(selection)]])
            edit = render_adjusted_audio(
                selection,
                target,
                settings,
                voice_path=inputs.get("voice"),
                control=control,
            )
            actual = audio_duration(target)
            if actual >= 180 or actual > MAX_CLIP_SECONDS + 0.002:
                target.unlink(missing_ok=True)
                raise ValueError(
                    "Les retouches ou l'introduction font dépasser la durée maximale de l'extrait."
                )
            track = remap_adjusted_subtitles(
                {"cues": data.get("cues", [])},
                [
                    {
                        "source_start": start,
                        "source_end": end,
                        "output_start": 0,
                        "output_end": end - start,
                    }
                ],
            )
            track = remap_adjusted_subtitles(
                track, edit["timeline"], edit["voice_ranges"]
            )
            clip.update(
                artifact_kind=kind,
                duration_seconds=actual,
                cues=track["cues"],
                audio_edit=edit,
            )
            artifacts[kind] = (target, "audio/wav")
            selection.unlink(missing_ok=True)
            report("Export des extraits", index / len(selected))
        archive = workspace / "extraits.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for clip in selected:
                output.write(
                    artifacts[clip["artifact_kind"]][0], f"{clip['artifact_kind']}.wav"
                )
                output.writestr(
                    f"{clip['artifact_kind']}.txt", str(clip.get("title", ""))
                )
                output.writestr(
                    f"{clip['artifact_kind']}.srt", serialize_subtitles(clip["cues"])
                )
        artifacts["clips_zip"] = (archive, "application/zip")
        data.update(clips=selected, review_required=False)

    elif step == "audio_edit":
        if data.get("source_is_video"):
            raise ValueError(
                "Les retouches de durée s'appliquent aux sources audio ; la vidéo importée reste intacte."
            )
        source = audio_source()
        settings = dict(
            data.get("audio_settings") or options.get("audio_settings") or {}
        )
        settings.setdefault("keep_ranges", [[0, audio_duration(source)]])
        target = workspace / "audio-adjusted.wav"
        edit = render_adjusted_audio(
            source, target, settings, voice_path=inputs.get("voice"), control=control
        )
        data["audio_edit"] = edit
        data["duration_seconds"] = edit["duration_seconds"]
        data["cues"] = remap_adjusted_subtitles(
            {"cues": data.get("cues", [])}, edit["timeline"], edit["voice_ranges"]
        )["cues"]
        if data.get("segments"):
            data["segments"] = remap_adjusted_subtitles(
                {"cues": data["segments"]}, edit["timeline"], edit["voice_ranges"]
            )["cues"]
        data["words"] = []  # word timings referenced the old audio
        data.update(review_required=False, audio_sha256=_hash_file(target))
        artifacts["audio"] = (target, "audio/wav")
        _subtitle_exports(workspace, data, artifacts)

    elif step == "export":
        duration = float(data.get("duration_seconds") or audio_duration(audio_source()))
        if data.get("cues"):
            data["cues"] = validate_cues(data["cues"], duration)
            # Manual review is authoritative for derived text exports, while the
            # exact originally supplied text stays available for comparison.
            if data.get("review_confirmed"):
                if "original_text" in data:
                    data.setdefault("supplied_text_original", data["original_text"])
                data["original_text"] = "\n".join(cue["text"] for cue in data["cues"])
        _subtitle_exports(workspace, data, artifacts)

    elif step == "render":
        if data.get("review_required"):
            raise ValueError("Validez la revue demandée avant de générer la vidéo.")
        clips = data.get("clips", []) if options.get("shorts") else []
        if clips:
            background = inputs.get("background")
            if background is None:
                raise ValueError("Choisissez un fond pour les vidéos des extraits.")
            produced = []
            for index, clip in enumerate(clips, 1):
                if not clip.get("selected", True):
                    continue
                key = clip.get("artifact_kind")
                if key not in inputs:
                    raise ValueError(
                        "Un extrait audio est indisponible pour le montage."
                    )
                target = workspace / f"video-{index:03d}.mp4"
                render_montage(
                    background,
                    inputs[key],
                    target,
                    output_format=options.get("format", "16:9"),
                    cues=clip.get("cues") if options.get("subtitles") else None,
                    control=control,
                )
                with av.open(str(target)) as container:
                    actual = float(container.duration or 0) / av.time_base
                if actual >= 180:
                    raise ValueError(
                        "Le rendu vidéo dépasse la limite de trois minutes."
                    )
                kind = f"video_{index:03d}"
                artifacts[kind] = (target, "video/mp4")
                clip["video_artifact_kind"] = kind
                produced.append((target, target.name))
            archive = workspace / "videos.zip"
            with zipfile.ZipFile(
                archive, "w", compression=zipfile.ZIP_STORED
            ) as output:
                for path, name in produced:
                    output.write(path, name)
            artifacts["videos_zip"] = (archive, "application/zip")
        else:
            target = workspace / "video.mp4"
            cues = data.get("cues", []) if options.get("subtitles") else []
            if data.get("source_is_video") and not options.get("montage"):
                burn_video_subtitles(
                    inputs["source"], audio_source(), target, cues, control
                )
            else:
                if "background" not in inputs:
                    raise ValueError(
                        "Choisissez une image ou un fond vidéo pour le montage."
                    )
                render_montage(
                    inputs["background"],
                    audio_source(),
                    target,
                    output_format=options.get("format", "16:9"),
                    cues=cues,
                    control=control,
                    progress=lambda value: report("Encodage de la vidéo", value),
                )
            artifacts["video"] = (target, "video/mp4")
        _subtitle_exports(workspace, data, artifacts)
    else:
        raise ValueError(f"Étape Studio inconnue : {step}")

    data["last_step"] = step
    data["elapsed_seconds"] = round(time.monotonic() - started, 3)
    document = workspace / "document.json"
    document.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    artifacts["document"] = (document, "application/json")
    report("Étape terminée", 1)
    return StudioMediaResult(artifacts, data)
