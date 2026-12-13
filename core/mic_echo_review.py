"""분리 녹음 전사문에서 사용자가 원음을 비교할 마이크·상대 발화 쌍을 찾는다."""

from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Protocol

from core.recording_channels import SELF_SPEAKER

_WINDOW_SECONDS = 3.0
_MIN_CHARS = 12
_MAX_CHARS = 512
_MIN_RATIO = 0.85
_NUMBER_REVIEW_RATIO = 0.68
_NUMBER_REVIEW_WINDOW = 1.5
_MAX_NEIGHBORS = 12
# 반복 문자열의 최악 비용과 과밀한 타임스탬프에서의 후보 수를 제한한다.
_MAX_FUZZY_WORK = 8_000_000
_COUNTER = r"(?:퍼센트|개월|시간|분|초|원|명|권|개|번|배|건|대|년|월|일|%)"
# 수량 표기만 비교한다. 일반 단어에 포함된 '한', '세' 등은 수로 해석하지 않는다.
_QUANTITY = re.compile(
    rf"[+−-]?\d+(?:[.,]\d+)*(?:\s*[십백천만억조]+)?(?:\s*{_COUNTER})?"
    rf"|(?<![가-힣])(?:한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|스무)\s*{_COUNTER}"
)


class _Utterance(Protocol):
    """화면에 표시할 전사 발화의 내용과 시간 범위."""

    text: str
    speaker: str
    start: float
    end: float


@dataclass
class MicEchoReview:
    """두 목록 모두 마이크 행 번호를 상대 행 번호에 연결한다."""

    candidates: dict[int, int] = field(default_factory=dict)
    number_disagreements: dict[int, int] = field(default_factory=dict)


def find_mic_echo_review(utterances: Sequence[_Utterance]) -> MicEchoReview:
    """분리 녹음의 유사한 발화와 숫자 표기가 달라 따로 들어봐야 하는 발화를 찾는다."""
    result = MicEchoReview()
    mic: list[tuple[float, int, str]] = []
    remote: list[tuple[float, int, str]] = []
    numbers: dict[int, list[str]] = {}
    for index, row in enumerate(utterances):
        if not math.isfinite(row.start) or row.start < 0 or len(row.text) > _MAX_CHARS * 4:
            continue
        speaker = row.speaker.strip()
        if not speaker or speaker in {"UNKNOWN", "참석자 ?", "화자 확인 필요"}:
            continue
        text = unicodedata.normalize("NFC", row.text).casefold()
        text = "".join(ch for ch in text if ch.isalnum())
        if _MIN_CHARS <= len(text) <= _MAX_CHARS:
            (mic if speaker == SELF_SPEAKER else remote).append((row.start, index, text))
            numbers[index] = [
                "".join(token.split()).replace("−", "-")
                for token in _QUANTITY.findall(unicodedata.normalize("NFKC", row.text))
            ]
    if not mic or not remote:
        return result

    remote.sort()
    starts = [row[0] for row in remote]
    pairs: list[tuple[bool, float, float, int, int]] = []
    remaining_work = _MAX_FUZZY_WORK
    for start, i, text in mic:
        lo = bisect_left(starts, start - _WINDOW_SECONDS)
        hi = bisect_right(starts, start + _WINDOW_SECONDS)
        if hi - lo > _MAX_NEIGHBORS:
            continue
        for other_start, j, other in remote[lo:hi]:
            delta = abs(start - other_start)
            different_numbers = numbers[i] != numbers[j]
            if different_numbers:
                # 숫자가 다르면 유사도가 높아도 접을 수 없다. 실제로 겹치는 구간만 검토한다.
                overlap_end = min(utterances[i].end, utterances[j].end)
                if delta > _NUMBER_REVIEW_WINDOW or overlap_end <= max(start, other_start):
                    continue
            threshold = _NUMBER_REVIEW_RATIO if different_numbers else _MIN_RATIO
            ratio = 1.0
            if text != other:
                cost = len(text) * len(other)
                if cost > remaining_work:
                    continue
                matcher = SequenceMatcher(None, text, other, autojunk=False)
                if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
                    continue
                remaining_work -= cost
                ratio = matcher.ratio()
                if threshold <= ratio < _MIN_RATIO:
                    # 긴 일치 구절과 별개의 일치 부분이 모두 있어야 흔한 맞장구와 구별한다.
                    spans = [
                        block.size for block in matcher.get_matching_blocks() if block.size >= 3
                    ]
                    if min(len(text), len(other)) < 18 or len(spans) < 2 or max(spans) < 7:
                        continue
            if ratio >= threshold:
                pairs.append((different_numbers, -ratio, delta, i, j))

    used_mic: set[int] = set()
    used_remote: set[int] = set()
    for different_numbers, _, _, i, j in sorted(pairs):
        if i not in used_mic and j not in used_remote:
            target = result.number_disagreements if different_numbers else result.candidates
            target[i] = j
            used_mic.add(i)
            used_remote.add(j)
    return result
