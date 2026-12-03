"""합성 Zoom 캡처를 중간 종료해 실제 프로세스, 파일, 정지 경합을 검증한다."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.routers.recording import router
from config import AppConfig, PathsConfig
from core.recording_recovery import _wav_header, load_recording_parts, pending_recording_manifests
from core.zoom_topic import ZoomTopicObservation
from steps.recorder import AudioRecorder, FFmpegRecordError
from steps.zoom_activity import ZoomActivityResult
from steps.zoom_capture_session import ChannelActivity
from steps.zoom_detector import ZoomDetector

_HELPER = r"""
import os, pathlib, select, sys
target, gate, header, finished, number, mode = sys.argv[1:]
pcm = bytes([int(number), 1, int(number) + 4, 2]) * 160
path = pathlib.Path(target)
path.write_bytes(bytes.fromhex(header) + pcm)
if mode != "waiting":
    print("frame:160\nlavfi.astats.1.RMS_level=-20\nlavfi.astats.2.RMS_level=-18", flush=True)
while True:
    if pathlib.Path(gate).exists():
        if mode == "bare":
            os._exit(2)
        stage = "wav_write" if mode == "disk" else "input_layout"
        code = 1 if mode == "permission" else 7
        domain = "RecapCapture"
        if mode in ("os-denied", "device-gone"):
            domain = "NSOSStatusErrorDomain"
            code = -10847 if mode == "os-denied" else int.from_bytes(b"!dev", "big")
        print('capture-failure={"stage":"%s","error_domain":"%s","error_code":%s}' %
              (stage, domain, code), file=sys.stderr, flush=True)
        os._exit(2)
    if select.select([sys.stdin], [], [], .01)[0]:
        sys.stdin.buffer.read(1)
        path.write_bytes(bytes.fromhex(finished) + pcm)
        sys.exit(0)
