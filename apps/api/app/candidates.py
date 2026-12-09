"""
Safe parsing of what clip-picking models send back.

Models return JSON wrapped in prose or code fences, truncated JSON, numbers as strings
("92.5", "92/100"), and items with missing or nonsense fields. One bad item must never fail
the whole analysis: each item is validated on its own and skipped when it can't be used.
"""

import json
import logging
import re
from typing import Any, List, Optional

from pydantic import BaseModel, ValidationError, field_validator

log = logging.getLogger("clipperx.candidates")


class MalformedResponse(ValueError):
    """The model's answer held no usable JSON at all."""


_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def coerce_number(value: Any) -> Optional[float]:
    """92, 92.5, "92.5", "92/100", "score: 7" -> a float; anything else -> None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        match = _NUMBER.search(text)
        if not match:
            return None
        number = float(match.group(0))
        denom = re.search(r"/\s*(\d+(?:\.\d+)?)", text[match.end():])
        if denom and float(denom.group(1)) > 0:
            number = number / float(denom.group(1)) * 100
        return number
    return None


def coerce_score(value: Any, scale: float = 100.0) -> float:
    """A 0..scale score from whatever the model sent; unusable values become 0."""
    number = coerce_number(value)
    if number is None:
        return 0.0
    return max(0.0, min(scale, number))


def _strip_fences(text: str) -> str:
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    return fence.group(1) if fence else text


def _loads_lenient(text: str) -> Any:
    text = _strip_fences(text or "")
    try:
        return json.loads(text)
    except ValueError:
        pass
    # Prose around the JSON: try the outermost object, then the outermost array
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start, end = text.find(open_c), text.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    # Truncated answer (hit the output limit): keep every complete item of the first array
    start = text.find("[")
    if start != -1:
        items, depth, item_start, in_str, escape = [], 0, None, False, False
        for i, ch in enumerate(text[start + 1:], start + 1):
            if in_str:
                escape = (ch == "\\") and not escape
                if ch == '"' and not escape:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                if depth == 0:
                    item_start = i
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and item_start is not None:
                    try:
                        items.append(json.loads(text[item_start:i + 1]))
                    except ValueError:
                        pass
                    item_start = None
        if items:
            return items
    raise MalformedResponse("The model's answer wasn't JSON.")


def parse_model_clips(text: str, key: str = "clips") -> List[dict]:
    """
    The list of clip dicts in a model answer: {"clips": [...]}, a bare [...], fenced or
    surrounded by prose, or truncated. Non-dict items are dropped.
    Raises MalformedResponse when there is nothing usable at all.
    """
    data = _loads_lenient(text)
    if isinstance(data, dict):
        data = data.get(key)
    if not isinstance(data, list):
        raise MalformedResponse(f'The model\'s answer had no "{key}" list.')
    items = [item for item in data if isinstance(item, dict)]
    dropped = len(data) - len(items)
    if dropped:
        log.warning("dropped %d non-object clip items from a model answer", dropped)
    return items


# --- Gemini multimodal answers --------------------------------------------------------------

class WordTiming(BaseModel):
    word: str
    start_time: float
    end_time: float


class TranscriptLine(BaseModel):
    start_offset: float
    end_offset: float
    text: str
    words: Optional[List[WordTiming]] = None


class GeminiClip(BaseModel):
    """One clip from the Gemini video engine. Scores are coerced, timestamps required."""
    clip_id: int = 0
    title: str = "Untitled clip"
    start_time: str
    end_time: str
    duration_seconds: float = 0.0
    virality_score: float = 0.0
    hook_transcript: str = ""
    reasoning: str = ""
    transcript_lines: Optional[List[TranscriptLine]] = None

    @field_validator("virality_score", mode="before")
    @classmethod
    def _score(cls, value: Any) -> float:
        return round(coerce_score(value))

    @field_validator("clip_id", mode="before")
    @classmethod
    def _id(cls, value: Any) -> int:
        number = coerce_number(value)
        if number is None:
            raise ValueError("clip_id is not a number")
        return int(number)

    @field_validator("title", "hook_transcript", "reasoning", mode="before")
    @classmethod
    def _text(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("transcript_lines", mode="before")
    @classmethod
    def _lines(cls, value: Any) -> Optional[list]:
        if not isinstance(value, list):
            return None
        good = []
        for line in value:
            try:
                good.append(TranscriptLine.model_validate(line))
            except ValidationError:
                continue
        return good


def parse_gemini_clips(text: str) -> List[dict]:
    """Validated clips from a Gemini answer; invalid items are skipped and logged."""
    clips = []
    for item in parse_model_clips(text):
        try:
            clip = GeminiClip.model_validate(item).model_dump()
        except ValidationError as exc:
            log.warning("skipped an invalid clip from Gemini: %s", exc.errors()[:2])
            continue
        clip["virality_score"] = int(clip["virality_score"])
        clips.append(clip)
    return clips
