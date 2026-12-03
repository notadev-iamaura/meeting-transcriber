"""합성 서버와 실제 SPA로 마이크 복구·녹음 저장 실패의 사용자 흐름을 검증한다."""

from __future__ import annotations

import io
import re
import wave

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from tests.ui.audio_recovery_fixture import MEETING_ID, audio_recovery_server

pytestmark = pytest.mark.ui


def _control(page: Page, action: str) -> None:
    """제품 API와 분리한 합성 검증 버튼을 누른다."""
    page.locator(f'[data-fixture="{action}"]').click()


def _open_mic_review(page: Page, count: int) -> None:
    page.locator(".viewer-more-actions summary").press("Enter")
    label = f"마이크 전사 구간 확인 ({count}개)" if count else "마이크 전사 구간 확인"
    page.get_by_role("button", name=label, exact=True).press("Enter")
    expect(page.locator("#viewerMicTitle")).to_be_focused()


def _send_event(page: Page, kind: str, data: dict) -> None:
    page.evaluate(
        "([kind, detail]) => document.dispatchEvent(new CustomEvent('ws:' + kind, {detail}))",
        [kind, data],
    )


def test_review_switches_tracks_at_the_same_missing_interval(browser: Browser) -> None:
    """키보드로 두 번째 구간을 재생하고 트랙 전환 시 똑같은 시각부터 비교한다."""
    with audio_recovery_server("partial") as fixture:
        fixture.mic.update(split_playback_available=True, uncovered_intervals=[[20, 22], [51, 59]])
        with io.BytesIO() as buffer:
            with wave.open(buffer, "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(8 * 8000 * 2))
            payload = buffer.getvalue()
        context = browser.new_context()
        page = context.new_page()
        try:
            page.route(
                "**/audio/clip?*",
                lambda route: route.fulfill(content_type="audio/wav", body=payload),
            )
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            _open_mic_review(page, 2)
            page.get_by_text("의심 구간 2개 듣기", exact=True).press("Enter")
            track = page.get_by_role("combobox", name="재생 트랙")
            track.select_option("mic")
            with page.expect_request("**/audio/clip?track=mic&start=51&end=59"):
                page.get_by_role("button", name="00:51–00:59 듣기").press("Enter")
            expect(page.get_by_role("button", name="재생 정지")).to_be_visible()
            for selected in ("system", "mix"):
                with page.expect_request(f"**/audio/clip?track={selected}&start=51&end=59"):
                    track.select_option(selected)
            page.get_by_role("button", name="재생 정지").click()
            expect(page.locator("audio")).to_have_count(0)
            expect(page.get_by_role("button", name="00:51–00:59 듣기")).to_be_visible()
        finally:
            context.close()


def test_home_mic_warning_opens_the_affected_meeting(browser: Browser) -> None:
    """홈에서 최초 누락 알림을 받고 해당 회의의 상태·재시도 화면으로 이동한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "mic-warning")
            expect(page.locator("#micGlobalWarning")).to_be_visible()
            page.get_by_role("button", name="해당 회의 확인", exact=True).click()
            expect(page).to_have_url(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            expect(page.locator("#micGlobalWarning")).to_be_hidden()
            _control(page, "mic-ready")
            expect(page.locator("#viewerMicRetry")).to_be_enabled()
        finally:
            context.close()


def test_global_mic_warning_can_close_or_yield_to_the_meeting_sidebar(browser: Browser) -> None:
    """홈 알림을 닫거나 목록으로 회의에 진입해도 회의별 복구 안내는 보존한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "mic-warning")
            page.get_by_role("button", name="마이크 알림 닫기").press("Enter")
            notice = page.locator("#micGlobalWarning")
            expect(notice).to_be_hidden()
            warning = fixture.mic_state("empty")
            _send_event(page, "mic_transcription_warning", warning)
            expect(notice).to_be_hidden()
            page.reload()
            expect(page.locator("#listContent .meeting-item").first).to_be_visible()
            _send_event(page, "mic_transcription_warning", warning)
            expect(notice).to_be_hidden()
            _send_event(page, "mic_transcription_warning", {**warning, "meeting_id": "other"})
            expect(notice).to_be_visible()
            page.get_by_role("button", name="마이크 알림 닫기").click()
            _send_event(
                page,
                "pipeline_status",
                {"meeting_id": MEETING_ID, "step": "transcribe", "status": "transcribing"},
            )
            _send_event(page, "mic_transcription_warning", warning)
            expect(notice).to_be_visible()
            page.locator(f'.meeting-item[data-meeting-id="{MEETING_ID}"]').click()
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            expect(notice).to_be_hidden()
        finally:
            context.close()


