"""
Zoom 프로세스 감지기 모듈 (Zoom Process Detector Module)

목적: macOS에서 Zoom 미팅 프로세스(CptHost)를 폴링 방식으로 감지하여
     미팅 시작/종료 이벤트를 발행한다.
주요 기능:
    - pgrep -f CptHost로 Zoom 미팅 프로세스 감지 (5초 폴링)
    - asyncio.Event로 미팅 시작/종료 이벤트 발행
    - 콜백 패턴으로 외부 컴포넌트에 상태 변화 알림
    - graceful start/stop 지원
    - 중복 이벤트 방지 (상태 변화 시에만 이벤트 발행)
의존성: config 모듈 (zoom 섹션 설정)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, cast

from config import AppConfig, get_config
from core.zoom_topic import ZoomTopicObservation, normalize_zoom_topic
from steps.zoom_activity import ZoomAudioActivityChecker

if TYPE_CHECKING:
    from steps.recorder import AudioRecorder, CaptureStartError

logger = logging.getLogger(__name__)

# 장치 전환 중 Zoom이 I/O를 닫았다가 다시 여는 시간만 기다린다.
# 조회 시간을 포함한 전체 제한은 녹음기의 동일 회의 확인 단계가 적용한다.
_RESUME_RECHECK_DELAYS = (0.25, 0.5, 1.0)


# === 에러 계층 ===


class ZoomDetectorError(Exception):
    """Zoom 감지기에서 발생하는 에러의 기본 클래스."""


class ProcessCheckError(ZoomDetectorError):
    """프로세스 확인 중 에러가 발생했을 때."""

    def __init__(self, message: str, original_error: Exception | None = None) -> None:
        self.original_error = original_error
        super().__init__(message)


class AlreadyRunningError(ZoomDetectorError):
    """감지기가 이미 실행 중일 때 start()를 호출한 경우."""


# === 콜백 타입 정의 ===

# 동기 콜백: (meeting_started: bool) -> None
SyncCallback = Callable[[bool], None]
# 비동기 콜백: (meeting_started: bool) -> Coroutine
AsyncCallback = Callable[[bool], Coroutine[Any, Any, None]]


class ZoomDetector:
    """Zoom 미팅 프로세스 감지기.

    macOS에서 pgrep 명령을 사용하여 Zoom 미팅 프로세스(CptHost)의
    존재 여부를 주기적으로 폴링하고, 미팅 시작/종료 이벤트를 발행한다.

    이벤트 구독 방법:
        1. asyncio.Event: meeting_started_event / meeting_ended_event
        2. 콜백: on_meeting_change(callback) 등록

    Args:
        config: 애플리케이션 설정 (None이면 싱글턴 사용)

    사용 예시:
        detector = ZoomDetector(config)
        detector.on_meeting_change(my_callback)
        await detector.start()
        # ... 감지 루프 실행 중 ...
        await detector.stop()
    """

    def __init__(self, config: AppConfig | None = None) -> None:
        """ZoomDetector를 초기화한다.

        Args:
            config: 애플리케이션 설정 (None이면 get_config() 사용)
        """
        self._config = config or get_config()

        # Zoom 설정 로드
        self._process_name: str = self._config.zoom.process_name
        self._poll_interval: int = self._config.zoom.poll_interval_seconds
        detection_backend = getattr(self._config.zoom, "detection_backend", "coreaudio")
        self._activity_checker = ZoomAudioActivityChecker(
            process_name=self._process_name,
            prefer_coreaudio=detection_backend == "coreaudio",
            strict_process_errors=detection_backend == "process",
        )

        # 상태 관리
        self._is_meeting_active: bool = False
        self._awaiting_inactive_sample = False
        self._is_running: bool = False
        self._poll_task: asyncio.Task[None] | None = None

        # 이벤트 (asyncio.Event)
        self.meeting_started_event: asyncio.Event = asyncio.Event()
        self.meeting_ended_event: asyncio.Event = asyncio.Event()

        # 콜백 목록
        self._sync_callbacks: list[SyncCallback] = []
        self._async_callbacks: list[AsyncCallback] = []
        self._recording_topic: ZoomTopicObservation | None = None
        self._recorder: AudioRecorder | None = None
        self._auto_session: ZoomTopicObservation | None = None
        self._pending_start: CaptureStartError | None = None
        self._manual_generation = 0
        self._confirmed_audio = False
        self._active_pids: tuple[int, ...] = ()
        self._session_pids: tuple[int, ...] = ()
        self._sample_lock = asyncio.Lock()

        logger.info(
            f"ZoomDetector 초기화: "
            f"process_name={self._process_name}, "
            f"poll_interval={self._poll_interval}초"
        )

    @property
    def is_meeting_active(self) -> bool:
        """현재 Zoom 미팅이 진행 중인지 반환한다."""
        return self._is_meeting_active

    @property
    def is_running(self) -> bool:
        """감지 루프가 실행 중인지 반환한다."""
        return self._is_running

    def observe_recording_topic(self) -> ZoomTopicObservation:
        """자동 녹음이 시작된 현재 회의 한 건에만 주제 관측을 연결한다."""
        self._recording_topic = ZoomTopicObservation()
        return self._recording_topic

    def bind_recorder(self, recorder: AudioRecorder) -> None:
        """회의 변화와 다음 실제 오디오 표본에 자동 녹음기를 연결한다."""
        self._recorder = recorder
        recorder.on_zoom_recovery_check(self._can_resume_zoom)

    def _owns_active_session(self, session: ZoomTopicObservation) -> bool:
        return (
            self._is_meeting_active
            and session is self._auto_session
            and not session.ambiguous
            and bool(self._session_pids)
            and self._config.recording.enabled
            and self._config.recording.auto_record_on_zoom
        )

    async def _can_resume_zoom(self, session: ZoomTopicObservation) -> bool:
        """녹음기 잠금 안에서 호출되므로 폴링 잠금을 잡거나 회의 전이를 발생시키지 않는다."""
        try:
            for delay in (0.0, *_RESUME_RECHECK_DELAYS):
                if delay:
                    await asyncio.sleep(delay)
                if not self._owns_active_session(session):
                    return False
                current = await self._activity_checker.check(require_coreaudio=True)
                if current.source != "coreaudio" or not self._owns_active_session(session):
                    return False
                if current.active:
                    break
            else:
                return False
            if current.active_pids != self._session_pids:
                return False
            topic, ambiguous, authorized = await self._activity_checker.read_meeting_topic()
        except Exception as exc:
            logger.warning("Zoom 재개 전 회의 확인 실패 (%s)", type(exc).__name__)
            return False
        if not self._owns_active_session(session):
            return False
        title = normalize_zoom_topic(topic) if authorized else ""
        if session.title and not title:
            return False
        session.observe(title, ambiguous=ambiguous)
        return not session.ambiguous

    def cancel_recording_retry(self) -> None:
        """수동 시작·정지가 먼저 접수되면 진행 중인 자동 시작도 재예약할 수 없다."""
        self._manual_generation += 1
        self._pending_start = None

    async def _start_recording(
        self, *, allow_retry: bool, retry_failure: CaptureStartError | None = None
    ) -> None:
        from steps.recorder import CaptureStartError

        recorder = self._recorder
        assert recorder is not None
        generation = self._manual_generation
        try:
            await recorder.start_recording(
                zoom_meeting=True,
                defer_transient_zoom_error=allow_retry,
                retry_failure=retry_failure,
            )
        except CaptureStartError as exc:
            if (
                allow_retry
                and exc.deferred_failure is not None
                and generation == self._manual_generation
            ):
                self._pending_start = exc
            logger.warning("Zoom 자동 녹음 시작 실패: %s", exc)
        except Exception as exc:
            logger.error("Zoom 자동 녹음 시작 실패: %s", exc)
        else:
            if recorder.is_recording:
                self._auto_session = self.observe_recording_topic()
                self._session_pids = self._active_pids
                recorder.track_zoom_topic(self._auto_session)
        # 두 번째 시도가 녹음기의 성공·실패 처리에 이르지 못한 경우도 최초 진단을 전달한다.
        if (
            retry_failure is not None
            and retry_failure.deferred_failure is not None
            and generation == self._manual_generation
        ):
            await recorder.report_deferred_start_failure(retry_failure)

    async def _on_recording_change(self, active: bool) -> None:
        if active:
            logger.info("Zoom 회의 감지 → 자동 녹음 시작")
            await self._start_recording(allow_retry=self._confirmed_audio)
        elif self._auto_session is not None:
            recorder = self._recorder
            assert recorder is not None
            session, self._auto_session = self._auto_session, None
            self._session_pids = ()
            try:
                await recorder.stop_recording(zoom_session=session)
            except Exception as exc:
                logger.error("Zoom 자동 녹음 정지 실패: %s", exc)

    async def _finish_pending_start(self, active: bool) -> None:
        failure, self._pending_start = self._pending_start, None
        if failure is None:
            return
        recorder = self._recorder
        assert recorder is not None
        if recorder.is_recording:
            return
        if (
            active
            and self._config.recording.enabled
            and self._config.recording.auto_record_on_zoom
        ):
            logger.info("Zoom 오디오 활동 재확인 → 입력 장치 준비 후 자동 녹음 한 번 더 시도")
            await self._start_recording(allow_retry=False, retry_failure=failure)
        else:
            await recorder.report_deferred_start_failure(failure)

    async def _sample_meeting(self) -> bool:
        """한 번의 확인 결과로 보류된 시작과 회의 전이를 순서대로 처리한다."""
        async with self._sample_lock:
            self._confirmed_audio = False
            self._active_pids = ()
            try:
                active = await self._check_zoom_process()
            except ProcessCheckError:
                self._session_pids = ()
                await self._finish_pending_start(False)
                raise
            await self._finish_pending_start(active and self._confirmed_audio)
            changed = await self._handle_state_change(active, notify=False)
        if changed:
            await self._notify_callbacks(active)
        return active

    def on_meeting_change(self, callback: SyncCallback | AsyncCallback) -> None:
        """미팅 상태 변화 콜백을 등록한다.

        콜백은 미팅 시작 시 True, 종료 시 False를 인자로 받는다.
        동기 함수와 비동기 코루틴 모두 지원한다.

        Args:
            callback: 미팅 상태 변화 시 호출될 함수 또는 코루틴
        """
        cb_name = getattr(callback, "__name__", repr(callback))
        if asyncio.iscoroutinefunction(callback):
            self._async_callbacks.append(cast(AsyncCallback, callback))
        else:
            self._sync_callbacks.append(cast(SyncCallback, callback))
        logger.debug(f"미팅 상태 변화 콜백 등록: {cb_name}")

    async def _check_zoom_process(self) -> bool:
        """Zoom 회의 오디오 활동 여부를 확인한다.

        CoreAudio process list에서 Zoom 계열 프로세스가 실제 오디오 입력/출력을
        실행 중인지 우선 확인한다. CoreAudio 확인이 불가능하면 checker 내부에서
        기존 pgrep 기반 감지로 폴백한다.

        Returns:
            Zoom 오디오 활동 감지 시 True, 아니면 False

        Raises:
            ProcessCheckError: 감지 실행 자체가 실패한 경우
        """
        try:
            result = await self._activity_checker.check()
            self._confirmed_audio = result.source == "coreaudio" and result.active
            self._active_pids = result.active_pids if self._confirmed_audio else ()
            if result.source != "coreaudio" or (
                result.active and self._session_pids != self._active_pids
            ):
                # 관측이 끊기거나 다른 프로세스가 섞인 통화는 나중에 PID가 같아져도 이어 붙이지 않는다.
                self._session_pids = ()
            logger.debug(
                f"Zoom 활동 확인: active={result.active}, "
                f"source={result.source}, processes={result.process_count}"
            )
            if result.source == "pgrep-timeout":
                return self._is_meeting_active
            if result.source == "coreaudio" and self._is_meeting_active and not result.active:
                # 이어폰을 분리하며 Zoom이 I/O를 다시 여는 한 번의 공백은 같은 회의다.
                if not self._awaiting_inactive_sample:
                    self._awaiting_inactive_sample = True
                    return True
            self._awaiting_inactive_sample = False
            return result.active
        except Exception as e:
            raise ProcessCheckError(
                f"Zoom 활동 확인 중 에러 발생: {e}",
                original_error=e,
            ) from e

    async def _notify_callbacks(self, meeting_started: bool) -> None:
        """등록된 콜백들에 미팅 상태 변화를 알린다.

        콜백 실행 중 발생하는 에러는 로깅하고 무시한다.
        (콜백 에러가 감지 루프를 중단시키지 않도록)

        Args:
            meeting_started: True면 미팅 시작, False면 미팅 종료
        """
        # 동기 콜백 실행
        for sync_cb in self._sync_callbacks:
            try:
                sync_cb(meeting_started)
            except Exception as e:
                cb_name = getattr(sync_cb, "__name__", repr(sync_cb))
                logger.error(f"동기 콜백 실행 에러 ({cb_name}): {e}")

        # 비동기 콜백 실행
        for async_cb in self._async_callbacks:
            try:
                await async_cb(meeting_started)
            except Exception as e:
                cb_name = getattr(async_cb, "__name__", repr(async_cb))
                logger.error(f"비동기 콜백 실행 에러 ({cb_name}): {e}")

    async def _handle_state_change(self, is_active: bool, *, notify: bool = True) -> bool:
        """미팅 상태 변화를 처리한다.

        이전 상태와 다른 경우에만 이벤트를 발행하고 콜백을 호출한다.
        (중복 이벤트 방지)

        Args:
            is_active: 현재 미팅 활성 상태
        """
        if is_active == self._is_meeting_active:
            return False

        self._is_meeting_active = is_active
        self._recording_topic = None

        if is_active:
            # 미팅 시작
            logger.info("Zoom 미팅 시작 감지")
            self.meeting_started_event.set()
            self.meeting_ended_event.clear()
        else:
            # 미팅 종료
            logger.info("Zoom 미팅 종료 감지")
            self.meeting_ended_event.set()
            self.meeting_started_event.clear()
        if self._recorder is not None:
            await self._on_recording_change(is_active)
        if notify:
            await self._notify_callbacks(is_active)
        return True

    async def _poll_loop(self) -> None:
        """Zoom 프로세스 감지 폴링 루프.

        지정된 간격(poll_interval_seconds)으로 프로세스 존재 여부를
        반복 확인하고, 상태 변화 시 이벤트를 발행한다.
        """
        logger.info(
            f"감지 루프 시작: {self._poll_interval}초 간격으로 "
            f"'{self._process_name}' 프로세스 감시"
        )

        # 연속 에러 카운터 (과도한 로깅 방지 및 백오프)
        consecutive_errors: int = 0
        max_logged_errors: int = 5  # 이 횟수 초과 시 로그 레벨 낮춤
        # 연속 에러 시 폴링 간격 배수 상한 (원래 간격의 최대 6배)
        max_backoff_multiplier: int = 6

        while self._is_running:
            try:
                is_active = await self._sample_meeting()
                observation = self._recording_topic
                if is_active and observation is not None:
                    (
                        topic,
                        ambiguous,
                        authorized,
                    ) = await self._activity_checker.read_meeting_topic()
                    if self._recording_topic is observation:
                        observation.observe(topic, ambiguous=ambiguous)
                        if not authorized or observation.ambiguous:
                            self._recording_topic = None

                # 프로세스 확인 성공 시 에러 카운터 초기화
                if consecutive_errors > 0:
                    logger.info(f"프로세스 확인 복구 (연속 {consecutive_errors}회 에러 후)")
                    consecutive_errors = 0

            except ProcessCheckError as e:
                consecutive_errors += 1
                if consecutive_errors <= max_logged_errors:
                    logger.error(f"프로세스 확인 실패 ({consecutive_errors}회 연속): {e}")
                elif consecutive_errors == max_logged_errors + 1:
                    logger.error("프로세스 확인 반복 실패. 이후 에러는 DEBUG 레벨로 기록합니다.")
                else:
                    logger.debug(f"프로세스 확인 실패 ({consecutive_errors}회 연속): {e}")

            except asyncio.CancelledError:
                logger.info("감지 루프 취소됨")
                break

            # 연속 에러 시 폴링 간격을 점진적으로 늘려 리소스 낭비 방지
            backoff_multiplier = min(1 + consecutive_errors, max_backoff_multiplier)
            sleep_interval = self._poll_interval * backoff_multiplier

            # 다음 폴링까지 대기
            try:
                await asyncio.sleep(sleep_interval)
            except asyncio.CancelledError:
                logger.info("감지 루프 대기 중 취소됨")
                break

    async def start(self) -> None:
        """Zoom 프로세스 감지를 시작한다.

        비동기 폴링 태스크를 생성하여 백그라운드에서 실행한다.

        Raises:
            AlreadyRunningError: 이미 감지가 실행 중인 경우
        """
        if self._is_running:
            raise AlreadyRunningError("Zoom 감지기가 이미 실행 중입니다.")

        self._is_running = True

        # 초기 상태 확인
        # 회귀 방지: 앱 시작 시 Zoom 회의가 이미 진행 중이면 _handle_state_change 로
        # 시작 콜백을 발화해야 자동 녹음이 트리거된다. 단순히 _is_meeting_active 를
        # 직접 True 로 설정하면 폴링 루프의 단락(if is_active == self._is_meeting_active)
        # 때문에 콜백이 영원히 호출되지 않는 버그가 있었다.
        try:
            initial_active = await self._sample_meeting()
            if initial_active:
                # 기본값 self._is_meeting_active=False 와 다르므로 _handle_state_change 가
                # 시작 콜백(_notify_callbacks(True)) 을 호출한다.
                logger.info("초기 상태: Zoom 미팅 진행 중 (시작 콜백 호출)")
            else:
                # 초기에 활성 아님 → 상태 전이 없으므로 콜백 미호출이 정상.
                # 다만 종료 이벤트는 명시적으로 설정해 대기 중인 코드가 즉시 진행되도록 한다.
                self.meeting_ended_event.set()
                logger.info("초기 상태: Zoom 미팅 없음")
        except ProcessCheckError as e:
            logger.warning(f"초기 프로세스 확인 실패 (감지는 계속 시도): {e}")

        # 폴링 태스크 시작
        self._poll_task = asyncio.create_task(
            self._poll_loop(),
            name="zoom_detector_poll",
        )
        logger.info("Zoom 감지기 시작")

    async def stop(self) -> None:
        """Zoom 프로세스 감지를 중지한다.

        실행 중인 폴링 태스크를 취소하고 정리한다.
        이미 중지된 상태에서 호출해도 에러 없이 무시한다.

        주의: `_is_meeting_active` 와 이벤트도 함께 리셋한다. 이렇게 해야
        stop() 후 같은 인스턴스로 start() 를 재호출할 때 _handle_state_change
        가 단락되지 않고 시작 콜백이 정상 발화된다 (회귀 방지).
        본 메서드는 종료 콜백을 발화하지 않는다 — 단순 cleanup 이다.
        """
        self.cancel_recording_retry()
        self._recording_topic = None
        if self._auto_session is not None and self._recorder is not None:
            self._auto_session = None
            self._session_pids = ()
            self._recorder.cancel_capture_resume()
        if not self._is_running:
            logger.debug("Zoom 감지기가 이미 중지 상태입니다.")
            return

        self._is_running = False

        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

        # 다음 start() 호출 시 단락 방지를 위해 내부 상태 초기화
        self._is_meeting_active = False
        self._awaiting_inactive_sample = False
        self.meeting_started_event.clear()
        self.meeting_ended_event.clear()

        logger.info("Zoom 감지기 중지")

    async def check_once(self) -> bool:
        """Zoom 미팅 상태를 1회 확인한다.

        폴링 루프와 독립적으로 현재 상태를 즉시 확인할 때 사용한다.

        Returns:
            미팅 진행 중이면 True, 아니면 False

        Raises:
            ProcessCheckError: pgrep 실행 실패 시
        """
        return await self._sample_meeting()

    def reset_events(self) -> None:
        """이벤트 상태를 초기화한다. 테스트 용도."""
        self.meeting_started_event.clear()
        self.meeting_ended_event.clear()
        self._is_meeting_active = False
