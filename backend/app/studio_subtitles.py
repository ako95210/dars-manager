"""Subtitle import and conservative alignment to acoustic word timestamps.

Alignment uses locally recognized words as acoustic anchors. It is deliberately
not advertised as phoneme forced alignment: missing/replaced words are marked
for review, and the supplied text is never silently rewritten.
"""

from __future__ import annotations

import difflib
import math
import re
import unicodedata
from typing import Any

MAX_TEXT_CHARACTERS = 500_000
MAX_CUES = 20_000
_WORD_CHAR = r"[\w\u0300-\u036f\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]"
TOKEN = re.compile(_WORD_CHAR + r"+(?:['’]" + _WORD_CHAR + r"+)*", re.UNICODE)
TIMECODE = re.compile(r"(?:(\d{1,3}):)?(\d{2}):(\d{2})[,.](\d{3})")


def normalized_token(text: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text.casefold())
        if unicodedata.category(c) != "Mn" and c.isalnum()
    )


def validate_cues(cues: object, duration: float) -> list[dict[str, Any]]:
    if not isinstance(cues, list) or len(cues) > MAX_CUES:
        raise ValueError(
            "Le fichier contient trop de sous-titres ou un format invalide."
        )
    result: list[dict[str, Any]] = []
    previous_start = -1.0
    for cue in cues:
        if not isinstance(cue, dict):
            raise ValueError("Un sous-titre est invalide.")
        try:
            start, end = float(cue["start"]), float(cue["end"])
        except (TypeError, KeyError, ValueError):
            raise ValueError(
                "Les sous-titres doivent avoir un début et une fin."
            ) from None
        text = str(cue.get("text", "")).strip()
        if (
            not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end <= start
            or end > duration + 0.05
            or start < previous_start
            or not text
            or len(text) > 10_000
        ):
            raise ValueError(
                "Les sous-titres doivent être ordonnés et compris dans la durée du média."
            )
        previous_start = start
        result.append({**cue, "start": start, "end": min(duration, end), "text": text})
    return result


def _parse_timestamp(value: str) -> float:
    match = TIMECODE.fullmatch(value.strip())
    if not match:
        raise ValueError("Horodatage SRT/VTT invalide.")
    hours, minutes, seconds, millis = match.groups()
    if int(minutes) > 59 or int(seconds) > 59:
        raise ValueError("Horodatage SRT/VTT invalide.")
    return (
        int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000
    )


def parse_timed_subtitles(text: str, duration: float) -> list[dict[str, Any]]:
    if len(text) > MAX_TEXT_CHARACTERS:
        raise ValueError("Le fichier de sous-titres est trop volumineux.")
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.strip().splitlines()
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            raise ValueError("Un bloc SRT/VTT ne contient aucun horodatage.")
        left, right = lines[timing_index].split("-->", 1)
        right = right.strip().split()[0]
        content = "\n".join(lines[timing_index + 1 :]).strip()
        if not content:
            continue
        cues.append(
            {
                "start": _parse_timestamp(left),
                "end": _parse_timestamp(right),
                "text": content,
                "alignment_status": "provided",
            }
        )
    if not cues:
        raise ValueError("Aucun sous-titre horodaté trouvé dans ce fichier.")
    return validate_cues(cues, duration)


def subtitle_timestamp(seconds: float, *, vtt: bool = False) -> str:
    total = max(0, round(seconds * 1000))
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    second, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{second:02d}{'.' if vtt else ','}{millis:03d}"


def serialize_subtitles(cues: list[dict], *, vtt: bool = False) -> str:
    blocks = ["WEBVTT\n"] if vtt else []
    for index, cue in enumerate(cues, 1):
        blocks.append(
            f"{index}\n{subtitle_timestamp(cue['start'], vtt=vtt)} --> "
            f"{subtitle_timestamp(cue['end'], vtt=vtt)}\n{cue['text']}\n"
        )
    return "\n".join(blocks)


def align_supplied_text(text: str, acoustic_words: list[dict], duration: float) -> dict:
    """Retain supplied words, use matched acoustic anchors, flag all guesses."""
    if not text.strip() or len(text) > MAX_TEXT_CHARACTERS:
        raise ValueError("La transcription fournie est vide ou trop volumineuse.")
    written = list(TOKEN.finditer(text))
    if not written:
        raise ValueError("La transcription fournie ne contient aucun mot.")
    recognized = []
    for word in acoustic_words:
        try:
            start, end = float(word["start"]), float(word["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (
            math.isfinite(start)
            and math.isfinite(end)
            and 0 <= start < end <= duration + 0.05
        ):
            continue
        for token in TOKEN.findall(str(word.get("word", word.get("text", "")))):
            recognized.append(
                {
                    "token": normalized_token(token),
                    "start": start,
                    "end": min(duration, end),
                    "probability": float(word.get("probability", 1.0)),
                }
            )
    source_tokens = [normalized_token(match.group()) for match in written]
    matches: dict[int, int] = {}
    matcher = difflib.SequenceMatcher(
        None,
        source_tokens,
        [word["token"] for word in recognized],
        autojunk=len(source_tokens) > 1000,
    )
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            matches[block.a + offset] = block.b + offset

    # Small screens rather than a proportional allocation over the entire audio.
    groups: list[tuple[int, int]] = []
    start = 0
    for index, token in enumerate(written):
        next_start = (
            written[index + 1].start() if index + 1 < len(written) else len(text)
        )
        suffix = text[token.end() : next_start]
        if (
            index - start >= 9
            or next_start - written[start].start() >= 72
            or re.search(r"[.!?؟\n]", suffix)
        ):
            groups.append((start, index + 1))
            start = index + 1
    if start < len(written):
        groups.append((start, len(written)))

    cues = []
    previous_start = 0.0
    for first, last in groups:
        anchors = [
            recognized[matches[index]]
            for index in range(first, last)
            if index in matches
        ]
        uncertain = len(anchors) != last - first or any(
            word["probability"] < 0.45 for word in anchors
        )
        if anchors:
            left, right = anchors[0]["start"], anchors[-1]["end"]
        else:
            before = next(
                (
                    recognized[matches[i]]["end"]
                    for i in range(first - 1, -1, -1)
                    if i in matches
                ),
                0.0,
            )
            after = next(
                (
                    recognized[matches[i]]["start"]
                    for i in range(last, len(written))
                    if i in matches
                ),
                duration,
            )
            left, right = before, max(before + 0.04, after)
        left = min(max(previous_start, left), max(0.0, duration - 0.04))
        right = min(duration, max(left + 0.04, right))
        previous_start = left
        char_start = 0 if first == 0 else written[first].start()
        char_end = written[last].start() if last < len(written) else len(text)
        cue = {
            "start": round(left, 6),
            "end": round(right, 6),
            "text": text[char_start:char_end].strip(),
            "alignment_status": "review" if uncertain else "anchored",
        }
        if uncertain:
            cue.update(
                uncertain=True,
                uncertainty_reason="Certains mots n'ont pas de repère acoustique fiable ; vérifier les bornes à l'écoute.",
            )
        cues.append(cue)
    matched_fraction = len(matches) / len(written)
    required = any(cue.get("uncertain") for cue in cues) or matched_fraction < 0.9
    return {
        "cues": validate_cues(cues, duration),
        "original_text": text,
        "alignment_method": "local_acoustic_word_anchors",
        "alignment_match_ratio": round(matched_fraction, 4),
        "review_required": required,
        "warnings": (
            ["La synchronisation contient des passages à vérifier avant le rendu."]
            if required
            else []
        ),
    }