def test_batch_mic_warnings_stay_on_home_and_preserve_each_meeting(browser: Browser) -> None:
    with audio_recovery_server("complete") as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            meeting = page.locator(f'.meeting-item[data-meeting-id="{MEETING_ID}"]')
            expect(meeting).to_be_visible()
            notice = page.locator("#micGlobalWarning")
            for mid in ("meeting_a", "meeting_b", "meeting_a"):
                _send_event(
                    page, "mic_transcription_warning", {"meeting_id": mid, "status": "empty"}
                )
            expect(notice).to_have_attribute("data-meeting-id", "meeting_a")
            meeting.click()
            expect(notice).to_be_hidden()
            _send_event(
                page,
                "mic_transcription_warning",
                {"meeting_id": "meeting_c", "status": "low_volume"},
            )
            _send_event(
                page,
                "pipeline_status",
                {"meeting_id": "meeting_b", "step": "transcribe", "status": "transcribing"},
            )
            expect(notice).to_be_hidden()
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
            page.locator("#navHome").click()
            expect(notice).to_have_attribute("data-meeting-id", "meeting_a")
            _control(page, "mic-warning")
            close = notice.get_by_role("button", name="마이크 알림 닫기")
            close.click()
            expect(notice).to_contain_text("meeting_c")
            close.click()
            expect(notice).to_contain_text("합성 오디오 복구 검증")
            notice.get_by_role("button", name="해당 회의 확인").click()
            expect(page).to_have_url(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            expect(notice).to_be_hidden()
            page.locator("#navHome").click()
            expect(notice).to_be_hidden()
        finally:
            context.close()


@pytest.mark.parametrize("initial_status", ["empty", "low_volume"])
def test_mic_retry_preserves_remote_text_and_refreshes_only_after_success(
    browser: Browser, initial_status: str
) -> None:
    """실제 버튼 클릭 한 번으로 재시도하며 진행 중에도 기존 발화를 읽을 수 있다."""
    with audio_recovery_server(initial_status) as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            notice = page.locator("#viewerMicTranscription")
            expect(notice).to_be_visible()
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            retry = page.get_by_role("button", name="내 마이크만 다시 전사", exact=True)
            retry.click()
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            expect(notice).to_contain_text("기존 전사문은 계속 확인")
            assert fixture.retry_posts == 1
            _control(page, "mic-running")
            expect(notice).to_contain_text("다시 전사하고 있습니다")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            _control(page, "mic-complete")
            expect(notice).to_contain_text("내 마이크 전사를 반영했습니다")
            expect(page.locator(".utterance-text")).to_have_text(
                ["원래 상대방 발화", "복구된 내 발화"]
            )
            expect(page.locator("#viewerMicRetry")).to_be_hidden()
        finally:
            context.close()


def test_mic_retry_request_and_worker_failures_keep_retry_action(browser: Browser) -> None:
    """등록 오류와 실행 오류가 성공으로 보이지 않고 재시도 버튼이 회복된다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            _control(page, "request-failed")
            retry = page.locator("#viewerMicRetry")
            retry.click()
            expect(page.locator("#viewerMicError")).to_contain_text("합성 작업 등록 오류")
            expect(retry).to_be_enabled()
            fixture.retry_error = False
            retry.click()
            expect(retry).to_be_disabled()
            _control(page, "mic-failed")
            expect(page.locator("#viewerMicTitle")).to_have_text(
                "내 마이크 재전사를 완료하지 못했습니다"
            )
            expect(retry).to_be_enabled()
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
        finally:
            context.close()


def test_pending_mic_retry_recovers_without_websocket_event(browser: Browser) -> None:
    """화면을 다시 열었어도 진행 상태를 복원하고 이벤트 없이 폴링으로 결과를 갱신한다."""
    with audio_recovery_server("retry_queued") as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            _control(page, "mic-poll-complete")
            expect(page.locator("#viewerMicTitle")).to_have_text(
                "내 마이크 전사를 반영했습니다", timeout=5000
            )
            expect(page.locator(".utterance-text")).to_have_text(
                ["원래 상대방 발화", "복구된 내 발화"]
            )
        finally:
            context.close()


def test_partial_mic_retry_keeps_existing_self_and_remote_speech(browser: Browser) -> None:
    """저장된 일부 누락 후보는 검토를 열 때만 표시하며 재시도 후 양측 원문을 보존한다."""
    with audio_recovery_server("partial") as fixture:
        fixture.mic["uncovered_intervals"].extend([[None, 2], ["bad", 3], [-1, 2], [4, 3]])
        fixture.utterances.append({"speaker": "나", "text": "원래 내 발화", "start": 0, "end": 1})
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            meeting = page.locator(f'.meeting-item[data-meeting-id="{MEETING_ID}"]')
            expect(meeting).to_be_visible()
            _send_event(page, "mic_transcription_warning", fixture.mic)
            expect(page.locator("#micGlobalWarning")).to_be_hidden()
            meeting.click()
            expect(page.locator(".utterance-text")).to_have_count(2)
            notice = page.locator("#viewerMicTranscription")
            expect(notice).to_be_hidden()
            _open_mic_review(page, 2)
            expect(notice).not_to_have_class(re.compile("is-error"))
            expect(page.locator("#viewerMicMessage")).to_contain_text("이전 분석")
            page.get_by_role("button", name="구간 확인 닫기").press("Enter")
            _send_event(page, "mic_transcription_warning", fixture.mic)
            expect(notice).to_be_hidden()
            page.reload()
            _open_mic_review(page, 2)
            intervals = page.locator("#viewerMicIntervals")
            intervals.get_by_text("의심 구간 2개 듣기").click()
            expect(intervals.get_by_role("button")).to_have_text(
                ["00:20–00:23 듣기", "00:51–00:55 듣기"]
            )
            page.locator("#viewerMicRetry").click()
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            _control(page, "mic-complete")
            expect(page.locator("#viewerMicTitle")).to_have_text("내 마이크 전사를 반영했습니다")
            expect(page.locator(".utterance-text")).to_have_text(
                ["원래 상대방 발화", "원래 내 발화", "복구된 내 발화"]
            )
        finally:
            context.close()


@pytest.mark.parametrize("initial_status", ["complete", "unknown"])
def test_manual_mic_recheck_has_no_false_warning_or_false_addition(
    browser: Browser, initial_status: str
) -> None:
    """완료·과거 회의는 작은 수동 작업만 제공하고 추가0 결과를 성공 문구와 구별한다."""
    with audio_recovery_server(initial_status) as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
            page.locator(".viewer-more-actions summary").click()
            page.locator(".mic-track-retry").click()
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            _control(page, "mic-no-new")
            expect(page.locator("#viewerMicTitle")).to_have_text("새로 추가할 내 발화가 없습니다")
            expect(page.locator("#viewerMicMessage")).to_contain_text(
                "기존 발화와 편집을 그대로 보존"
            )
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
        finally:
            context.close()


@pytest.mark.parametrize("rechecked_status", ["partial", "complete"])
@pytest.mark.parametrize(("saved_status", "version"), [("partial", 1), ("complete", 2)])
def test_old_gap_review_rechecks_once_and_preserves_existing_text(
    browser: Browser, rechecked_status: str, saved_status: str, version: int
) -> None:
    with audio_recovery_server(saved_status) as fixture:
        fixture.mic.update(gap_evidence_version=version, recheck_available=True)
        context = browser.new_context()
        page = context.new_page()
        held: list[Route] = []
        try:
            page.route("**/mic-transcription/recheck", lambda route: held.append(route))
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
            _open_mic_review(page, 2 if saved_status == "partial" else 0)
            if saved_status == "complete":
                expect(page.locator("#viewerMicMessage")).to_contain_text("짧은 발화")
            recheck = page.locator("#viewerMicRecheck")
            with page.expect_request("**/mic-transcription/recheck"):
                recheck.click()
            expect(recheck).to_be_disabled()
            expect(page.locator("#viewerMicRetry")).to_be_disabled()
            recheck.dispatch_event("click")
            assert len(held) == 1 and held[0].request.method == "POST"
            held.pop().fulfill(status=503, json={"detail": "합성 읽기 오류"})
            expect(page.locator("#viewerMicError")).to_contain_text("구간 확인 실패")
            if saved_status == "partial":
                expect(page.locator("#viewerMicIntervals summary")).to_have_text(
                    "의심 구간 2개 듣기"
                )
            else:
                expect(page.locator("#viewerMicIntervals")).to_be_hidden()
            with page.expect_request("**/mic-transcription/recheck"):
                recheck.click()
            data = fixture.mic_state(rechecked_status)
            data.update(
                recheck_available=False,
                gap_evidence_version=3,
                uncovered_intervals=[[20, 23]] if rechecked_status == "partial" else [],
            )
            fixture.mic = data
            held.pop().fulfill(json=data)
            expect(recheck).to_be_hidden()
            expect(page.locator("#viewerMicError")).to_be_hidden()
            before = 2 if saved_status == "partial" else 0
            after = 1 if rechecked_status == "partial" else 0
            expect(page.locator("#viewerMicMessage")).to_contain_text(
                f"재검사 전 후보 {before}개 · 재검사 후 {after}개"
            )
            if rechecked_status == "partial":
                expect(page.locator("#viewerMicIntervals summary")).to_have_text(
                    "의심 구간 1개 듣기"
                )
                expect(page.locator("#viewerMicMessage")).not_to_contain_text("이전 분석")
            else:
                expect(page.locator("#viewerMicTitle")).to_contain_text(
                    "확인할 마이크 구간이 없습니다"
                )
                expect(page.locator("#viewerMicIntervals")).to_be_hidden()
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            assert fixture.retry_posts == 0
        finally:
            context.close()


def test_short_mic_check_runs_only_on_request_and_keeps_existing_subtitles(
    browser: Browser,
) -> None:
    """기본 공백 검사까지 끝난 녹취에서도 짧은 구간을 따로 요청할 수 있다."""
    with audio_recovery_server("complete") as fixture:
        fixture.mic.update(
            gap_evidence_version=3, recheck_available=False, short_recheck_available=True
        )
        context = browser.new_context()
        page = context.new_page()
        held: list[Route] = []
        try:
            page.route("**/mic-transcription/recheck*", lambda route: held.append(route))
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
            _open_mic_review(page, 0)
            expect(page.locator("#viewerMicRecheck")).to_be_hidden()
            assert not held
            short = page.get_by_role("button", name="짧은 발화를 로컬 음성 인식으로 대조")
            with page.expect_request("**/mic-transcription/recheck?verify_short_speech=true"):
                short.click()
            expect(short).to_be_disabled()
            assert len(held) == 1 and held[0].request.method == "POST"
            fixture.mic = dict(
                fixture.mic_state("partial"),
                gap_evidence_version=3,
                short_recheck_available=False,
                uncovered_intervals=[[10.0, 11.5]],
            )
            held.pop().fulfill(json=fixture.mic)
            expect(short).to_be_hidden()
            expect(page.locator("#viewerMicMessage")).to_contain_text(
                "재검사 전 후보 0개 · 재검사 후 1개"
            )
            expect(page.locator("#viewerMicIntervals summary")).to_have_text("의심 구간 1개 듣기")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            assert fixture.retry_posts == 0
        finally:
            context.close()


def test_late_transcript_response_cannot_hide_recovered_mic_speech(browser: Browser) -> None:
    """복구 전 요청의 늦은 응답이 성공 후 추가된 내 발화를 되돌리지 않는다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        held: list[Route] = []

        def hold_one(route: Route) -> None:
            if not held:
                held.append(route)
            else:
                route.continue_()

        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            old_transcript = {
                "utterances": list(fixture.utterances),
                "speakers": ["SPEAKER_00"],
                "source_stage": "corrected",
            }
            page.locator("#viewerMicRetry").click()
            page.route("**/transcript", hold_one)
            with page.expect_request(lambda request: request.url.endswith("/transcript")):
                _control(page, "mic-running")
            expect(page.locator("#viewerMicTitle")).to_have_text(
                "내 마이크를 다시 전사하고 있습니다"
            )
            _control(page, "mic-complete")
            expect(page.locator(".utterance-text")).to_have_text(
                ["원래 상대방 발화", "복구된 내 발화"]
            )
            assert len(held) == 1
            held[0].fulfill(json=old_transcript)
            expect(page.locator(".utterance-text")).to_have_text(
                ["원래 상대방 발화", "복구된 내 발화"]
            )
        finally:
            context.close()


def test_late_mic_status_does_not_erase_immediate_warning(browser: Browser) -> None:
    """늦은 최초 상태 조회가 방금 전달받은 마이크 누락 경고를 숨기지 않는다."""
    with audio_recovery_server("not_applicable") as fixture:
        context = browser.new_context()
        page = context.new_page()
        held: list[Route] = []
        try:
            page.route("**/mic-transcription", lambda route: held.append(route))
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            _control(page, "mic-warning")
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            assert held
            held[0].fulfill(json=fixture.mic_state("not_applicable"))
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            expect(page.locator("#viewerMicTitle")).to_contain_text("반영되지 않았습니다")
        finally:
            context.close()


def test_stale_transcript_cannot_promote_partial_review_to_failure(browser: Browser) -> None:
    with audio_recovery_server("partial") as fixture:
        context = browser.new_context()
        page = context.new_page()
        held: list[Route] = []
        try:
            page.route("**/transcript", lambda route: held.append(route))
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            page.locator(".viewer-more-actions summary").click()
            review = page.get_by_role("button", name="마이크 전사 구간 확인 (2개)")
            expect(review).to_be_visible()
            held[0].fulfill(
                json={
                    "utterances": fixture.utterances,
                    "speakers": ["SPEAKER_00"],
                    "source_stage": "corrected",
                    "mic_transcription": fixture.mic_state("empty"),
                }
            )
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
            expect(review).to_be_visible()
        finally:
            context.close()


@pytest.mark.parametrize(
    "initial_status", ["not_applicable", "no_speech", "processing", "complete"]
)
def test_mic_notice_does_not_invent_missing_speech(browser: Browser, initial_status: str) -> None:
    """실제 누락 판정이 없는 회의를 실패로 표시하지 않는다."""
    with audio_recovery_server(initial_status) as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator(".utterance-text")).to_have_text(["원래 상대방 발화"])
            expect(page.locator("#viewerMicTranscription")).to_be_hidden()
        finally:
            context.close()


