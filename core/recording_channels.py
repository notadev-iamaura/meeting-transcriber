"""앱이 분리해 녹음한 WAV의 채널 계약 및 임시 전사용 트랙 생성."""

from __future__ import annotations

import logging
import math
import os
from bisect import bisect_left, bisect_right
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.channel_attribution import EchoWindow, replay_windows, stable_short_path

if TYPE_CHECKING:
    import numpy as np
    import torch
    from numpy.typing import NDArray
    from soundfile import SoundFile

    from config import SplitTrackProcessingConfig
    from steps.transcriber import AudioFileIdentity, TranscriptSegment

logger = logging.getLogger(__name__)

RECORDING_TRACK_COMMENT = "recap-microphone-system-v1"
_ECHO_REDUCED_MIC_COMMENT = "recap-echo-reduced-microphone-v1"
SELF_SPEAKER = "나"
MIC_CHANNEL = 0
SYSTEM_CHANNEL = 1


@dataclass(frozen=True)
class PreparedRecordingTrack:
    """원래 시간축을 유지하는 전사용 WAV와 처리할 구간."""

    path: Path
    clip_timestamps: tuple[float, ...]
    active_rms_dbfs: float
    speech_intervals: tuple[tuple[float, float], ...] = ()
    review_speech_intervals: tuple[tuple[float, float], ...] = ()


def matches_track_layout(source: SoundFile) -> bool:
    """앱 표시가 있고 저장 포맷도 일치하는 파일만 두 트랙으로 해석한다."""
    return (
        source.format in {"WAV", "WAVEX"}
        and source.channels == 2
        and source.subtype == "PCM_16"
        and source.comment == RECORDING_TRACK_COMMENT
    )


def has_separate_mic_track(wav_path: Path) -> bool:
    """녹음 파일 표시를 no-follow로 읽고 일반 오디오와 구분한다."""
    import soundfile as sf

    from steps.transcriber import open_audio_path_no_symlinks

    with open_audio_path_no_symlinks(wav_path) as (source_fd, _):
        try:
            with sf.SoundFile(source_fd, closefd=False) as source:
                return matches_track_layout(source)
        except sf.LibsndfileError:
            return False


def has_sustained_recording_signal(
    wav_path: Path, minimum_rms: float, expected_identity: AudioFileIdentity | None = None
) -> bool | None:
    """출처가 확인된 WAV에서 어느 한 채널에 지속 신호가 있는지 확인한다."""
    import numpy as np
    import soundfile as sf

    from core.audio_quality import AudioFailureKind
    from steps.transcriber import AudioAdmissionError, open_audio_path_no_symlinks

    with open_audio_path_no_symlinks(wav_path) as (source_fd, identity):
        if expected_identity is not None and identity != expected_identity:
            raise AudioAdmissionError(
                "음량 검사 전에 분리 녹음 파일이 변경되었습니다.",
                failure_kind=AudioFailureKind.SOURCE_BUSY,
            )
        try:
            with sf.SoundFile(source_fd, closefd=False) as audio:
                if not matches_track_layout(audio):
                    return None
                window = max(1, round(audio.samplerate * 0.10))
                found = False
                for block in audio.blocks(blocksize=window * 256, dtype="float32", always_2d=True):
                    complete = len(block) // window * window
                    powers = np.square(block[:complete], dtype=np.float64)
                    rms_squared = powers.reshape(-1, window, 2).mean(axis=1)
                    if np.any(rms_squared > minimum_rms * minimum_rms):
                        found = True
                        break
        except sf.LibsndfileError:
            return None  # 지원 여부와 전체 디코딩 판정은 공통 FFmpeg 경로가 담당한다.
        stat = os.fstat(source_fd)
        if identity != (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        ):
            raise AudioAdmissionError(
                "음량 검사 중 분리 녹음 파일이 변경되었습니다.",
                failure_kind=AudioFailureKind.SOURCE_BUSY,
            )
        return found


