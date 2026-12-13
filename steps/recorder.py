"""
오디오 녹음 모듈 (Audio Recorder Module)

목적: ffmpeg를 사용하여 macOS에서 오디오를 녹음한다.
주요 기능:
    - ffmpeg + AVFoundation 기반 마이크 녹음
    - BlackHole 가상 오디오 디바이스 자동 감지 (시스템 오디오 캡처)
    - Zoom 감지 연동 자동 녹음 시작/정지
    - 녹음 파일을 recordings_temp → audio_input 이동 (FolderWatcher 연동)
    - 최대 녹음 시간 가드 (max_duration_seconds)
    - 비동기(async) 인터페이스
    - WebSocket 이벤트 브로드캐스트
의존성: asyncio, config 모듈
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import shutil
import time
import uuid
import wave
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Union, cast

from config import AppConfig, get_config
from core.coreaudio_helper import get_aggregate_device_names
from core.quarantine import QuarantineError
from core.recording_channels import RECORDING_TRACK_COMMENT, has_sustained_recording_signal
from core.recording_recovery import merge_recording_parts, recording_part_seconds
from core.zoom_topic import ZoomTopicObservation, save_recording_topic
from security.audio_retention import preserve_short_recording
from steps.zoom_activity import ZoomActivityError, ZoomAudioActivityChecker, use_zoom_tap
from steps.zoom_capture_session import ChannelActivity, ZoomCaptureSession

logger = logging.getLogger(__name__)

_CAPTURE_FAILURE_PREFIX = b"capture-failure="
# AudioHardwareBase.h의 장치 중지·교체·스트림 변경·준비 지연만 자동 재연결한다.
_RECOVERABLE_AUDIO_STATUS = {
    int.from_bytes(code, "big") for code in (b"stop", b"!obj", b"!dev", b"!str", b"nrdy")
}
_CAPTURE_FAILURE_STAGES = (
    "startup",
    "input_layout",
    "input_queue",
    "writer_queue",
    "audio_convert",
    "wav_write",
    "meter_write",
    "stop_wait",
    "device_stop",
    "wav_finalize",
)
_CAPTURE_ERROR_DOMAINS = (
    "RecapCapture",
    "NSOSStatusErrorDomain",
    "NSPOSIXErrorDomain",
    "NSCocoaErrorDomain",
    "AVFoundationErrorDomain",
    "other",
)
_CAPTURE_PROBLEMS = {
    1: b"permission",
    2: b"microphone",
    3: b"layout",
    5: b"aggregate_inputs",
    6: b"stream_format",
    7: b"input_buffers",
}
_CAPTURE_START_MESSAGES = {
    b"permission": "시스템 설정에서 Recap의 마이크 권한을 허용해 주세요.",
    b"microphone": "사용할 수 있는 마이크 입력을 찾지 못했습니다. Mac의 사운드 입력 설정을 확인해 주세요.",
    b"layout": "마이크와 시스템 오디오의 입력 채널 구성을 확인하지 못했습니다.",
    b"aggregate_inputs": "마이크와 Zoom 오디오의 입력 채널 구성이 준비되지 않았습니다. Mac의 입력 장치가 연결되면 다시 시작해 주세요.",
    b"stream_format": "마이크와 Zoom 오디오의 입력 형식을 함께 사용할 수 없습니다. Mac의 사운드 입력 장치를 확인해 주세요.",
    b"input_buffers": "Core Audio가 전달한 입력 프레임과 채널 구성이 일치하지 않습니다. Mac의 사운드 입력 장치를 확인해 주세요.",
}


@dataclass(frozen=True)
class _NativeCaptureFailure:
    """헬퍼가 전달한 단계·코드·입력 시각 중 검증한 필드만 보존한다."""

    stage: str
    error_domain: str
    error_code: int
    last_input_frame_at: str | None
    frame_time_valid: bool = True

    @classmethod
    def from_line(cls, line: bytes) -> _NativeCaptureFailure | None:
        """고정 형식의 짧은 진단 한 줄을 읽는다."""
        if len(line) > 512 or not line.startswith(_CAPTURE_FAILURE_PREFIX):
            return None
        try:
            record = json.loads(line[len(_CAPTURE_FAILURE_PREFIX) :])
        except ValueError:
            return None
        if not isinstance(record, dict):
            return None
        stage = record.get("stage")
        error_domain = record.get("error_domain")
        error_code = record.get("error_code")
        if (
            stage not in _CAPTURE_FAILURE_STAGES
            or error_domain not in _CAPTURE_ERROR_DOMAINS
            or type(error_code) is not int
            or not -(1 << 63) <= error_code < (1 << 63)
        ):
            return None
        millis = record.get("last_input_frame_ms")
        frame_at = None
        if type(millis) is int and millis >= 0:
            with contextlib.suppress(OverflowError, OSError, ValueError):
                frame_at = datetime.fromtimestamp(millis / 1000, UTC).isoformat(
                    timespec="milliseconds"
                )
        return cls(
            stage, error_domain, error_code, frame_at, millis is None or frame_at is not None
        )


# === 에러 계층 ===


class RecorderError(Exception):
    """녹음 처리 중 발생하는 에러의 기본 클래스."""


class AlreadyRecordingError(RecorderError):
    """이미 녹음 중일 때 녹음 시작 시도 시 발생한다."""


class FFmpegRecordError(RecorderError):
    """ffmpeg 녹음 프로세스 관련 에러가 발생할 때."""


class RecordingInterruptedError(FFmpegRecordError):
    """이미 중단된 녹음의 정지 요청에 같은 실패를 반환한다."""

    def __init__(self, failure: dict[str, Any]) -> None:
        super().__init__(failure["error"])
        self.failure = failure.copy()


class AudioDeviceError(RecorderError):
    """오디오 장치를 찾거나 사용할 수 없을 때 발생한다."""


class CaptureStartError(AudioDeviceError):
    """첫 입력 프레임 전에 종료된 네이티브 녹음의 단계와 안내."""

    def __init__(self, message: str, stage: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.deferred_failure: dict[str, Any] | None = None
        self.reported_failure: dict[str, Any] | None = None
        self.generation = 0


# === 상태 및 결과 ===


class RecordingState(StrEnum):
    """녹음 상태를 정의하는 열거형.

    Attributes:
        IDLE: 대기 중
        RECORDING: 녹음 중
        STOPPING: 정지 중 (ffmpeg 종료 대기)
    """

    IDLE = "idle"
    RECORDING = "recording"
    STOPPING = "stopping"


@dataclass
class RecordingResult:
    """녹음 완료 결과를 담는 데이터 클래스.

    Attributes:
        file_path: 최종 저장된 파일 경로
        duration_seconds: 녹음 길이 (초)
        audio_device: 사용된 오디오 장치명
        started_at: 녹음 시작 시각 (ISO 형식)
        ended_at: 녹음 종료 시각 (ISO 형식)
        file_size_bytes: 파일 크기 (바이트)
    """

    file_path: Path
    duration_seconds: float
    audio_device: str
    started_at: str
    ended_at: str
    file_size_bytes: int
    file_paths: dict[str, Path] | None = None  # 멀티트랙: {"system": Path, "mic": Path}
    is_multitrack: bool = False
    short_recording: bool = False
    low_signal: bool = False
    gaps: list[dict[str, float]] = field(default_factory=list)


@dataclass
class AudioDevice:
    """오디오 장치 정보를 담는 데이터 클래스.

    Attributes:
        index: ffmpeg AVFoundation 장치 인덱스
        name: 장치 이름
        is_blackhole: BlackHole 가상 장치 여부
        is_virtual: 가상 오디오 장치 여부 (ZoomAudioDevice, SoundFlower 등)
        is_aggregate: macOS Aggregate Device 여부 (본인 마이크 + BlackHole 통합용)
    """

    index: int
    name: str
    is_blackhole: bool = False
    is_virtual: bool = False
    is_aggregate: bool = False

    def to_dict(self) -> dict[str, Any]:
        """딕셔너리로 변환한다."""
        return {
            "index": self.index,
            "name": self.name,
            "is_blackhole": self.is_blackhole,
            "is_virtual": self.is_virtual,
            "is_aggregate": self.is_aggregate,
        }


# 콜백 타입 정의
SyncCallback = Callable[[RecordingResult], None]
AsyncCallback = Callable[[RecordingResult], Coroutine[Any, Any, None]]


class AudioRecorder:
    """ffmpeg AVFoundation 기반 오디오 녹음기.

    macOS의 AVFoundation을 통해 마이크 또는 BlackHole 가상 장치로
    오디오를 녹음한다. 녹음 파일은 recordings_temp에 임시 저장 후,
    완료 시 audio_input으로 이동하여 FolderWatcher가 감지하도록 한다.

    Args:
        config: 애플리케이션 설정 인스턴스 (None이면 싱글턴 사용)
        ws_manager: WebSocket ConnectionManager (이벤트 브로드캐스트용)

    사용 예시:
        recorder = AudioRecorder(config)
        result = await recorder.start_recording()
        # ... 녹음 진행 ...
        result = await recorder.stop_recording()
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        ws_manager: Any | None = None,
    ) -> None:
        """AudioRecorder를 초기화한다.

        Args:
            config: 애플리케이션 설정 (None이면 get_config() 사용)
            ws_manager: WebSocket 매니저 (None이면 이벤트 미전송)
        """
        self._config = config or get_config()
        self._ws_manager = ws_manager

        # 녹음 설정 캐시
        self._recording_config = self._config.recording
        self._sample_rate = self._recording_config.sample_rate
        self._channels = self._recording_config.channels
        self._max_duration = self._recording_config.max_duration_seconds
        self._min_duration = max(
            self._recording_config.min_duration_seconds,
            self._config.audio_quality.min_duration_seconds,
        )
        self._graceful_timeout = self._recording_config.ffmpeg_graceful_timeout_seconds
        self._multi_track = self._recording_config.multi_track
        self._silence_threshold = self._recording_config.silence_threshold_rms

        # 경로 설정
        self._temp_dir = self._config.paths.resolved_recordings_temp_dir
        self._audio_input_dir = self._config.paths.resolved_audio_input_dir

        # 상태 (싱글트랙)
        self._state = RecordingState.IDLE
        # start/stop 전이 전체를 보호한다. 장치 선택과 ffmpeg spawn 사이에도
        # await가 있으므로 상태 검사만으로는 동시 start를 막을 수 없다.
        self._state_lock = asyncio.Lock()
        # 서버 종료 정리 중에는 완료 콜백이나 늦게 도착한 API 요청이 새 ffmpeg를
        # 시작하지 못하게 한다. 그렇지 않으면 cleanup()이 정리해야 할 세대와
        # 새 녹음 세대가 섞여 새 프로세스를 종료하거나 고아로 남길 수 있다.
        self._cleanup_in_progress = False
        self._process: asyncio.subprocess.Process | None = None
        self._current_file: Path | None = None
        self._start_time: float | None = None
        self._current_device: AudioDevice | None = None
        self._meeting_id: str | None = None
        self._zoom_topic: ZoomTopicObservation | None = None
        self._zoom_capture: ZoomCaptureSession | None = None
        self._zoom_recovery_check: Callable[[ZoomTopicObservation], Awaitable[bool]] | None = None
        self._auto_zoom = False
        self._recovering = False
        self._interrupted_failure: dict[str, Any] | None = None
        self._resume_probe: asyncio.Future[bool] | None = None
        self._resume_cancelled = False
        self._first_frame_at: float | None = None
        self._channel_activity = ChannelActivity()
        self._manual_zoom_topic_task: asyncio.Task[None] | None = None
        self._max_duration_task: asyncio.Task[None] | None = None
        self._duration_broadcast_task: asyncio.Task[None] | None = None
        self._capture_watchdog_task: asyncio.Task[None] | None = None
        self._capture_started_at = 0.0
        self._start_generation = 0
        self._last_recording_error: dict[str, Any] | None = None
        self._last_stop: dict[str, Any] | None = None
        self._stop_reason = ""
        self._capture_failure_callback: Callable[[], None] | None = None
        self._split_level_meter = False
        self._capture_start_error: str | None = None
        self._capture_meter_closed = False
        self._native_capture_failure: _NativeCaptureFailure | None = None
        self._native_capture_drain: asyncio.Task[None] | None = None
        self._last_meter_at: float | None = None
        self._audio_levels: dict[str, float] | None = None
        self._audio_levels_at = 0.0
        self._first_audio_levels = asyncio.Event()
        # ffmpeg stdout/stderr를 아무도 읽지 않으면 OS 파이프 버퍼가 가득 차
        # write()가 블록되어 graceful 종료(stdin 'q')에도 응답하지 못하고
        # 결국 SIGKILL로만 죽어 WAV data 청크 크기가 갱신되지 않는다.
        # 이를 막기 위해 프로세스별 drain 태스크를 추적한다.
        self._pipe_drain_tasks: list[asyncio.Task[None]] = []

        # 멀티트랙 상태
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._current_files: dict[str, Path] = {}
        self._current_devices: dict[str, AudioDevice] = {}

        # 콜백
        self._sync_callbacks: list[SyncCallback] = []
        self._async_callbacks: list[AsyncCallback] = []

        logger.info(
            f"AudioRecorder 초기화: "
            f"sample_rate={self._sample_rate}, "
            f"channels={self._channels}, "
            f"max_duration={self._max_duration}초, "
            f"multi_track={self._multi_track}"
        )

    @property
    def state(self) -> RecordingState:
        """현재 녹음 상태를 반환한다."""
        return self._state

    @property
    def is_recording(self) -> bool:
        """녹음 중인지 여부를 반환한다."""
        return self._state == RecordingState.RECORDING

    @property
    def current_duration(self) -> float:
        """현재 녹음 경과 시간(초)을 반환한다."""
        if self._start_time is None:
            return 0.0
        return time.time() - self._start_time

    @property
    def current_device_name(self) -> str:
        """현재 사용 중인 오디오 장치명을 반환한다."""
        if self._current_device is None:
            return ""
        return self._current_device.name

    def on_recording_complete(
        self,
        callback: Union[SyncCallback, AsyncCallback],
    ) -> None:
        """녹음 완료 콜백을 등록한다.

        Args:
            callback: 녹음 완료 시 호출할 콜백 함수
        """
        if asyncio.iscoroutinefunction(callback):
            self._async_callbacks.append(cast(AsyncCallback, callback))
        else:
            self._sync_callbacks.append(cast(SyncCallback, callback))

    def on_capture_failure(self, callback: Callable[[], None]) -> None:
        """녹음 실패 확정 시 호출할 즉시 반환 알림 콜백을 등록한다."""
        self._capture_failure_callback = callback

    def track_zoom_topic(self, observation: ZoomTopicObservation) -> None:
        """자동 시작에 성공한 녹음에서만 현재 회의의 주제를 관측한다."""
        if self.is_recording:
            self._zoom_topic = observation

    def on_zoom_recovery_check(
        self, check: Callable[[ZoomTopicObservation], Awaitable[bool]]
    ) -> None:
        """같은 자동 회의에서 녹음 재개가 허용되는지 확인하는 함수를 연결한다."""
        self._zoom_recovery_check = check

    def cancel_capture_resume(self, expected_meeting_id: str | None = None) -> None:
        """잠금을 기다리는 정지 요청도 다음 구간의 시작을 막을 수 있게 한다."""
        if expected_meeting_id and expected_meeting_id != self._meeting_id:
            return
        self._resume_cancelled = True
        if self._resume_probe is not None:
            self._resume_probe.cancel()
        if self._recovering:
            self._first_audio_levels.set()

    def _save_zoom_topic(self, source: Path, destination: Path) -> None:
        """감시 폴더로 녹음을 이동하기 전에 동일 원본의 회의명을 기록한다."""
        if self._zoom_topic is not None and self._zoom_topic.title:
            try:
                identity = source.stat(follow_symlinks=False)
            except OSError:
                return
            save_recording_topic(self._config, destination, identity, self._zoom_topic.title)

    async def _monitor_manual_zoom_topic(self, observation: ZoomTopicObservation) -> None:
        """수동 녹음 시작 시 실제 Zoom 오디오가 있었던 한 회의의 명시적 주제만 수집한다."""
        checker = ZoomAudioActivityChecker(self._config.zoom.process_name)
        started_in_zoom = False
        zoom_ended = False
        while self.is_recording:
            activity = await checker.check(require_coreaudio=True)
            if activity.source != "coreaudio":
                observation.observe("", ambiguous=True)
                return
            if activity.active:
                if zoom_ended:
                    observation.observe("", ambiguous=True)
                    return
                started_in_zoom = True
                topic, ambiguous, authorized = await checker.read_meeting_topic()
                if not authorized:
                    observation.observe("", ambiguous=True)
                    return
                observation.observe(topic, ambiguous=ambiguous)
                if observation.ambiguous:
                    return
            elif started_in_zoom:
                zoom_ended = True
            else:
                return
            await asyncio.sleep(self._config.zoom.poll_interval_seconds)

    async def detect_audio_devices(self) -> list[AudioDevice]:
        """사용 가능한 오디오 입력 장치 목록을 반환한다.

        ffmpeg -f avfoundation -list_devices true -i "" 명령의
        stderr 출력을 파싱하여 오디오 장치를 추출한다.

        Returns:
            오디오 장치 목록

        Raises:
            AudioDeviceError: ffmpeg 실행 실패 시
        """
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-f",
                "avfoundation",
                "-list_devices",
                "true",
                "-i",
                "",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
        except FileNotFoundError as e:
            raise AudioDeviceError(
                "ffmpeg가 설치되어 있지 않습니다. 'brew install ffmpeg'로 설치하세요."
            ) from e
        except OSError as e:
            raise AudioDeviceError(f"ffmpeg 실행 실패: {e}") from e

        return self._parse_device_list(stderr.decode("utf-8", errors="replace"))

    def _check_audio_energy(self, file_path: Path) -> bool:
        """녹음 파일의 RMS 에너지를 검사하여 무음 여부를 판정한다.

        soundfile로 WAV 파일을 읽고 RMS(Root Mean Square)를 계산한다.
        RMS가 silence_threshold_rms 미만이면 무음으로 판정한다.

        Args:
            file_path: 검사할 WAV 파일 경로

        Returns:
            True: 유효한 오디오 (무음 아님)
            False: 무음 파일
        """
        try:
            import numpy as np
            import soundfile as sf
        except ImportError:
            logger.warning(
                "soundfile/numpy 미설치 — 무음 감지를 건너뜁니다. "
                "'pip install soundfile numpy'로 설치하세요."
            )
            return True  # 라이브러리 없으면 통과시킨다

        try:
            # 분리 녹음의 작은 발화는 전사용 사본에서 보정·검사한다.
            # 녹음 종료 시에는 평균 음량으로 복구할 수 없는 원본 삭제를 하지 않는다.
            split_signal = has_sustained_recording_signal(file_path, 0.0)
            if split_signal is not None:
                return split_signal
            data, _ = sf.read(file_path, dtype="float32")
        except Exception as e:
            logger.warning(f"오디오 파일 읽기 실패 — 무음 감지를 건너뜁니다: {e}")
            return True  # 파일 읽기 실패 시 통과시킨다

        if data.size == 0:
            logger.warning(f"오디오 데이터가 비어있습니다: {file_path}")
            return False

        rms = float(np.sqrt(np.mean(data**2)))
        logger.info(f"오디오 RMS 에너지: {rms:.6f} (임계값: {self._silence_threshold})")

        if rms < self._silence_threshold:
            logger.warning(
                f"무음 파일 감지: RMS={rms:.6f} < 임계값={self._silence_threshold}. "
                f"오디오 장치를 확인하세요."
            )
            return False

        return True

    def _parse_device_list(
        self,
        stderr_output: str,
        _aggregate_name_fetcher: Callable[[], set[str]] | None = None,
    ) -> list[AudioDevice]:
        """ffmpeg stderr 출력에서 오디오 장치 목록을 파싱한다.

        Aggregate Device 판정에는 두 가지 방법을 OR 결합하여 사용한다:
          1. CoreAudio 정식 판정: system_profiler 로 coreaudio_device_transport 조회
             → 사용자가 임의 이름을 지정한 Aggregate Device 도 감지 가능
          2. 이름 키워드 매칭: "aggregate" 포함 여부 (폴백)
             → CoreAudio 조회 실패 시에도 기존 동작 유지

        두 방법의 OR 결합이므로 기존 키워드 매칭 기반 테스트는 모두 호환된다.

        Args:
            stderr_output: ffmpeg 의 stderr 출력 문자열
            _aggregate_name_fetcher: 테스트용 의존성 주입 인자.
                None 이면 get_aggregate_device_names() 를 사용한다.
                Callable[[], set[str]] 을 전달하면 해당 callable() 의 반환값을
                CoreAudio 조회 결과로 사용한다.

        Returns:
            파싱된 오디오 장치 목록
        """
        # CoreAudio 정식 Aggregate 이름 집합 조회 (루프 밖에서 한 번만 호출)
        # system_profiler 는 subprocess 호출이므로 루프 안에서 반복 호출하면 성능 낭비.
        if _aggregate_name_fetcher is not None:
            # 테스트 주입 경로: Callable[[], set[str]] 호출
            coreaudio_aggregate_names: set[str] = _aggregate_name_fetcher()
        else:
            # 기본 경로: 실제 system_profiler 호출
            coreaudio_aggregate_names = get_aggregate_device_names()

        devices: list[AudioDevice] = []
        in_audio_section = False

        for line in stderr_output.splitlines():
            # AVFoundation 오디오 장치 섹션 시작
            if "AVFoundation audio devices:" in line:
                in_audio_section = True
                continue

            # 비디오 섹션이 나오면 오디오 섹션 종료
            if in_audio_section and "AVFoundation video devices:" in line:
                break

            if not in_audio_section:
                continue

            # 장치 라인 파싱: "[AVFoundation ...] [0] Device Name"
            # 형식: [숫자] 장치이름
            if "] [" in line:
                try:
                    # 마지막 [숫자] 부분 추출
                    bracket_parts = line.split("] [")
                    if len(bracket_parts) >= 2:
                        index_and_name = bracket_parts[-1]
                        # "0] Device Name" 에서 인덱스와 이름 분리
                        idx_str, name = index_and_name.split("] ", 1)
                        idx = int(idx_str.strip())
                        name = name.strip()

                        name_lower = name.lower()
                        is_blackhole = "blackhole" in name_lower

                        # Aggregate Device 판정: CoreAudio 정식 조회 OR 이름 키워드 매칭.
                        # - CoreAudio 조회: coreaudio_device_transport="coreaudio_device_type_aggregate"
                        #   인 장치 → 임의 이름("통합 마이크", "My Combined Audio")도 감지
                        # - 키워드 매칭: "aggregate" 포함 → CoreAudio 조회 실패 시 폴백
                        # 본인 목소리 포함 녹음의 핵심 수단이므로 virtual 에서 제외하고
                        # 별도 플래그로 분리한다.
                        is_aggregate = (name in coreaudio_aggregate_names) or (
                            "aggregate" in name_lower
                        )

                        # 가상 장치 감지 (BlackHole·Aggregate 는 별도 플래그로 처리)
                        virtual_keywords = [
                            "zoom",
                            "virtual",
                            "soundflower",
                            "loopback",
                        ]
                        is_virtual = not is_aggregate and any(
                            kw in name_lower for kw in virtual_keywords
                        )
                        devices.append(
                            AudioDevice(
                                index=idx,
                                name=name,
                                is_blackhole=is_blackhole,
                                is_virtual=is_virtual,
                                is_aggregate=is_aggregate,
                            )
                        )
                except (ValueError, IndexError):
                    continue

        logger.info(f"오디오 장치 감지: {len(devices)}개")
        for dev in devices:
            # 장치 타입 레이블 생성
            label = ""
            if dev.is_aggregate:
                label = " (Aggregate)"
            elif dev.is_blackhole:
                label = " (BlackHole)"
            elif dev.is_virtual:
                label = " (가상 장치)"
            logger.info(f"  [{dev.index}] {dev.name}{label}")

        return devices

    async def _select_audio_device(self) -> AudioDevice:
        """녹음에 사용할 오디오 장치를 선택한다.

        선택 우선순위:
            0단계: config.preferred_device_name 명시 지정 (정확 매칭 → 부분 매칭)
            1단계: Aggregate Device (본인 마이크 + BlackHole 통합, prefer_system_audio 시)
            2단계: BlackHole (Aggregate 없을 때, prefer_system_audio 시)
            3단계: 가상·Aggregate·BlackHole 을 제외한 실제 장치 목록 필터링
            4단계: 마이크 키워드 매칭 (microphone, built-in 등)
            5단계: 실제 장치 중 첫 번째 선택
            6단계: 가상 장치만 있는 경우 경고 후 폴백

        Returns:
            선택된 오디오 장치

        Raises:
            AudioDeviceError: 사용 가능한 오디오 장치가 없을 때
        """
        devices = await self.detect_audio_devices()

        if not devices:
            raise AudioDeviceError("사용 가능한 오디오 입력 장치가 없습니다.")

        # 0단계: 명시적 장치명 지정 — 정확 매칭 우선, 없으면 부분 매칭
        preferred = getattr(self._recording_config, "preferred_device_name", "") or ""
        if preferred:
            pref_lower = preferred.lower()
            for dev in devices:
                if dev.name.lower() == pref_lower:
                    logger.info(f"명시 지정 장치 선택 (정확): [{dev.index}] {dev.name}")
                    return dev
            for dev in devices:
                if pref_lower in dev.name.lower():
                    logger.info(f"명시 지정 장치 선택 (부분): [{dev.index}] {dev.name}")
                    return dev
            logger.warning(f"preferred_device_name='{preferred}' 장치 미발견 → 자동 선택으로 폴백")

        if self._recording_config.prefer_system_audio:
            # 1단계: Aggregate Device 우선 — 본인 목소리 + 시스템 오디오 통합
            for dev in devices:
                if dev.is_aggregate:
                    logger.info(
                        f"Aggregate 장치 선택 (본인 + 시스템 오디오 통합): "
                        f"[{dev.index}] {dev.name}"
                    )
                    return dev

            # 2단계: BlackHole (Aggregate 없을 때 폴백)
            for dev in devices:
                if dev.is_blackhole:
                    logger.info(f"시스템 오디오 장치 선택: [{dev.index}] {dev.name}")
                    return dev

        # 3단계: 가상·Aggregate·BlackHole 제외한 실제 장치 목록
        real_devices = [
            d for d in devices if not d.is_virtual and not d.is_blackhole and not d.is_aggregate
        ]

        # 4단계: 마이크 키워드 매칭
        mic_keywords = ["microphone", "마이크", "built-in", "internal", "macbook"]
        for dev in real_devices:
            if any(kw in dev.name.lower() for kw in mic_keywords):
                logger.info(f"마이크 장치 선택: [{dev.index}] {dev.name}")
                return dev

        # 5단계: 가상 장치 제외 후 첫 번째
        if real_devices:
            selected = real_devices[0]
            logger.info(f"기본 오디오 장치 선택: [{selected.index}] {selected.name}")
            return selected

        # 6단계: 최후 폴백 (가상 장치만 있는 경우)
        selected = devices[0]
        logger.warning(
            f"실제 마이크를 찾을 수 없어 가상 장치를 사용합니다: "
            f"[{selected.index}] {selected.name}"
        )
        return selected

    async def start_recording(
        self,
        meeting_id: str | None = None,
        *,
        observe_manual_zoom_topic: bool = False,
        zoom_meeting: bool = False,
        defer_transient_zoom_error: bool = False,
        retry_failure: CaptureStartError | None = None,
    ) -> None:
        """녹음을 시작한다.

        ffmpeg subprocess를 시작하여 오디오를 recordings_temp에 저장한다.

        Args:
            meeting_id: 회의 식별자 (None이면 타임스탬프로 자동 생성)
            observe_manual_zoom_topic: 시스템 오디오를 포함한 수동 녹음에서 Zoom 주제를 확인한다.

        Raises:
            AlreadyRecordingError: 이미 녹음 중일 때
            AudioDeviceError: 오디오 장치를 사용할 수 없을 때
            FFmpegRecordError: ffmpeg 프로세스 시작 실패 시
        """
        async with self._state_lock:
            if retry_failure is not None and (
                retry_failure.deferred_failure is None
                or retry_failure.generation != self._start_generation
            ):
                raise AlreadyRecordingError(
                    "이미 종료되거나 다른 녹음으로 대체된 시작 요청입니다."
                )
            if self._cleanup_in_progress:
                raise AlreadyRecordingError("녹음기를 정리 중입니다.")
            if self._state != RecordingState.IDLE:
                raise AlreadyRecordingError(f"이미 녹음 중입니다. 현재 상태: {self._state.value}")

            if not self._recording_config.enabled:
                logger.warning("녹음 기능이 비활성화되어 있습니다 (recording.enabled=false)")
                return

            # 녹음 파일 경로 설정
            self._start_generation += 1
            if retry_failure is not None:
                retry_failure.generation = self._start_generation
            if meeting_id is None:
                meeting_id = datetime.now().strftime("meeting_%Y%m%d_%H%M%S")
            self._meeting_id = meeting_id
            self._auto_zoom = zoom_meeting
            self._resume_cancelled = False
            try:
                self._temp_dir.mkdir(parents=True, exist_ok=True)
                capture_id = meeting_id
                paths = (
                    folder / f"{meeting_id}{suffix}.wav"
                    for folder in (self._temp_dir, self._audio_input_dir)
                    for suffix in ("", "_mic", "_system")
                )
                manifest = self._temp_dir / f"{meeting_id}.parts.json"
                if (
                    manifest.exists()
                    or manifest.is_symlink()
                    or any(path.is_symlink() or path.exists() for path in paths)
                ):
                    capture_id = f"{meeting_id}_{uuid.uuid4().hex}"
                # 멀티트랙 vs 싱글트랙 분기
                if self._multi_track:
                    await self._start_multitrack_recording(capture_id)
                elif zoom_meeting and use_zoom_tap(self._recording_config):
                    await self._start_zoom_capture(capture_id)
                else:
                    await self._start_singletrack_recording(capture_id)

                self._state = RecordingState.RECORDING
                if retry_failure is not None:
                    retry_failure.deferred_failure = None
                self._start_time = time.time()
                self._capture_started_at = time.monotonic()
                self._last_recording_error = None
                self._last_stop = None

                # 최대 녹음 시간 가드 시작
                self._max_duration_task = asyncio.create_task(
                    self._max_duration_guard(),
                    name="recording-max-duration",
                )

                # 녹음 시간 브로드캐스트 시작
                self._duration_broadcast_task = asyncio.create_task(
                    self._duration_broadcast_loop(),
                    name="recording-duration-broadcast",
                )

                # WebSocket 이벤트 브로드캐스트
                device_name = (
                    self._current_device.name
                    if self._current_device
                    else ", ".join(d.name for d in self._current_devices.values())
                )
                await self._broadcast_event(
                    "recording_started",
                    {
                        "meeting_id": meeting_id,
                        "device": device_name,
                        "is_multitrack": bool(self._processes),
                        "capture_mode": self._capture_mode(),
                        "min_duration_seconds": self._min_duration,
                    },
                )
                self._capture_watchdog_task = asyncio.create_task(
                    self._capture_watchdog(), name="recording-capture-watchdog"
                )
                if observe_manual_zoom_topic and (
                    self._split_level_meter
                    or (self._current_device and self._current_device.is_blackhole)
                    or "system" in self._current_devices
                ):
                    self._zoom_topic = ZoomTopicObservation()
                    self._manual_zoom_topic_task = asyncio.create_task(
                        self._monitor_manual_zoom_topic(self._zoom_topic), name="manual-zoom-topic"
                    )

                pids = (
                    {k: p.pid for k, p in self._processes.items()}
                    if self._processes
                    else {"single": self._process.pid if self._process else None}
                )
                logger.info(f"녹음 시작 완료: PIDs={pids}")
            except BaseException as exc:
                # start 도중 취소/예외가 발생하면 다음 요청이 IDLE 상태와 고아 없는
                # 프로세스를 보도록 원자적으로 되돌린다.
                failure = None
                if isinstance(exc, CaptureStartError) or (
                    isinstance(exc, AudioDeviceError) and zoom_meeting
                ):
                    failure = self._recording_error_details(
                        meeting_id,
                        self._partial_recording_files(),
                        message=str(exc),
                        phase="startup",
                        stage=exc.stage if isinstance(exc, CaptureStartError) else "startup",
                    )
                    self._record_zoom_failure(failure)
                    if (
                        retry_failure is None
                        and defer_transient_zoom_error
                        and zoom_meeting
                        and isinstance(exc, CaptureStartError)
                        and failure["stage"] == "input_layout"
                        and failure["error_domain"] == "RecapCapture"
                        and failure["error_code"] == 5
                        and failure["exit_code"] == 2
                        and self._native_capture_failure is not None
                        and self._native_capture_failure.frame_time_valid
                        and not failure["partial_files_preserved"]
                        and self._last_meter_at is None
                        and failure["last_input_frame_at"] is None
                    ):
                        exc.deferred_failure = failure
                        exc.generation = self._start_generation
                        failure = None
                elif isinstance(exc, Exception) and retry_failure is not None:
                    failure = retry_failure.deferred_failure
                if failure is not None and retry_failure is not None:
                    failure = dict(
                        failure,
                        error=f"자동으로 한 번 더 시도했지만 녹음이 시작되지 않았습니다. {failure['error']}",
                    )
                    retry_failure.deferred_failure = None
                await self._cleanup_failed_start()
                if failure:
                    self._set_recording_error(failure)
                    if isinstance(exc, CaptureStartError):
                        exc.reported_failure = failure.copy()
                    await self._broadcast_event("recording_error", failure)
                raise

    async def report_deferred_start_failure(self, error: CaptureStartError) -> None:
        """다음 Zoom 활성 표본 없이 끝난 시작 시도의 최초 진단을 한 번만 알린다."""
        async with self._state_lock:
            failure, error.deferred_failure = error.deferred_failure, None
            if failure is None or error.generation != self._start_generation or self.is_recording:
                return
            self._set_recording_error(failure)
            await self._broadcast_event("recording_error", failure)

    async def _drain_pipe(self, stream: asyncio.StreamReader) -> None:
        """ffmpeg stdout/stderr를 EOF까지 계속 읽어 버린다.

        아무도 읽지 않으면 OS 파이프 버퍼(보통 64KB)가 가득 차 ffmpeg의 write()가
        블록되고, 그 상태에서는 stdin 'q'도 처리되지 않아 graceful 종료가 항상
        타임아웃되며 SIGKILL로만 종료된다. 강제 종료 시점에 RIFF data 청크 크기가
        갱신되지 않아 불완전한 WAV 헤더가 남는다.
        """
        try:
            while True:
                chunk = await stream.read(65536)
                # 실제 StreamReader는 bytes를 반환한다. 단위 테스트의 MagicMock/
                # AsyncMock처럼 bytes가 아니면 무한 루프·메모리 폭주를 막기 위해 중단한다.
                if not chunk or not isinstance(chunk, (bytes, bytearray, memoryview)):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # drain은 best-effort 백그라운드 작업이다. 어떤 예외든 녹음 자체를
            # 막으면 안 되므로 로그만 남기고 조용히 끝낸다.
            logger.debug(f"ffmpeg 파이프 drain 중 종료: {e}")

    async def _read_native_capture_failure(self, stream: asyncio.StreamReader) -> None:
        """stderr를 비우며 첫 구조화 진단만 읽는다."""
        try:
            while True:
                try:
                    line = await stream.readline()
                except ValueError:
                    continue  # 스트림 한도를 넘은 줄은 readline에서 소비된다.
                if not isinstance(line, bytes) or not line:
                    return
                failure = _NativeCaptureFailure.from_line(line)
                if failure is not None:
                    self._native_capture_failure = failure
                    self._first_audio_levels.set()
                    await self._drain_pipe(stream)
                    return
        except OSError:
            return

    async def _log_native_capture_failure(self, *, startup: bool = False) -> None:
        """종료 직전에 쓰인 진단을 회수해 생성한 헬퍼의 종료 코드와 함께 기록한다."""
        proc, drain = self._process, self._native_capture_drain
        if proc is None or drain is None:
            return
        if startup and proc.returncode is None:
            # stdout EOF나 오류 행이 프로세스 종료 통지보다 먼저 도착할 수 있다.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=0.25)
        if (startup or isinstance(proc.returncode, int)) and not drain.done():
            # EOF가 늦어져도 오류 알림과 실패 정리가 무기한 대기하지 않는다.
            await asyncio.wait((drain,), timeout=0.25)
        failure = self._native_capture_failure
        stage = "startup" if startup else "capture"
        error_domain, error_code = "unknown", "unknown"
        frame_at = None
        exit_code = proc.returncode
        if failure is not None:
            stage = failure.stage
            error_domain, error_code = failure.error_domain, str(failure.error_code)
            frame_at = failure.last_input_frame_at
        elif isinstance(exit_code, int) and not startup:
            stage = "process_exit"
        frame_time_source = "helper" if frame_at else "unknown"
        if frame_at is None and self._last_meter_at is not None:
            frame_at = datetime.fromtimestamp(self._last_meter_at, UTC).isoformat(
                timespec="milliseconds"
            )
            frame_time_source = "meter_received"
        logger.error(
            f"CoreAudio 녹음 실패 진단: pid={proc.pid}, stage={stage}, "
            f"error_domain={error_domain}, error_code={error_code}, exit_code={exit_code}, "
            f"last_input_frame_at={frame_at or 'unknown'}, frame_time_source={frame_time_source}"
        )

    def _capture_failure_reason(self) -> str | None:
        """종료 요청 전 프로세스 종료와 프레임 단절을 감지한다. 무음은 정상 입력이다."""
        processes = self._processes or ({"recording": self._process} if self._process else {})
        for label, proc in processes.items():
            if proc is not None and isinstance(proc.returncode, int):
                return f"{label}: 정지 요청 전 종료 코드 {proc.returncode}"
        if self._split_level_meter:
            last_frame = max(self._capture_started_at, self._audio_levels_at)
            if self._capture_meter_closed and self._first_frame_at is not None:
                return "분리 녹음 입력 스트림 종료"
            if (
                time.monotonic() - last_frame
                > self._recording_config.capture_stall_timeout_seconds
            ):
                return "분리 녹음 입력 프레임 수신 중단"
        return None

    def _partial_recording_files(self) -> list[Path]:
        """현재 녹음의 임시 파일 경로를 정리 전에 복사한다."""
        if self._zoom_capture is not None:
            return [part.path for part in self._zoom_capture.parts]
        return list(self._current_files.values()) or (
            [self._current_file] if self._current_file is not None else []
        )

    def _remember_recording_error(
        self, meeting_id: str | None, paths: list[Path], *, message: str | None = None
    ) -> dict[str, Any]:
        failure = self._recording_error_details(meeting_id, paths, message=message)
        self._set_recording_error(failure)
        return failure.copy()

    @staticmethod
    def _native_wav_has_pcm(path: Path) -> bool:
        """헤더의 data 길이가 아직 0이어도 실제로 쓰인 PCM 프레임을 확인한다."""
        try:
            with (
                open(
                    path,
                    "rb",
                    opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
                ) as raw,
                wave.open(raw) as wav,
            ):
                return bool(
                    os.fstat(raw.fileno()).st_size - raw.tell()
                    >= wav.getnchannels() * wav.getsampwidth()
                )
        except (OSError, EOFError, wave.Error):
            return False

    def _recording_error_details(
        self,
        meeting_id: str | None,
        paths: list[Path],
        *,
        message: str | None = None,
        phase: str = "capture",
        stage: str | None = None,
    ) -> dict[str, Any]:
        """보관 파일과 실제 오디오를 구분하고 최초 구조화 진단만 노출한다."""
        names: list[str] = []
        has_audio = False
        for path in paths:
            try:
                if not path.is_symlink() and path.is_file():
                    names.append(path.name)
                    if phase == "startup" and not has_audio:
                        has_audio = self._native_wav_has_pcm(path)
            except OSError:
                logger.warning("부분 녹음 파일의 상태를 확인하지 못했습니다.")
        preservation = (
            "부분 파일은 임시 녹음 폴더에 보존했습니다."
            if names
            else "저장된 부분 파일을 확인하지 못했습니다."
        )
        diagnostic = self._native_capture_failure
        exit_code = self._process.returncode if self._process else None
        frame_at = diagnostic.last_input_frame_at if diagnostic else None
        if frame_at is None and self._last_meter_at is not None:
            frame_at = datetime.fromtimestamp(self._last_meter_at, UTC).isoformat(
                timespec="milliseconds"
            )
        return {
            "meeting_id": meeting_id,
            "code": "capture_failed",
            "error": message
            or f"녹음을 정상적으로 완료하지 못했습니다. {preservation} 전사는 시작하지 않았습니다.",
            "occurred_at": datetime.now().isoformat(),
            "acknowledged": False,
            "partial_files_preserved": bool(names),
            "partial_file_names": names,
            "phase": phase,
            "stage": diagnostic.stage if diagnostic else stage,
            "error_domain": diagnostic.error_domain if diagnostic else None,
            "error_code": diagnostic.error_code if diagnostic else None,
            "exit_code": exit_code if type(exit_code) is int else None,
            "last_input_frame_at": frame_at,
            "partial_audio_detected": has_audio if phase == "startup" else None,
            "gaps": list(self._zoom_capture.gaps) if self._zoom_capture else [],
        }

    def _set_recording_error(self, failure: dict[str, Any]) -> None:
        self._last_recording_error = failure.copy()
        if self._capture_failure_callback is not None:
            try:
                self._capture_failure_callback()
            except Exception:
                logger.exception("녹음 실패 알림 콜백 오류")

    def acknowledge_recording_error(self, meeting_id: str | None, occurred_at: str) -> bool:
        """사용자가 실제로 본 오류에만 확인을 표시하고 부분 파일과 오류 상세를 보존한다."""
        failure = self._last_recording_error
        if not failure or (failure.get("meeting_id"), failure.get("occurred_at")) != (
            meeting_id,
            occurred_at,
        ):
            return False
        failure["acknowledged"] = True
        return True

    async def _capture_watchdog(self) -> None:
        """캡처 장애를 사용자 정지 없이 알리고 부분 파일과 실패 상태를 보존한다."""
        while True:
            await asyncio.sleep(0.25)
            async with self._state_lock:
                if self._state != RecordingState.RECORDING:
                    return
                reason = self._capture_failure_reason()
                if reason is None:
                    continue
                logger.error(f"녹음 도중 캡처 실패: {reason}")
                resumed = False
                try:
                    resumed = await self._resume_zoom_capture()
                finally:
                    if not resumed:
                        self._state = RecordingState.STOPPING
                        self._capture_watchdog_task = None
                        await self._await_critical_cleanup(
                            self._abort_capture_locked(_from_guard=False)
                        )
                if not resumed:
                    return

    def _record_zoom_failure(self, failure: dict[str, Any]) -> None:
        if self._zoom_capture is not None:
            try:
                self._zoom_capture.record_failure(failure)
            except (OSError, ValueError):
                logger.warning("녹음 중단 기록을 갱신하지 못했습니다. 원본은 보존합니다.")

    async def _same_zoom_session(self, session: ZoomTopicObservation) -> bool:
        if (
            self._resume_cancelled
            or self._cleanup_in_progress
            or self._zoom_recovery_check is None
        ):
            return False
        self._resume_probe = asyncio.ensure_future(self._zoom_recovery_check(session))
        try:
            allowed = await asyncio.wait_for(self._resume_probe, timeout=6)
        except asyncio.CancelledError:
            if self._resume_cancelled:
                return False
            raise
        finally:
            self._resume_probe = None
        return allowed and not self._resume_cancelled and not self._cleanup_in_progress

    def _may_restart_helper(self) -> bool:
        failure = self._native_capture_failure
        if failure is None:
            return self._capture_start_error is None
        if failure.stage not in {"input_layout", "input_queue", "audio_convert", "writer_queue"}:
            return False
        if failure.error_domain == "RecapCapture":
            return failure.error_code in {3, 4, 5, 7}
        return (
            failure.error_domain == "NSOSStatusErrorDomain"
            and failure.error_code in _RECOVERABLE_AUDIO_STATUS
        )

    async def _resume_zoom_capture(self) -> bool:
        """같은 자동 회의에서만 새 파일을 열고 첫 프레임 이후 소유권을 다시 확인한다."""
        recording, session, proc = self._zoom_capture, self._zoom_topic, self._process
        if (
            not self._auto_zoom
            or not recording
            or session is None
            or not proc
            or self._zoom_recovery_check is None
            or self._resume_cancelled
            or len(recording.parts) >= 3
        ):
            return False
        try:
            stalled = proc.returncode is None
            if stalled:
                self._recovering = True
                # 정지 가능한 헬퍼에는 헤더 마감을 요청한다. 무음 프레임은 이 경로에 오지 않는다.
                with contextlib.suppress(FFmpegRecordError):
                    await self._terminate_one_ffmpeg(proc, "interrupted")
            if proc.returncode is None:
                return False
            await self._log_native_capture_failure()
            if not self._may_restart_helper():
                return False
            self._recovering = True
            self._interrupted_failure = self._recording_error_details(
                self._meeting_id,
                self._partial_recording_files(),
                stage="frame_stall" if stalled else "process_exit",
            )
            recording.record_failure(self._interrupted_failure)
            self._process = None
            await self._release_capture_pipes()
            self._audio_levels = None
            await self._broadcast_event("recording_duration", self._live_status())
            if not await self._same_zoom_session(session):
                return False
            output = recording.prepare_next()
            await self._open_zoom_capture(output)
            if not await self._same_zoom_session(session):
                return False
            if (
                self._capture_failure_reason()
                or self._native_capture_failure
                or self._capture_meter_closed
            ):
                return False
            assert self._first_frame_at is not None
            recording.confirm(self._first_frame_at, self._sample_rate)
            self._recovering = False
            self._interrupted_failure = None
            await self._broadcast_event("recording_duration", self._live_status())
            logger.info("같은 Zoom 회의의 녹음을 새 구간에서 재개했습니다.")
            return True
        except Exception as exc:
            if isinstance(exc, CaptureStartError) and self._interrupted_failure is not None:
                self._interrupted_failure["resume_stage"] = exc.stage
                self._interrupted_failure["resume_message"] = str(exc)
            logger.warning("Zoom 녹음을 재개하지 못했습니다 (%s).", type(exc).__name__)
            return False

    async def _abort_capture_locked(self, *, _from_guard: bool) -> None:
        """실패를 먼저 알리고 남은 프로세스도 q로 마감하되 모든 원본을 보존한다."""
        if self._process and self._process.returncode is not None and self._native_capture_drain:
            await asyncio.wait((self._native_capture_drain,), timeout=0.25)
        failure = self._recording_error_details(
            self._meeting_id,
            self._partial_recording_files(),
            stage=(self._interrupted_failure or {}).get("resume_stage"),
        )
        self._record_zoom_failure(failure)
        if self._interrupted_failure is not None:
            notice = (
                "자동 재개를 취소했습니다."
                if self._resume_cancelled
                else "자동으로 녹음을 재개하지 못했습니다."
            )
            if not self._resume_cancelled and self._interrupted_failure.get("resume_message"):
                notice += f" {self._interrupted_failure['resume_message']}"
            failure["error"] = f"{notice} {failure['error']}"
            for key in (
                "stage",
                "error_domain",
                "error_code",
                "exit_code",
                "last_input_frame_at",
                "occurred_at",
            ):
                failure[key] = self._interrupted_failure[key]
        self._set_recording_error(failure)
        try:
            await self._cancel_background_tasks(_from_guard=_from_guard)
            # 종료 대기가 길어져도 오류와 타이머 정지는 즉시 알린다.
            await self._broadcast_event("recording_error", failure)
            processes = list(self._processes.items()) or (
                [("recording", self._process)] if self._process else []
            )
            for label, proc in processes:
                try:
                    await self._terminate_one_ffmpeg(proc, label)
                except FFmpegRecordError:
                    pass  # 실패 원본은 후처리·삭제·완료 콜백 없이 보존한다.
        finally:
            try:
                # 프레임 단절로 정리할 때도 종료 중 늦게 전달된 최초 진단을 회수한다.
                await self._log_native_capture_failure()
            finally:
                try:
                    await self._cleanup_recording_processes()
                finally:
                    await self._reset_recording_state()

    async def _read_audio_levels(
        self, stream: asyncio.StreamReader, *, require_frame: bool = False
    ) -> None:
        """녹음기의 채널별 숫자만 읽고 최신 프레임을 메모리에 둔다."""
        meters = {
            b"lavfi.astats.1.RMS_level": "mic_dbfs",
            b"lavfi.astats.2.RMS_level": "system_dbfs",
        }
        frame: dict[str, float] = {}
        valid_frame = not require_frame
        frame_number = 0
        try:
            while line := await stream.readline():
                key, _, value = line.strip().partition(b"=")
                if key == b"capture-error" and self._capture_start_error is None:
                    self._capture_start_error = _CAPTURE_START_MESSAGES.get(
                        value, "Core Audio가 녹음 입력을 시작하지 못했습니다."
                    )
                    self._first_audio_levels.set()
                if key.startswith(b"frame:"):
                    frame.clear()
                    count = key[6:]
                    frame_number = int(count) if len(count) <= 10 and count.isdigit() else 0
                    valid_frame = not require_frame or 0 < frame_number <= 2**32 - 1
                if not valid_frame or key not in meters:
                    continue
                try:
                    level = float(value)
                except ValueError:
                    continue
                if math.isfinite(level) or level == -math.inf:
                    frame[meters[key]] = round(min(0.0, max(-90.0, level)), 1)
                if len(frame) == len(meters):
                    self._audio_levels = frame.copy()
                    self._audio_levels_at = time.monotonic()
                    self._last_meter_at = time.time()
                    if require_frame and self._first_frame_at is None:
                        self._first_frame_at = (
                            self._audio_levels_at - frame_number / self._sample_rate
                        )
                    self._channel_activity.observe(
                        self._audio_levels_at, frame["mic_dbfs"], frame["system_dbfs"]
                    )
                    self._first_audio_levels.set()
        except (ValueError, OSError):
            await self._drain_pipe(stream)
        finally:
            self._capture_meter_closed = True
            self._first_audio_levels.set()

    def _recent_audio_levels(self) -> dict[str, float] | None:
        """정지했거나 수신이 끊긴 미터의 오래된 값은 반환하지 않는다."""
        if self.is_recording and time.monotonic() - self._audio_levels_at <= 2:
            return self._audio_levels
        return None

    def _start_pipe_drain(
        self,
        proc: asyncio.subprocess.Process,
        *,
        split_meter: bool = False,
        native_capture: bool = False,
    ) -> None:
        """프로세스의 stdout/stderr를 백그라운드에서 drain하기 시작한다."""
        if proc.stdout is not None:
            read = (
                self._read_audio_levels(proc.stdout, require_frame=native_capture)
                if split_meter
                else self._drain_pipe(proc.stdout)
            )
            self._pipe_drain_tasks.append(asyncio.create_task(read))
        if proc.stderr is not None:
            if native_capture:
                self._native_capture_drain = asyncio.create_task(
                    self._read_native_capture_failure(proc.stderr)
                )
                self._pipe_drain_tasks.append(self._native_capture_drain)
            else:
                self._pipe_drain_tasks.append(asyncio.create_task(self._drain_pipe(proc.stderr)))

    async def _start_singletrack_recording(self, meeting_id: str) -> None:
        """싱글트랙 녹음을 시작한다 (기존 로직).

        Args:
            meeting_id: 회의 식별자
        """
        if use_zoom_tap(self._recording_config):
            checker = ZoomAudioActivityChecker(self._config.zoom.process_name)
            if await checker.is_active():
                await self._start_zoom_capture(meeting_id)
                return
        device = await self._select_audio_device()
        self._current_device = device

        output_file = self._temp_dir / f"{meeting_id}.wav"
        self._current_file = output_file

        cmd = [
            "ffmpeg",
            "-n",
            "-f",
            "avfoundation",
            "-i",
            f":{device.index}",
        ]

        mic_channel = None
        native_capture = False
        if device.is_aggregate and self._recording_config.separate_mic_track:
            checker = ZoomAudioActivityChecker(self._config.zoom.process_name)
            mic_channel = await checker.aggregate_mic_channel(device.name)
            if mic_channel is None:
                logger.warning(
                    f"Aggregate의 마이크/BlackHole 구성을 확인하지 못했습니다: {device.name}"
                )
            elif self._recording_config.split_track_processing.native_capture:
                cmd = checker.split_recording_command(device.name, output_file, self._sample_rate)
                native_capture = True

        # Aggregate Device 3채널 다운믹스 보정:
        # 기본 -ac 1 평균화는 마이크(c0) 를 1/3 로 희석해 본인 목소리가 약 10dB 저하된다.
        # aggregate_mic_boost=True 이면 pan 필터로 c0 비중을 2배 (0.5) 로 유지하고
        # BlackHole 좌/우 (c1,c2) 를 각 0.25 로 낮춰 합계 1.0 로 클리핑을 피하면서
        # 마이크 채널만 상대적으로 보호한다.
        if native_capture:
            logger.info("Aggregate 분리 녹음 (CoreAudio): 마이크(L), 시스템 오디오(R)")
        elif mic_channel is not None:
            rx_left, rx_right = (1, 2) if mic_channel == 0 else (0, 1)
            # channelmap이 누락된 입력 채널을 검출한다. pan만 쓰면 없는 채널이
            # 무음으로 채워져 잘못된 위치를 정상 분리 녹음으로 저장할 수 있다.
            filter_spec = (
                "channelmap=map=0|1|2:channel_layout=3.0,"
                f"pan=stereo|c0=c{mic_channel}|c1=0.5*c{rx_left}+0.5*c{rx_right},"
                f"aresample={self._sample_rate},asetnsamples=n={self._sample_rate // 4}:p=0,"
                "astats=metadata=1:reset=1:measure_perchannel=RMS_level:measure_overall=none,"
                r"ametadata=print:file='pipe\:1':direct=1"
            )
            cmd += ["-af", filter_spec, "-metadata", f"comment={RECORDING_TRACK_COMMENT}"]
            logger.info("Aggregate 분리 녹음: 마이크(L), 시스템 오디오(R)")
        elif device.is_aggregate and self._recording_config.aggregate_mic_boost:
            cmd += ["-af", "pan=mono|c0=0.5*c0+0.25*c1+0.25*c2"]
            logger.info("Aggregate 마이크 보정 필터 적용: pan=mono|c0=0.5*c0+0.25*c1+0.25*c2")
        else:
            cmd += ["-ac", str(self._channels)]

        if not native_capture:
            cmd += ["-acodec", "pcm_s16le", "-ar", str(self._sample_rate), str(output_file)]

        logger.info(
            f"싱글트랙 녹음 시작: meeting_id={meeting_id}, "
            f"장치=[{device.index}] {device.name}, "
            f"출력={output_file}"
        )

        await self._launch_capture(cmd, mic_channel is not None, native_capture)

    async def _start_zoom_capture(self, meeting_id: str) -> None:
        """출력 장치와 독립된 Zoom 탭을 녹음 세션 전체에서 유지한다."""
        output = self._temp_dir / f"{meeting_id}.wav"
        try:
            self._zoom_capture = ZoomCaptureSession(output)
        except (OSError, ValueError) as exc:
            raise CaptureStartError(
                "녹음 구간 기록을 만들지 못했습니다. 저장 공간과 폴더 권한을 확인해 주세요.",
                "wav_write",
            ) from exc
        await self._open_zoom_capture(output)
        assert self._first_frame_at is not None
        self._zoom_capture.confirm(self._first_frame_at, self._sample_rate)

    async def _open_zoom_capture(self, output: Path) -> None:
        checker = ZoomAudioActivityChecker(self._config.zoom.process_name)
        try:
            cmd = await checker.tap_command(output, self._sample_rate)
        except (ZoomActivityError, OSError) as exc:
            raise CaptureStartError(
                "Recap의 Zoom 오디오 모듈을 준비할 수 없습니다.", "helper_prepare"
            ) from exc
        self._current_device = AudioDevice(-1, "마이크 + Zoom (Core Audio Tap)", is_aggregate=True)
        self._current_file = output
        timeout = self._recording_config.permission_wait_seconds
        if self._recovering:
            if self._resume_cancelled:
                raise CaptureStartError("녹음 재개를 취소했습니다.", "startup")
            timeout = min(10, timeout)
        await self._launch_capture(cmd, True, True, timeout)
        if self._zoom_capture is not None:
            self._zoom_capture.remember_file(output)

    async def _launch_capture(
        self, cmd: list[str], split_meter: bool, native_capture: bool, timeout: float = 4.0
    ) -> None:
        """첫 입력 프레임을 확인한 뒤에만 네이티브 녹음 시작을 알린다."""
        try:
            self._first_audio_levels.clear()
            self._audio_levels = None
            self._capture_start_error = None
            self._capture_meter_closed = False
            self._first_frame_at = None
            self._channel_activity = ChannelActivity()
            self._process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._split_level_meter = split_meter
            self._start_pipe_drain(
                self._process, split_meter=split_meter, native_capture=native_capture
            )
        except FileNotFoundError as e:
            if native_capture:
                raise CaptureStartError(
                    "CoreAudio 분리 녹음 실행 파일을 찾을 수 없습니다.", "helper_launch"
                ) from e
            raise FFmpegRecordError(
                "ffmpeg가 설치되어 있지 않습니다. 'brew install ffmpeg'로 설치하세요."
            ) from e
        except OSError as e:
            if native_capture:
                raise CaptureStartError(
                    "Core Audio 녹음 모듈을 실행하지 못했습니다.", "helper_launch"
                ) from e
            raise FFmpegRecordError(f"녹음 프로세스 시작 실패: {e}") from e
        if native_capture:
            try:
                await asyncio.wait_for(self._first_audio_levels.wait(), timeout=timeout)
            except TimeoutError as e:
                await self._log_native_capture_failure(startup=True)
                raise self._native_start_error("first_frame_wait") from e
            if (
                self._audio_levels is None
                or self._process.returncode is not None
                or self._native_capture_failure is not None
                or self._capture_start_error
                or self._capture_meter_closed
            ):
                await self._log_native_capture_failure(startup=True)
                raise self._native_start_error("startup")
            if self._current_file is None or not self._native_wav_has_pcm(self._current_file):
                raise CaptureStartError(
                    "입력 미터는 수신했지만 녹음 파일에서 첫 오디오 프레임을 확인하지 못했습니다.",
                    "wav_write",
                )

    def _native_start_error(self, stage: str) -> CaptureStartError:
        failure = self._native_capture_failure
        message = self._capture_start_error
        if failure is not None:
            stage = failure.stage
            if failure.error_domain == "RecapCapture":
                message = _CAPTURE_START_MESSAGES.get(
                    _CAPTURE_PROBLEMS.get(failure.error_code, b""), message
                )
            if stage in {"wav_write", "wav_finalize"}:
                message = "녹음 파일을 저장하지 못했습니다. 저장 공간과 녹음 폴더의 쓰기 권한을 확인해 주세요."
        if message is None:
            message = (
                "제한 시간 안에 첫 입력 프레임을 받지 못했습니다. Mac의 입력 장치와 녹음 권한을 확인해 주세요."
                if stage == "first_frame_wait"
                else "Core Audio 녹음기가 첫 입력을 받기 전에 종료됐습니다."
            )
        return CaptureStartError(message, stage)

    async def _select_devices_multitrack(self) -> dict[str, AudioDevice]:
        """멀티트랙 녹음용 장치를 선택한다.

        BlackHole(시스템 오디오) + 마이크를 동시에 반환한다.
        BlackHole이 없으면 마이크만 반환 (싱글트랙 폴백).

        Returns:
            {"system": BlackHole장치, "mic": 마이크장치} 또는 {"mic": 마이크장치}
        """
        devices = await self.detect_audio_devices()
        if not devices:
            raise AudioDeviceError("사용 가능한 오디오 입력 장치가 없습니다.")

        result: dict[str, AudioDevice] = {}
        blackhole = None
        mic = None

        # multi_track 경로는 BlackHole 과 물리 마이크를 각각 따로 녹음한다.
        # Aggregate Device 는 본인 마이크 + BlackHole 을 이미 합성한 장치이므로
        # mic 후보에서 제외한다 — 그렇지 않으면 Aggregate 가 "mic" 로 잡히면서
        # system 채널과 겹쳐 이중 녹음이 된다.
        for dev in devices:
            if dev.is_aggregate or dev.is_virtual:
                continue
            if dev.is_blackhole and blackhole is None:
                blackhole = dev
            elif not dev.is_blackhole and mic is None:
                mic = dev

        if blackhole is not None and mic is not None:
            result["system"] = blackhole
            result["mic"] = mic
            logger.info(
                f"멀티트랙 장치 선택: system=[{blackhole.index}] {blackhole.name}, "
                f"mic=[{mic.index}] {mic.name}"
            )
        elif mic is not None:
            result["mic"] = mic
            logger.warning(f"BlackHole 미감지, 마이크만 사용: [{mic.index}] {mic.name}")
        elif blackhole is not None:
            result["system"] = blackhole
            logger.warning(
                f"마이크 미감지, BlackHole만 사용: [{blackhole.index}] {blackhole.name}"
            )
        else:
            raise AudioDeviceError("사용 가능한 오디오 입력 장치가 없습니다.")

        return result

    async def _start_multitrack_recording(self, meeting_id: str) -> None:
        """멀티트랙 녹음을 시작한다 (BlackHole + 마이크 동시).

        Args:
            meeting_id: 회의 식별자

        Raises:
            FFmpegRecordError: ffmpeg 프로세스 시작 실패 시
        """
        selected = await self._select_devices_multitrack()
        self._current_devices = selected

        # BlackHole 하나만이면 싱글트랙으로 폴백
        if len(selected) == 1:
            track_name = next(iter(selected))
            device = selected[track_name]
            logger.info(f"멀티트랙 장치 1개만 감지, 싱글트랙으로 폴백: {track_name}")
            self._current_device = device
            output_file = self._temp_dir / f"{meeting_id}.wav"
            self._current_file = output_file
            cmd = [
                "ffmpeg",
                "-n",
                "-f",
                "avfoundation",
                "-i",
                f":{device.index}",
                "-acodec",
                "pcm_s16le",
                "-ar",
                str(self._sample_rate),
                "-ac",
                str(self._channels),
                str(output_file),
            ]
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                self._start_pipe_drain(self._process)
            except FileNotFoundError as e:
                raise FFmpegRecordError("ffmpeg가 설치되어 있지 않습니다.") from e
            except OSError as e:
                raise FFmpegRecordError(f"ffmpeg 프로세스 시작 실패: {e}") from e
            return

        # 2개 이상 → 각 트랙별 ffmpeg 프로세스 시작
        for track_name, device in selected.items():
            suffix = "_system" if track_name == "system" else "_mic"
            output_file = self._temp_dir / f"{meeting_id}{suffix}.wav"
            self._current_files[track_name] = output_file

            cmd = [
                "ffmpeg",
                "-n",
                "-f",
                "avfoundation",
                "-i",
                f":{device.index}",
                "-acodec",
                "pcm_s16le",
                "-ar",
                str(self._sample_rate),
                "-ac",
                str(self._channels),
                str(output_file),
            ]

            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                self._start_pipe_drain(proc)
                self._processes[track_name] = proc
                logger.info(
                    f"멀티트랙 녹음 시작: {track_name}=[{device.index}] {device.name}, "
                    f"PID={proc.pid}, 출력={output_file}"
                )
            except (FileNotFoundError, OSError) as e:
                # 이미 시작된 프로세스 정리
                await self._cleanup_multitrack_processes()
                raise FFmpegRecordError(
                    f"멀티트랙 ffmpeg 프로세스 시작 실패 ({track_name}): {e}"
                ) from e

    def _build_multitrack_paths(self, meeting_id: str) -> dict[str, Path]:
        """멀티트랙 녹음 파일 경로를 생성한다.

        Args:
            meeting_id: 회의 식별자

        Returns:
            {"system": Path, "mic": Path} 형식의 경로 딕셔너리
        """
        return {
            "system": self._temp_dir / f"{meeting_id}_system.wav",
            "mic": self._temp_dir / f"{meeting_id}_mic.wav",
        }

    async def stop_recording(
        self,
        *,
        _from_guard: bool = False,
        zoom_session: ZoomTopicObservation | None = None,
    ) -> RecordingResult | None:
        """녹음을 정지하고 파일을 audio_input으로 이동한다.

        ffmpeg에 'q' 명령을 보내 정상 종료한다.
        타임아웃 시 SIGTERM으로 강제 종료한다.

        Args:
            _from_guard: _max_duration_guard에서 호출 시 True (내부 전용)
            zoom_session: Zoom 종료 이벤트가 시작했던 녹음에만 정지를 적용한다.

        Returns:
            저장된 녹음 결과 또는 저장할 오디오가 없으면 None

        Raises:
            FFmpegRecordError: ffmpeg 종료 처리 실패 시
        """
        result, _ = await self.stop_recording_with_outcome(
            _from_guard=_from_guard, zoom_session=zoom_session
        )
        return result

    async def stop_recording_with_outcome(
        self,
        *,
        _from_guard: bool = False,
        zoom_session: ZoomTopicObservation | None = None,
        expected_meeting_id: str | None = None,
    ) -> tuple[RecordingResult | None, dict[str, Any] | None]:
        """요청한 녹음만 종료하고 같은 시점에 확정한 저장 결과를 반환한다."""
        if zoom_session is not None and self._zoom_topic is not zoom_session:
            return None, None
        if expected_meeting_id and self._meeting_id and expected_meeting_id != self._meeting_id:
            return None, None
        self.cancel_capture_resume(expected_meeting_id)
        stop = self._finish_recording_stop(_from_guard, zoom_session, expected_meeting_id)
        if not _from_guard and self._zoom_capture and len(self._zoom_capture.parts) > 1:
            # 이미 병합을 시작한 요청이 취소돼도 저장 결과와 완료 알림을 함께 확정한다.
            from core.nightly_window import finish_started_write

            return await finish_started_write(stop)
        return await stop

    async def _finish_recording_stop(
        self,
        _from_guard: bool,
        zoom_session: ZoomTopicObservation | None,
        expected_meeting_id: str | None,
    ) -> tuple[RecordingResult | None, dict[str, Any] | None]:
        async with self._state_lock:
            if zoom_session is not None and self._zoom_topic is not zoom_session:
                return None, None
            meeting_id = self._meeting_id
            if expected_meeting_id and meeting_id and expected_meeting_id != meeting_id:
                return None, None
            if self._state == RecordingState.IDLE and self._last_recording_error is not None:
                if (
                    expected_meeting_id
                    and expected_meeting_id != self._last_recording_error["meeting_id"]
                ):
                    return None, None
                raise RecordingInterruptedError(self._last_recording_error)
            if self._state != RecordingState.RECORDING:
                previous = self._last_stop
                if previous and (
                    not expected_meeting_id or previous["meeting_id"] == expected_meeting_id
                ):
                    return None, previous
                return None, None
            self._stop_reason = ""
            expected_files = len(self._current_files) if self._processes else 1
            partial_paths = self._partial_recording_files()
            try:
                result = await self._stop_recording_locked(_from_guard=_from_guard)
            except FFmpegRecordError as exc:
                logger.error(f"녹음 종료 실패: {exc}")
                # 정상 종료 경로에서 실패한 경우도 abort에서 한 번만 알린다.
                if self._last_recording_error is None:
                    failure = self._remember_recording_error(meeting_id, partial_paths)
                    await self._broadcast_event("recording_error", failure)
                raise
            paths: list[Path] = []
            if result is not None:
                paths = (
                    list(result.file_paths.values()) if result.file_paths else [result.file_path]
                )
            outcome = {
                "meeting_id": meeting_id,
                "ended_at": result.ended_at if result else datetime.now().isoformat(),
                "saved": bool(paths),
                "discarded": not paths,
                "short_recording": bool(result and result.short_recording),
                "low_signal": bool(result and result.low_signal),
                "reason": self._stop_reason,
                "files": [path.name for path in paths],
                "expected_files": expected_files,
                "gaps": result.gaps if result else [],
            }
            self._last_stop = outcome

        # 콜백은 외부 코드이므로 상태 lock 밖에서 호출한다. 콜백이 다음 녹음을
        # 시작해도 re-entrant lock 대기로 멈추지 않아야 한다.
        await self._notify_recording_stopped(result, outcome)
        return result, outcome

    async def _stop_recording_locked(
        self,
        *,
        _from_guard: bool,
    ) -> RecordingResult | None:
        """상태 lock을 보유한 채 녹음을 정지한다."""
        self._state = RecordingState.STOPPING
        terminated_cleanly = False
        reason = None
        try:
            # watcher보다 stop이 lock을 먼저 얻어도 이미 실패한 캡처를 게시하지 않는다.
            reason = self._capture_failure_reason()
            await self._cancel_background_tasks(_from_guard=_from_guard)
            if reason is not None:
                raise FFmpegRecordError(f"녹음 중 캡처가 중단됐습니다 ({reason}).")

            # 멀티트랙 vs 싱글트랙 종료 분기
            if self._processes:
                result = await self._terminate_multitrack()
            else:
                result = await self._terminate_ffmpeg()
            terminated_cleanly = True

            return result
        except (OSError, FFmpegRecordError) as exc:
            await self._await_critical_cleanup(self._abort_capture_locked(_from_guard=_from_guard))
            terminated_cleanly = True  # 실패 정리가 이미 모든 프로세스를 회수했다.
            if reason is not None and self._last_recording_error is not None:
                raise RecordingInterruptedError(self._last_recording_error) from exc
            if isinstance(exc, OSError):
                raise FFmpegRecordError("녹음 파일을 저장하지 못했습니다.") from exc
            raise
        finally:
            # 종료 중 예외/취소가 나도 STOPPING 상태와 ffmpeg 참조를 남기지 않는다.
            try:
                if not terminated_cleanly:
                    await self._await_critical_cleanup(self._cleanup_recording_processes())
            finally:
                await self._reset_recording_state()

    async def _notify_recording_stopped(
        self,
        result: RecordingResult | None,
        outcome: dict[str, Any],
    ) -> None:
        """상태 전이가 끝난 뒤 완료 콜백과 WebSocket 이벤트를 전달한다."""
        if result is not None:
            await self._broadcast_event(
                "recording_stopped",
                {
                    **outcome,
                    "duration_seconds": result.duration_seconds,
                    "file_path": str(result.file_path),
                    "audio_device": result.audio_device,
                    "is_multitrack": result.is_multitrack,
                },
            )
            # 완료 콜백은 다음 녹음을 시작할 수 있다. stopped 이벤트를 먼저
            # 전달해야 새 recording_started 뒤에 이전 회의의 stopped 이벤트가
            # 도착해 UI가 새 녹음을 숨기는 역전이 생기지 않는다.
            if not result.short_recording and not result.low_signal:
                await self._fire_callbacks(result)
            return

        await self._broadcast_event("recording_stopped", outcome)

    async def _cancel_background_tasks(self, *, _from_guard: bool) -> None:
        """녹음 가드와 경과시간 브로드캐스트 태스크를 종료한다."""
        topic_task, self._manual_zoom_topic_task = self._manual_zoom_topic_task, None
        if topic_task is not None:
            topic_task.cancel()
            await asyncio.gather(topic_task, return_exceptions=True)
        watchdog, self._capture_watchdog_task = self._capture_watchdog_task, None
        if watchdog is not None and watchdog is not asyncio.current_task():
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        # 가드 태스크 취소 (_from_guard=True이면 자기 자신이므로 건너뜀)
        if not _from_guard and self._max_duration_task is not None:
            self._max_duration_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._max_duration_task
        self._max_duration_task = None

        # 브로드캐스트 태스크 취소
        if self._duration_broadcast_task is not None:
            self._duration_broadcast_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._duration_broadcast_task
        self._duration_broadcast_task = None
        self._split_level_meter = False
        self._audio_levels = None
        self._audio_levels_at = 0.0

    async def _await_critical_cleanup(self, cleanup: Coroutine[Any, Any, None]) -> None:
        """취소가 중첩돼도 subprocess 정리가 끝날 때까지 기다린다.

        녹음 시작/정지 요청은 HTTP 연결 종료와 앱 종료에서 연속 취소될 수 있다.
        첫 취소 뒤 cleanup을 다시 취소하면 ffmpeg 참조와 STOPPING 상태만 남고
        실제 프로세스가 고아가 될 수 있으므로, 내부 task는 shield로 보호한다.
        cleanup 완료 뒤에는 원래 취소를 다시 전파한다.
        """
        cleanup_task = asyncio.create_task(cleanup)
        cancellation_requested = False

        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancellation_requested = True

        try:
            cleanup_task.result()
        except BaseException:
            if cancellation_requested:
                raise asyncio.CancelledError from None
            raise

        if cancellation_requested:
            raise asyncio.CancelledError

    async def _cleanup_failed_start(self) -> None:
        """시작 중단 뒤 ffmpeg와 상태 참조를 정리한다."""

        async def cleanup() -> None:
            try:
                await self._cancel_background_tasks(_from_guard=False)
                await self._cleanup_recording_processes()
            finally:
                await self._reset_recording_state()

        await self._await_critical_cleanup(cleanup())

    async def _cleanup_recording_processes(self) -> None:
        """싱글/멀티트랙 ffmpeg 프로세스가 남지 않도록 정리한다."""
        if self._processes:
            await self._cleanup_multitrack_processes()
        await self._kill_orphan_process()

    async def _reset_recording_state(self) -> None:
        """다음 녹음 요청을 위한 상태 참조를 IDLE로 초기화한다."""
        self._state = RecordingState.IDLE
        self._process = None
        self._current_file = None
        self._start_time = None
        self._current_device = None
        self._meeting_id = None
        self._zoom_topic = None
        self._max_duration_task = None
        self._duration_broadcast_task = None
        self._capture_started_at = 0.0
        self._processes.clear()
        self._current_files.clear()
        self._current_devices.clear()
        if self._zoom_capture is not None:
            self._zoom_capture.close()
            self._zoom_capture = None
        self._recovering = False
        self._interrupted_failure = None
        self._auto_zoom = False
        await self._release_capture_pipes()

    async def _release_capture_pipes(self) -> None:
        # 프로세스 종료로 파이프는 이미 EOF에 도달했거나 곧 도달하므로 drain
        # 태스크는 자연 종료되지만, 남아있는 태스크는 명시적으로 취소하고 기다린다.
        drain_tasks, self._pipe_drain_tasks = self._pipe_drain_tasks, []
        for task in drain_tasks:
            if not task.done():
                task.cancel()
        if drain_tasks:
            await asyncio.gather(*drain_tasks, return_exceptions=True)
        self._native_capture_drain = None
        self._native_capture_failure = None
        self._last_meter_at = None

    def _is_short_recording(self, elapsed: float, paths: list[Path]) -> bool:
        """장치 준비 지연으로 실제 PCM이 짧은 녹음도 전사 없이 보관한다."""
        if elapsed < self._min_duration:
            return True
        durations = []
        for path in paths:
            try:
                with wave.open(str(path), "rb") as wav:
                    durations.append(wav.getnframes() / wav.getframerate())
            except (OSError, EOFError, wave.Error, ZeroDivisionError):
                continue  # 나머지 검사와 저장 오류 처리는 기존 경로에서 수행한다.
        return bool(durations) and max(durations) < self._min_duration

    def _publish_recording(self, source: Path, *, short: bool) -> Path:
        """짧은 녹음은 보관 전용 폴더에, 나머지는 감시되는 입력 폴더에 게시한다."""
        if short:
            recorded_at = datetime.fromtimestamp(self._start_time or time.time(), UTC)
            try:
                return preserve_short_recording(
                    source, self._config.paths.short_recordings_dir, recorded_at
                )
            except QuarantineError as exc:
                raise OSError("짧은 녹음 원본을 보관 폴더로 옮기지 못했습니다") from exc
        self._audio_input_dir.mkdir(parents=True, exist_ok=True)
        dest = self._audio_input_dir / source.name
        self._save_zoom_topic(source, dest)
        shutil.move(str(source), str(dest))
        return dest

    async def _terminate_ffmpeg(self) -> RecordingResult | None:
        """ffmpeg 프로세스를 종료하고 녹음 결과를 반환한다.

        Returns:
            저장된 녹음 결과 또는 저장할 오디오가 없으면 None

        Raises:
            FFmpegRecordError: 프로세스 종료 실패 시
        """
        if self._process is None or self._current_file is None:
            raise FFmpegRecordError("녹음 프로세스 또는 출력 파일을 확인할 수 없습니다.")

        duration = self.current_duration
        ended_at = datetime.now().isoformat()
        started_at = ""
        if self._start_time is not None:
            started_at = datetime.fromtimestamp(self._start_time).isoformat()

        logger.info(f"ffmpeg 종료 시도: 녹음 시간={duration:.1f}초")

        # native 캡처와 ffmpeg 모두 성공 종료가 확인된 파일만 후처리한다.
        # 실패 파일은 짧거나 비어 있어도 삭제하지 않고 임시 위치에 보존한다.
        await self._terminate_one_ffmpeg(self._process, "recording")

        if self._zoom_capture is not None and len(self._zoom_capture.parts) > 1:
            from core.nightly_window import finish_started_write

            return await finish_started_write(
                asyncio.to_thread(
                    self._publish_recovered_recording, self._zoom_capture, started_at, ended_at
                )
            )

        short = self._is_short_recording(duration, [self._current_file])

        # 파일 유효성 확인
        if not self._current_file.exists():
            raise FFmpegRecordError(f"녹음 파일이 생성되지 않았습니다: {self._current_file}")

        file_size = self._current_file.stat().st_size
        if file_size == 0:
            self._stop_reason = "녹음 파일이 비어 있습니다."
            logger.warning(f"녹음 파일이 비어있습니다: {self._current_file}")
            self._current_file.unlink()
            return None

        # 전체 RMS만으로 짧은 발화의 부재를 증명할 수 없다. 감시 폴더 밖에 보존한다.
        low_signal = not short and not await asyncio.to_thread(
            self._check_audio_energy, self._current_file
        )
        if low_signal:
            self._stop_reason = (
                "소리가 감지되지 않거나 작아 원본을 보관했습니다. 자동 전사는 시작하지 않았습니다."
            )
        dest_file = self._publish_recording(self._current_file, short=short or low_signal)
        if short:
            self._stop_reason = f"{self._min_duration:g}초 미만이어서 자동 전사하지 않습니다."
        logger.info(f"녹음 파일 이동: {self._current_file} → {dest_file}")

        return RecordingResult(
            file_path=dest_file,
            duration_seconds=round(duration, 1),
            audio_device=self._current_device.name if self._current_device else "",
            started_at=started_at,
            ended_at=ended_at,
            file_size_bytes=file_size,
            short_recording=short,
            low_signal=low_signal,
        )

    def _publish_recovered_recording(
        self, recording: ZoomCaptureSession, started_at: str, ended_at: str
    ) -> RecordingResult:
        """보존한 원본의 실제 길이로 게시 대상을 정하고 한 회의만 전사에 넘긴다."""
        captured = sum(
            recording_part_seconds(part.path) for part in recording.parts if part.confirmed
        )
        short = captured < self._min_duration
        folder = self._config.paths.short_recordings_dir if short else self._audio_input_dir
        folder.mkdir(parents=True, exist_ok=True)
        recorded_at = datetime.fromtimestamp(self._start_time or time.time(), UTC)
        try:
            merged = merge_recording_parts(
                recording.manifest,
                folder / recording.parts[0].path.name,
                lock=recording.lock,
                short_recorded_at=recorded_at if short else None,
                before_publish=None if short else self._save_zoom_topic,
            )
        except ValueError as exc:
            raise FFmpegRecordError(
                "중단 전후 녹음을 합치지 못했습니다. 구간 원본을 보존했습니다."
            ) from exc
        gaps = [{"start_seconds": start, "end_seconds": end} for start, end in merged.gaps]
        self._stop_reason = "중단 전후 녹음을 합쳤습니다. 녹음이 끊긴 구간에는 음성이 없습니다."
        if short:
            self._stop_reason += (
                f" 실제 녹음은 {self._min_duration:g}초 미만이어서 자동 전사하지 않습니다."
            )
        return RecordingResult(
            file_path=merged.path,
            duration_seconds=merged.duration_seconds,
            audio_device=self.current_device_name,
            started_at=started_at,
            ended_at=ended_at,
            file_size_bytes=merged.path.stat().st_size,
            short_recording=short,
            gaps=gaps,
        )

    async def _terminate_one_ffmpeg(
        self,
        proc: asyncio.subprocess.Process,
        label: str,
    ) -> None:
        """캡처 프로세스를 종료하고 정상 종료 여부를 확인한다.

        Args:
            proc: 종료할 프로세스
            label: 로그용 트랙 라벨 (예: "system", "mic")
        """
        # 정지 상태로 전환한 뒤 백그라운드 태스크를 정리하는 await 사이에도
        # 캡처가 끝날 수 있다. q를 보내기 직전에 다시 확인해 코드 0도 실패로 남긴다.
        returncode = proc.returncode
        exited_before_stop = isinstance(returncode, int)
        stop_pipe_failed = False
        stdin = proc.stdin
        if not exited_before_stop and stdin is not None:
            try:
                if stdin.is_closing():
                    stop_pipe_failed = True
                else:
                    stdin.write(b"q")
                    await stdin.drain()
            except (OSError, RuntimeError):
                # 종료 확인 직후 파이프가 닫히면 uvloop는 RuntimeError를 낸다.
                stop_pipe_failed = True
            if stop_pipe_failed:
                logger.debug(f"녹음 프로세스 stdin 전송 실패 ({label})")

        # 종료 신호가 필요했던 파일은 끝부분의 완전성을 확인할 수 없다.
        forced = False
        if not exited_before_stop:
            try:
                returncode = await asyncio.wait_for(proc.wait(), timeout=self._graceful_timeout)
            except TimeoutError:
                forced = True
                logger.warning(f"ffmpeg graceful 타임아웃 ({label}). SIGTERM 전송")
                try:
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    returncode = await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    logger.error(f"ffmpeg SIGTERM 타임아웃 ({label}). SIGKILL 전송")
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    returncode = await proc.wait()

        if forced or returncode != 0 or exited_before_stop or stop_pipe_failed:
            if forced:
                reason = "정상 종료 시간 초과"
            elif exited_before_stop or stop_pipe_failed:
                reason = f"정지 요청 전 종료 코드 {returncode}"
            else:
                reason = f"종료 코드 {returncode}"
            raise FFmpegRecordError(
                f"녹음이 정상적으로 완료되지 않았습니다 ({label}: {reason}). "
                f"부분 파일은 {self._temp_dir}에 보존했습니다."
            )
        logger.info(f"녹음 프로세스 정상 종료 ({label})")

    async def _terminate_multitrack(self) -> RecordingResult | None:
        """멀티트랙 ffmpeg 프로세스를 모두 종료하고 결과를 반환한다.

        Returns:
            저장된 녹음 결과 또는 저장할 오디오가 없으면 None
        """
        duration = self.current_duration
        ended_at = datetime.now().isoformat()
        started_at = ""
        if self._start_time is not None:
            started_at = datetime.fromtimestamp(self._start_time).isoformat()

        logger.info(
            f"멀티트랙 ffmpeg 종료 시도: {len(self._processes)}개 프로세스, 녹음 시간={duration:.1f}초"
        )

        # 모든 프로세스 종료
        for track_name, proc in self._processes.items():
            await self._terminate_one_ffmpeg(proc, track_name)

        short = self._is_short_recording(duration, list(self._current_files.values()))
        if short:
            self._stop_reason = f"{self._min_duration:g}초 미만이어서 자동 전사하지 않습니다."
        moved_files: dict[str, Path] = {}
        total_size = 0
        failed_files: list[str] = []

        for track_name, file_path in self._current_files.items():
            try:
                if not file_path.exists():
                    logger.warning(f"멀티트랙 파일 미생성: {track_name}={file_path}")
                    continue
                file_size = file_path.stat().st_size
                if file_size == 0:
                    logger.warning(f"멀티트랙 파일 비어있음: {track_name}={file_path}")
                    file_path.unlink()
                    continue
                dest = self._publish_recording(file_path, short=short)
            except OSError:
                logger.exception(f"멀티트랙 파일 저장 실패: {track_name}")
                failed_files.append(file_path.name)
                continue
            moved_files[track_name] = dest
            total_size += file_size
            logger.info(f"멀티트랙 파일 이동: {file_path} → {dest}")

        if failed_files and not moved_files:
            raise FFmpegRecordError("녹음 트랙을 저장하지 못했습니다.")
        if failed_files:
            warning = f"저장하지 못한 파일({', '.join(failed_files)})은 임시 녹음 폴더에서 확인해 주세요."
            self._stop_reason = f"{self._stop_reason} {warning}".strip()
        if not moved_files:
            self._stop_reason = "저장할 오디오 트랙이 없습니다."
            logger.warning("유효한 멀티트랙 파일이 없습니다.")
            return None

        # 첫 번째 파일을 file_path로 (하위 호환)
        first_file = next(iter(moved_files.values()))
        device_names = ", ".join(d.name for d in self._current_devices.values())

        return RecordingResult(
            file_path=first_file,
            duration_seconds=round(duration, 1),
            audio_device=device_names,
            started_at=started_at,
            ended_at=ended_at,
            file_size_bytes=total_size,
            file_paths=moved_files,
            is_multitrack=True,
            short_recording=short,
        )

    async def _cleanup_multitrack_processes(self) -> None:
        """시작 실패 시 이미 시작된 멀티트랙 프로세스를 정리한다."""
        for track_name, proc in list(self._processes.items()):
            if isinstance(proc.returncode, int):
                continue
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5)
            except (TimeoutError, ProcessLookupError, OSError):
                try:
                    proc.kill()
                    await proc.wait()
                except (ProcessLookupError, OSError):
                    pass
            logger.info(f"멀티트랙 프로세스 정리: {track_name}")
        self._processes.clear()
        self._current_files.clear()

    async def _max_duration_guard(self) -> None:
        """최대 녹음 시간 초과 시 자동 정지한다."""
        try:
            await asyncio.sleep(self._max_duration)
            logger.warning(f"최대 녹음 시간 초과 ({self._max_duration}초). 자동 정지")
            await self.stop_recording(_from_guard=True)
        except (asyncio.CancelledError, FFmpegRecordError):
            # 정지 중 발견한 캡처 실패의 알림과 파일 정리는 이미 정지 경로에서 끝났다.
            pass

    def _capture_mode(self) -> str:
        """설정의 선호 장치가 아닌 실제 열린 입력 경로를 반환한다."""
        if self._split_level_meter:
            return "zoom_split" if self._zoom_capture is not None else "split"
        if self._processes:
            if "system" in self._processes and "mic" in self._processes:
                return "multi"
            return "system" if "system" in self._processes else "mic"
        device = self._current_device
        if not device:
            return "unknown"
        if device.is_aggregate:
            return "mixed"
        if device.is_blackhole:
            return "system"
        return "unknown" if device.is_virtual else "mic"

    def _live_status(self) -> dict[str, Any]:
        levels = None if self._recovering else self._recent_audio_levels()
        return {
            "state": "recovering" if self._recovering else self._state.value,
            "is_recording": self.is_recording,
            "meeting_id": self._meeting_id,
            "duration_seconds": round(self.current_duration, 1),
            "audio_levels": levels,
            "quiet_channel": self._channel_activity.quiet if levels else None,
            "weak_channel": self._channel_activity.weak if levels else None,
            "capture_mode": self._capture_mode(),
            "gaps": list(self._zoom_capture.gaps) if self._zoom_capture else [],
        }

    async def _duration_broadcast_loop(self) -> None:
        """녹음 시간과 분리 녹음의 최신 채널 음량을 전송한다."""
        try:
            while True:
                await asyncio.sleep(0.5 if self._split_level_meter else 10)
                if self._state == RecordingState.RECORDING:
                    await self._broadcast_event("recording_duration", self._live_status())
        except asyncio.CancelledError:
            pass

    async def _broadcast_event(
        self,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        """WebSocket 이벤트를 브로드캐스트한다.

        Args:
            event_type: 이벤트 타입 문자열
            data: 이벤트 데이터
        """
        if self._ws_manager is None:
            return

        try:
            from api.websocket import WebSocketEvent

            event = WebSocketEvent(event_type=event_type, data=data)
            await self._ws_manager.broadcast_event(event)
        except Exception as e:
            logger.debug(f"WebSocket 브로드캐스트 실패: {e}")

    async def _fire_callbacks(self, result: RecordingResult) -> None:
        """등록된 콜백을 호출한다.

        Args:
            result: 녹음 결과
        """
        for sync_cb in self._sync_callbacks:
            try:
                sync_cb(result)
            except Exception as e:
                logger.error(f"동기 콜백 실행 실패: {e}")

        for async_cb in self._async_callbacks:
            try:
                await async_cb(result)
            except Exception as e:
                logger.error(f"비동기 콜백 실행 실패: {e}")

    async def cleanup(self) -> None:
        """녹음 중이면 정지하고 리소스를 정리한다.

        ffmpeg 프로세스가 고아로 남는 것을 방지하기 위해
        모든 상태에서 프로세스 종료를 확인한다 (STAB: 고아 프로세스 방지).
        """
        self.cancel_capture_resume()
        async with self._state_lock:
            if self._cleanup_in_progress:
                return
            self._cleanup_in_progress = True

        async def cleanup_lifecycle() -> None:
            try:
                async with self._state_lock:
                    should_stop = self._state == RecordingState.RECORDING

                if should_stop:
                    logger.info("AudioRecorder 정리: 녹음 정지 중...")
                    try:
                        await self.stop_recording()
                    except Exception as e:
                        logger.error(f"녹음 정지 중 에러 발생: {e}")

                async with self._state_lock:
                    # STOPPING에서 취소된 경우와 IDLE인데 프로세스 참조만 남은 경우 모두
                    # 같은 lock 아래에서 정리해 다음 start가 고아 프로세스를 덮어쓰지 않게 한다.
                    await self._cleanup_recording_processes()
                    await self._reset_recording_state()
            finally:
                async with self._state_lock:
                    self._cleanup_in_progress = False

        await self._await_critical_cleanup(cleanup_lifecycle())

    async def _kill_orphan_process(self) -> None:
        """고아 ffmpeg 프로세스가 남아있으면 강제 종료한다.

        cleanup() 또는 비정상 종료 후 호출되어
        ffmpeg 프로세스가 백그라운드에서 계속 실행되는 것을 방지한다.
        (STAB: ffmpeg 고아 프로세스 방지)
        """
        if self._process is None:
            return

        # 이미 종료된 프로세스인지 확인
        if self._process.returncode is not None:
            logger.debug("ffmpeg 프로세스 이미 종료됨")
            self._process = None
            return

        pid = self._process.pid
        logger.warning(f"고아 ffmpeg 프로세스 감지: PID={pid}, 강제 종료 시도")

        try:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
                logger.info(f"고아 ffmpeg 프로세스 SIGTERM 종료: PID={pid}")
            except TimeoutError:
                logger.warning(f"고아 ffmpeg SIGTERM 타임아웃, SIGKILL 전송: PID={pid}")
                self._process.kill()
                await self._process.wait()
                logger.info(f"고아 ffmpeg 프로세스 SIGKILL 종료: PID={pid}")
        except ProcessLookupError:
            logger.debug(f"ffmpeg 프로세스가 이미 사라짐: PID={pid}")
        except OSError as e:
            logger.error(f"고아 ffmpeg 프로세스 종료 실패: PID={pid}, 에러={e}")
        finally:
            self._process = None

    def get_status(self) -> dict[str, Any]:
        """현재 녹음 상태를 딕셔너리로 반환한다.

        Returns:
            녹음 상태 정보 딕셔너리
        """
        return {
            **self._live_status(),
            "min_duration_seconds": self._min_duration,
            "has_short_recordings": self._config.paths.short_recordings_dir.is_dir(),
            "device": self._current_device.name if self._current_device else None,
            "last_stop": self._last_stop,
            "last_error": self._last_recording_error.copy()
            if self._last_recording_error
            else None,
            "is_system_audio": (
                # Aggregate 는 BlackHole 경로를 포함하므로 시스템 오디오 캡처에 해당한다
                (self._current_device.is_blackhole or self._current_device.is_aggregate)
                if self._current_device
                else False
            ),
        }