def test_recording_failure_is_persistent_and_late_events_cannot_restart_timer(
    browser: Browser,
) -> None:
    """확인 전에는 새로고침 후에도 오류를 알리고, 새 녹음에서는 과거 이벤트를 무시한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            expect(page.locator("#recordingOverlay")).to_have_class("recording-overlay visible")
            _control(page, "record-failed")
            alert = page.locator("#recordingFailure")
            expect(alert).to_be_visible()
            expect(alert).to_contain_text("자동 전사하지 않았습니다")
            expect(page.locator("#recordingOverlay")).not_to_have_class(
                "recording-overlay visible"
            )
            expect(page.locator("#recordingDuration")).to_have_text("00:00")
            _control(page, "late-duration")
            expect(page.locator("#recordingDuration")).to_have_text("00:00")
            page.reload()
            expect(alert).to_be_visible()
            alert.get_by_text("보존된 부분 파일", exact=True).click()
            expect(alert.locator("li")).to_have_text(
                ["synthetic.mic.partial.wav", "<b>system</b>.partial.wav"]
            )
            expect(alert.locator("li b")).to_have_count(0)
            _control(page, "record-start")
            expect(alert).to_be_hidden()
            _control(page, "old-failure")
            expect(alert).to_be_hidden()
            expect(page.locator("#recordingOverlay")).to_have_class("recording-overlay visible")
        finally:
            context.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_zoom_input_start_failure_preserves_its_phase_on_replay(
    browser: Browser, legacy: bool
) -> None:
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            fault = {
                **fixture.failure(),
                "error": "Core Audio에서 마이크와 Zoom 입력 채널을 열 수 없습니다.",
                "partial_files_preserved": True,
                "partial_file_names": ["capture.partial.wav"],
            }
            if not legacy:
                fault.update(
                    phase="startup",
                    stage="input_layout",
                    error_domain="RecapCapture",
                    error_code=6,
                    exit_code=2,
                    partial_audio_detected=False,
                )
            fixture.recording["last_error"] = fault
            _send_event(page, "recording_error", fault)
            alert = page.locator("#recordingFailure")
            expect(alert).to_be_visible()
            expect(alert.locator("strong")).to_have_text("녹음을 시작하지 못했습니다")
            expect(alert.locator("#recordingFailureTime")).to_contain_text("시작 실패 시각")
            expect(alert.locator("#recordingFailureAdvice")).to_contain_text("사운드 입력 장치")
            diagnostic = alert.locator("#recordingFailureDiagnostic")
            if legacy:
                expect(diagnostic).to_be_hidden()
            else:
                expect(diagnostic).to_have_text("입력 형식 · RecapCapture 6 · 종료 2")
            expect(alert.locator("#recordingFailurePreserved")).to_contain_text(
                "재생할 수 있는 음성은 확인되지 않았습니다"
            )
            assert "저장 공간" not in alert.inner_text()
            alert.get_by_text("준비 중 생성된 파일", exact=True).click()
            expect(alert.locator("li")).to_have_text(["capture.partial.wav"])
            _send_event(page, "recording_error", fault)
            expect(alert.locator("li")).to_be_visible()
            page.reload()
            expect(alert.locator("strong")).to_have_text("녹음을 시작하지 못했습니다")
            if not legacy:
                expect(diagnostic).to_have_text("입력 형식 · RecapCapture 6 · 종료 2")
            with page.expect_response("**/api/recording/error/acknowledge"):
                alert.get_by_role("button", name="녹음 오류 닫기").click()
            page.reload()
            expect(alert).to_be_hidden()
            _send_event(page, "recording_error", fault)
            expect(alert).to_be_hidden()
            # 다음 녹음의 실제 저장 오류에는 파일 보존 및 저장 위치 안내를 다시 표시한다.
            _control(page, "record-start")
            expect(page.locator("#recordingOverlay")).to_have_class("recording-overlay visible")
            storage = {**fixture.failure(), "phase": "capture", "stage": "wav_write"}
            _send_event(page, "recording_error", storage)
            expect(alert.locator("strong")).to_have_text("오류로 녹음이 중단됐습니다")
            expect(diagnostic).to_have_text("WAV 쓰기")
            expect(alert.locator("#recordingFailureAdvice")).to_contain_text(
                "저장 공간과 폴더 접근 권한"
            )
            expect(alert.locator("#recordingFailurePreserved")).to_contain_text(
                "부분 녹음 파일을 보존했습니다"
            )
        finally:
            context.close()


def test_manual_start_error_has_one_notice_for_http_and_ws(browser: Browser) -> None:
    with audio_recovery_server() as fixture:
        page = browser.new_page()
        try:
            fault = {
                **fixture.failure(),
                "error": "사용 가능한 입력을 열 수 없습니다.",
                "phase": "startup",
                "stage": "input_layout",
                "error_domain": "RecapCapture",
                "error_code": 6,
                "exit_code": 2,
            }
            endpoint = "**/api/recording/start"
            page.route(
                endpoint,
                lambda route: route.fulfill(
                    status=500, json={"detail": fault["error"], "recording_error": fault}
                ),
            )
            page.goto(f"{fixture.url}/app")
            button = page.get_by_role("main").get_by_role("button", name="녹음 시작", exact=True)
            button.click()
            alert = page.locator("#recordingFailure")
            expect(alert).to_be_visible()
            expect(alert.locator("#recordingFailureDiagnostic")).to_have_text(
                "입력 형식 · RecapCapture 6 · 종료 2"
            )
            expect(page.locator("#homeStatusMessage")).to_be_empty()
            alert.locator("summary").click()
            _send_event(page, "recording_error", fault)
            expect(alert.locator("li").first).to_be_visible()
            expect(page.locator("#homeStatusMessage")).to_be_empty()
            alert.get_by_role("button", name="녹음 오류 닫기").click()
            page.unroute(endpoint)
            page.route(
                endpoint,
                lambda route: route.fulfill(status=500, json={"detail": "합성 일반 오류"}),
            )
            button.click()
            expect(page.locator("#homeStatusMessage")).to_contain_text("합성 일반 오류")
            expect(alert).to_be_hidden()
            redacted = {
                **fault,
                "occurred_at": "2026-12-03T11:00:00Z",
                "stage": "/private/input",
                "error_domain": "/private/device-name",
                "error_code": None,
                "exit_code": None,
            }
            _send_event(page, "recording_error", redacted)
            expect(alert).to_be_visible()
            expect(alert.locator("#recordingFailureDiagnostic")).to_be_hidden()
            assert "/private/" not in alert.inner_text()
        finally:
            page.close()


def test_dismissing_a_recording_failure_acknowledges_only_that_incident(browser: Browser) -> None:
    """닫기는 동일 오류의 재조회·다른 창·재진입에 적용하고 새 오류는 즉시 알린다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            _control(page, "record-failed")
            alert = page.locator("#recordingFailure")
            expect(alert).to_be_visible()
            expect(alert.locator("#recordingFailureTime")).to_contain_text("중단 시각")
            other = context.new_page()
            other.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(other.locator("#recordingFailure")).to_be_visible()
            with page.expect_response("**/api/recording/error/acknowledge") as ack:
                alert.get_by_role("button", name="녹음 오류 닫기").click()
            assert ack.value.json() == {"acknowledged": True}
            expect(alert).to_be_hidden()
            expect(other.locator("#recordingFailure")).to_be_hidden()
            other.close()
            _control(page, "replay-failure")
            expect(alert).to_be_hidden()
            with browser.new_context() as private_window:
                fresh = private_window.new_page()
                with fresh.expect_response("**/api/recording/status") as status:
                    fresh.goto(f"{fixture.url}/app")
                assert status.value.json()["last_error"]["acknowledged"]
                expect(fresh.locator("#recordingFailure")).to_be_hidden()
            with page.expect_response("**/api/recording/status"):
                page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicTranscription")).to_be_visible()
            expect(alert).to_be_hidden()
            assert fixture.recording["last_error"]["partial_files_preserved"]
            # 동일 회의 식별자라도 다른 시각에 일어난 장애는 다시 알려야 한다.
            fixture.recording["last_error"]["occurred_at"] = "2026-11-18T12:01:00+09:00"
            fixture.recording["last_error"]["acknowledged"] = False
            with page.expect_response("**/api/recording/status"):
                page.reload()
            expect(alert).to_be_visible()
            alert.locator("summary").press("Escape")
            expect(alert).to_be_hidden()
            _control(page, "record-start")
            _control(page, "record-failed")
            expect(alert).to_be_visible()
            expect(page.locator("#recordingOutcome")).to_be_hidden()
        finally:
            context.close()


