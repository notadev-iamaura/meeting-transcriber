"""수동 녹음 API 라우터."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from api.dependencies import get_recorder as _get_recorder

logger = logging.getLogger(__name__)

router = APIRouter()


class RecordingGap(BaseModel):
    """녹음 시작 기준으로 음성을 저장하지 못한 구간."""

    start_seconds: float
    end_seconds: float


class RecordingErrorResponse(BaseModel):
    """경로·시스템 오류를 노출하지 않는 최근 녹음 실패 안내."""

    meeting_id: str | None = None
    code: str
    error: str
    phase: str | None = None
    stage: str | None = None
    error_domain: str | None = None
    error_code: int | None = None
    exit_code: int | None = None
    last_input_frame_at: str | None = None
    partial_audio_detected: bool | None = None
    occurred_at: str
    acknowledged: bool = False
    partial_files_preserved: bool
    partial_file_names: list[str]
    gaps: list[RecordingGap] = Field(default_factory=list)


class RecordingStopOutcome(BaseModel):
    """종료가 확정된 녹음의 저장 결과와 실제 파일 이름."""

    meeting_id: str | None = None
    ended_at: str
    saved: bool
    discarded: bool
    short_recording: bool = False
    low_signal: bool = False
    reason: str
    files: list[str]
    expected_files: int
    gaps: list[RecordingGap] = Field(default_factory=list)


class RecordingStatusResponse(BaseModel):
    """녹음 상태 응답 스키마.

    Attributes:
        state: 녹음 상태 ("idle", "recording", "recovering", "stopping")
        is_recording: 녹음 중 여부
        duration_seconds: 현재 녹음 경과 시간 (초)
        meeting_id: 현재 녹음 중인 회의 ID
        device: 사용 중인 오디오 장치명
        is_system_audio: 시스템 오디오 캡처 여부
    """

    state: str
    is_recording: bool = False
    duration_seconds: float = 0.0
    min_duration_seconds: float = 0.0
    has_short_recordings: bool = False
    meeting_id: str | None = None
    device: str | None = None
    is_system_audio: bool = False
    audio_levels: dict[str, float] | None = None
    quiet_channel: Literal["mic", "system"] | None = None
    weak_channel: Literal["mic", "system"] | None = None
    capture_mode: str = "unknown"
    gaps: list[RecordingGap] = Field(default_factory=list)
    last_error: RecordingErrorResponse | None = None
    last_stop: RecordingStopOutcome | None = None


class AudioDeviceItem(BaseModel):
    """오디오 장치 응답 스키마.

    Attributes:
        index: ffmpeg 장치 인덱스
        name: 장치 이름
        is_blackhole: BlackHole 가상 장치 여부
        is_aggregate: macOS Aggregate Device 여부 (본인 마이크 + 시스템 오디오 통합)
    """

    index: int
    name: str
    is_blackhole: bool = False
    is_aggregate: bool = False


class RecordingErrorAcknowledgement(BaseModel):
    """사용자가 닫은 녹음 오류를 특정한다."""

    meeting_id: str | None
    occurred_at: str


class RecordingStartRequest(BaseModel):
    """녹음 시작 요청 스키마.

    Attributes:
        meeting_id: 회의 식별자 (선택, 없으면 자동 생성)
    """

    meeting_id: str | None = None


def _cancel_zoom_start_retry(request: Request) -> None:
    detector = getattr(request.app.state, "zoom_detector", None)
    if detector is not None:
        detector.cancel_recording_retry()


@router.get("/recording/status", response_model=RecordingStatusResponse)
async def get_recording_status(
    request: Request,
) -> RecordingStatusResponse:
    """녹음 상태를 조회한다.

    Args:
        request: FastAPI Request 객체

    Returns:
        RecordingStatusResponse: 현재 녹음 상태
    """
    recorder = _get_recorder(request)
    status = recorder.get_status()
    return RecordingStatusResponse(**status)


@router.post("/recording/error/acknowledge")
async def acknowledge_recording_error(
    request: Request, body: RecordingErrorAcknowledgement
) -> dict[str, bool]:
    """이전 창에서 늦게 도착한 닫기 요청이 새 오류를 닫지 않도록 한다."""
    recorder = _get_recorder(request)
    return {
        "acknowledged": recorder.acknowledge_recording_error(body.meeting_id, body.occurred_at)
    }


@router.post("/recording/start")
async def start_recording(
    request: Request,
    response: Response,
    body: RecordingStartRequest | None = None,
) -> dict[str, Any]:
    """수동 녹음을 시작한다.

    Args:
        request: FastAPI Request 객체
        body: 녹음 시작 요청 (선택)

    Returns:
        녹음 시작 결과

    Raises:
        HTTPException: 이미 녹음 중(409), 장치 에러(500), 서버 에러(500)
    """
    recorder = _get_recorder(request)
    meeting_id = body.meeting_id if body else None
    _cancel_zoom_start_retry(request)

    try:
        from steps.recorder import AlreadyRecordingError, AudioDeviceError, CaptureStartError

        await recorder.start_recording(meeting_id=meeting_id, observe_manual_zoom_topic=True)
        if not recorder.is_recording:
            raise HTTPException(status_code=409, detail="녹음이 활성화되어 있지 않습니다.")
        return {
            "status": "ok",
            "message": "녹음을 시작했습니다.",
            "meeting_id": recorder._meeting_id,
            "device": recorder.current_device_name,
        }
    except HTTPException:
        raise
    except AlreadyRecordingError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except CaptureStartError as e:
        if e.reported_failure is None:
            raise HTTPException(status_code=500, detail=str(e)) from e
        response.status_code = 500
        return {
            "detail": str(e),
            "recording_error": RecordingErrorResponse(**e.reported_failure).model_dump(),
        }
    except AudioDeviceError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:
        logger.exception(f"녹음 시작 실패: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"녹음 시작 중 오류가 발생했습니다: {e}",
        ) from e


@router.post("/recording/stop")
async def stop_recording(
    request: Request, response: Response, body: RecordingStartRequest | None = None
) -> dict[str, Any]:
    """녹음을 정지한다.

    Args:
        request: FastAPI Request 객체

    Returns:
        녹음 정지 결과

    Raises:
        HTTPException: 서버 에러(500)
    """
    recorder = _get_recorder(request)
    from steps.recorder import FFmpegRecordError, RecordingInterruptedError

    expected = body.meeting_id if body else None
    if not expected or expected == recorder._meeting_id:
        _cancel_zoom_start_retry(request)
    try:
        result, outcome = await recorder.stop_recording_with_outcome(expected_meeting_id=expected)
        if outcome is None:
            raise HTTPException(status_code=409, detail="요청한 녹음이 진행 중이지 않습니다.")
        receipt = {
            "status": "ok",
            "message": "녹음을 끝냈습니다.",
            **outcome,
        }
        if result is not None:
            receipt.update(
                file_path=str(result.file_path),
                duration_seconds=result.duration_seconds,
                audio_device=result.audio_device,
            )
        return receipt
    except HTTPException:
        raise
    except RecordingInterruptedError as e:
        response.status_code = 409
        return {
            "detail": str(e),
            "recording_error": RecordingErrorResponse(**e.failure).model_dump(),
        }
    except FFmpegRecordError as e:
        raise HTTPException(
            status_code=500,
            detail="녹음을 정상적으로 완료하지 못했습니다. 녹음 상태의 안내를 확인하세요.",
        ) from e
    except Exception as e:
        logger.exception(f"녹음 정지 실패: {e}")
        raise HTTPException(
            status_code=500,
            detail="녹음 종료 결과를 확인하지 못했습니다. 녹음 상태를 확인해 주세요.",
        ) from e


@router.get("/recording/devices", response_model=list[AudioDeviceItem])
async def get_recording_devices(
    request: Request,
) -> list[AudioDeviceItem]:
    """사용 가능한 오디오 장치 목록을 반환한다.

    Args:
        request: FastAPI Request 객체

    Returns:
        오디오 장치 목록

    Raises:
        HTTPException: 장치 검색 실패(500)
    """
    recorder = _get_recorder(request)

    try:
        devices = await recorder.detect_audio_devices()
        return [
            AudioDeviceItem(
                index=dev.index,
                name=dev.name,
                is_blackhole=dev.is_blackhole,
                is_aggregate=dev.is_aggregate,
            )
            for dev in devices
        ]
    except Exception as e:
        logger.exception(f"오디오 장치 조회 실패: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"오디오 장치 조회 중 오류가 발생했습니다: {e}",
        ) from e
