"""Turn provider words into readable speaker turns without changing their punctuation."""

import unicodedata
from dataclasses import dataclass
from datetime import timedelta

from kikoe.core.models import Segment


@dataclass(frozen=True, slots=True)
class TranscriptWord:
    """A validated token with optional timing and speaker identity."""

    text: str
    start: timedelta | None
    end: timedelta | None
    speaker: str | None


def group_words(words: tuple[TranscriptWord, ...]) -> tuple[Segment, ...]:
    result: list[Segment] = []
    group: list[TranscriptWord] = []
    for word in words:
        if group and (
            group[-1].speaker != word.speaker
            or group[-1].text.endswith((".", "?", "!", "。", "\uff1f", "\uff01"))
        ):
            result.append(_segment(group))
            group = []
        group.append(word)
    if group:
        result.append(_segment(group))
    return tuple(result)


def _segment(words: list[TranscriptWord]) -> Segment:
    text = words[0].text
    for word in words[1:]:
        text += _separator(text[-1], word.text[0]) + word.text
    return Segment(text, words[0].start, words[-1].end, words[0].speaker)


def _separator(left: str, right: str) -> str:
    """CJK providers commonly emit individual characters, not space-separated words."""
    if _wide_punctuation(left) or _wide_punctuation(right):
        return ""  # Its glyph already includes the gap, also next to Latin text.
    return "" if _cjk(left) and _cjk(right) else " "


def _cjk(char: str) -> bool:
    """Scripts written without spaces, and full-width forms; Korean does use spaces."""
    return "\u2e80" <= char <= "\u9fff" or "\uff00" <= char <= "\uffef"


def _wide_punctuation(char: str) -> bool:
    return unicodedata.category(char).startswith("P") and (
        unicodedata.east_asian_width(char) in ("W", "F")
    )