def test_stop_http_failure_restores_persistent_capture_warning(browser: Browser) -> None:
    """WebSocket 실패 알림을 놓쳐도 정지 API 오류 뒤 상태를 조회한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            _control(page, "record-stop-failed")
            page.locator("#recordingOverlayStopBtn").click()
            expect(page.locator("#recordingFailure")).to_be_visible()
            expect(page.locator("#recordingDuration")).to_have_text("00:00")
            expect(page.locator("#recordingFailure")).not_to_contain_text("폐기")
        finally:
            context.close()


def test_home_recovers_once_and_meeting_shows_preserved_gap(browser: Browser) -> None:
    """기존 녹음 복구가 실패해도 재시도할 수 있고 저장한 공백은 회의에서 볼 수 있다."""
    with audio_recovery_server("complete") as fixture:
        pending = {
            "id": "retry-id",
            "name": "합성 녹음",
            "captured_seconds": 45,
            "short_recording": False,
        }
        fixture.recoverable = [pending]
        posts = []

        def recover(route: Route) -> None:
            posts.append(route.request.method)
            if len(posts) == 1:
                route.fulfill(status=409, json={"detail": "현재 녹음을 마친 뒤 복구해 주세요."})
                return
            fixture.recoverable = []
            fixture.recording_gaps = [{"start_seconds": 21.5, "end_seconds": 24.1}]
            route.fulfill(
                json={**pending, "name": "synthetic.wav", "gaps": fixture.recording_gaps}
            )

        page = browser.new_page()
        try:
            page.route("**/api/recording/recoverable/retry-id", recover)
            page.goto(f"{fixture.url}/app")
            home = page.locator("#homeRecovery")
            expect(home).to_contain_text("45초")
            button = home.get_by_role("button", name="남은 녹음 복구 합성 녹음")
            button.click()
            expect(home).to_contain_text("현재 녹음을 마친 뒤")
            expect(button).to_be_enabled()
            button.evaluate("el => { el.click(); el.click(); }")
            expect(home).to_contain_text("synthetic.wav")
            expect(home).to_contain_text("00:00:21–00:00:25")
            expect(button).to_have_count(0)
            assert posts == ["POST", "POST"]
            page.reload()
            expect(home).to_be_hidden()
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            gaps = page.locator("#viewerRecordingGaps")
            expect(gaps).to_be_visible()
            expect(gaps).to_contain_text("00:00:21–00:00:25")
            expect(gaps).to_contain_text("무음")
            fixture.recording_gaps = []
            fixture.partial_recording = True
            page.reload()
            expect(gaps).to_contain_text("마지막 저장 시점")
            expect(gaps).not_to_contain_text("무음")
            fixture.partial_recording = False
            page.reload()
            expect(page.locator(".utterance-text").first).to_be_visible()
            expect(gaps).to_be_hidden()
        finally:
            page.close()


def test_interruption_freezes_hud_then_keeps_gap_after_resume_and_save(browser: Browser) -> None:
    """재연결 중에는 녹음 표시를 멈추고, 저장·전사·다시 열기까지 공백을 유지한다."""
    with audio_recovery_server() as fixture:
        page = browser.new_page()
        try:
            page.clock.install()
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            expect(page.locator("#recordingChannelLevels")).to_be_visible()
            fixture.recording.update(state="recovering", audio_levels=None)
            _send_event(page, "recording_duration", fixture.recording)
            overlay = page.locator("#recordingOverlay")
            expect(overlay).to_contain_text("녹음 중단 · 재연결 중")
            expect(overlay).to_contain_text("음성이 저장되지 않습니다")
            expect(overlay.locator(".recording-wave")).to_be_hidden()
            expect(page.locator("#recordingChannelLevels")).to_be_hidden()
            page.clock.fast_forward(2200)
            expect(page.locator("#recordingOverlayTimer")).to_have_text("00:00:37")
            page.reload()
            pill = page.locator("#recordingStatus")
            expect(pill).to_be_visible()
            expect(pill).to_contain_text("재연결 중")
            expect(pill.locator(".recording-waveform")).to_be_hidden()
            fixture.recording.update(
                state="recording",
                duration_seconds=45,
                gaps=[{"start_seconds": 37.8, "end_seconds": 40.1}],
                audio_levels={"mic_dbfs": -16, "system_dbfs": -22},
            )
            _send_event(page, "recording_duration", fixture.recording)
            expect(pill).to_contain_text("녹음 재개됨")
            expect(overlay).to_be_hidden()
            page.locator("#recordingExpandBtn").click()
            expect(page.locator("#recordingChannelLevels")).to_be_visible()
            gap = "00:00:37–00:00:41"
            expect(page.locator("#recordingContinuity")).to_contain_text(gap)
            expect(page.locator("#recordingFailure")).to_be_hidden()
            page.locator("#recordingOverlayStopBtn").click()
            result = page.locator("#recordingOutcome")
            expect(result).to_contain_text(gap)
            _control(page, "record-complete")
            expect(result).to_contain_text("전사 완료")
            expect(result).to_contain_text(gap)
            page.reload()
            expect(result).to_contain_text(gap)
            _control(page, "record-start")
            expect(overlay).to_be_visible()
            expect(page.locator("#recordingContinuity")).to_be_hidden()
            expect(result).to_be_hidden()
        finally:
            page.close()


def test_stop_during_reconnection_cancels_resume_once(browser: Browser) -> None:
    """재개 대기 중에도 해당 녹음을 끝내고 늦은 진행 이벤트를 무시한다."""
    with audio_recovery_server() as fixture:
        page = browser.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            expect(page.locator("#recordingOverlay")).to_be_visible()
            fixture.recording.update(state="recovering", duration_seconds=9)
            late = {**fixture.recording, "state": "recording"}
            _send_event(page, "recording_duration", fixture.recording)
            with page.expect_request("**/api/recording/stop") as request:
                page.get_by_role("button", name="재개 취소하고 끝내기", exact=True).click()
            assert request.value.post_data_json == {"meeting_id": late["meeting_id"]}
            alert = page.locator("#recordingFailure")
            expect(alert).to_contain_text("자동 재개를 취소했습니다")
            expect(alert).to_contain_text("입력 프레임 중단")
            alert.locator("summary").click()
            _send_event(page, "recording_error", fixture.recording["last_error"])
            expect(alert.locator("li").first).to_be_visible()
            # 토스트는 전환 효과를 위해 닫힌 상태에서도 화면 위쪽에 배치된다.
            expect(page.locator("#errorBanner")).not_to_be_in_viewport()
            expect(page.locator("#errorBanner")).to_have_attribute("aria-hidden", "true")
            expect(page.locator("#errorMessage")).to_be_empty()
            expect(page.locator("#recordingOutcome")).to_be_hidden()
            _send_event(page, "recording_duration", late)
            expect(page.locator("#recordingOverlay")).to_be_hidden()
            expect(page.locator("#recordingStatus")).to_be_hidden()
            assert fixture.stop_posts == 1
        finally:
            page.close()


def test_quiet_input_is_a_hint_and_failed_recovery_keeps_previous_gaps(browser: Browser) -> None:
    """순간 무음은 무시하고 한쪽 저음만 안내한다. 실제 중단은 별도 오류로 남긴다."""
    with audio_recovery_server() as fixture:
        page = browser.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            expect(page.locator("#recordingChannelLevels")).to_be_visible()
            hint = page.locator("#recordingContinuity")
            fixture.recording.update(audio_levels={"mic_dbfs": -90, "system_dbfs": -15})
            _send_event(page, "recording_duration", fixture.recording)
            expect(hint).to_be_hidden()
            fixture.recording.update(quiet_channel="mic")
            _send_event(page, "recording_duration", fixture.recording)
            expect(hint).to_contain_text("음소거 중이면 정상입니다")
            fixture.recording.update(
                quiet_channel="system", audio_levels={"mic_dbfs": -12, "system_dbfs": -90}
            )
            _send_event(page, "recording_duration", fixture.recording)
            expect(hint).to_contain_text("Zoom의 스피커 설정")
            expect(page.locator("#recordingFailure")).to_be_hidden()
            fixture.recording.update(quiet_channel=None)
            _send_event(page, "recording_duration", fixture.recording)
            expect(hint).to_be_hidden()
            fault = {
                **fixture.failure(),
                "phase": "capture",
                "stage": "input_layout",
                "error": "입력을 다시 연결하지 못했습니다.",
                "gaps": [{"start_seconds": 12, "end_seconds": 16}],
            }
            fixture.recording = {"state": "idle", "is_recording": False, "last_error": fault}
            _send_event(page, "recording_error", fault)
            alert = page.locator("#recordingFailure")
            expect(alert).to_contain_text("입력을 다시 연결하지 못했습니다")
            expect(alert).to_contain_text("00:00:12–00:00:16")
            expect(page.locator("#recordingOverlay")).to_be_hidden()
            page.reload()
            expect(alert).to_contain_text("00:00:12–00:00:16")
        finally:
            page.close()


def test_only_one_stop_action_and_actual_transcription_state(browser: Browser) -> None:
    """대형·축소 화면에서 한 번 종료하고 회의 등록·대기·실행·완료를 순서대로 확인한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            stop = page.get_by_role("button", name="녹음 끝내기", exact=True)
            expect(stop).to_have_count(1)
            page.get_by_role("button", name="녹음 HUD 최소화").click()
            expect(stop).to_have_count(1)
            stop.click()
            notice = page.locator("#recordingOutcome")
            expect(notice).to_contain_text("녹음 파일을 저장했습니다")
            expect(notice).to_contain_text("미등록 · 전사 시작 전")
            assert fixture.stop_posts == 1
            for action, label in [
                ("record-register", "전사 시작 전"),
                ("record-queue", "전사 대기열에 등록됨"),
                ("record-transcribe", "전사 중"),
                ("record-complete", "전사 완료"),
            ]:
                _control(page, action)
                expect(page.locator("#recordingOutcomeMessage")).to_have_text(label)
            expect(notice.get_by_role("link", name="회의 열기")).to_have_attribute(
                "href", "/app/viewer/capture_1"
            )
            page.reload()
            expect(notice).to_contain_text("전사 완료")
            notice.get_by_role("button", name="녹음 결과 닫기").click()
            page.reload()
            expect(notice).to_be_hidden()
        finally:
            context.close()