"""


@pytest.fixture
async def call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    recorder = AudioRecorder(AppConfig(paths=PathsConfig(base_dir=str(tmp_path))))
    recorder._min_duration = 0
    event, complete, verify = AsyncMock(), AsyncMock(), AsyncMock(return_value=True)
    recorder.on_recording_complete(complete)
    recorder.on_zoom_recovery_check(verify)
    monkeypatch.setattr(recorder, "_broadcast_event", event)
    monkeypatch.setattr("steps.recorder.use_zoom_tap", lambda _: True)
    modes = {}
    created = []

    def command(path, rate):
        number = len(created) + 1
        created.append(path)
        return [
            sys.executable,
            "-c",
            _HELPER,
            str(path),
            str(tmp_path / f"fail{number}"),
            _wav_header(rate, 0).hex(),
            _wav_header(rate, 160).hex(),
            str(number),
            modes.get(number, "normal"),
        ]

    monkeypatch.setattr(
        "steps.recorder.ZoomAudioActivityChecker.tap_command", AsyncMock(side_effect=command)
    )

    async def start():
        await recorder.start_recording("meeting", zoom_meeting=True)
        recorder.track_zoom_topic(ZoomTopicObservation())

    try:
        yield SimpleNamespace(
            rec=recorder,
            event=event,
            complete=complete,
            verify=verify,
            modes=modes,
            paths=created,
            start=start,
            fail=lambda i: (tmp_path / f"fail{i}").touch(),
            manifest=recorder._temp_dir / "meeting.parts.json",
        )
    finally:
        await recorder.cleanup()


async def _until(condition):
    async with asyncio.timeout(6):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("change", ["same_call", "new_pid", "new_topic"])
async def test_watchdog_waits_for_route_and_rechecks_call_after_first_frame(
    call: Any, monkeypatch: pytest.MonkeyPatch, change: str
):
    """실제 자식 종료 뒤 첫 시도와 첫 프레임 확인 시점 모두 장치 교체 공백을 주입한다."""
    detector = ZoomDetector(call.rec._config)
    detector.bind_recorder(call.rec)
    monkeypatch.setattr("steps.zoom_detector._RESUME_RECHECK_DELAYS", (0,))
    active = ZoomActivityResult(True, "coreaudio", 1, (101,))
    inactive = ZoomActivityResult(False, "coreaudio")
    restored = ZoomActivityResult(True, "coreaudio", 1, (202,)) if change == "new_pid" else active
    samples = AsyncMock(side_effect=[active, inactive, restored, inactive, active])
    monkeypatch.setattr(detector._activity_checker, "check", samples)
    topics = AsyncMock(
        side_effect=[
            ("회의 A", False, True),
            ("회의 B" if change == "new_topic" else "회의 A", False, True),
        ]
    )
    monkeypatch.setattr(detector._activity_checker, "read_meeting_topic", topics)
    await detector.check_once()
    call.rec._zoom_topic.observe("회의 A")
    call.fail(1)
    await _until(lambda: bool(call.rec.get_status()["gaps"]) or not call.rec.is_recording)
    if change == "same_call":
        assert samples.await_count == 5 and topics.await_count == 2
        assert len(call.paths) == 2
        result = await call.rec.stop_recording()
        assert result is not None and len(result.gaps) == 1
        call.complete.assert_awaited_once()
    else:
        await _until(lambda: call.rec._zoom_capture is None)
        parts = load_recording_parts(call.paths[0].with_suffix(".parts.json"))
        assert [part.confirmed for part in parts] == (
            [True] if change == "new_pid" else [True, False]
        )
        assert call.rec.get_status()["last_error"]["error_code"] == 7
        call.complete.assert_not_awaited()


async def test_stop_interrupts_route_recheck_delay_without_opening_another_helper(
    call: Any, monkeypatch: pytest.MonkeyPatch
):
    detector = ZoomDetector(call.rec._config)
    detector.bind_recorder(call.rec)
    monkeypatch.setattr("steps.zoom_detector._RESUME_RECHECK_DELAYS", (10,))
    samples = AsyncMock(
        side_effect=[
            ZoomActivityResult(True, "coreaudio", 1, (101,)),
            ZoomActivityResult(False, "coreaudio"),
        ]
    )
    monkeypatch.setattr(detector._activity_checker, "check", samples)
    topics = AsyncMock(return_value=("", False, False))
    monkeypatch.setattr(detector._activity_checker, "read_meeting_topic", topics)
    await detector.check_once()
    call.fail(1)
    await _until(lambda: samples.await_count == 2)
    with pytest.raises(FFmpegRecordError):
        await asyncio.wait_for(call.rec.stop_recording(), 2)
    assert samples.await_count == 2 and len(call.paths) == 1
    topics.assert_not_awaited()
    assert not call.rec.is_recording and call.paths[0].is_file()


@pytest.mark.parametrize("short", [False, True])
async def test_resume_preserves_both_channels_and_publishes_one_timeline(call: Any, short: bool):
    rec = call.rec
    if short:
        rec._min_duration = 1
    await call.start()
    guard = rec._max_duration_task
    call.fail(1)
    await _until(lambda: len(rec.get_status()["gaps"]) == 1)
    assert rec.is_recording and rec._max_duration_task is guard
    live_gaps = rec.get_status()["gaps"]
    assert rec.get_status()["meeting_id"] == "meeting" and not rec.get_status()["last_error"]
    assert call.verify.await_count == 2
    assert not pending_recording_manifests(rec._temp_dir)
    result, outcome = await rec.stop_recording_with_outcome()
    assert result and outcome and result.short_recording == short and outcome["saved"]
    assert outcome["gaps"] == result.gaps == rec.get_status()["last_stop"]["gaps"]
    assert live_gaps == result.gaps
    metadata = json.loads(result.file_path.with_suffix(".recovery.json").read_text())
    assert metadata["gaps"] == result.gaps
    assert metadata["parts"][0]["failure"]["error_code"] == 7
    with wave.open(str(result.file_path), "rb") as wav:
        assert wav.getnchannels() == 2
        pcm = wav.readframes(wav.getnframes())
    assert pcm[:640] == bytes([1, 1, 5, 2]) * 160
    assert pcm[-640:] == bytes([2, 1, 6, 2]) * 160
    assert len(pcm) > 1280 and not any(pcm[640:-640])
    events = [entry.args[0] for entry in call.event.await_args_list]
    assert events.count("recording_started") == events.count("recording_stopped") == 1
    assert "recording_error" not in events
    assert call.complete.await_count == int(not short)
    assert any(entry.args[1].get("state") == "recovering" for entry in call.event.await_args_list)


async def test_cancel_during_merge_still_publishes_one_outcome_and_one_callback(
    call: Any, monkeypatch: pytest.MonkeyPatch
):
    from core.recording_recovery import merge_recording_parts

    await call.start()
    call.fail(1)
    await _until(lambda: bool(call.rec.get_status()["gaps"]))
    entered, release = threading.Event(), threading.Event()

    def pause_merge(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return merge_recording_parts(*args, **kwargs)

    monkeypatch.setattr("steps.recorder.merge_recording_parts", pause_merge)
    stop = asyncio.create_task(call.rec.stop_recording())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        stop.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await stop
    saved = call.rec.get_status()["last_stop"]
    assert saved["saved"] and len(saved["files"]) == 1
    assert await call.rec.stop_recording_with_outcome() == (None, saved)
    call.complete.assert_awaited_once()
    assert sum(item.args[0] == "recording_stopped" for item in call.event.await_args_list) == 1


@pytest.mark.parametrize("mode", ["permission", "os-denied", "disk"])
async def test_permanent_failure_preserves_last_part_and_skips_restart(call: Any, mode: str):
    call.modes[1] = mode
    await call.start()
    call.fail(1)
    await _until(lambda: not call.rec.is_recording and call.rec._process is None)
    assert len(call.paths) == 1 and call.paths[0].exists()
    call.verify.assert_not_awaited()
    assert call.rec.get_status()["last_error"]["partial_files_preserved"]
    call.complete.assert_not_awaited()


async def test_repeated_interruptions_are_bounded_and_keep_all_sources(call: Any):
    call.modes[1] = "device-gone"
    call.modes[2] = "bare"
    await call.start()
    for index in (1, 2):
        call.fail(index)
        await _until(lambda count=index: len(call.rec.get_status()["gaps"]) == count)
    call.fail(3)
    await _until(lambda: call.rec._zoom_capture is None)
    assert len(call.paths) == 3 and all(path.is_file() for path in call.paths)
    assert len(load_recording_parts(call.manifest)) == 3
    failure = call.rec.get_status()["last_error"]
    assert len(failure["gaps"]) == 2 and len(failure["partial_file_names"]) == 3
    assert sum(item.args[0] == "recording_error" for item in call.event.await_args_list) == 1
    call.complete.assert_not_awaited()


@pytest.mark.parametrize("same_before", [True, False])
async def test_other_meeting_never_enters_the_joined_recording(call: Any, same_before: bool):
    call.verify.side_effect = [same_before, False]
    await call.start()
    call.fail(1)
    await _until(lambda: call.rec._zoom_capture is None)
    parts = load_recording_parts(call.manifest)
    assert [part.confirmed for part in parts] == ([True, False] if same_before else [True])
    assert all(path.exists() for path in call.paths)
    assert call.rec.get_status()["last_error"]["error_code"] == 7
    call.complete.assert_not_awaited()


async def test_stop_interrupts_frame_wait_and_never_claims_unverified_segment(call: Any):
    call.modes[2] = "waiting"
    await call.start()
    call.fail(1)
    await _until(lambda: len(call.paths) == 2 and call.paths[1].exists())
    assert call.rec.get_status()["state"] == "recovering"
    assert await call.rec.stop_recording_with_outcome(expected_meeting_id="other") == (None, None)
    with pytest.raises(FFmpegRecordError):
        await asyncio.wait_for(call.rec.stop_recording(), 4)
    assert not call.rec.is_recording and call.rec._process is None
    assert "자동 재개를 취소" in call.rec.get_status()["last_error"]["error"]
    assert [part.confirmed for part in load_recording_parts(call.manifest)] == [True, False]
    call.complete.assert_not_awaited()


@pytest.mark.parametrize("cancel_watchdog", [False, True])
async def test_interrupting_identity_check_releases_lock_and_preserves_first_diagnostic(
    call: Any, cancel_watchdog: bool
):
    entered = asyncio.Event()

    async def blocked(_session):
        entered.set()
        await asyncio.Event().wait()

    call.verify.side_effect = blocked
    await call.start()
    watchdog = call.rec._capture_watchdog_task
    call.fail(1)
    await asyncio.wait_for(entered.wait(), 3)
    if cancel_watchdog:
        watchdog.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(watchdog, 2)
    else:
        with pytest.raises(FFmpegRecordError):
            await asyncio.wait_for(call.rec.stop_recording(), 2)
    assert not call.rec.is_recording and call.rec._process is None
    assert len(call.paths) == 1 and call.paths[0].exists()
    assert call.rec.get_status()["last_error"]["error_code"] == 7
    assert len(pending_recording_manifests(call.rec._temp_dir)) == 1


async def test_live_helper_with_stalled_frames_is_closed_before_new_process(call: Any):
    await call.start()
    old = call.rec._process
    call.rec._audio_levels_at = call.rec._capture_started_at = 0.0
    await _until(lambda: bool(call.rec.get_status()["gaps"]))
    assert old.returncode == 0 and old is not call.rec._process
    assert load_recording_parts(call.manifest)[0].failure["stage"] == "frame_stall"
    await call.rec.stop_recording()
    call.complete.assert_awaited_once()


async def test_failed_join_keeps_originals_and_emits_no_completion(
    call: Any, monkeypatch: pytest.MonkeyPatch
):
    await call.start()
    call.fail(1)
    await _until(lambda: bool(call.rec.get_status()["gaps"]))

    def full_disk(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr("steps.recorder.merge_recording_parts", full_disk)
    with pytest.raises(FFmpegRecordError):
        await call.rec.stop_recording()
    assert all(path.is_file() for path in call.paths)
    assert call.manifest.exists() and not list(call.rec._audio_input_dir.glob("*.wav"))
    call.complete.assert_not_awaited()


@pytest.mark.parametrize(
    ("mic", "system", "quiet"),
    [(-90, -24, "mic"), (-24, -90, "system"), (-90, -90, None), (-82, -24, None)],
)
def test_channel_advisory_requires_sustained_asymmetry_and_clears_on_return(mic, system, quiet):
    activity = ChannelActivity()
    for tick in range(120):
        activity.observe(tick / 4, mic, system)
        assert activity.quiet is None
    activity.observe(30, mic, system)
    assert activity.quiet == quiet
    activity.observe(30.25, -35, -28)
    assert activity.quiet is None


async def test_stop_during_reconnect_returns_original_event_once(call: Any) -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.recorder = call.rec
    call.modes[2] = "waiting"
    await call.start()
    call.fail(1)
    await _until(lambda: len(call.paths) == 2 and call.paths[1].exists())
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/api/recording/status")).json()["state"] == "recovering"
        stopped = await asyncio.wait_for(
            client.post("/api/recording/stop", json={"meeting_id": "meeting"}), 4
        )
        status = (await client.get("/api/recording/status")).json()
    assert stopped.status_code == 409
    failure = stopped.json()["recording_error"]
    assert status["state"] == "idle" and status["last_error"] == failure
    assert failure["error_code"] == 7 and failure["exit_code"] == 2
    assert "자동 재개를 취소" in failure["error"]
    assert [
        event.args[1] for event in call.event.await_args_list if event.args[0] == "recording_error"
    ] == [failure]
    assert all(path.is_file() for path in call.paths)
