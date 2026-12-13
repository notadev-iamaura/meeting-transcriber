"""로컬 전사 모델의 단어 시각과 원문을 손실 없이 연결한다."""

from __future__ import annotations

import math
import unicodedata
from typing import TypedDict


class TimedWord(TypedDict):
    """원문의 공백과 문장부호를 포함하는 단어 및 절대 시각."""

    word: str
    start: float
    end: float


def aligned_words(text: str, raw_words: object) -> list[TimedWord]:
    """원문 전체를 순서대로 복원할 수 있을 때만 단어 단위 배정을 허용한다."""
    if not isinstance(raw_words, list) or not raw_words:
        return []
    text = unicodedata.normalize("NFC", text)
    cursor = 0
    previous_end = 0.0
    words: list[TimedWord] = []
    for item in raw_words:
        if not isinstance(item, dict) or not isinstance(item.get("word"), str):
            return []
        token = unicodedata.normalize("NFC", item["word"].strip())
        begin = cursor
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if not token or not text.startswith(token, cursor):
            return []
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, ValueError, TypeError, OverflowError):
            return []
        if not (math.isfinite(start) and math.isfinite(end) and previous_end <= start < end):
            return []
        previous_end = end
        cursor += len(token)
        words.append({"word": text[begin:cursor], "start": start, "end": end})
    if text[cursor:].strip():
        return []
    words[-1]["word"] += text[cursor:]
    return words