def extract_recording_tracks(
    wav_path: Path,
    output_dir: Path,
    channels: tuple[int, ...],
    expected_identity: AudioFileIdentity,
    *,
    echo_settings: SplitTrackProcessingConfig | None = None,
    evidence: list[EchoWindow] | None = None,
    gain_guard: list[tuple[float, float]] | None = None,
) -> dict[int, Path]:
    """원래 시간을 유지해 채널을 분리하고, 요청된 마이크 사본에만 누설을 줄인다."""
    import numpy as np
    import soundfile as sf

    from core.audio_quality import AudioFailureKind
    from core.echo_suppression import EchoPath, suppress_recording_echo
    from steps.transcriber import AudioAdmissionError, open_audio_path_no_symlinks

    paths = {channel: output_dir / f"channel-{channel}.wav" for channel in channels}
    audible: set[int] = set()
    with open_audio_path_no_symlinks(wav_path) as (source_fd, identity), ExitStack() as stack:
        if identity != expected_identity:
            raise AudioAdmissionError(
                "품질 검사 후 분리 녹음 파일이 변경되었습니다.",
                failure_kind=AudioFailureKind.SOURCE_BUSY,
            )
        source = stack.enter_context(sf.SoundFile(source_fd, closefd=False))
        if not matches_track_layout(source) or source.frames <= 0:
            raise ValueError("분리 녹음의 WAV 프로필이 유효하지 않습니다.")
        suppress = (
            MIC_CHANNEL in channels
            and echo_settings is not None
            and echo_settings.echo_suppression
        )
        delay = (
            source.samplerate * echo_settings.echo_max_delay_ms // 1000
            if suppress and echo_settings is not None
            else 0
        )
        outputs = {}
        for channel, path in paths.items():
            file = stack.enter_context(path.open("xb"))
            outputs[channel] = stack.enter_context(
                sf.SoundFile(
                    file,
                    mode="w",
                    samplerate=source.samplerate,
                    channels=1,
                    format="WAV",
                    subtype="PCM_16",
                )
            )
        read_frames = 0
        echo_blocks = 0
        previous_paths: list[EchoPath] = []
        block_size = source.samplerate * 24 if suppress else 65536
        for start in range(0, source.frames, block_size):
            stop = min(source.frames, start + block_size)
            if suppress:
                # 경계 직전 기기 지연이 바뀌거나 마지막 블록이 짧아도 양쪽에서
                # 검증 구간을 확보한다. 중앙 구간만 기록해 샘플이 겹치지 않는다.
                context = 3 * source.samplerate
                right = min(source.frames, stop + context)
                # 끝에 수 초만 남아도 두 트랙의 속도 차이를 측정할 시간은 확보한다.
                # 추가로 읽는 앞부분은 분석에만 사용하고 아래에서 원래 경계로 자른다.
                local_left = max(0, start - context)
                # 원래의 초 단위 격자를 지켜 파일 끝의 불완전한 20ms 무음 프레임도 보호한다.
                extended_left = (right // source.samplerate - 12) * source.samplerate
                left = max(0, min(local_left, extended_left))
                adaptive = bool(echo_settings and echo_settings.adaptive_echo_delay)
                history = delay
                ref_start = max(0, left - history)
                source.seek(ref_start)
                audio = source.read(right - ref_start, dtype="float32", always_2d=True)
                reference = np.pad(audio[:, SYSTEM_CHANNEL], (history - (left - ref_start), 0))
                raw_mic = audio[start - ref_start : stop - ref_start, MIC_CHANNEL]
                local_delay = min(delay, round(source.samplerate * 0.28)) if adaptive else delay
                if evidence is not None or history > local_delay:
                    windows = replay_windows(
                        raw_mic,
                        reference[start - left : stop - left + history],
                        source.samplerate,
                        start,
                    )
                    if evidence is not None:
                        evidence.extend(windows)
                    if history > local_delay and stable_short_path(
                        windows, local_delay / source.samplerate
                    ):
                        # 채널 전환이 블록 끝에 걸치면 다음 블록의 문맥도 확인한다.
                        contextual_windows = replay_windows(
                            audio[left - ref_start :, MIC_CHANNEL],
                            reference,
                            source.samplerate,
                            left,
                        )
                        if stable_short_path(contextual_windows, local_delay / source.samplerate):
                            reference = reference[history - local_delay :]
                # 긴 문맥의 경로가 현재 출력에서 확인되지 않으면 최근 장치 전환을 고려해
                # 가까운 문맥으로 다시 맞춘다. 두 후보 모두 실제 출력에서도 검증한다.
                analysis_starts = (left, local_left) if left < local_left else (left,)
                for analysis_left in analysis_starts:
                    cleaned, applied = suppress_recording_echo(
                        audio[analysis_left - ref_start :, MIC_CHANNEL],
                        reference[analysis_left - left :],
                        source.samplerate,
                        previous_paths,
                        confirm_from=start - analysis_left if left < local_left else None,
                    )
                    if applied:
                        break
                block = audio[start - ref_start : stop - ref_start]
                if applied and gain_guard is not None:
                    # 잔차가 원음보다 40dB 이상 작고 활동 하한 부근일 때만 증폭을 보류한다.
                    width = max(1, round(source.samplerate * 0.02))
                    before = _frame_power(raw_mic, width)
                    after = _frame_power(
                        cleaned[start - analysis_left : stop - analysis_left], width
                    )
                    guard = (before > 1e-6) & (after * 10000 < before) & (after < 1e-6)
                    edges = np.flatnonzero(np.diff(guard, prepend=False, append=False))
                    gain_guard.extend(
                        (
                            (start + int(i) * width) / source.samplerate,
                            (start + int(j) * width) / source.samplerate,
                        )
                        for i, j in edges.reshape(-1, 2)
                    )
                # PCM16으로 내림 저장할 때 FFT 수치 오차가 1 LSB의 잡음이 되지 않게 한다.
                block[:, MIC_CHANNEL] = (
                    np.rint(cleaned[start - analysis_left : stop - analysis_left] * 32768) / 32768
                )
                echo_blocks += int(applied)
            else:
                block = source.read(stop - start, dtype="int16", always_2d=True)
            read_frames += len(block)
            for channel, output in outputs.items():
                samples = block[:, channel]
                if channel not in audible and samples.any():
                    audible.add(channel)
                output.write(samples)
        if read_frames != source.frames:
            raise ValueError("분리 녹음의 모든 샘플을 읽을 수 없습니다.")
        if echo_blocks:
            outputs[MIC_CHANNEL].comment = _ECHO_REDUCED_MIC_COMMENT
            logger.info(f"마이크 전사용 사본에서 검증된 스피커 누설 감소: {echo_blocks}개 구간")

    return {channel: path for channel, path in paths.items() if channel in audible}


def _replay_dominates(mic: NDArray[np.float32], remote: NDArray[np.float32], frame: int) -> bool:
    """긴 구간의 평균에 짧은 겹말이 묻히지 않도록 80ms마다 원음 일치를 재확인한다."""
    import numpy as np

    if len(mic) != len(remote) or len(mic) < 3 * frame:
        return False
    a, b = mic.astype(np.float64), remote.astype(np.float64)
    energy = float(a @ a) * float(b @ b)
    cross = float(a @ b)
    if energy <= 0 or cross**2 < 0.92**2 * energy:
        return False
    starts = np.arange(0, len(a), frame)
    x, y = np.add.reduceat(a * a, starts), np.add.reduceat(b * b, starts)
    active = x > np.diff(starts, append=len(a)) * 1e-5
    if np.count_nonzero(active) < 3:
        return False
    correlation = np.sign(cross) * np.add.reduceat(a * b, starts)
    return bool(np.all(correlation[active] > 0.80 * np.sqrt(x[active] * y[active])))


def dominant_mic_rows(
    path: Path,
    expected: AudioFileIdentity,
    segments: list[TranscriptSegment],
    windows: list[EchoWindow],
) -> list[int]:
    """반사음과 압축으로 에코가 남아도 원음이 재생 신호와 계속 같으면 화자 확정을 보류한다."""
    import numpy as np
    import soundfile as sf

    from steps.transcriber import open_audio_path_no_symlinks

    result: list[int] = []
    ends = [end + delay for _, end, delay in windows]
    with open_audio_path_no_symlinks(path) as (fd, identity), sf.SoundFile(fd, closefd=False) as f:
        if identity != expected or not matches_track_layout(f):
            return []
        rate = f.samplerate
        for i, segment in enumerate(segments):
            if segment.speaker != SELF_SPEAKER or segment.recovered_reply:
                continue
            if not 0 < segment.end - segment.start <= 60:
                continue
            first = bisect_left(ends, segment.start - 0.5)
            last = bisect_right(ends, segment.end + 1.5)
            lags = [
                delay
                for start, _, delay in windows[first:last]
                if start + delay < segment.end + 0.5
            ]
            if len(lags) < 3 or max(lags) - min(lags) > 0.004:
                continue
            delay = round(float(np.median(lags)) * rate)
            left, right = round(segment.start * rate), round(segment.end * rate)
            if left < delay or right > f.frames:
                continue
            f.seek(left - delay)
            data = f.read(right - left + delay, dtype="float32", always_2d=True)
            if len(data) != right - left + delay:
                continue
            if _replay_dominates(
                data[delay:, MIC_CHANNEL], data[: right - left, SYSTEM_CHANNEL], round(rate * 0.08)
            ):
                result.append(i)
    return result


def _frame_power(samples: NDArray[np.float32], frame_size: int) -> NDArray[np.float64]:
    """분석 프레임별 평균 제곱값을 계산한다. 마지막 짧은 프레임도 반영한다."""
    import numpy as np

    complete = len(samples) // frame_size * frame_size
    squared = np.square(samples, dtype=np.float64)
    powers: NDArray[np.float64] = squared[:complete].reshape(-1, frame_size).mean(axis=1)
    if complete < len(squared):
        powers = np.append(powers, squared[complete:].mean())
    return powers


def _active_ranges(
    active: NDArray[np.bool_], interval_seconds: float, duration: float, min_gap: float
) -> list[tuple[float, float]]:
    """짧은 발화를 보존하고, 긴 무음 사이에 있는 발화 구간을 반환한다."""
    import numpy as np

    edges = np.flatnonzero(np.diff(active, prepend=False, append=False))
    candidates: list[tuple[int, int]] = []
    bridge = math.ceil(0.14 / interval_seconds)
    for start, end in edges.reshape(-1, 2):
        if candidates and start - candidates[-1][1] <= bridge:
            candidates[-1] = (candidates[-1][0], int(end))
        else:
            candidates.append((int(start), int(end)))

    regions: list[tuple[float, float]] = []
    for start, end in candidates:
        if np.count_nonzero(active[start:end]) * interval_seconds < 0.06:
            continue
        left = max(0.0, start * interval_seconds - 0.45)
        right = min(duration, end * interval_seconds + 0.45)
        if regions and left - regions[-1][1] < min_gap:
            regions[-1] = (regions[-1][0], right)
        else:
            regions.append((left, right))
    return regions


def prepare_recording_track(
    path: Path,
    settings: SplitTrackProcessingConfig,
    minimum_dbfs: float,
    *,
    gain_guard: list[tuple[float, float]] | None = None,
) -> PreparedRecordingTrack | None:
    """발화가 있는 순간을 기준으로 음량을 보정하고 무음 건너뛰기 범위를 만든다."""
    import numpy as np
    import soundfile as sf

    windows = []
    with sf.SoundFile(path) as audio:
        echo_reduced = audio.comment == _ECHO_REDUCED_MIC_COMMENT
        rate = audio.samplerate
        duration = audio.frames / rate
        frame = max(1, round(rate * 0.020))
        for samples in audio.blocks(blocksize=frame * 1024, dtype="float32"):
            windows.append(_frame_power(samples, frame))
    if not windows:
        return None
    powers = np.concatenate(windows)
    # 소프트한 말까지 살리기 위해 바닥값을 낮게 유지한다. 녹음에 확인 가능한
    # 배경음이 있을 때만 그보다 약간 높은 신호를 후보로 본다.
    floor = 10 ** (settings.speech_floor_dbfs / 10)
    noise, upper = np.quantile(powers, [0.1, 0.95])
    threshold = max(floor, noise * 2.5) if upper >= noise * 4 else floor
    active = powers >= threshold
    regions = _active_ranges(active, frame / rate, duration, settings.silence_gap_seconds)
    if not regions:
        return None
    # 순간적인 클릭이나 짧은 큰 잡음이 전체 발화의 증폭량을 결정하지 않는다.
    # 활성 프레임의 중앙값을 사용하고, 포화 제한은 해당 샘플에만 적용한다.
    active_dbfs = 10 * math.log10(float(np.median(powers[active])))
    gain_db = min(settings.max_gain_db, max(-26.0, minimum_dbfs + 3) - active_dbfs)
    gain_db = max(0.0, gain_db)
    prepared_dbfs = active_dbfs + gain_db
    if gain_db >= 0.1:
        normalized = path.with_name(f"{path.stem}-speech.wav")
        with (
            sf.SoundFile(path) as audio,
            normalized.open("xb") as destination,
            sf.SoundFile(
                destination, mode="w", samplerate=rate, channels=1, format="WAV", subtype="PCM_16"
            ) as output,
        ):
            gain = 10 ** (gain_db / 20)
            gains = np.full(len(powers), gain, dtype=np.float32)
            for left, right in gain_guard or ():
                gains[round(left * rate / frame) : round(right * rate / frame)] = 1
            for i, samples in enumerate(audio.blocks(blocksize=frame * 1024, dtype="float32")):
                factors = np.repeat(gains[i * 1024 : (i + 1) * 1024], frame)[: len(samples)]
                output.write(np.clip(samples * factors, -0.98, 0.98))
        path = normalized
    verified_speech: tuple[tuple[float, float], ...] = ()
    review_speech: list[tuple[float, float]] = []
    if settings.speech_verification:
        # 에너지만으로는 선풍기·키보드·순간 잡음과 말소리를 구별할 수 없다.
        # 작은 목소리를 먼저 보정한 사본에서 검사하고, 원본은 변경하지 않는다.
        speech = _detect_recording_speech(path, settings.speech_threshold, review_speech)
        if echo_reduced:
            # 잔향이 증폭 뒤 말소리처럼 들려도 실제 마이크 사본에서 발화 최저 음량을
            # 넘는 부분에만 STT를 허용한다. 조용한 말의 시작·끝을 위한 여백은 보존한다.
            audible = _active_ranges(powers >= floor, frame / rate, duration, 0.0)
            speech = _supported_speech(speech, audible)
        if not speech:
            return None
        verified_speech = tuple(speech)
        # 누락 안내는 증폭 전에도 음량 기준을 넘은 실제 프레임만 근거로 삼는다.
        # 전사에 쓰는 450ms 여백이나 문장 사이의 묵음은 포함하지 않는다.
        edges = np.flatnonzero(np.diff(active, prepend=False, append=False))
        audible_frames = [
            (int(start) * frame / rate, min(duration, int(end) * frame / rate))
            for start, end in edges.reshape(-1, 2)
        ]
        review_speech = _supported_speech(_supported_speech(review_speech, speech), audible_frames)
        regions = []
        for left, right in speech:
            if regions and left - regions[-1][1] < settings.silence_gap_seconds:
                regions[-1] = (regions[-1][0], max(regions[-1][1], right))
            else:
                regions.append((left, right))
        if echo_reduced:
            # 앞뒤 문장을 묶더라도 두 문장 사이에 제외된 에코만 있는 구간을 다시 열지 않는다.
            regions = _supported_speech(regions, audible)
    times = tuple(time for region in regions for time in region)
    included = sum(end - start for start, end in regions)
    logger.info(
        f"분리 음성 전처리: {included:.2f}/{duration:.2f}초 전사, "
        f"활성 음량 {active_dbfs:.1f}dBFS, 보정 {gain_db:.1f}dB"
    )
    return PreparedRecordingTrack(
        path, times, prepared_dbfs, verified_speech, tuple(review_speech)
    )


def _supported_speech(
    detected: list[tuple[float, float]],
    audible: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """정렬된 두 구간 목록에서 원음과 음성 감지 양쪽이 지지하는 시간대를 반환한다."""
    supported = []
    i = j = 0
    while i < len(detected) and j < len(audible):
        left = max(detected[i][0], audible[j][0])
        right = min(detected[i][1], audible[j][1])
        if left < right:
            supported.append((left, right))
        if detected[i][1] < audible[j][1]:
            i += 1
        else:
            j += 1
    return supported


class _SpeechProbabilityCollector:
    """Silero가 전사용 경계를 정할 때 이미 계산한 프레임별 음성 확률을 보관한다."""

    def __init__(self, model: Any) -> None:
        self.model = model
        self.probabilities: list[float] = []

    def reset_states(self) -> None:
        self.model.reset_states()
        self.probabilities.clear()

    def __call__(self, samples: torch.Tensor, rate: int) -> torch.Tensor:
        probability: torch.Tensor = self.model(samples, rate)
        self.probabilities.append(float(probability.item()))
        return probability


def _detect_recording_speech(
    path: Path, threshold: float, review: list[tuple[float, float]] | None = None
) -> list[tuple[float, float]]:
    """전사용 범위를 반환하고, review를 전달하면 같은 추론에서 확인한 무패딩 범위를 채운다."""
    import numpy as np
    import soundfile as sf
    import torch
    from silero_vad import get_speech_timestamps, load_silero_vad

    from core.whisper_backend import resample_pcm_16khz

    model = load_silero_vad()  # 패키지 내부 JIT 가중치만 사용하며 다운로드하지 않는다.
    collector = _SpeechProbabilityCollector(model) if review is not None else None
    regions: list[tuple[float, float]] = []
    with sf.SoundFile(path) as audio:
        rate = audio.samplerate
        if audio.channels != 1:
            raise ValueError("분리 음성 검사는 mono WAV가 필요합니다.")
        detector_rate = 8000 if rate == 8000 else 16000
        # 겹쳐 읽어 블록 경계에서 시작한 짧은 발화도 양쪽 문맥으로 검사한다.
        block_size, overlap = rate * 24, rate * 2
        offset = 0
        while offset < audio.frames:
            audio.seek(offset)
            samples = audio.read(block_size, dtype="float32")
            stop = offset + len(samples)
            if rate != detector_rate:
                # 재전사는 변환 전 원본에서 채널을 추출하므로 블록마다 감지 속도를 맞춘다.
                samples = resample_pcm_16khz(samples, rate).copy()
            with torch.inference_mode():
                speech = get_speech_timestamps(
                    torch.from_numpy(samples),
                    collector if collector is not None else model,
                    sampling_rate=detector_rate,
                    threshold=threshold,
                    min_speech_duration_ms=64,
                    min_silence_duration_ms=300,
                    speech_pad_ms=450,
                )
            for interval in speech:
                left = offset / rate + interval["start"] / detector_rate
                right = min(stop / rate, offset / rate + interval["end"] / detector_rate)
                if left < right:
                    regions.append((left, right))
            if collector is not None and review is not None:
                # Silero의 표준 음성 임계값 0.5를 넘는 32ms 프레임이 96ms 이상 이어진 범위.
                # 묵음 연결이나 패딩 없이, 마지막 부분 프레임도 원본 길이까지만 쓴다.
                confident = np.asarray(collector.probabilities) >= 0.5
                edges = np.flatnonzero(np.diff(confident, prepend=False, append=False))
                for first, end in edges.reshape(-1, 2):
                    if end - first >= 3:
                        review.append(
                            (
                                offset / rate + int(first) * 0.032,
                                min(stop / rate, offset / rate + int(end) * 0.032),
                            )
                        )
            if stop >= audio.frames:
                break
            offset += block_size - overlap
    if review is not None:
        review[:] = _merge_overlapping_intervals(review)
    return _merge_overlapping_intervals(regions)


def _merge_overlapping_intervals(regions: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """중첩해서 검사한 블록의 구간을 원래 시간축에서 한 번만 센다."""
    merged: list[tuple[float, float]] = []
    for left, right in sorted(regions):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged
