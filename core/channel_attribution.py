"""분리 WAV의 재생 지연과 단어 시각으로 마이크에 재유입된 구절을 찾는다."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import groupby, pairwise
from typing import TYPE_CHECKING

from core.stt_words import TimedWord, aligned_words

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from steps.transcriber import TranscriptSegment

REVIEW_SPEAKER = "화자 확인 필요"
_RESPONSES = {"네", "네네", "예", "응", "어", "맞아요", "아", "음", "아니요", "아뇨", "잠깐만요"}
# 상대 소리가 먼저 도착한 시각, 구간 끝, 마이크까지의 지연(초)
EchoWindow = tuple[float, float, float]


def restore_echo_windows(raw: object) -> list[EchoWindow] | None:
    """파형 근거가 손상된 체크포인트는 단어 대조를 건너뛴다. 정상적인 빈 목록은 유지한다."""
    if not isinstance(raw, list):
        return None
    result: list[EchoWindow] = []
    for row in raw:
        if not isinstance(row, list) or len(row) != 3:
            return None
        if any(type(value) not in (int, float) for value in row):
            return None
        left, right, delay = row
        if not (0 <= delay <= 1 and -delay <= left < right and right - left <= 1.000001):
            return None
        result.append((left, right, delay))
    return result


def replay_windows(
    mic: NDArray[np.float32], reference: NDArray[np.float32], rate: int, offset: int
) -> list[EchoWindow]:
    """원음 1초씩 양의 지연만 검사한다. 작은 잡음과 주기음의 모호한 피크는 제외한다."""
    import numpy as np

    history = len(reference) - len(mic)
    result: list[EchoWindow] = []
    for pos in range(0, len(mic), rate):
        x = mic[pos : pos + rate].astype(np.float64)
        n = len(x)
        power = float(x @ x)
        if n < rate // 4 or power < n * 1e-7:
            continue
        y = reference[pos : pos + history + n].astype(np.float64)
        integral = np.r_[0.0, np.cumsum(y * y)]
        energy = integral[n:] - integral[:-n]
        if energy.max() < n * 1e-5:
            continue
        size = 1 << (len(y) - 1).bit_length()
        corr = np.fft.irfft(np.fft.rfft(y, size) * np.fft.rfft(x, size).conj(), size)[
            : history + 1
        ]
        score = np.abs(corr) / np.sqrt(power * np.maximum(energy, n * 1e-5))
        peak = int(score.argmax())
        margin = max(1, rate // 200)
        other = max(
            score[: max(0, peak - margin)].max(initial=0),
            score[peak + margin + 1 :].max(initial=0),
        )
        if score[peak] >= 0.50 and score[peak] - other >= 0.05:
            delay = (history - peak) / rate
            result.append(
                ((offset + pos) / rate - delay, (offset + pos + n) / rate - delay, delay)
            )
    return result


def stable_short_path(windows: list[EchoWindow], limit: float) -> bool:
    """짧은 경로가 안정적일 때만 탐색을 줄인다. 증거가 적거나 경로가 바뀌면 상한까지 살핀다."""
    lags = [delay for _, _, delay in windows]
    return len(lags) >= 4 and max(lags) <= limit and max(lags) - min(lags) <= 0.025


def _clean(s: str) -> str:
    return "".join(c for c in s.casefold() if c.isalnum())


def _mid(word: TimedWord) -> float:
    return (word["start"] + word["end"]) * 0.5


def _bounded_words(segment: TranscriptSegment) -> list[TimedWord]:
    """양쪽 모두 발화 구간 안에서 원문을 복원하는 단어만 대조한다."""
    words = aligned_words(segment.text, getattr(segment, "words", None))
    if words and segment.start <= words[0]["start"] and words[-1]["end"] <= segment.end:
        return words
    return []


@dataclass(frozen=True)
class MicPart:
    text: str
    start: float
    end: float
    decision: str


class ChannelComparison:
    """한 마이크 행을 여러 상대 행에 맞춘다. 원문을 재구성할 수 없는 단어는 사용하지 않는다."""

    def __init__(self, remote: list[TranscriptSegment], windows: list[EchoWindow]) -> None:
        self.words = sorted((w for s in remote for w in _bounded_words(s)), key=_mid)
        self.times = [_mid(w) for w in self.words]
        self.windows = sorted(windows)
        self.starts = [v[0] for v in self.windows]

    def _supported(self, t: float) -> bool:
        i = bisect_left(self.starts, t - 1.35)
        return any(left - 0.35 <= t <= right + 0.35 for left, right, _ in self.windows[i : i + 4])

    def _boundary_match(self, word: TimedWord) -> tuple[int, float] | None:
        """경계 보강에는 단어, 재생 지연, 파형이 함께 맞는 유일한 상대 단어만 쓴다."""
        token = _clean(word["word"])
        if not token or token in _RESPONSES or any(c.isdigit() for c in token):
            return None
        t = _mid(word)
        first = bisect_left(self.times, t - 0.25)
        last = bisect_right(self.times, t + 0.25)
        matches = [i for i in range(first, last) if _clean(self.words[i]["word"]) == token]
        if len(matches) != 1:
            return None
        index = matches[0]
        ref = self.times[index]
        start = bisect_left(self.starts, ref - 1.0)
        for left, right, delay in self.windows[start : start + 4]:
            if left <= ref <= right and abs(t - ref - delay) <= 0.10:
                return index, delay
        return None

    def boundary_folds(self, mic: list[TranscriptSegment], max_gap: float) -> dict[int, set[int]]:
        """두 행은 대조할 때만 잇는다. 접는 범위에는 행 사이의 소리를 넣지 않는다."""
        result: dict[int, set[int]] = {}
        if not 0 < max_gap <= 0.5 or not self.windows:
            return result
        for left, right in pairwise(mic):
            if not 0 <= right.start - left.end <= max_gap:
                continue
            before, after = _bounded_words(left), _bounded_words(right)
            if not before or not after or after[0]["start"] - before[-1]["end"] > max_gap:
                continue
            # 각 행 전체를 다시 대조하지 않고 경계 양쪽에서 연속된 단어만 따라간다.
            words = before[-12:] + after[:12]
            edge = min(len(before), 12)
            anchor = self._boundary_match(words[edge])
            if anchor is None:
                continue
            first = last = edge
            for step in (-1, 1):
                i = edge + step
                while 0 <= i < len(words):
                    j = min(i, i - step)
                    if words[j + 1]["start"] - words[j]["end"] > max_gap:
                        break
                    match = self._boundary_match(words[i])
                    if (
                        match is None
                        or match[0] != anchor[0] + i - edge
                        or abs(match[1] - anchor[1]) > 0.025
                    ):
                        break
                    first, last = min(first, i), max(last, i)
                    i += step
            if edge - first < 2 or last - edge < 1:
                continue
            if sum(len(_clean(w["word"])) for w in words[first : last + 1]) < 12:
                continue
            result.setdefault(id(left), set()).update(
                range(len(before) - edge + first, len(before))
            )
            result.setdefault(id(right), set()).update(range(last - edge + 1))
        return result

    def _actions(self, segment: TranscriptSegment, words: list[TimedWord]) -> list[str]:
        """한 행에서 공통 문자열 중 시각·파형이 맞는 온전한 단어를 찾는다."""
        actions = ["keep"] * len(words)
        lo = bisect_left(self.times, segment.start - 1)
        hi = bisect_right(self.times, segment.end + 1)
        far = self.words[lo:hi]
        if not far:
            return actions
        own_tokens = [_clean(w["word"]) for w in words]
        far_tokens = [_clean(w["word"]) for w in far]
        a, b = "".join(own_tokens), "".join(far_tokens)
        if min(len(a), len(b)) < 12 or len(a) * len(b) > 1_000_000:
            return actions
        mi = [i for i, s in enumerate(own_tokens) for _ in s]
        ri = [i for i, s in enumerate(far_tokens) for _ in s]
        for x, y, n in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
            if n < 12:
                continue
            # 부분 단어, 다른 숫자와 맞장구의 경계는 절대 잘라내지 않는다.
            pairs: dict[int, list[int]] = {}
            for k in range(n):
                pairs.setdefault(mi[x + k], []).append(ri[y + k])
            whole = [i for i, js in pairs.items() if len(js) == len(own_tokens[i])]
            if len(whole) < 2:
                continue
            matches = []
            for i in whole:
                js = pairs[i]
                # 공백·문장부호를 없애면 소수점, 부호, 단위와 더 긴 수의 일부가 같아진다.
                if any(c.isdigit() for c in own_tokens[i]) and (
                    js[0] != js[-1] or words[i]["word"].strip() != far[js[0]]["word"].strip()
                ):
                    continue
                mid = _mid(words[i])
                ref = (_mid(far[js[0]]) + _mid(far[js[-1]])) * 0.5
                if abs(mid - ref) <= 0.25:
                    matches.append((i, ref))
            if sum(len(own_tokens[i]) for i, _ in matches) < 10:
                continue
            for i, ref in matches:
                if own_tokens[i] in _RESPONSES:
                    continue
                if not self._supported(ref):
                    actions[i] = "review"
                else:
                    actions[i] = "fold"
        return actions

    def split(
        self,
        segment: TranscriptSegment,
        boundary: set[int] | None = None,
        replies: list[float] | None = None,
    ) -> list[MicPart]:
        """발화 순서와 별도 응답이 들어갈 시간 간격을 유지한다."""
        dominant = getattr(segment, "replay_dominant", False) is True and not getattr(
            segment, "recovered_reply", False
        )
        original = [
            MicPart(segment.text, segment.start, segment.end, "review" if dominant else "keep")
        ]
        words = _bounded_words(segment)
        if not words:
            return original
        actions = self._actions(segment, words)
        for index in boundary or ():
            if actions[index] == "keep":
                actions[index] = "fold"
        if dominant:
            # 음향 일치만으로 텍스트를 숨기지 않는다. 다른 말과 숫자는 검토 행에 남긴다.
            actions = ["review" if action == "keep" else action for action in actions]
        times = replies or []
        if all(choice == "keep" for choice in actions) and (
            bisect_left(times, segment.start) == bisect_left(times, segment.end)
        ):
            return original
        parts = []
        for (decision, _), items in groupby(
            zip(actions, words, strict=True),
            key=lambda item: (item[0], bisect_left(times, _mid(item[1]))),
        ):
            chunk = [w for _, w in items]
            parts.append(
                MicPart(
                    "".join(w["word"] for w in chunk).strip(),
                    chunk[0]["start"],
                    chunk[-1]["end"],
                    decision,
                )
            )
        return parts
