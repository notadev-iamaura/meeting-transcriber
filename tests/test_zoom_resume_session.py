"""합성 Zoom 활동으로 같은 통화 소유권과 재개 직전의 확인 조건을 검증한다."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from config import AppConfig, PathsConfig
from core.zoom_topic import ZoomTopicObservation
from steps.zoom_activity import ZoomActivityError, ZoomActivityResult
from steps.zoom_detector import ProcessCheckError, ZoomDetector

ACTIVE = ZoomActivityResult(True, "coreaudio", 2, (101, 202))
INACTIVE = ZoomActivityResult(False, "coreaudio")
OTHER = ZoomActivityResult(True, "coreaudio", 2, (101, 303))


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setattr("steps.zoom_detector._RESUME_RECHECK_DELAYS", (0, 0, 0))
    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    detector = ZoomDetector(config)
    checker = detector._activity_checker
    monkeypatch.setattr(checker, "check", AsyncMock(return_value=ACTIVE))
    monkeypatch.setattr(checker, "read_meeting_topic", AsyncMock(return_value=("", False, False)))
    recorder = Mock(is_recording=True, start_recording=AsyncMock(), stop_recording=AsyncMock())
    detector.bind_recorder(recorder)
    check = recorder.on_zoom_recovery_check.call_args.args[0]
    return detector, checker, recorder, check


async def test_resume_requires_fresh_audio_and_the_exact_auto_session(call):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    assert not await check(ZoomTopicObservation())
    # 감지기가 녹음 종료를 기다리는 중에도 확인 콜백은 같은 잠금을 요구하지 않는다.
    async with detector._sample_lock:
        assert await asyncio.wait_for(check(session), 1)
    checker.check.assert_awaited_with(require_coreaudio=True)
    recorder.start_recording.assert_awaited_once()


@pytest.mark.parametrize(
    "sample",
    [
        INACTIVE,
        OTHER,
        ZoomActivityResult(True, "coreaudio"),
        ZoomActivityResult(True, "pgrep"),
        ZoomActivityResult(True, "pgrep-timeout"),
    ],
)
async def test_unverified_or_replaced_audio_cannot_resume(call, sample):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    checker.check.return_value = sample
    assert not await check(session)
    assert checker.check.await_count == (5 if sample == INACTIVE else 2)
    checker.read_meeting_topic.assert_not_awaited()


@pytest.mark.parametrize("sample", [OTHER, ZoomActivityResult(True, "pgrep"), "error"])
async def test_observation_loss_or_changed_pid_cannot_be_undone_by_later_pid_match(call, sample):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    if sample == "error":
        checker.check.side_effect = ZoomActivityError("unavailable")
        with pytest.raises(ProcessCheckError):
            await detector.check_once()
        checker.check.side_effect = None
    else:
        checker.check.return_value = sample
        await detector.check_once()
    checker.check.return_value = ACTIVE
    await detector.check_once()
    assert not await check(session)


async def test_short_route_pause_requires_new_active_audio_before_resume(call):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    checker.check.return_value = INACTIVE
    assert await detector.check_once()  # 장치 전환 중 한 표본은 종료 유예 중
    checker.check.side_effect = [INACTIVE, INACTIVE, ACTIVE]
    assert await check(session)
    checker.read_meeting_topic.assert_awaited_once()


@pytest.mark.parametrize("unknown", [OTHER, ZoomActivityResult(False, "unavailable")])
async def test_retry_stops_immediately_when_route_proof_changes(call, unknown):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    checker.check.side_effect = [INACTIVE, unknown, ACTIVE]
    assert not await check(session)
    assert checker.check.await_count == 3
    checker.read_meeting_topic.assert_not_awaited()


async def test_unknown_start_identity_is_never_inferred_from_later_audio(call):
    detector, checker, recorder, check = call
    checker.check.return_value = ZoomActivityResult(True, "pgrep")
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    checker.check.return_value = ACTIVE
    await detector.check_once()
    assert not await check(session)


@pytest.mark.parametrize(
    "next_topic", [("다른 회의", False, True), ("", True, True), ("", False, False)]
)
async def test_second_check_rejects_conflicting_or_missing_observed_topic(call, next_topic):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    checker.read_meeting_topic.return_value = ("회의 A", False, True)
    assert await check(session)
    checker.read_meeting_topic.return_value = next_topic
    assert not await check(session)


@pytest.mark.parametrize("change", ["shutdown", "meeting_end", "disable", "new_meeting"])
async def test_session_is_rechecked_after_waiting_for_fresh_audio(call, change):
    detector, checker, recorder, check = call
    await detector.check_once()
    session = recorder.track_zoom_topic.call_args.args[0]
    entered, release = asyncio.Event(), asyncio.Event()

    async def probe(*, require_coreaudio=False):
        if require_coreaudio:
            entered.set()
            await release.wait()
            return ACTIVE
        return INACTIVE

    checker.check.side_effect = probe
    verifying = asyncio.create_task(check(session))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if change == "shutdown":
            await detector.stop()
            recorder.cancel_capture_resume.assert_called_once()
        elif change == "disable":
            detector._config.recording.auto_record_on_zoom = False
        else:
            await detector.check_once()
            await detector.check_once()
            recorder.stop_recording.assert_awaited_once_with(zoom_session=session)
            if change == "new_meeting":
                checker.check.side_effect = None
                await detector.check_once()
    finally:
        release.set()
    assert not await verifying
