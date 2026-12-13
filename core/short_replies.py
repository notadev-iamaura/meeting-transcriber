"""분리 전사의 단어 사이에서 재생음과 구별되는 짧은 마이크 응답만 다시 듣는다."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import accumulate, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import soundfile as sf
from numpy.typing import NDArray

from core.channel_attribution import REVIEW_SPEAKER, ChannelComparison, _bounded_words, _clean
from core.recording_channels import SELF_SPEAKER
from core.stt_words import TimedWord

if TYPE_CHECKING:
    from steps.transcriber import TranscriptResult, TranscriptSegment

_RATE = 16_000
_FRAME = 320  # 20ms
_FFT = 512
_HOP = _FFT // 4
_WINDOW = np.sqrt(np.hanning(_FFT))
_SHORT_ANSWERS = {"네", "예", "응", "아니요", "아뇨", "맞아요", "잠깐만요"}


@dataclass(frozen=True)
class ReplyClip:
    """기본 전사와는 독립된 재인식 입력이다. 파형은 파일이나 체크포인트에 쓰지 않는다."""

    start: float
    end: float
    isolated: NDArray[np.float32]
    original: NDArray[np.float32]
    remote_speech: bool


def _gaps(
    transcript: TranscriptResult,
) -> Iterator[tuple[float, float, float, bool]]:
    """두 채널에서 양옆 단어와 재생 지연이 확인되는 짧은 공백을 선택한다."""
    if not transcript.separate_mic_track or not transcript.echo_windows:
        return
    remote = [s for s in transcript.segments if s.speaker is None]
    check = ChannelComparison(remote, transcript.echo_windows)

    def paired(word: TimedWord) -> bool:
        """같은 시점에 원문 단어 전체가 일치해야 한다."""
        token = _clean(word["word"])
        mid = (word["start"] + word["end"]) / 2
        lo = bisect_left(check.times, mid - 0.25)
        hi = bisect_right(check.times, mid + 0.25)
        return bool(token) and any(_clean(w["word"]) == token for w in check.words[lo:hi])

    # 긴 행의 공백 안에 이미 다른 마이크 자막이 있을 수 있다. 겹치는 자막도
    # 빠짐없이 검사하도록 각 시작점까지의 가장 늦은 종료 시각을 저장한다.
    mic_rows = [
        (s, _bounded_words(s))
        for s in transcript.segments
        if s.speaker in {SELF_SPEAKER, REVIEW_SPEAKER}
    ]
    occupied = sorted(
        span
        for row, aligned in mic_rows
        for span in ([(w["start"], w["end"]) for w in aligned] or [(row.start, row.end)])
    )
    starts = [a for a, _ in occupied]
    ends = list(accumulate((b for _, b in occupied), max))
    for segment, words in mic_rows:
        if segment.speaker != SELF_SPEAKER or segment.recovered_reply:
            continue
        for left, right in pairwise(words):
            start, end = left["end"], right["start"]
            if not 0.20 <= end - start <= 2.0 or not (paired(left) and paired(right)):
                continue
            pos = bisect_left(starts, end)
            if pos and ends[pos - 1] > start:
                continue
            lo = bisect_left(check.starts, start - 3)
            hi = bisect_left(check.starts, end + 2)
            lags = [d for _, stop, d in check.windows[lo:hi] if stop > start - 2]
            if len(lags) < 2:
                continue
            delay = float(np.median(lags))
            if sum(abs(d - delay) <= 0.006 for d in lags) < 2:
                continue
            lo = bisect_left(check.times, start)
            hi = bisect_right(check.times, end)
            yield start, end, delay, hi > lo


def _spectrum(samples: NDArray[np.float32]) -> NDArray[np.complex128]:
    """16kHz 입력에서 32ms 창을 8ms씩 옮긴다."""
    frames = np.lib.stride_tricks.sliding_window_view(samples, _FFT)[::_HOP]
    return np.fft.rfft(frames * _WINDOW, axis=1).astype(np.complex128, copy=False)


def _isolate(
    mic: NDArray[np.float32], reference: NDArray[np.float32], left: int, right: int
) -> NDArray[np.float32] | None:
    """공백 밖의 강한 재생음으로 주파수별 전달량을 추정한다. 본 전사 입력은 바꾸지 않는다."""
    x, y = _spectrum(mic), _spectrum(reference)
    centers = np.arange(len(x)) * _HOP + _FFT // 2
    context = (centers < left - 800) | (centers > right + 800)
    count = max(6, len(x) // 10)
    if np.count_nonzero(context) < count:
        return None
    power = np.abs(y) ** 2
    strong = np.argpartition(np.where(context[:, None], power, -1), -count, axis=0)[-count:]
    ratio = np.abs(x) / (np.abs(y) + 1e-6)
    gain = np.median(np.take_along_axis(ratio, strong, axis=0), axis=0)
    # 지연에 작은 오차가 있어도 앞뒤 프레임의 재생음까지 감안한다.
    smoothed = power.copy()
    smoothed[1:-1] = (power[:-2] + power[1:-1] + power[2:]) / 3
    mask = (1 + 3 * gain**2 * smoothed / (np.abs(x) ** 2 + 1e-10)) ** -2
    mask[:, :4] = 0  # 125Hz 미만의 진동은 발화 근거로 사용하지 않는다.
    frames = np.fft.irfft(x * mask, axis=1) * (_WINDOW / 2)
    output = np.zeros(len(mic), dtype=np.float32)
    for i in range(0, _FFT, _HOP):
        block = frames[:, i : i + _HOP].reshape(-1)
        output[i : i + len(block)] += block
    return output[left:right]


def _power(samples: NDArray[np.float32]) -> NDArray[np.float64]:
    """원본과 분리 신호의 완전한 20ms 프레임을 같은 경계에서 비교한다."""
    frames = samples[: len(samples) // _FRAME * _FRAME].reshape(-1, _FRAME)
    powers: NDArray[np.float64] = np.mean(np.square(frames, dtype=np.float64), axis=1)
    return powers


def _candidate(
    mic: sf.SoundFile, far: sf.SoundFile, start: float, end: float, delay: float, overlap: bool
) -> ReplyClip | None:
    """지연을 맞춘 뒤 60ms 이상 남는 소리와 상대 채널보다 강한 순간을 함께 확인한다."""
    shift = round(delay * _RATE)
    offset = max(shift, round((start - 2.5) * _RATE))
    stop = min(mic.frames, round((end + 2.5) * _RATE))
    left, right = round(start * _RATE) - offset, round(end * _RATE) - offset
    if left < _FFT or right + _FFT > stop - offset:
        return None
    mic.seek(offset)
    far.seek(offset - shift)
    x = mic.read(stop - offset, dtype="float32")
    y = far.read(stop - offset, dtype="float32")
    if len(x) != stop - offset or len(x) != len(y):
        return None
    isolated = _isolate(x, y, left, right)
    if isolated is None:
        return None
    original = x[left:right]
    residual = _power(isolated)
    index = int(np.convolve(residual, np.ones(3), "valid").argmax())
    peak = slice(index, index + 3)
    # 작은 잡음과 잔향이 정규화로 증폭되기 전에 거른다.
    if residual[peak].mean() < 10 ** (-46 / 10):
        return None
    if residual[peak].sum() < _power(original)[peak].sum() * 10 ** (-8 / 10):
        return None
    lo, hi = max(0, index - 3), index + 10
    ref = _power(y[left:right])
    # 단일 클릭이나 먼 배경음에 반응하지 않게 40ms 연속으로 12dB 차이를 요구한다.
    independent = ((residual > 1e-6) & (residual > ref * 10 ** (12 / 10)))[lo:hi]
    if not np.any(independent[:-1] & independent[1:]):
        return None
    a, b = lo * _FRAME, min(len(original), hi * _FRAME)
    return ReplyClip(start + a / _RATE, start + b / _RATE, isolated[a:b], original[a:b], overlap)


def _normalized(samples: NDArray[np.float32]) -> NDArray[np.float32]:
    """짧은 발화의 상대 크기를 유지하며 클리핑 없이 맞춘다."""
    return samples * (0.7 / max(1e-5, float(np.max(np.abs(samples)))))


def _voiced(clip: ReplyClip, detector: Any) -> bool:
    """고립된 신호를 기존 Silero 모델로 확인하여 클릭과 들숨을 제외한다."""
    import torch

    detector.reset_states()
    samples = torch.from_numpy(np.pad(_normalized(clip.isolated), (2048, 4096)))
    with torch.inference_mode():
        return any(
            detector(frame, _RATE).item() >= 0.8
            for frame in samples.split(512)
            if frame.size(0) == 512
        )


def find_reply_clips(
    transcript: TranscriptResult, mic_path: Path, far_path: Path, limit: int
) -> list[ReplyClip]:
    """처리 중인 임시 채널만 읽고 회의별로 제한된 수의 후보를 반환한다."""
    if limit <= 0 or transcript.provider != "local":
        return []
    clips: list[ReplyClip] = []
    detector = None
    with sf.SoundFile(mic_path) as mic, sf.SoundFile(far_path) as far:
        if mic.frames != far.frames or any(
            f.channels != 1 or f.samplerate != _RATE for f in (mic, far)
        ):
            return []
        for start, end, lag, overlap in _gaps(transcript):
            clip = _candidate(mic, far, start, end, lag, overlap)
            if clip is None or any(clip.start < c.end and c.start < clip.end for c in clips):
                continue
            if detector is None:
                from silero_vad import load_silero_vad

                detector = load_silero_vad()
            if _voiced(clip, detector):
                clips.append(clip)
                if len(clips) >= limit:
                    break
    return clips


def recognize_reply(backend: Any, clip: ReplyClip) -> TranscriptSegment | None:
    """서로 다른 여백의 분리 신호와 마이크 원음이 같은 짧은 대답을 낼 때만 보완한다."""
    from steps.transcriber import TranscriptSegment

    recognized = ""
    for samples, padding in ((clip.isolated, 3200), (clip.isolated, 7200), (clip.original, 3200)):
        pcm = np.pad(_normalized(samples), padding)
        result = backend.transcribe(pcm, language="ko", word_timestamps=False)
        answer = _clean(result["text"])
        if answer not in _SHORT_ANSWERS or (recognized and answer != recognized):
            return None
        recognized = answer
    # 상대 쪽에도 단어가 있으면 같은 음절을 두 사람이 말했는지 단정하지 않는다.
    return TranscriptSegment(
        text=recognized,
        start=clip.start,
        end=clip.end,
        speaker=REVIEW_SPEAKER if clip.remote_speech else SELF_SPEAKER,
        recovered_reply=True,
    )
