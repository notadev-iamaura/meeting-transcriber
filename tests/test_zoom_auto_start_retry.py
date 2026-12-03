"""Zoom 활성 표본·사용자 조작·녹음 시작 실패를 물리 장치 없이 조합한다."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.routers.recording import router
from config import AppConfig, PathsConfig
from steps.recorder import AudioRecorder, CaptureStartError, _NativeCaptureFailure
from steps.zoom_activity import ZoomActivityError, ZoomActivityResult
from steps.zoom_detector import ProcessCheckError, ZoomDetector

ACTIVE = ZoomActivityResult(True, "coreaudio")
INACTIVE = ZoomActivityResult(False, "coreaudio")


@pytest.fixture
def recording(tmp_path, monkeypatch):
    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    detector = ZoomDetector(config)
    recorder = AudioRecorder(config)
    detector.bind_recorder(recorder)
    monkeypatch.setattr("steps.recorder.use_zoom_tap", lambda _: True)
    monkeypatch.setattr(recorder, "_broadcast_event", AsyncMock())
    monkeypatch.setattr(recorder, "_terminate_ffmpeg", AsyncMock(return_value=None))
    monkeypatch.setattr(recorder, "_start_singletrack_recording", AsyncMock())
    notice = Mock()
    recorder.on_capture_failure(notice)
    zoom_samples = AsyncMock(return_value=ACTIVE)
    monkeypatch.setattr(detector._activity_checker, "check", zoom_samples)
    return recorder, detector, notice, zoom_samples


def simulate_capture(recorder, monkeypatch, outcomes):
    remaining = iter(outcomes)

    async def launch(meeting_id):
        result = next(remaining)
        if result == "ready":
            return
        if result == "generic":
            raise OSError("synthetic launch failure")
        stage, code = ("permission", 1) if result == "permission" else ("input_layout", 5)
        if result == "permanent":
            code = 3
        last_frame = "2026-12-02T00:00:00.000+00:00" if result == "input_seen" else None
        recorder._native_capture_failure = _NativeCaptureFailure(
            stage, "RecapCapture", code, last_frame
        )
        recorder._process = Mock(returncode=2)
        if result == "partial":
            recorder._current_file = recorder._temp_dir / f"{meeting_id}.wav"
            recorder._current_file.write_bytes(b"existing WAV")
        raise CaptureStartError("합성 시작 실패", stage)

    capture = AsyncMock(side_effect=launch)
    monkeypatch.setattr(recorder, "_start_zoom_capture", capture)
    return capture


def error_events(recorder):
    return [
        c.args[1]
        for c in recorder._broadcast_event.await_args_list
        if c.args[0] == "recording_error"
    ]


@pytest.mark.parametrize("second", ["ready", "transient", "permission", "generic"])
async def test_same_call_retries_once_and_only_publishes_final_outcome(
    recording, monkeypatch, second
):
    recorder, detector, notice, _ = recording
    capture = simulate_capture(recorder, monkeypatch, ["transient", second])
    await detector.check_once()
    notice.assert_not_called()
    assert not error_events(recorder) and not recorder.is_recording
    # 별도 조회와 폴링이 겹쳐도 한 번만 재시도한다.
    await asyncio.gather(detector.check_once(), detector.check_once())
    assert capture.await_count == 2
    assert recorder.is_recording == (second == "ready")
    if second == "ready":
        notice.assert_not_called()
        assert recorder.get_status()["last_error"] is None
        assert not error_events(recorder)
        assert [c.args[0] for c in recorder._broadcast_event.await_args_list].count(
            "recording_started"
        ) == 1
        await recorder.stop_recording()
    else:
        notice.assert_called_once()
        assert error_events(recorder) == [recorder.get_status()["last_error"]]
        assert error_events(recorder)[0]["error_code"] == (1 if second == "permission" else 5)


@pytest.mark.parametrize(
    "exception", [OSError("launch"), CaptureStartError("start", "startup"), None]
)
async def test_retry_that_never_reaches_recorder_outcome_keeps_first_failure(
    recording, monkeypatch, exception
):
    recorder, detector, notice, _ = recording
    simulate_capture(recorder, monkeypatch, ["transient"])
    await detector.check_once()
    monkeypatch.setattr(recorder, "start_recording", AsyncMock(side_effect=exception))
    await detector.check_once()
    await detector.check_once()
    notice.assert_called_once()
    assert len(error_events(recorder)) == 1
    assert error_events(recorder)[0]["error_code"] == 5


@pytest.mark.parametrize("source", ["inactive", "pgrep", "pgrep-timeout", "check_error"])
async def test_unconfirmed_next_sample_finishes_first_failure_once(recording, monkeypatch, source):
    recorder, detector, notice, zoom_samples = recording
    capture = simulate_capture(recorder, monkeypatch, ["transient"])
    await detector.check_once()
    if source == "check_error":
        zoom_samples.side_effect = ZoomActivityError("synthetic check failure")
        with pytest.raises(ProcessCheckError):
            await detector.check_once()
        zoom_samples.side_effect = None
    else:
        zoom_samples.return_value = (
            INACTIVE if source == "inactive" else ZoomActivityResult(True, source)
        )
        await detector.check_once()
    zoom_samples.return_value = ACTIVE
    await detector.check_once()
    capture.assert_awaited_once()
    notice.assert_called_once()
    assert len(error_events(recorder)) == 1


@pytest.mark.parametrize(
    "first", ["permission", "permanent", "partial", "input_seen", "process_only"]
)
async def test_permanent_uncertain_and_recorded_starts_are_never_retried(
    recording, monkeypatch, first
):
    recorder, detector, notice, zoom_samples = recording
    if first == "process_only":
        zoom_samples.return_value = ZoomActivityResult(True, "pgrep")
    capture = simulate_capture(
        recorder, monkeypatch, ["transient" if first == "process_only" else first]
    )
    await detector.check_once()
    zoom_samples.return_value = ACTIVE
    await detector.check_once()
    capture.assert_awaited_once()
    notice.assert_called_once()
    assert len(error_events(recorder)) == 1
    if first == "partial":
        assert error_events(recorder)[0]["partial_files_preserved"]
        assert len(list(recorder._temp_dir.glob("*.wav"))) == 1


def client_for(recorder, detector):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.recorder = recorder
    app.state.zoom_detector = detector
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost")


@pytest.mark.parametrize("manual", ["start_stop", "stop"])
async def test_manual_request_blocks_retry_even_if_manual_recording_is_already_idle(
    recording, monkeypatch, manual
):
    recorder, detector, notice, _ = recording
    capture = simulate_capture(recorder, monkeypatch, ["transient"])
    await detector.check_once()
    async with client_for(recorder, detector) as client:
        if manual == "start_stop":
            assert (await client.post("/api/recording/start")).status_code == 200
        response = await client.post("/api/recording/stop")
        assert response.status_code == (200 if manual == "start_stop" else 409)
    await detector.check_once()
    capture.assert_awaited_once()
    notice.assert_not_called()
    assert not recorder.is_recording


async def test_meeting_end_after_recovery_does_not_stop_replacement_manual_session(
    recording, monkeypatch
):
    recorder, detector, _, zoom_samples = recording
    simulate_capture(recorder, monkeypatch, ["transient", "ready"])
    await detector.check_once()
    await detector.check_once()
    async with client_for(recorder, detector) as client:
        assert (await client.post("/api/recording/stop")).status_code == 200
        assert (await client.post("/api/recording/start")).status_code == 200
        zoom_samples.return_value = INACTIVE
        await detector.check_once()
        assert not await detector.check_once()
        assert recorder.is_recording
        assert (await client.post("/api/recording/stop")).status_code == 200


async def test_stop_requested_while_first_helper_is_failing_prevents_late_retry(
    recording, monkeypatch
):
    recorder, detector, notice, _ = recording
    simulated = simulate_capture(recorder, monkeypatch, ["transient"])
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_stop(meeting_id):
        started.set()
        await release.wait()
        await simulated(meeting_id)

    monkeypatch.setattr(recorder, "_start_zoom_capture", wait_for_stop)
    initial = asyncio.create_task(detector.check_once())
    await asyncio.wait_for(started.wait(), 1)
    async with client_for(recorder, detector) as client:
        # 수동 요청은 녹음기 잠금에서 대기하기 전에 자동 재시도를 취소해야 한다.
        accepted = asyncio.Event()
        cancel = detector.cancel_recording_retry

        def cancel_retry():
            cancel()
            accepted.set()

        monkeypatch.setattr(detector, "cancel_recording_retry", cancel_retry)
        stop = asyncio.create_task(client.post("/api/recording/stop"))
        try:
            await asyncio.wait_for(accepted.wait(), 1)
        finally:
            release.set()
        await initial
        assert (await stop).status_code == 409
    await detector.check_once()
    simulated.assert_awaited_once()
    notice.assert_not_called()


async def test_disabled_manual_start_does_not_return_success(recording):
    recorder, detector, _, _ = recording
    recorder._recording_config.enabled = False
    async with client_for(recorder, detector) as client:
        assert (await client.post("/api/recording/start")).status_code == 409
    assert not recorder.is_recording


async def test_manual_start_failure_matches_status_and_websocket_identity(recording, monkeypatch):
    recorder, detector, notice, _ = recording
    capture = simulate_capture(recorder, monkeypatch, ["permission"])
    monkeypatch.setattr(recorder, "_start_singletrack_recording", capture)
    async with client_for(recorder, detector) as client:
        response = await client.post("/api/recording/start")
        saved = (await client.get("/api/recording/status")).json()["last_error"]
    assert response.status_code == 500
    assert response.json() == {"detail": "합성 시작 실패", "recording_error": saved}
    assert saved["phase"] == "startup" and saved["error_code"] == 1
    assert error_events(recorder) == [saved]
    notice.assert_called_once()


async def test_meeting_listener_can_recheck_activity_without_duplicate_start(
    recording, monkeypatch
):
    recorder, detector, _, _ = recording
    capture = simulate_capture(recorder, monkeypatch, ["ready"])
    samples = []

    async def recheck(active):
        if active:
            samples.append(await detector.check_once())

    detector.on_meeting_change(recheck)
    await asyncio.wait_for(detector.check_once(), 1)
    assert samples == [True]
    capture.assert_awaited_once()
    await recorder.stop_recording()


async def test_existing_manual_recording_remains_unowned_on_zoom_start_and_end(
    recording, monkeypatch
):
    recorder, detector, _, zoom_samples = recording
    capture = simulate_capture(recorder, monkeypatch, [])
    async with client_for(recorder, detector) as client:
        assert (await client.post("/api/recording/start")).status_code == 200
        await detector.check_once()
        zoom_samples.return_value = INACTIVE
        await detector.check_once()
        await detector.check_once()
        capture.assert_not_awaited()
        assert recorder.is_recording and recorder._zoom_topic is None
        assert (await client.post("/api/recording/stop")).status_code == 200


async def test_new_call_rearms_auto_start_and_only_stops_its_own_recording(recording, monkeypatch):
    recorder, detector, notice, zoom_samples = recording
    capture = simulate_capture(recorder, monkeypatch, ["transient", "transient", "ready"])
    await detector.check_once()
    await detector.check_once()
    notice.assert_called_once()
    zoom_samples.return_value = INACTIVE
    await detector.check_once()
    await detector.check_once()
    zoom_samples.return_value = ACTIVE
    await detector.check_once()
    assert recorder.is_recording
    assert recorder._zoom_topic is not None and recorder._zoom_topic is detector._recording_topic
    zoom_samples.return_value = INACTIVE
    await detector.check_once()
    await detector.check_once()
    assert not recorder.is_recording
    assert capture.await_count == 3
    notice.assert_called_once()


@pytest.mark.parametrize("target", ["current", "previous", "unspecified"])
async def test_manual_stop_cancels_only_matching_resume_before_waiting_for_recorder(
    recording, monkeypatch, target
):
    recorder, detector, _, _ = recording
    simulate_capture(recorder, monkeypatch, ["ready"])
    await detector.check_once()
    requested = {"current": recorder._meeting_id, "previous": "older_call", "unspecified": None}
    recorder._recovering = True
    recorder._first_audio_levels.clear()
    entered = asyncio.Event()
    stop = recorder.stop_recording_with_outcome

    async def observe_stop(**kwargs):
        entered.set()
        return await stop(**kwargs)

    monkeypatch.setattr(recorder, "stop_recording_with_outcome", observe_stop)
    async with client_for(recorder, detector) as client:
        async with recorder._state_lock:
            pending = asyncio.create_task(
                client.post("/api/recording/stop", json={"meeting_id": requested[target]})
            )
            await asyncio.wait_for(entered.wait(), 1)
            if target == "previous":
                assert (await asyncio.wait_for(asyncio.shield(pending), 1)).status_code == 409
            else:
                assert not pending.done()
            interrupted = recorder._first_audio_levels.is_set()
            recorder._recovering = False
        response = await pending
        if target == "previous":
            assert response.status_code == 409 and recorder.is_recording
            assert (await client.post("/api/recording/stop")).status_code == 200
        else:
            assert response.status_code == 200 and not recorder.is_recording
        assert interrupted == (target != "previous")


async def test_late_stop_for_another_call_cannot_cancel_pending_automatic_start(
    recording, monkeypatch
):
    recorder, detector, _, _ = recording
    simulate_capture(recorder, monkeypatch, ["transient", "ready"])
    await detector.check_once()
    async with client_for(recorder, detector) as client:
        response = await client.post("/api/recording/stop", json={"meeting_id": "older_call"})
    assert response.status_code == 409
    await detector.check_once()
    assert recorder.is_recording
    await recorder.stop_recording()