@pytest.mark.parametrize("automatic", [False, True])
def test_short_recording_has_no_transcription_link(browser: Browser, automatic: bool) -> None:
    """버튼과 자동 종료 모두 짧은 녹음의 저장 여부와 전사 미시작을 안내한다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app")
            _control(page, "record-start")
            with page.expect_response("**/__fixture/record-short"):
                _control(page, "record-short")
            expect(page.locator("#recordingOverlayCountdown")).to_contain_text(
                "전사 최소 길이까지"
            )
            if automatic:
                _control(page, "record-auto-stop")
            else:
                stop = page.get_by_role("button", name="녹음 끝내기", exact=True)
                stop.click()
                dialog = page.get_by_role("dialog", name="지금 녹음을 끝낼까요?")
                keep = dialog.get_by_role("button", name="계속 녹음")
                expect(keep).to_be_focused()
                keep.click()
                expect(dialog).to_be_hidden()
                assert fixture.stop_posts == 0
                stop.click()
                dialog.get_by_role("button", name="저장하고 끝내기").click()
            notice = page.locator("#recordingOutcome")
            expect(notice).to_contain_text("녹음 파일을 저장했습니다")
            expect(notice).to_contain_text("30초 미만이어서 자동 전사하지 않습니다")
            expect(notice).to_contain_text("capture_1.wav")
            expect(notice.get_by_role("link")).to_have_count(0)
            assert fixture.stop_posts == int(not automatic)
            with page.expect_response("**/system/open-audio-folder?short_recordings=true"):
                notice.get_by_role("button", name="짧은 녹음 폴더 열기").click()
            assert fixture.folder_opens == 1
            notice.get_by_role("button", name="녹음 결과 닫기").click()
            page.reload()
            expect(notice).to_be_hidden()
            expect(page.locator("#homeShortFolder")).to_be_visible()
        finally:
            context.close()


def test_audio_warnings_fit_mobile_viewport(browser: Browser) -> None:
    """좁은 화면에서도 오류·재시도 버튼이 잘리지 않는다."""
    with audio_recovery_server() as fixture:
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        try:
            page.goto(f"{fixture.url}/app/viewer/{MEETING_ID}")
            expect(page.locator("#viewerMicRetry")).to_be_visible()
            for selector in ("#viewerMicTranscription", "#viewerMicRetry"):
                bounds = page.locator(selector).bounding_box()
                assert bounds and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390
            _control(page, "record-start")
            _control(page, "record-failed")
            expect(page.locator("#recordingFailure")).to_be_visible()
            bounds = page.locator("#recordingFailure").bounding_box()
            assert bounds and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390
        finally:
            context.close()
