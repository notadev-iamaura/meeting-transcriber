"""기존 v2 마이크 보고서를 명시적으로 갱신할 때의 공개 API 계약."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.io_utils import atomic_write_json_pinned
from core.mic_transcription import _clip_mic_gap_segments, _new_mic_rows
from core.recording_channels import PreparedRecordingTrack
from steps.transcriber import (
    EmptyTranscriptError,
    ModelNotAvailableError,
    TranscriptionError,
    TranscriptResult,
    TranscriptSegment,
)
from tests import test_mic_transcription as mic_api

meeting = mic_api.env


def test_whisper_rounding_clamps_only_new_gap_rows_and_rejects_actual_overlap() -> None:
    start, end = 10.878125, 12.121875
    clips = [[start, end]]
    adjacent = [
        dict(speaker="나", text="앞 자막", start=8, end=start),
        dict(speaker="나", text="뒤 자막", start=end, end=14),
    ]
    exact_clip = TranscriptSegment("복구할 문장", round(start, 4), round(end, 4))
    earlier = TranscriptSegment("실제로 앞 자막과 겹침", 10.8780, 11.9)
    later = TranscriptSegment("실제로 뒤 자막과 겹침", 11.2, 12.1220)
    clipped = _clip_mic_gap_segments([earlier, exact_clip, later], clips, clips)
    assert [(seg.text, seg.start, seg.end) for seg in clipped] == [(exact_clip.text, start, end)]
    assert exact_clip.start == 10.8781 and exact_clip.end == 12.1219
    assert _new_mic_rows({"utterances": adjacent}, [clipped[0].to_dict()], 0.0)
    assert [adjacent[0]["end"], adjacent[1]["start"]] == [start, end]


@pytest.mark.parametrize(("previous", "after"), [("complete", "partial"), ("partial", "complete")])
async def test_recheck_v2_compares_original_audio_against_current_edits_once(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, previous: str, after: str
) -> None:
    report = meeting.cp / "mic_transcription.json"
    old_spans = [[6, 8]] if previous == "partial" else []
    atomic_write_json_pinned(
        report, dict(version=2, status=previous, uncovered_intervals=old_spans)
    )
    prior = report.read_bytes()
    own = dict(meeting.original["utterances"][0], speaker="나", start=1, end=4, text="직접 편집")
    rows = [own, *meeting.original["utterances"]]
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=rows))
    minutes = meeting.cp / "summarize.json"
    minutes.write_text('{"summary":"사용자가 작성한 회의록"}')
    original = [p.read_bytes() for p in (meeting.source, minutes, meeting.audio)]
    cores = ((1.0, 4.0), (12.0, 18.0)) if after == "partial" else ((1.0, 4.0),)
    prepare = Mock(
        side_effect=lambda wav, *_: PreparedRecordingTrack(wav, (0, 20), -24, cores, cores)
    )
    monkeypatch.setattr("core.mic_transcription.prepare_recording_track", prepare)

    for endpoint in ("mic-transcription", "transcript"):
        response = await mic_api.request(meeting, "GET", endpoint)
        assert response.status_code == 200, response.text
        state = (
            response.json()
            if endpoint == "mic-transcription"
            else response.json()["mic_transcription"]
        )
        assert (state["status"], state["gap_evidence_version"], state["uncovered_intervals"]) == (
            previous,
            2,
            old_spans,
        )
        assert state["recheck_available"]
        assert state["short_recheck_available"]
    assert report.read_bytes() == prior
    prepare.assert_not_called()

    first, again = await asyncio.gather(
        *(mic_api.request(meeting, "POST", "mic-transcription/recheck") for _ in range(2))
    )
    assert first.status_code == again.status_code == 200, first.text
    assert first.json() == again.json()
    state = first.json()
    assert state["status"] == after and state["gap_evidence_version"] == 4
    assert not state["recheck_available"]
    assert state["short_recheck_available"]
    assert state["uncovered_intervals"] == ([[12.0, 18.0]] if after == "partial" else [])
    assert json.loads(report.read_text())["version"] == 4
    prepare.assert_called_once()

    # 구형 완료 저널이 복구되더라도 방금 마친 원음 검사 결과가 대체되지 않아야 한다.
    atomic_write_json_pinned(
        meeting.cp / "mic_retry.json",
        dict(
            version=2, phase="complete", no_change=True, request_id="", review_speech_intervals=[]
        ),
    )
    upgraded = report.read_bytes()
    await meeting.pipeline.retry_mic(
        meeting.audio, meeting.mid, stt_model=meeting.config.stt.model_name
    )
    assert report.read_bytes() == upgraded
    assert [p.read_bytes() for p in (meeting.source, minutes, meeting.audio)] == original
    meeting.pipeline._transcribe_wav.assert_not_awaited()
    meeting.reindex.assert_not_awaited()


@pytest.mark.parametrize(
    ("version", "status", "result_code"),
    [(2, "empty", 200), (2, "no_speech", 200), (2, "retry_failed", 409), (5, "partial", 409)],
)
async def test_other_statuses_and_newer_reports_are_preserved(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, version: int, status: str, result_code: int
) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(report, dict(version=version, status=status))
    prior = report.read_bytes()
    prepare = Mock()
    monkeypatch.setattr("core.mic_transcription.prepare_recording_track", prepare)
    state = (await mic_api.request(meeting, "GET", "mic-transcription")).json()
    assert (
        state["status"] == status
        and not state["recheck_available"]
        and not state["short_recheck_available"]
    )
    response = await mic_api.request(meeting, "POST", "mic-transcription/recheck")
    assert response.status_code == result_code
    assert report.read_bytes() == prior
    prepare.assert_not_called()


@pytest.mark.parametrize(
    ("version", "status"), [(1, "partial"), (2, "complete"), (3, "complete"), (3, "partial")]
)
async def test_opt_in_short_speech_checks_live_mic_wav_once_and_keeps_originals(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, version: int, status: str
) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(
        report,
        dict(
            version=version,
            status=status,
            model="local-test",
            uncovered_intervals=[],
            short_speech_checked=version == 3,
        ),
    )
    own = dict(meeting.original["utterances"][0], speaker="나", start=1, end=4, text="직접 편집")
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=[own]))
    before = meeting.source.read_bytes(), meeting.audio.read_bytes()

    async def confirm(track, rows, settings, model):
        assert track.path.is_file() and track.path != meeting.audio
        assert rows == [own] and model == "local-test"
        return [[8.2, 9.2], [8.2, 9.2]]

    verify = AsyncMock(side_effect=confirm)
    monkeypatch.setattr(meeting.pipeline, "_verify_short_mic_gaps", verify)
    before_check = (await mic_api.request(meeting, "GET", "mic-transcription")).json()
    assert before_check["short_recheck_available"]
    endpoint = "mic-transcription/recheck?verify_short_speech=true"
    first, duplicate = await asyncio.gather(
        *(mic_api.request(meeting, "POST", endpoint) for _ in range(2))
    )
    assert first.status_code == duplicate.status_code == 200, first.text
    assert first.json() == duplicate.json()
    state = first.json()
    assert state["status"] == "partial" and state["uncovered_intervals"] == [[8.2, 9.2]]
    assert not state["recheck_available"] and not state["short_recheck_available"]
    saved = json.loads(report.read_text())
    assert saved["version"] == 4 and saved["short_speech_checked"]
    assert (meeting.source.read_bytes(), meeting.audio.read_bytes()) == before
    verify.assert_awaited_once()
    meeting.pipeline._transcribe_wav.assert_not_awaited()
    meeting.reindex.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "status"), [(TranscriptionError, 409), (ModelNotAvailableError, 503)]
)
async def test_failed_optional_decoder_retains_previous_check_and_can_repeat(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, error: type[Exception], status: int
) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(
        report, dict(version=3, status="partial", uncovered_intervals=[[7, 10]])
    )
    own = dict(meeting.original["utterances"][0], speaker="나", start=1, end=4)
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=[own]))
    before = report.read_bytes()
    verify = AsyncMock(side_effect=[error("단문 대조 실패"), []])
    monkeypatch.setattr(meeting.pipeline, "_verify_short_mic_gaps", verify)
    quick = await mic_api.request(meeting, "POST", "mic-transcription/recheck")
    assert quick.status_code == 200 and quick.json()["short_recheck_available"]
    verify.assert_not_awaited()
    endpoint = "mic-transcription/recheck?verify_short_speech=true"
    failure = await mic_api.request(meeting, "POST", endpoint)
    assert failure.status_code == status and report.read_bytes() == before
    current = (await mic_api.request(meeting, "GET", "mic-transcription")).json()
    assert current["short_recheck_available"] and current["uncovered_intervals"] == [[7, 10]]
    success = await mic_api.request(meeting, "POST", endpoint)
    assert success.status_code == 200 and not success.json()["short_recheck_available"]
    assert verify.await_count == 2


async def test_opt_in_without_edge_candidates_never_starts_whisper(meeting: Any) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(report, dict(version=3, status="complete"))
    own = dict(meeting.original["utterances"][0], speaker="나", start=1, end=4)
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=[own]))
    response = await mic_api.request(
        meeting, "POST", "mic-transcription/recheck?verify_short_speech=true"
    )
    assert response.status_code == 200, response.text
    assert not response.json()["short_recheck_available"]
    meeting.pipeline._transcribe_wav.assert_not_awaited()


async def test_cancelling_short_check_interrupts_before_next_batch_without_publishing(
    meeting: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(report, dict(version=3, status="complete"))
    before = report.read_bytes()
    own = dict(meeting.original["utterances"][0], speaker="나", start=1, end=4)
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=[own]))
    monkeypatch.setattr(
        "core.mic_transcription.mic_caption_edge_candidates",
        lambda *_: [[i + 5.0, i + 5.5] for i in range(12)],
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def decode(path, **kwargs):
        started.set()
        await release.wait()
        return TranscriptResult([], "", "ko", str(path))

    meeting.pipeline._transcribe_wav.side_effect = decode
    task = asyncio.create_task(
        mic_api.request(meeting, "POST", "mic-transcription/recheck?verify_short_speech=true")
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task in done and report.read_bytes() == before
    meeting.pipeline._transcribe_wav.assert_awaited_once()
    assert (await mic_api.request(meeting, "GET", "mic-transcription")).json()[
        "short_recheck_available"
    ]


async def test_cancelled_wav_preparation_keeps_temp_file_and_lease_until_worker_exits(
    meeting: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = meeting.cp / "mic_transcription.json"
    atomic_write_json_pinned(report, dict(version=2, status="complete"))
    before = report.read_bytes()
    started = threading.Event()
    release = threading.Event()
    files = []

    def prepare(wav, *_):
        files.append(wav)
        started.set()
        assert release.wait(3) and wav.is_file()
        return None

    monkeypatch.setattr("core.mic_transcription.prepare_recording_track", prepare)
    acquired = asyncio.Event()

    async def contend():
        async with meeting.pipeline.meeting_mutation_coordinator.lease(meeting.mid):
            acquired.set()

    task = asyncio.create_task(mic_api.request(meeting, "POST", "mic-transcription/recheck"))
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    contender = asyncio.create_task(contend())
    try:
        await asyncio.sleep(0)
        assert not task.done() and not acquired.is_set()
        assert files[0].is_file()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await contender
    assert acquired.is_set() and not files[0].exists() and report.read_bytes() == before
    meeting.pipeline._transcribe_wav.assert_not_awaited()


@pytest.mark.parametrize("ordinary_gap", [False, True])
async def test_retry_publishes_the_verified_short_phrase_without_decoding_it_again(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, ordinary_gap: bool
) -> None:
    rows = [
        dict(
            meeting.original["utterances"][0],
            speaker="나",
            start=1,
            end=3,
            text="오늘 일정부터 살펴봅시다",
        ),
        dict(
            meeting.original["utterances"][1],
            speaker="나",
            start=4.5,
            end=7,
            text="다음 주제로 넘어가요",
        ),
    ]
    # 새 마이크 문장과 동시에 말한 상대의 편집 원문도 보존한다.
    rows.insert(1, dict(meeting.original["utterances"][0], start=3.1, end=4.4))
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=rows))
    extra = ((10.0, 11.5),) if ordinary_gap else ()
    spans = ((1, 3), (3.05, 4.45), (4.5, 7), *extra)
    clips = ((1, 7), *extra)
    monkeypatch.setattr(
        "core.mic_transcription.prepare_recording_track",
        lambda wav, *_: PreparedRecordingTrack(
            wav, tuple(t for span in clips for t in span), -24, clips, spans
        ),
    )
    phrase = "예약 내역을 확인합니다"
    result = TranscriptResult(
        [TranscriptSegment(phrase, 3.1, 4.4)], phrase, "ko", str(meeting.audio)
    )
    meeting.pipeline._transcribe_wav.side_effect = [
        result,
        EmptyTranscriptError("별도 구간 인식 실패"),
    ]
    assert (await mic_api.request(meeting, "POST", "mic-transcription/retry")).status_code == 202
    assert await meeting.worker._process_job(meeting.queue.get_job(meeting.job_id))
    calls = meeting.pipeline._transcribe_wav.await_args_list
    assert all(call.kwargs["selected_provider"] == "local" for call in calls)
    assert [call.kwargs["prepared_track"].clip_timestamps for call in calls] == [
        (3.05, 4.45),
        *extra,
    ]
    state = (await mic_api.request(meeting, "GET", "mic-transcription")).json()
    assert state["status"] == ("partial" if ordinary_gap else "complete")
    assert state["uncovered_intervals"] == [list(span) for span in extra]
    assert not state["short_recheck_available"]
    saved = json.loads((meeting.cp / "mic_transcription.json").read_text())
    assert saved["short_speech_checked"]
    assert saved["verified_caption_edges"] == []
    updated = json.loads(meeting.source.read_text())["utterances"]
    assert all(row in updated for row in rows)
    assert [row["text"] for row in updated if row not in rows] == [phrase]


@pytest.mark.parametrize("matching_field", ["text", "original_text"])
async def test_full_retry_rejects_caption_echo_in_short_gap_and_keeps_other_new_speech(
    meeting: Any, monkeypatch: pytest.MonkeyPatch, matching_field: str
) -> None:
    rows = [
        dict(
            meeting.original["utterances"][0],
            speaker="나",
            start=1,
            end=3,
            text="오늘 사용할 자료를 확인합니다",
            original_text="개발자가 사용량을 검토합니다",
        ),
        dict(
            meeting.original["utterances"][1],
            speaker="나",
            start=4.5,
            end=7,
            text="다음 주제로 넘어가요",
        ),
    ]
    atomic_write_json_pinned(meeting.source, dict(meeting.original, utterances=rows))
    spans = ((1, 3), (3.05, 4.45), (4.5, 7))
    clips = (1, 7, 10.5, 12.1)
    monkeypatch.setattr(
        "core.mic_transcription.prepare_recording_track",
        lambda wav, *_: PreparedRecordingTrack(wav, clips, -24, (*spans, (10.5, 12.1)), spans),
    )
    repeated = TranscriptSegment(rows[0][matching_field], 3.1, 4.4)
    extra = TranscriptSegment("후속 업무를 별도로 정합니다", 11, 12)
    meeting.pipeline._transcribe_wav.side_effect = [
        TranscriptResult([repeated], repeated.text, "ko", str(meeting.audio)),
        TranscriptResult([repeated, extra], extra.text, "ko", str(meeting.audio)),
    ]
    assert (await mic_api.request(meeting, "POST", "mic-transcription/retry")).status_code == 202
    assert await meeting.worker._process_job(meeting.queue.get_job(meeting.job_id))
    assert [
        call.kwargs["prepared_track"].clip_timestamps
        for call in meeting.pipeline._transcribe_wav.await_args_list
    ] == [(3.05, 4.45), clips]
    updated = json.loads(meeting.source.read_text())["utterances"]
    assert all(row in updated for row in rows)
    assert [row["text"] for row in updated if row not in rows] == [extra.text]
