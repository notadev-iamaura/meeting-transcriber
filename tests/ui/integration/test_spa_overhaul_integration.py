"""SPA 통합 갭 검증 — 7 UI/UX Overhaul 컴포넌트가 실제 SPA 에서 동작하는지 확인.

본 테스트는 fixture-as-source-of-truth 패턴의 한계를 메우는 SPA-level e2e 다.
실제 `ui/web/index.html` 을 정적 서버로 띄우고 `spa.js` 를 그대로 로드한 뒤
`page.route()` 로 `/api/*` 호출을 mock 하여 SPA 의 렌더링 결과를 검증한다.

검증 대상 7 컴포넌트:
    T-101 empty-state (3 위치: meeting-list, search, chat)
    T-102 dark-mode-tones (보강 토큰 적용)
    T-103 skeleton-shimmer (4 위치)
    T-201 focus-visible (Tab focus 링)
    T-202 command-palette (⌘K dialog)
    T-301 aria-sync (nav aria-current 동기화)
    T-302 mobile-responsive (햄버거 + drawer)

SKIP 또는 FAIL → SPA 통합 갭. fixture 가 PASS 했더라도 실제 SPA 미적용일 수 있음.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Browser, Page, Route, expect

pytestmark = [pytest.mark.ui]


def _mock_api(route: Route) -> None:
    """SPA 의 fetch /api/* 호출을 빈 응답으로 mock."""
    url = route.request.url
    if "/api/wiki/search" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"results": []}',
        )
    elif "/api/wiki/health" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"status": "no_lint_yet", "raw_markdown": null}',
        )
    elif "/api/wiki/pages/" in url:
        route.fulfill(
            status=404,
            content_type="application/json",
            body='{"detail": "not found"}',
        )
    elif "/api/wiki/pages" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"pages": []}',
        )
    elif "/api/ab-tests/" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_ab_test_detail()),
        )
    elif "/api/ab-tests" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"tests": []}',
        )
    elif "/api/meetings" in url:
        # 빈 회의 목록 → empty-state 트리거
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"meetings": []}',
        )
    elif "/api/search" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"results": []}',
        )
    elif "/api/chat" in url or "/api/sessions" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"messages": [], "sessions": []}',
        )
    elif "/api/health" in url or "/api/status" in url:
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"status": "ok"}',
        )
    elif "/api/" in url:
        # 그 외 모든 API → 빈 JSON
        route.fulfill(
            status=200,
            content_type="application/json",
            body="{}",
        )
    else:
        route.continue_()


def _ab_test_detail(status: str = "completed") -> dict:
    """A/B 결과 뷰 테스트용 최소 응답."""
    return {
        "metadata": {
            "test_id": "ab_20260505-120000_abcdef12",
            "test_type": "llm",
            "status": status,
            "source_meeting_id": "meeting-a",
            "started_at": "2026-05-05T12:00:00",
            "variant_a": {"label": "모델 A", "model_id": "model-a"},
            "variant_b": {"label": "모델 B", "model_id": "model-b"},
            "current_variant": "A",
            "current_step": "correct",
            "progress_pct": 35,
        },
        "variant_a": {
            "correct": {
                "utterances": [{"start": 0, "speaker": "SPEAKER_00", "text": "안녕하세요"}]
            },
            "metrics": {
                "elapsed_seconds": {"total": 10},
                "char_count": {"correct": 5},
                "forbidden_patterns": {"total": 0},
            },
        },
        "variant_b": {
            "correct": {
                "utterances": [{"start": 0, "speaker": "SPEAKER_00", "text": "안녕합니다"}]
            },
            "metrics": {
                "elapsed_seconds": {"total": 12},
                "char_count": {"correct": 5},
                "forbidden_patterns": {"total": 1},
            },
        },
    }


def _setup_readiness_payload(ready: bool = False) -> dict:
    """Setup readiness 뷰 테스트용 최소 응답."""
    return {
        "status": "pass" if ready else "fail",
        "configured": ready,
        "ready": ready,
        "capabilities": {
            "recording_usable": ready,
            "full_meeting_capture_ready": False,
            "stt_model_ready": ready,
        },
        "checks": [
            {
                "id": "base_dir",
                "status": "pass",
                "message": "데이터 디렉토리 준비됨",
                "details": {
                    "path": "/tmp/recap",
                    "actual_mode": "0700",
                    "expected_mode": "0700",
                },
            },
            {
                "id": "ffmpeg",
                "status": "pass",
                "message": "ffmpeg 사용 가능",
                "details": {"path": "/opt/homebrew/bin/ffmpeg"},
            },
            {
                "id": "python_runtime",
                "status": "fail",
                "ready": False,
                "message": "현재 인터프리터 후보에 실행 권한이 없습니다.",
                "details": {
                    "advisory": True,
                    "runtime_scope": "server_reconstructed",
                    "python_source": "current_interpreter",
                    "python_executable": "/tmp/runtime-python<script>",
                    "running_python": "/usr/bin/python3",
                    "selected_matches_running_python": False,
                    "selected_is_file": True,
                    "selected_is_executable": False,
                },
                "actions": [
                    {
                        "id": "check_system_python",
                        "label": "Python 확인 <img src=x>",
                        "kind": "command",
                        "value": "python3 --version\n<script>bad()</script>",
                        "description": "터미널에서 직접 실행 <script>bad()</script>",
                    }
                ],
            },
            {
                "id": "hf_token_env",
                "status": "warn",
                "message": '토큰 미설정 <img src=x onerror="window.__setupXss = true">',
                "action_hint": "HuggingFace 토큰을 발급하세요 <script>bad()</script>",
                "details": {
                    "configured": False,
                    "environment_variables_present": ["HF_TOKEN<script>"],
                },
                "actions": [
                    {
                        "id": "open_hf_token_settings",
                        "label": "토큰 발급 <script>bad()</script>",
                        "kind": "external_link",
                        "value": "https://huggingface.co/settings/tokens",
                        "description": "브라우저에서 직접 엽니다.",
                    },
                    {
                        "id": "bad_external_link",
                        "label": "악성 링크",
                        "kind": "external_link",
                        "value": "javascript:alert(1)",
                    },
                    {
                        "id": "export_hf_token_placeholder",
                        "label": '환경변수 예시 <img src=x onerror="bad()">',
                        "kind": "command",
                        "value": "export HUGGINGFACE_TOKEN=hf_xxxxx\nexport HF_TOKEN=hf_xxxxx",
                        "description": "placeholder만 표시합니다 <script>bad()</script>",
                    },
                ],
            },
            {
                "id": "audio_devices",
                "status": "fail",
                "message": "Aggregate Device 없음",
                "action_hint": "오디오 녹음 셋업을 먼저 진행하세요.",
                "details": {
                    "has_blackhole": False,
                    "has_aggregate": False,
                    "selected_mode": "aggregate",
                },
            },
            {
                "id": "stt_model",
                "status": "unknown",
                "message": "모델 상태 확인 불가",
                "details": {
                    "active_model_id": "whisper-large-v3-turbo",
                    "model_status": "not_downloaded",
                },
                "actions": [
                    {
                        "id": "open_stt_settings",
                        "label": "설정에서 모델 관리",
                        "kind": "route",
                        "value": "/app/settings",
                    },
                    {
                        "id": "bad_route",
                        "label": "나쁜 설정 라우트",
                        "kind": "route",
                        "value": "/api/setup/run",
                    },
                ],
            },
        ],
    }


@contextmanager
def _spa_page(
    browser: Browser,
    base_url: str,
    viewport: dict,
    scheme: str = "light",
    path: str = "/",
    api_handler: Callable[[Route], None] | None = None,
) -> Iterator[Page]:
    """SPA 페이지 컨텍스트 — viewport, color-scheme, API mock 자동 설정."""
    ctx = browser.new_context(
        viewport=viewport,
        device_scale_factor=2,
        color_scheme=scheme,
    )
    page = ctx.new_page()
    page.route("**/api/**", api_handler or _mock_api)
    try:
        page.goto(base_url + path)
        # Viewer/AB test routes may start polling immediately. Waiting for
        # networkidle makes the helper depend on timer behavior instead of SPA
        # readiness, so each test waits for its own target UI below.
        page.wait_for_load_state("domcontentloaded")
        yield page
    finally:
        ctx.close()


# ============================================================
# T-101 empty-state — 3 위치
# ============================================================


def test_t101_meeting_list_empty_state(browser: Browser, spa_static_server: str) -> None:
    """회의 0개 → '아직 회의가 없어요' empty-state 노출."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        # SPA 가 listContent 에 회의 목록 fetch 후 empty 렌더링
        page.wait_for_timeout(800)
        empty = page.locator('[data-empty="meeting-list"]')
        if empty.count() == 0:
            pytest.fail("회의 목록 empty-state 미렌더 — [data-empty='meeting-list'] 부재")
        title = empty.locator(".empty-state-title").first
        assert title.inner_text().strip() == "아직 회의가 없어요", (
            f"empty-state 제목 불일치: {title.inner_text()!r}"
        )


def _choose_chat_meeting(page: Page, meeting_id: str) -> None:
    """두 줄 회의 목록에서 보이는 항목을 골라 실제 변경 이벤트를 발생시킨다."""
    page.locator("#chatMeetingFilterPicker").click()
    page.locator(f"#chatMeetingFilterPickerOptions [data-value='{meeting_id}']").click()


def test_meeting_list_loads_more_in_50_item_pages(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """회의 목록은 최초 50건 후 스크롤 시 50건씩 추가 로드한다."""
    meetings = [
        {
            "meeting_id": f"meeting-{idx:03d}",
            "status": "completed",
            "created_at": f"2026-05-05T10:{idx % 60:02d}:00",
            "summary_preview": f"요약 {idx:03d}",
        }
        for idx in range(120)
    ]
    requests: list[tuple[int, int]] = []

    def paged_meetings_api(route: Route) -> None:
        url = route.request.url
        parsed = urlparse(url)
        if parsed.path == "/api/meetings":
            query = parse_qs(parsed.query)
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["50"])[0])
            requests.append((offset, limit))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": meetings[offset : offset + limit],
                        "total": len(meetings),
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 520},
        path="/app",
        api_handler=paged_meetings_api,
    ) as page:
        page.wait_for_function("() => document.querySelectorAll('.meeting-item').length === 50")
        assert page.locator("#listCount").inner_text().strip() == "50/120"

        page.locator("#listContent").evaluate(
            "(el) => { el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event('scroll')); }"
        )
        page.wait_for_function("() => document.querySelectorAll('.meeting-item').length === 100")
        assert page.locator("#listCount").inner_text().strip() == "100/120"

        page.locator("#listContent").evaluate(
            "(el) => { el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event('scroll')); }"
        )
        page.wait_for_function("() => document.querySelectorAll('.meeting-item').length === 120")
        assert page.locator("#listCount").inner_text().strip() == "120/120"

    # 홈의 최근 녹취 조회와 사이드바 페이지 요청의 도착 순서는 독립적이다.
    assert (0, 6) in requests
    assert [r for r in requests if r != (0, 6)] == [(0, 50), (50, 50), (100, 50)]


@pytest.mark.parametrize("width", [390, 1280])
def test_meeting_headings_and_palette_open_the_same_recording(
    browser: Browser, spa_static_server: str, width: int
) -> None:
    """두 줄의 순서, 날짜 역전, 긴 제목, 키보드 이동과 실제 회의 ID를 함께 확인한다."""
    recent_id = "meeting_20261117_132405"
    older_id = "meeting_20261116_175600"
    name = "팀 <회의> " + "장기 일정 검토 " * 10 + "마무리"
    meetings = [
        {"id": 32, "meeting_id": older_id, "title": "", "status": "recorded"},
        {"id": 17, "meeting_id": recent_id, "title": name, "status": "recorded"},
    ]
    for meeting in meetings:
        meeting["created_at"] = "2026-11-18T19:00:00"

    def api(route: Route) -> None:
        path = urlparse(route.request.url).path
        if path == "/api/meetings":
            route.fulfill(json={"meetings": meetings, "total": len(meetings)})
        elif path == "/api/meetings/" + recent_id:
            route.fulfill(json=meetings[1])
        elif path == "/api/dashboard/stats":
            route.fulfill(json={"total_meetings": len(meetings)})
        else:
            _mock_api(route)

    with _spa_page(
        browser, spa_static_server, {"width": width, "height": 800}, api_handler=api
    ) as page:
        recent = page.locator(".home-recent-row").first
        date = recent.locator(".meeting-heading-date")
        title = recent.locator(".meeting-heading-name")
        expect(date).to_have_text("2026-11-17 13:24")
        expect(title).to_have_text(name)
        expect(title).to_have_attribute("title", name)
        box_date, box_title = date.bounding_box(), title.bounding_box()
        assert box_date and box_title and box_date["y"] + box_date["height"] <= box_title["y"] + 1
        if width == 390:
            page.locator("#mobile-menu-toggle").click()
        side = page.locator(".meeting-item")
        expect(side.first).to_have_attribute("data-meeting-id", recent_id)
        page.locator("#listSortSelect").select_option("oldest")
        expect(side.first).to_have_attribute("data-meeting-id", older_id)
        expect(side.first.locator(".meeting-heading-name")).to_have_text("제목 없는 회의")
        if width == 390:
            page.keyboard.press("Escape")
        page.keyboard.press("Meta+k")
        palette = page.locator("dialog.command-palette")
        palette.get_by_role("searchbox").fill("마무리")
        option = palette.get_by_role("option").filter(has_text="마무리")
        expect(option).to_have_attribute("data-meeting-id", recent_id)
        expect(option.locator(".meeting-heading-date")).to_have_text("2026-11-17 13:24")
        page.keyboard.press("Enter")
        page.wait_for_url("**/app/viewer/" + recent_id)
        expect(page.locator("#viewerMeetingDate")).to_have_text("2026-11-17 13:24")
        expect(page.locator(".viewer-title-text")).to_have_text(name)
        page.get_by_role("button", name="제목 편집").press("Enter")
        expect(page.get_by_role("textbox", name="회의 제목", exact=True)).to_have_value(name)
        page.keyboard.press("Escape")
        expect(page.locator(".viewer-title-text")).to_have_text(name)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize(
    ("route_path", "field", "field_label"),
    [
        ("/app/chat", "chatMeetingFilter", "검색 범위"),
        ("/app/ab-test/new", "abSourceMeeting", "소스 회의"),
    ],
)
def test_meeting_picker_two_lines_keyboard_and_cancel(
    browser: Browser, spa_static_server: str, route_path: str, field: str, field_label: str
) -> None:
    """좁은 화면의 선택 버튼과 후보에서 제목을 읽고, 화살표 탐색 후 확정·취소한다."""
    selected_id = "meeting_20261117_164330"
    title = "합성 회의 " + "매우 긴 이름 " * 8 + "끝"

    def api(route: Route) -> None:
        if urlparse(route.request.url).path == "/api/meetings":
            route.fulfill(
                json={
                    "meetings": [
                        {"meeting_id": selected_id, "title": title, "status": "completed"},
                        {"meeting_id": "meeting_20261116_100000", "status": "completed"},
                    ]
                }
            )
        else:
            _mock_api(route)

    with _spa_page(
        browser, spa_static_server, {"width": 390, "height": 745}, path=route_path, api_handler=api
    ) as page:
        trigger = page.locator(f"#{field}Picker")
        value = page.locator(f"#{field}")
        trigger.press("Enter")
        options = page.get_by_role("listbox", name=field_label)
        row = options.locator(f"[data-value='{selected_id}']")
        expect(row.locator(".meeting-heading-name")).to_have_text(title)
        date_box = row.locator(".meeting-heading-date").bounding_box()
        title_box = row.locator(".meeting-heading-name").bounding_box()
        assert date_box and title_box and date_box["y"] + date_box["height"] <= title_box["y"] + 1
        trigger.press("ArrowDown")
        trigger.press("Enter")
        expect(value).to_have_value(selected_id)
        expect(trigger.locator(".meeting-heading-date")).to_have_text("2026-11-17 16:43")
        expect(trigger.locator(".meeting-heading-name")).to_have_text(title)
        expect(trigger).to_be_focused()
        trigger.press("End")
        trigger.press("Escape")
        expect(options).to_be_hidden()
        expect(trigger).to_be_focused()
        expect(value).to_have_value(selected_id)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_search_resolves_titles_beyond_the_loaded_meetings(
    browser: Browser, spa_static_server: str
) -> None:
    """목록 밖의 한 회의를 인용하는 두 검색 결과가 상세 정보를 공유하고 발화로 이동한다."""
    meeting_id = "meeting_20261112_084500"
    detail_requests = []
    chunk = {
        "meeting_id": meeting_id,
        "date": "2026-11-12",
        "text": "합성 발화",
        "start_time": 3,
        "end_time": 5,
        "source": "fts",
        "score": 0.6,
        "chunk_index": 0,
        "speakers": [],
    }

    def api(route: Route) -> None:
        path = urlparse(route.request.url).path
        if path == "/api/meetings":
            route.fulfill(json={"meetings": [{"meeting_id": "other", "status": "completed"}]})
        elif path == "/api/reindex/status":
            route.fulfill(json={"total": 2, "indexed": 2})
        elif path == "/api/search":
            route.fulfill(json={"results": [chunk, {**chunk, "start_time": 9}]})
        elif path == "/api/meetings/" + meeting_id:
            detail_requests.append(path)
            route.fulfill(
                json={"meeting_id": meeting_id, "title": "편집한 제목", "status": "completed"}
            )
        else:
            _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=api,
    ) as page:
        search = page.locator("#searchQuery")
        search.fill("발화")
        search.press("Enter")
        rows = page.locator(".result-item")
        expect(rows.locator(".meeting-heading-name")).to_have_text(["편집한 제목", "편집한 제목"])
        expect(rows.first.locator(".meeting-heading-date")).to_have_text("2026-11-12 08:45")
        assert len(detail_requests) == 1
        rows.nth(1).press("Enter")
        page.wait_for_url("**/app/viewer/" + meeting_id + "?**")
        assert parse_qs(urlparse(page.url).query) == {"t": ["9"], "q": ["발화"]}


def test_home_recent_meetings_preserves_focus_and_opens_viewer(
    browser: Browser, spa_static_server: str
) -> None:
    """최근 녹취 6건의 표시·갱신 포커스·상세 화면 이동을 확인한다."""

    def recent_api(route: Route) -> None:
        if urlparse(route.request.url).path == "/api/meetings":
            route.fulfill(
                json={
                    "meetings": [
                        {
                            "meeting_id": f"recent-{i}",
                            "title": f"최근 회의 {i}",
                            "status": "recorded",
                            "status_label": "녹음 완료",
                        }
                        for i in range(6)
                    ]
                }
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1280, "height": 800},
        path="/app",
        api_handler=recent_api,
    ) as page:
        rows = page.locator(".home-recent-row")
        expect(rows).to_have_count(6)
        expect(page.locator(".home-view .empty-view")).to_be_hidden()
        rows.nth(2).focus()
        with page.expect_response("**/api/meetings?limit=6"):
            page.evaluate("document.dispatchEvent(new CustomEvent('recap:dashboard-refresh'))")
        expect(rows.nth(2)).to_be_focused()
        rows.nth(2).click()
        page.wait_for_url("**/app/viewer/recent-2")


def test_home_route_stats_actions_dropdowns_and_public_boundary(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """EmptyView 모듈 분리 후 홈 stats/action/dropdown 계약을 검증."""
    folder_posts: list[str] = []
    batch_payloads: list[dict] = []

    def home_api(route: Route) -> None:
        url = route.request.url
        if "/api/dashboard/stats" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "this_week_meetings": 2,
                        "total_meetings": 9,
                        "queue_pending": 3,
                        "untranscribed_recordings": 4,
                        "active_processing": 1,
                    }
                ),
            )
            return
        if "/api/system/open-audio-folder" in url:
            folder_posts.append(url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"opened": true, "path": "/tmp/audio_input"}',
            )
            return
        if "/api/meetings/batch/review" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "queued": 2,
                        "skipped": 0,
                        "matched": 2,
                        "candidates": [
                            {"meeting_id": mid, "eligible": True}
                            for mid in ["review-a", "review-b"]
                        ],
                    }
                ),
            )
            return
        if "/api/meetings/batch" in url:
            batch_payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"queued": 2, "skipped": 1}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
        api_handler=home_api,
    ) as page:
        page.wait_for_selector(".home-view", state="attached")
        page.wait_for_function(
            "() => document.querySelector('#homeStatThisWeek').textContent === '2'"
        )

        assert page.evaluate(
            "() => Boolean(window.SPA && window.SPA.EmptyView && window.MeetingEmptyView)"
        )
        assert page.locator(".home-stats").count() == 1
        assert page.locator(".empty-view").count() == 1
        assert page.locator("#homeStatTotal").inner_text() == "9"
        expect(
            page.get_by_label("홈 빠른 작업").get_by_role("button", name="녹음 시작", exact=True)
        ).to_be_visible()
        assert page.locator("#homeStatQueue").inner_text() == "3"
        assert page.locator("#homeStatQueueSub").inner_text() == "미전사 4"
        assert page.locator("#homeStatActive").inner_text() == "1"
        assert (
            page.evaluate(
                "() => document.querySelector('#homeStatQueue').parentElement.getAttribute('aria-label')"
            )
            == "처리 대기 3개, 미전사 녹음 4개"
        )

        page.locator("#homeActionImport").click()
        assert "hidden" not in (page.locator("#importModal").get_attribute("class") or "")
        assert page.evaluate("() => document.activeElement.id") == "importDropzone"
        page.evaluate("() => document.querySelector('#importModal').classList.add('hidden')")

        page.locator("#homeActionOpenFolder").click()
        page.wait_for_function(
            "() => document.querySelector('#homeStatusMessage').textContent.includes('/tmp/audio_input')"
        )
        assert folder_posts
        assert "전사 폴더 열기" in page.locator("#homeActionOpenFolder").inner_text()

        page.locator(".home-action-btn--dropdown[data-dropdown='all-bulk']").click()
        page.locator(".home-action-dropdown [role='menuitemradio'][data-option='both']").click()
        page.wait_for_selector("#homeBatchConfirmModal:not(.hidden)", state="attached")
        page.wait_for_selector("#homeBatchConfirmStart:not(:disabled)")
        page.locator("#homeBatchConfirmStart").click()
        page.wait_for_function(
            "() => document.querySelector('#backgroundWorkMessage').textContent.includes('2건을 접수')"
        )

        page.evaluate("() => window.SPA.Router.navigate('/app/chat')")
        page.wait_for_url("**/app/chat")
        page.evaluate("() => window.SPA.Router.navigate('/app')")
        page.wait_for_selector(".home-view", state="attached")
        page.locator(".home-action-btn--dropdown[data-dropdown='recent-24h']").click()
        page.locator(
            ".home-action-dropdown [role='menuitemradio'][data-option='transcribe']"
        ).click()
        page.wait_for_selector("#homeBatchConfirmModal:not(.hidden)", state="attached")
        page.wait_for_selector("#homeBatchConfirmStart:not(:disabled)")
        page.locator("#homeBatchConfirmStart").click()
        page.wait_for_function(
            "() => document.querySelector('#backgroundWorkMessage').textContent.includes('2건을 접수')"
        )

    assert [body["action"] for body in batch_payloads] == ["full", "transcribe"]
    assert all(
        body["scope"] == "selected" and body["meeting_ids"] == ["review-a", "review-b"]
        for body in batch_payloads
    )


def test_home_zero_meetings_prioritizes_first_meeting_cta(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """회의 0건 홈에서는 첫 회의 CTA만 보이고 일괄 작업은 숨긴다."""

    def home_zero_api(route: Route) -> None:
        url = route.request.url
        if "/api/dashboard/stats" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "this_week_meetings": 0,
                        "total_meetings": 0,
                        "queue_pending": 0,
                        "untranscribed_recordings": 0,
                        "active_processing": 0,
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
        api_handler=home_zero_api,
    ) as page:
        page.wait_for_selector(".home-view", state="attached")
        page.wait_for_function(
            "() => document.querySelector('#homeStatTotal').textContent === '0'"
        )

        assert page.locator("#homeOnboarding").is_visible()
        assert page.locator("#homeActionStartRecording").is_visible()
        assert page.locator("#homeActionImportPrimary").is_visible()

        assert page.locator("#homeActionImport").is_hidden()
        assert page.locator(".home-action-btn--dropdown[data-dropdown='all-bulk']").is_hidden()
        assert page.locator(".home-action-btn--dropdown[data-dropdown='recent-24h']").is_hidden()


def test_home_stale_async_does_not_mutate_after_destroy(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """stats/open-folder 지연 응답이 destroy 이후 현재 route 를 오염시키지 않는다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
    ) as page:
        page.wait_for_selector(".home-view", state="attached")
        page.evaluate(
            """
            () => {
                window.__homeStatsRequests = [];
                window.__homeFolderRequests = [];
                window.MeetingApp.apiRequest = function(endpoint) {
                    if (endpoint === '/dashboard/stats') {
                        return new Promise((resolve) => {
                            window.__homeStatsRequests.push(resolve);
                        });
                    }
                    return Promise.resolve({});
                };
                window.MeetingApp.apiPost = function(endpoint, body) {
                    if (endpoint === '/system/open-audio-folder') {
                        return new Promise((resolve) => {
                            window.__homeFolderRequests.push(resolve);
                        });
                    }
                    return Promise.resolve({});
                };
            }
            """
        )
        page.evaluate("() => document.dispatchEvent(new Event('recap:dashboard-refresh'))")
        page.wait_for_function("() => window.__homeStatsRequests.length === 1")
        page.locator("#homeActionOpenFolder").click()
        page.wait_for_function("() => window.__homeFolderRequests.length === 1")

        page.evaluate("() => window.SPA.Router.navigate('/app/chat')")
        page.wait_for_url("**/app/chat")
        page.evaluate(
            """
            () => {
                window.__homeStatsRequests[0]({
                    this_week_meetings: 99,
                    total_meetings: 99,
                    queue_pending: 99,
                    untranscribed_recordings: 99,
                    active_processing: 99
                });
                window.__homeFolderRequests[0]({
                    opened: true,
                    path: '/tmp/late-audio'
                });
            }
            """
        )
        page.wait_for_timeout(150)

        assert page.locator(".home-view").count() == 0
        assert page.locator("#homeStatusMessage").count() == 0
        assert "/tmp/late-audio" not in page.locator("body").inner_text()


def test_bulk_action_bar_module_wiring_posts_once(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """BulkActionBar 모듈 분리 후 SPA wiring 과 selected batch payload 를 검증."""
    batch_payloads: list[dict] = []

    def bulk_api(route: Route) -> None:
        url = route.request.url
        if urlparse(url).path == "/api/meetings/batch/review":
            body = route.request.post_data_json
            route.fulfill(
                json={
                    "candidates": [
                        {"meeting_id": mid, "eligible": True} for mid in body["meeting_ids"]
                    ]
                }
            )
            return
        if "/api/meetings/batch" in url:
            batch_payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"queued": 1, "skipped": 0}',
            )
            return
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {
                                "meeting_id": "meeting_20260505_090000",
                                "status": "completed",
                                "created_at": "2026-05-05T09:00:00",
                                "title": "Bulk wiring A",
                                "summary_preview": "요약 A",
                            },
                            {
                                "meeting_id": "meeting_20260505_100000",
                                "status": "completed",
                                "created_at": "2026-05-05T10:00:00",
                                "title": "Bulk wiring B",
                                "summary_preview": "요약 B",
                            },
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
        api_handler=bulk_api,
    ) as page:
        page.wait_for_selector(".meeting-item", state="attached")

        assert page.evaluate("() => Boolean(window.MeetingBulkActionBar)")
        assert page.evaluate("() => Boolean(window.SPA && window.SPA.BulkActionBar)")

        page.locator(".meeting-item").nth(0).locator(".meeting-item-checkbox").click()
        page.wait_for_selector(".bulk-action-bar:not([hidden])", state="attached")
        page.locator('input[name="bulkTask"][value="transcribe"]').check()
        page.locator(".bulk-action-btn[data-action='run']").click()
        page.locator("#homeBatchConfirmStart").click()
        expect(page.locator("#backgroundWorkMessage")).to_contain_text("1건을 접수")

    assert [{k: v for k, v in body.items() if k != "request_id"} for body in batch_payloads] == [
        {
            "action": "transcribe",
            "scope": "selected",
            "meeting_ids": ["meeting_20260505_100000"],
        }
    ]


def test_global_resource_bar_renders_resources_and_ignores_failures(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """전역 리소스 바 factory 분리 후 렌더링/실패 무시 계약을 검증."""
    fail_resources = {"enabled": False}

    def resource_api(route: Route) -> None:
        url = route.request.url
        if "/api/system/resources" in url:
            if fail_resources["enabled"]:
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"detail": "boom"}',
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "ram_used_gb": 8,
                        "ram_total_gb": 10,
                        "cpu_percent": 91,
                        "loaded_model": "gemma-test",
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
        api_handler=resource_api,
    ) as page:
        page.wait_for_selector("#globalResourceBar", state="attached")
        page.wait_for_function(
            "() => document.querySelector('#grb-ram-text').textContent === '8/10G'"
        )

        assert page.evaluate("() => Boolean(window.MeetingGlobalResourceBar)")
        assert page.locator("#globalResourceBar").get_attribute("role") == "status"
        assert page.locator("#globalResourceBar").get_attribute("aria-live") == "polite"
        assert page.locator("#grb-ram-text").inner_text() == "8/10G"
        assert "warning" in (page.locator("#grb-ram-bar").get_attribute("class") or "")
        assert page.locator("#grb-cpu-text").inner_text() == "91%"
        assert "danger" in (page.locator("#grb-cpu-bar").get_attribute("class") or "")
        assert page.locator("#grb-model-text").inner_text() == "gemma-test"

        fail_resources["enabled"] = True
        page.evaluate(
            """
            () => {
                const bar = window.MeetingGlobalResourceBar.create({
                    App: window.MeetingApp,
                    intervalMs: 999999
                });
                bar.start();
            }
            """
        )
        page.wait_for_timeout(150)
        assert "visible" not in (page.locator("#errorBanner").get_attribute("class") or "")


def test_home_medium_width_layout_does_not_overlap_status_bar(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """사이드바가 있는 중간 폭에서 홈 카드와 전역 리소스 바가 겹치지 않는다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 887, "height": 500},
        path="/app",
    ) as page:
        page.wait_for_selector(".home-view", state="attached")
        page.wait_for_selector("#globalResourceBar", state="attached")

        layout = page.evaluate(
            """
            () => {
                const bar = document.querySelector('#globalResourceBar').getBoundingClientRect();
                const stats = document.querySelector('.home-stats').getBoundingClientRect();
                const theme = document.querySelector('#themeToggle').getBoundingClientRect();
                const cards = [...document.querySelectorAll('.home-stat-card')]
                    .map((el) => el.getBoundingClientRect());
                const intersects = (a, b) => !(
                    a.right <= b.left || a.left >= b.right ||
                    a.bottom <= b.top || a.top >= b.bottom
                );
                return {
                    barParentId: document.querySelector('#globalResourceBar').parentElement.id,
                    barBottom: bar.bottom,
                    statsTop: stats.top,
                    cardRows: new Set(cards.map((card) => Math.round(card.top))).size,
                    barOverlapsTheme: intersects(bar, theme),
                    barOverlapsCards: cards.some((card) => intersects(bar, card))
                };
            }
            """
        )

        assert layout["barParentId"] == "content-wrapper"
        assert layout["barBottom"] <= layout["statsTop"]
        assert layout["cardRows"] == 2
        assert layout["barOverlapsTheme"] is False
        assert layout["barOverlapsCards"] is False


def test_global_resource_bar_singleton_and_stop_guard(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """중복 start 와 stop 이후 늦은 응답의 DOM mutation 방지를 검증."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app",
    ) as page:
        page.wait_for_selector("#globalResourceBar", state="attached")
        result = page.evaluate(
            """
            async () => {
                const pending = [];
                const activeTimers = new Set();
                let nextTimerId = 1;
                const bar = window.MeetingGlobalResourceBar.create({
                    App: {
                        apiRequest(endpoint) {
                            return new Promise((resolve) => {
                                pending.push({ endpoint, resolve });
                            });
                        }
                    },
                    intervalMs: 10,
                    setInterval(fn, ms) {
                        const id = nextTimerId++;
                        activeTimers.add(id);
                        return id;
                    },
                    clearInterval(id) {
                        activeTimers.delete(id);
                    }
                });

                bar.start();
                bar.start();
                const domCountAfterStart = document.querySelectorAll('#globalResourceBar').length;
                const activeAfterStart = activeTimers.size;
                bar.stop();
                const activeAfterStop = activeTimers.size;
                pending[pending.length - 1].resolve({
                    ram_used_gb: 99,
                    ram_total_gb: 100,
                    cpu_percent: 99,
                    loaded_model: 'late-model'
                });
                await Promise.resolve();
                return {
                    domCountAfterStart,
                    activeAfterStart,
                    activeAfterStop,
                    ramText: document.querySelector('#grb-ram-text').textContent,
                    modelText: document.querySelector('#grb-model-text').textContent
                };
            }
            """
        )

        assert result["domCountAfterStart"] == 1
        assert result["activeAfterStart"] == 1
        assert result["activeAfterStop"] == 0
        assert result["ramText"] != "99/100G"
        assert result["modelText"] != "late-model"


def test_t101_search_empty_markup_present(browser: Browser, spa_static_server: str) -> None:
    """검색 라우트 진입 시 검색 empty 마크업 존재 (미표시 상태도 OK)."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
    ) as page:
        page.wait_for_timeout(800)
        empty = page.locator('[data-empty="search"], #searchEmpty')
        if empty.count() == 0:
            pytest.fail("검색 empty-state 마크업 미존재 — [data-empty='search'] 또는 #searchEmpty")
        # 텍스트 확인 — 표시되지 않더라도 마크업 안에 텍스트는 있어야 함
        title = empty.locator(".empty-state-title").first
        assert "검색 결과가 없어요" in title.inner_text(), (
            f"검색 empty-state 제목 불일치: {title.inner_text()!r}"
        )


def test_search_route_renders_public_module_boundary(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """SearchView 모듈 분리 후 /app/search shell 과 0건 가드 계약을 검증."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
    ) as page:
        page.wait_for_selector("#searchQuery", state="attached")

        assert page.title() == "검색 · Recap"
        assert page.locator(".search-view").count() == 1
        assert page.locator("#navSearch").get_attribute("aria-current") == "page"
        assert "active" in (page.locator("#navSearch").get_attribute("class") or "")
        assert page.locator("#searchQuery").is_disabled()
        assert page.locator("#searchFilterDate").is_disabled()
        assert "회의를 추가하면 검색할 수 있습니다." in (
            page.locator("#searchQuery").get_attribute("placeholder") or ""
        )
        assert "검색할 회의가 아직 없습니다" in page.locator("#searchHint").inner_text()
        assert page.evaluate(
            "() => Boolean(window.SPA && window.SPA.SearchView && window.MeetingSearchView)"
        )


def test_search_with_meetings_but_no_index_shows_recovery_cta(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """회의는 있으나 검색 인덱스가 0건이면 검색 입력 대신 복구 CTA를 노출한다."""
    search_calls: list[dict] = []

    def no_index_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        if "/api/reindex/status" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "total": 1,
                        "indexed": 0,
                        "missing": 1,
                        "missing_meeting_ids": ["meeting-a"],
                    }
                ),
            )
            return
        if "/api/search" in url:
            search_calls.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail": "search should be gated"}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=no_index_api,
    ) as page:
        page.wait_for_function(
            "() => document.querySelector('#searchQuery')"
            "  ?.getAttribute('placeholder')"
            "  ?.includes('검색 인덱스를 준비')"
        )

        assert page.locator("#searchQuery").is_disabled()
        assert page.locator("#searchBtn").is_disabled()
        assert "검색 인덱스가 아직 준비되지 않았습니다" in page.locator("#searchHint").inner_text()

        page.locator("#searchQuery").evaluate("(el) => el.value = '결정사항'")
        page.locator("#searchForm").evaluate(
            "(form) => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))"
        )
        assert search_calls == []

        page.locator("[data-search-empty-action='go-reindex']").click()
        page.wait_for_url("**/app/settings/reindex")


def test_search_submit_payload_empty_state_and_error_banner(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """검색 payload, 필터 초기화, 빈 결과 문구, 503 배너 계약을 검증."""
    payloads: list[dict] = []
    respond_503 = {"enabled": False}

    def search_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        if "/api/search" in url:
            payloads.append(json.loads(route.request.post_data or "{}"))
            if respond_503["enabled"]:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body='{"detail": "search engine unavailable"}',
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"results": [], "vector_count": 0, "fts_count": 0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=search_api,
    ) as page:
        page.wait_for_selector("#searchQuery", state="attached")
        page.locator("#searchFilterDate").fill("2026-05-05")
        page.locator("#searchFilterSpeaker").fill(" SPEAKER_00 ")
        page.locator("#searchQuery").fill("  출시 일정  ")
        page.keyboard.press("Enter")
        page.wait_for_selector("#searchEmpty", state="attached")
        page.wait_for_function(
            "() => document.querySelector('#searchEmpty').style.display === 'block'"
        )

        assert payloads[0] == {
            "query": "출시 일정",
            "date_filter": "2026-05-05",
            "speaker_filter": "SPEAKER_00",
        }
        assert (
            "'출시 일정'에 대한 검색 결과가 없습니다"
            in page.locator("#searchEmptyText").inner_text()
        )
        assert "날짜/화자 필터" in page.locator("#searchEmptySub").inner_text()

        page.locator("#searchFilterClearBtn").click()
        assert page.locator("#searchFilterDate").input_value() == ""
        assert page.locator("#searchFilterSpeaker").input_value() == ""
        page.wait_for_timeout(150)
        assert payloads[1] == {"query": "출시 일정"}
        page.locator("#searchQuery").fill("   ")
        page.keyboard.press("Enter")
        page.wait_for_timeout(150)
        assert len(payloads) == 2

        respond_503["enabled"] = True
        page.locator("#searchQuery").fill("검색 장애")
        page.keyboard.press("Enter")
        page.wait_for_function(
            "() => document.querySelector('#errorBanner').classList.contains('visible')"
        )
        assert (
            "검색 엔진이 아직 초기화되지 않았습니다." in page.locator("#errorMessage").inner_text()
        )


def test_search_results_are_safe_and_navigate_to_viewer(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """검색 결과 렌더링, XSS 방어, 클릭/키보드 viewer 딥링크를 검증."""
    captured_payloads: list[dict] = []

    def result_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        if "/api/search" in url:
            captured_payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "vector_count": 1,
                        "fts_count": 1,
                        "results": [
                            {
                                "meeting_id": "회의/알파",
                                "score": 0.98765,
                                "text": "<img src=x onerror=window.__xss=1>본문",
                                "date": "2026-05-05<script>window.__xss=1</script>",
                                "speakers": ["SPEAKER_00<img src=x onerror=window.__xss=1>"],
                                "start_time": 12.5,
                                "end_time": 25.0,
                                "source": 'bad"><img src=x onerror=window.__xss=1>',
                            }
                        ],
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=result_api,
    ) as page:
        page.wait_for_selector("#searchQuery", state="attached")
        page.evaluate("() => { window.__xss = 0; }")
        page.locator("#searchQuery").fill("프로젝트 일정")
        page.keyboard.press("Enter")
        page.wait_for_selector(".result-item", state="attached")

        assert captured_payloads[0] == {"query": "프로젝트 일정"}
        assert "관련 결과 1건" in page.locator("#searchStats").inner_text()
        assert page.locator(".result-score").count() == 0
        assert page.locator(".result-item img").count() == 0
        assert page.evaluate("() => window.__xss") == 0
        assert page.locator(".result-source-tag").count() == 0
        assert "검색 세부 정보" in page.locator(".search-result-details").inner_text()
        assert "bad" in (page.locator(".search-result-details").text_content() or "").lower()

        page.locator(".result-item").press("Enter")
        page.wait_for_url("**/app/viewer/**")
        assert "/app/viewer/%ED%9A%8C%EC%9D%98%2F%EC%95%8C%ED%8C%8C" in page.url
        assert "q=%ED%94%84%EB%A1%9C%EC%A0%9D%ED%8A%B8%20%EC%9D%BC%EC%A0%95" in page.url
        assert "t=12.5" in page.url


def test_speaker_search_scope_and_return_to_result(
    browser: Browser, spa_static_server: str
) -> None:
    """표시명 직접 검색·회의별 화자 선택·결과 복귀를 실제 SPA에서 검사한다."""
    sent: list[dict] = []
    meeting = {"meeting_id": "meeting-a", "title": "검색 복귀 시험", "status": "completed"}

    def api(route: Route) -> None:
        path = urlparse(route.request.url).path
        if path == "/api/meetings":
            route.fulfill(json={"meetings": [meeting]})
        elif path == "/api/meetings/meeting-a":
            route.fulfill(json=meeting)
        elif path == "/api/search":
            sent.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                json={
                    "query": "일정",
                    "results": [
                        {
                            **meeting,
                            "chunk_id": f"c{i}",
                            "chunk_index": i,
                            "text": f"일정 {i}",
                            "start_time": i,
                            "end_time": i + 1,
                            "score": 0.1,
                            "speakers": ["SPEAKER_09"],
                            "speaker_labels": {"SPEAKER_09": "참석자 1"},
                        }
                        for i in range(8)
                    ],
                }
            )
        else:
            _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=api,
    ) as page:
        page.get_by_label("검색 날짜 필터").fill("2026-11-22")
        page.get_by_label("검색 화자 필터").fill("참석자 1")
        query = page.get_by_role("textbox", name="회의 내용 검색")
        query.fill("일정")
        query.press("Enter")
        chip = page.get_by_role("button", name="이 회의의 참석자 1 발화로 검색").last
        chip.press("Enter")
        expect(page.locator("#searchSpeakerScope")).to_contain_text("검색 복귀 시험")
        result = page.locator(".result-open").last
        result.scroll_into_view_if_needed()
        result.focus()
        scroll = page.locator("#content").evaluate("(el) => el.scrollTop")
        assert scroll > 0
        result.press("Enter")
        page.wait_for_url("**/app/viewer/meeting-a?**")
        page.go_back()
        expect(query).to_have_value("일정")
        expect(page.locator("#searchFilterDate")).to_have_value("2026-11-22")
        expect(page.locator("#searchFilterSpeaker")).to_have_value("참석자 1")
        expect(result).to_be_focused()
        assert abs(page.locator("#content").evaluate("(el) => el.scrollTop") - scroll) < 2
        result.press("Enter")
        page.get_by_role("navigation", name="주요 내비게이션").get_by_role(
            "button", name="검색"
        ).click()
        expect(result).to_be_focused()
        expect(page.locator("#searchSpeakerScope")).to_contain_text("검색 복귀 시험")
        assert abs(page.locator("#content").evaluate("(el) => el.scrollTop") - scroll) < 2
        assert sent == [
            {"query": "일정", "date_filter": "2026-11-22", "speaker_label_filter": "참석자 1"},
            {
                "query": "일정",
                "date_filter": "2026-11-22",
                "speaker_filter": "SPEAKER_09",
                "meeting_id_filter": "meeting-a",
            },
        ]


def test_search_stale_requests_do_not_mutate_after_newer_search_or_destroy(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """느린 이전 검색과 destroy 이후 실패가 현재 뷰를 오염시키지 않는지 검증."""

    def search_ready_api(route: Route) -> None:
        if "/api/meetings" in route.request.url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=search_ready_api,
    ) as page:
        page.wait_for_selector("#searchQuery", state="attached")
        page.evaluate(
            """
            () => {
                window.__searchRequests = [];
                window.MeetingApp.apiPost = function(endpoint, body) {
                    return new Promise((resolve, reject) => {
                        window.__searchRequests.push({ endpoint, body, resolve, reject });
                    });
                };
            }
            """
        )

        page.locator("#searchQuery").fill("느린 검색")
        page.evaluate(
            """
            () => document.querySelector('#searchForm').dispatchEvent(
                new Event('submit', { bubbles: true, cancelable: true })
            )
            """
        )
        page.locator("#searchQuery").fill("최신 검색")
        page.evaluate(
            """
            () => document.querySelector('#searchForm').dispatchEvent(
                new Event('submit', { bubbles: true, cancelable: true })
            )
            """
        )
        page.wait_for_function("() => window.__searchRequests.length === 2")
        page.evaluate(
            """
            () => window.__searchRequests[1].resolve({
                vector_count: 1,
                fts_count: 0,
                results: [{
                    meeting_id: 'latest',
                    score: 1,
                    text: '최신 결과',
                    date: '2026-05-05',
                    speakers: ['SPEAKER_00'],
                    start_time: 1,
                    end_time: 2,
                    source: 'vector'
                }]
            })
            """
        )
        page.wait_for_selector(".result-item", state="attached")
        assert "최신 결과" in page.locator("#searchResultsList").inner_text()

        page.evaluate(
            """
            () => window.__searchRequests[0].resolve({
                vector_count: 1,
                fts_count: 0,
                results: [{
                    meeting_id: 'stale',
                    score: 1,
                    text: '이전 결과',
                    date: '2026-05-05',
                    speakers: [],
                    start_time: 1,
                    end_time: 2,
                    source: 'fts'
                }]
            })
            """
        )
        page.wait_for_timeout(150)
        assert "최신 결과" in page.locator("#searchResultsList").inner_text()
        assert "이전 결과" not in page.locator("#searchResultsList").inner_text()

        page.locator("#searchQuery").fill("파괴 후 실패")
        page.evaluate(
            """
            () => document.querySelector('#searchForm').dispatchEvent(
                new Event('submit', { bubbles: true, cancelable: true })
            )
            """
        )
        page.wait_for_function("() => window.__searchRequests.length === 3")
        page.evaluate("() => window.SPA.Router.navigate('/app/chat')")
        page.wait_for_url("**/app/chat")
        page.evaluate(
            """
            () => {
                const err = new Error('late failure');
                err.status = 503;
                window.__searchRequests[2].reject(err);
            }
            """
        )
        page.wait_for_timeout(150)
        assert "visible" not in (page.locator("#errorBanner").get_attribute("class") or "")


def test_t101_chat_empty_state(browser: Browser, spa_static_server: str) -> None:
    """채팅 라우트 → welcome empty-state 노출."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
    ) as page:
        page.wait_for_timeout(800)
        empty = page.locator('[data-empty="chat"]')
        if empty.count() == 0:
            pytest.fail("채팅 empty-state 미렌더 — [data-empty='chat'] 부재")
        title = empty.locator(".empty-state-title").first
        assert title.count() > 0, "채팅 empty-state-title 부재"


def test_chat_route_renders_interactive_shell(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """ChatView 모듈 분리 후 /app/chat 의 주요 DOM 계약을 검증."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
    ) as page:
        page.wait_for_timeout(800)
        for selector in (
            "#chatInput",
            "#chatSendBtn",
            "#chatCancelBtn",
            "#chatMeetingFilter",
            "#chatMessagesArea",
            "#chatBtnClearChat",
        ):
            assert page.locator(selector).count() == 1, f"{selector} 부재"

        assert page.title() == "채팅 · Recap"
        list_panel_class = page.locator("#list-panel").get_attribute("class") or ""
        assert "chat-mode" in list_panel_class

        has_public_api = page.evaluate(
            "() => Boolean(window.SPA && window.SPA.ChatView && window.MeetingChatView)"
        )
        assert has_public_api, "ChatView 공개 factory/API 계약 누락"


def test_chat_send_preserves_payload_session_and_filter(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """메시지 전송 payload, 회의 필터, 세션 유지/초기화 계약을 검증."""
    captured_payloads: list[dict] = []

    def chat_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {"meeting_id": "meeting-a", "status": "completed"},
                            {"meeting_id": "meeting-b", "status": "completed"},
                        ]
                    }
                ),
            )
            return

        if "/api/reindex/status" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"indexed": 2}',
            )
            return

        if "/api/chat" in url:
            captured_payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "answer": f"응답 {len(captured_payloads)}",
                        "references": [],
                        "source_type": "rag",
                        "wiki_sources": [],
                        "llm_used": True,
                    }
                ),
            )
            return

        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
        api_handler=chat_api,
    ) as page:
        page.wait_for_selector(
            "#chatMeetingFilter option[value='meeting-b']",
            state="attached",
        )
        _choose_chat_meeting(page, "meeting-b")

        page.locator("#chatInput").fill("첫 질문")
        page.locator("#chatSendBtn").click()
        page.wait_for_function(
            "() => document.querySelectorAll('.message.assistant').length === 1"
        )

        page.locator("#chatInput").fill("두 번째 질문")
        page.keyboard.press("Enter")
        page.wait_for_function(
            "() => document.querySelectorAll('.message.assistant').length === 2"
        )

        assert len(captured_payloads) == 2
        assert captured_payloads[0]["query"] == "첫 질문"
        assert captured_payloads[1]["query"] == "두 번째 질문"
        assert captured_payloads[0]["session_id"] == captured_payloads[1]["session_id"]
        assert captured_payloads[0]["meeting_id_filter"] == "meeting-b"
        assert captured_payloads[0]["date_filter"] is None
        assert captured_payloads[0]["speaker_filter"] is None

        page.locator("#chatBtnClearChat").click()
        page.locator("#chatInput").fill("새 질문")
        page.locator("#chatSendBtn").click()
        page.wait_for_function(
            "() => document.querySelectorAll('.message.assistant').length === 1"
        )

        assert len(captured_payloads) == 3
        assert captured_payloads[2]["query"] == "새 질문"
        assert captured_payloads[2]["session_id"] != captured_payloads[0]["session_id"]
        assert captured_payloads[2]["meeting_id_filter"] == "meeting-b"


def test_chat_selected_missing_meeting_disables_input(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """선택한 회의만 미색인이면 해당 범위 질문을 막고 복구 CTA를 노출한다."""
    chat_calls: list[dict] = []

    def chat_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {"meeting_id": "meeting-a", "status": "completed"},
                            {"meeting_id": "meeting-b", "status": "completed"},
                        ]
                    }
                ),
            )
            return
        if "/api/reindex/status" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "total": 2,
                        "indexed": 1,
                        "missing": 1,
                        "missing_meeting_ids": ["meeting-b"],
                    }
                ),
            )
            return
        if "/api/chat" in url:
            chat_calls.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail": "chat should be gated"}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
        api_handler=chat_api,
    ) as page:
        page.wait_for_selector("#chatMeetingFilter option[value='meeting-b']", state="attached")

        _choose_chat_meeting(page, "meeting-b")
        assert page.locator("#chatInput").is_disabled()
        assert "검색 준비 필요" in page.locator("#chatScopeStatus").inner_text()
        assert (
            "선택한 회의의 검색 준비가 필요합니다"
            in page.locator("#chatMessagesArea").inner_text()
        )
        assert chat_calls == []

        _choose_chat_meeting(page, "meeting-a")
        assert not page.locator("#chatInput").is_disabled()
        assert "선택한 회의에서 검색" in page.locator("#chatScopeStatus").inner_text()


def test_chat_no_grounding_preserves_repair_actions(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """근거 없음 응답은 백엔드 안내문과 복구 액션을 UI에 보존한다."""

    def chat_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        if "/api/reindex/status" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"total": 1, "indexed": 1, "missing": 0, "missing_meeting_ids": []}',
            )
            return
        if "/api/chat" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "answer": "관련 회의 내용을 찾지 못해 답변을 생성하지 않았습니다.",
                        "references": [],
                        "query": "없는 안건",
                        "has_context": False,
                        "llm_used": False,
                        "llm_called": False,
                        "grounding_status": "no_results",
                        "repair_actions": ["clear_filters", "reindex"],
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
        api_handler=chat_api,
    ) as page:
        page.wait_for_selector("#chatMeetingFilter option[value='meeting-a']", state="attached")
        page.locator("#chatInput").fill("없는 안건")
        page.locator("#chatSendBtn").click()
        page.wait_for_selector(".message.assistant", state="attached")

        assert "관련 회의 내용을 찾지 못해" in page.locator(".message.assistant").inner_text()
        assert page.locator(".chat-repair-btn", has_text="범위 초기화").count() == 1
        assert page.locator(".chat-repair-btn", has_text="검색 인덱스 복구").count() == 1


def test_wiki_route_renders_shell_tree_and_public_api(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """WikiView 모듈 분리 후 /app/wiki 의 shell, 트리, 공개 API 계약을 검증."""

    def wiki_api(route: Route) -> None:
        url = route.request.url
        if "/api/wiki/health" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "raw_markdown": "# Health"}),
            )
            return
        if "/api/wiki/pages" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "pages": [
                            {
                                "path": "decisions/launch.md",
                                "type": "decision",
                                "title": "출시 결정",
                                "last_updated": "2026-05-01T00:00:00",
                            },
                            {
                                "path": "people/철수.md",
                                "type": "person",
                                "title": "철수",
                                "last_updated": "2026-05-02T00:00:00",
                            },
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/wiki",
        api_handler=wiki_api,
    ) as page:
        page.wait_for_selector(".wiki-tree__item", state="attached")
        # C3: /app/wiki 기본 탭이 '현황'이므로 검색 탭으로 전환해 트리/검색/미리보기 노출.
        page.locator("#wikiTabSearch").click()

        for selector in (
            ".wiki-view",
            "#wikiSearchInput",
            "#wikiHealthBadge",
            "#wikiTree",
            "#wikiPreview",
        ):
            assert page.locator(selector).count() == 1, f"{selector} 부재"

        assert page.title() == "위키 · Recap"
        assert page.locator("#navWiki").get_attribute("aria-current") == "page"
        assert "active" in (page.locator("#navWiki").get_attribute("class") or "")
        assert "chat-mode" in (page.locator("#list-panel").get_attribute("class") or "")

        has_public_api = page.evaluate(
            "() => Boolean(window.SPA && window.SPA.WikiView && window.MeetingWikiView)"
        )
        assert has_public_api, "WikiView 공개 factory/API 계약 누락"

        decisions = page.locator('.wiki-tree__category[data-cat="decisions"]')
        assert "결정사항" in decisions.inner_text()
        header = decisions.locator(".wiki-tree__category-header")
        assert header.get_attribute("aria-expanded") == "true"
        header.click()
        assert header.get_attribute("aria-expanded") == "false"
        assert "wiki-tree__category--collapsed" in (decisions.get_attribute("class") or "")


def test_wiki_search_detail_citation_and_unicode_slug_contract(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """검색, 상세 조회, 한국어 nested slug, citation 라우팅 계약을 검증."""
    search_urls: list[str] = []
    captured_detail = {"url": ""}

    def wiki_api(route: Route) -> None:
        url = route.request.url
        if "/api/wiki/search" in url:
            search_urls.append(url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "results": [
                            {
                                "path": "people/team/철수.md",
                                "type": "person",
                                "title": "철수 상세",
                                "snippet": "출시 담당자",
                            }
                        ]
                    }
                ),
            )
            return
        if "/api/wiki/pages/person/team/%EC%B2%A0%EC%88%98" in url:
            captured_detail["url"] = url
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "path": "people/team/철수.md",
                        "type": "person",
                        "title": "철수 상세",
                        "frontmatter": {
                            "title": "철수 상세",
                            "aliases": ["김철수", "CS"],
                            "meta": {"team": "제품"},
                        },
                        "content": ("# 철수\n\n출시 담당자입니다. [meeting:abc12345@01:02:03]"),
                    }
                ),
            )
            return
        if "/api/wiki/health" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "raw_markdown": "# Health"}),
            )
            return
        if "/api/wiki/pages" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "pages": [
                            {
                                "path": "people/team/철수.md",
                                "type": "person",
                                "title": "철수 상세",
                                "last_updated": "2026-05-02T00:00:00",
                            }
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/wiki",
        api_handler=wiki_api,
    ) as page:
        page.wait_for_selector(".wiki-tree__item", state="attached")
        # C3: 검색 탭으로 전환해 검색 input 노출(기본 탭=현황).
        page.locator("#wikiTabSearch").click()
        page.locator("#wikiSearchInput").fill("출시")
        page.wait_for_timeout(450)

        assert len(search_urls) == 1
        assert "q=%EC%B6%9C%EC%8B%9C" in search_urls[0]
        assert "limit=50" in search_urls[0]
        assert "page_type=decision" in search_urls[0]

        # C3: 검색 결과는 카드(.wiki-result-card)로 승격됨.
        page.locator(".wiki-result-card", has_text="철수 상세").click()
        page.wait_for_selector(".wiki-preview-page-title", state="attached")

        detail_url = captured_detail["url"]
        assert "/api/wiki/pages/person/team/%EC%B2%A0%EC%88%98" in detail_url
        assert "team%2F" not in detail_url
        assert page.locator(".wiki-preview-page-title").inner_text() == "철수 상세"
        assert "김철수, CS" in page.locator(".wiki-preview-frontmatter").inner_text()
        assert '"team":"제품"' in page.locator(".wiki-preview-frontmatter").inner_text()

        citation = page.locator(".wiki-citation").first
        assert citation.get_attribute("data-mid") == "abc12345"
        assert citation.get_attribute("data-seconds") == "3723"
        citation.click()
        page.wait_for_url("**/app/viewer/abc12345?t=3723")


def test_wiki_decision_filters_and_pending_category_contract(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """DW-E01/E03/E04: decision 필터 query와 pending category/detail 표시를 검증."""
    search_urls: list[str] = []

    def wiki_api(route: Route) -> None:
        url = route.request.url
        if "/api/wiki/search" in url:
            search_urls.append(url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "results": [
                            {
                                "path": "decisions/launch.md",
                                "type": "decisions",
                                "title": "출시 결정",
                                "snippet": "Q3 출시일 확정",
                                "score": 1.2,
                                "citations": ["[meeting:abc12345@00:01:20]"],
                                "metadata": {
                                    "status": "decided",
                                    "project": "Apollo",
                                    "confidence": 9,
                                },
                            }
                        ]
                    }
                ),
            )
            return
        if "/api/wiki/pages/pending/decisions/review" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "path": "pending/decisions/review.md",
                        "type": "pending",
                        "title": "검토 필요 결정",
                        "frontmatter": {
                            "status": "pending",
                            "confidence": 5,
                            "source_meetings": ["abc12345"],
                            "owners": ["지연"],
                        },
                        "content": "# 검토 필요 결정\n\n확인 필요 [meeting:abc12345@00:01:20]",
                    }
                ),
            )
            return
        if "/api/wiki/health" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "raw_markdown": "# Health"}),
            )
            return
        if "/api/wiki/pages" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "pages": [
                            {
                                "path": "pending/decisions/review.md",
                                "type": "pending",
                                "title": "검토 필요 결정",
                                "last_updated": "2026-05-21T00:00:00",
                            }
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1280, "height": 800},
        path="/app/wiki",
        api_handler=wiki_api,
    ) as page:
        page.wait_for_selector(".wiki-tree__item", state="attached")
        # C3: 검색 탭으로 전환해 트리/필터 노출(기본 탭=현황).
        page.locator("#wikiTabSearch").click()
        pending = page.locator('.wiki-tree__category[data-cat="pending"]')
        assert "검토 필요" in pending.inner_text()

        page.locator(".wiki-tree__item", has_text="검토 필요 결정").click()
        page.wait_for_selector(".wiki-preview-page-title", state="attached")
        frontmatter = page.locator(".wiki-preview-frontmatter").inner_text()
        assert "pending" in frontmatter
        assert "abc12345" in frontmatter
        assert "지연" in frontmatter

        page.locator("#wikiStatusFilter").select_option("decided")
        page.locator("#wikiProjectFilter").fill("Apollo")
        page.locator("#wikiPersonFilter").fill("지연")
        page.locator("#wikiDateFromFilter").fill("2026-05-01")
        page.locator("#wikiDateToFilter").fill("2026-05-31")
        page.locator("#wikiConfidenceFilter").fill("7")
        page.wait_for_timeout(450)

        assert search_urls, "filter change should call /api/wiki/search"
        latest = search_urls[-1]
        for fragment in (
            "page_type=decision",
            "status=decided",
            "project=Apollo",
            "person=%EC%A7%80%EC%97%B0",
            "date_from=2026-05-01",
            "date_to=2026-05-31",
            "min_confidence=7",
        ):
            assert fragment in latest


def test_settings_wiki_backfill_panel_calls_start_cancel_resume_retry(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """DW-F06: Settings Decision Wiki 백필 패널의 API contract를 검증."""
    calls: list[str] = []

    def settings_api(route: Route) -> None:
        url = route.request.url
        if "/api/wiki/backfill/job-start/retry-failed" in url:
            calls.append("retry")
            route.fulfill(
                status=202,
                content_type="application/json",
                body='{"job_id":"job-retry","started_at":"2026-05-21T10:00:03","message":"retry"}',
            )
            return
        if "/api/wiki/backfill/job-start/resume" in url:
            calls.append("resume")
            route.fulfill(
                status=202,
                content_type="application/json",
                body='{"job_id":"job-start","started_at":"2026-05-21T10:00:02","message":"resume"}',
            )
            return
        if "/api/wiki/backfill/job-start/cancel" in url:
            calls.append("cancel")
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"job_id":"job-start","status":"cancelling"}',
            )
            return
        if "/api/wiki/backfill/job-start" in url:
            calls.append("status")
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "job_id": "job-start",
                        "status": "running",
                        "processed": 1,
                        "total": 2,
                        "succeeded": 1,
                        "published": 0,
                        "pending": 1,
                        "failed": 1,
                        "errors": [
                            {
                                "meeting_id": "deadbeef",
                                "error_type": "summary_missing",
                                "message": "요약 없음",
                            }
                        ],
                    }
                ),
            )
            return
        if "/api/wiki/backfill" in url:
            calls.append("start")
            route.fulfill(
                status=202,
                content_type="application/json",
                body='{"job_id":"job-start","started_at":"2026-05-21T10:00:00","message":"started"}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1280, "height": 800},
        path="/app/settings/wiki-backfill",
        api_handler=settings_api,
    ) as page:
        page.wait_for_selector("#wikiBackfillStartBtn", state="attached")
        page.locator("#wikiBackfillStartBtn").click()
        page.wait_for_function("() => localStorage.getItem('wikiBackfillJobId') === 'job-start'")
        page.wait_for_timeout(300)
        assert "start" in calls
        assert "status" in calls
        assert "실패 1" in page.locator("#wikiBackfillProgressText").inner_text()
        assert "게시 0" in page.locator("#wikiBackfillProgressText").inner_text()
        assert "검토 필요 1" in page.locator("#wikiBackfillProgressText").inner_text()
        assert "deadbeef" in page.locator("#wikiBackfillErrors").inner_text()

        page.locator("#wikiBackfillCancelBtn").click()
        page.wait_for_timeout(100)
        assert "cancel" in calls

        page.evaluate("() => document.querySelector('#wikiBackfillResumeBtn').disabled = false")
        page.locator("#wikiBackfillResumeBtn").click()
        page.wait_for_timeout(100)
        assert "resume" in calls

        page.evaluate("() => document.querySelector('#wikiBackfillRetryBtn').disabled = false")
        page.locator("#wikiBackfillRetryBtn").click()
        page.wait_for_timeout(100)
        assert "retry" in calls


def test_wiki_health_modal_closes_and_destroy_cleans_it(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """Health 모달 focus 복귀와 라우트 이동 시 destroy cleanup 을 검증."""

    def wiki_api(route: Route) -> None:
        url = route.request.url
        if "/api/wiki/health" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "raw_markdown": "# Health\n\n정상"}),
            )
            return
        if "/api/wiki/pages" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"pages": []}),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/wiki",
        api_handler=wiki_api,
    ) as page:
        page.wait_for_selector("#wikiHealthBadge", state="attached")
        page.locator("#wikiHealthBadge").click()
        modal = page.locator(".wiki-health-modal")
        assert modal.count() == 1
        assert modal.get_attribute("role") == "dialog"
        assert modal.get_attribute("aria-modal") == "true"
        assert page.evaluate("() => document.activeElement.className") == (
            "wiki-health-modal-close"
        )

        page.locator(".wiki-health-modal-close").click()
        page.wait_for_selector(".wiki-health-modal", state="detached")
        assert page.evaluate("() => document.activeElement.id") == "wikiHealthBadge"

        page.locator("#wikiHealthBadge").click()
        assert page.locator(".wiki-health-modal").count() == 1
        page.evaluate("() => window.SPA.Router.navigate('/app/chat')")
        page.wait_for_url("**/app/chat")
        assert page.locator(".wiki-health-modal").count() == 0
        assert page.locator(".wiki-view").count() == 0


def test_ab_test_routes_render_and_expose_module_boundary(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """A/B 모듈 분리 후 세 라우트가 ReferenceError 없이 렌더링된다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test",
    ) as page:
        page.wait_for_selector(".ab-test-view", state="attached")
        assert page.locator("#abTestList").count() == 1
        assert "chat-mode" in (page.locator("#list-panel").get_attribute("class") or "")
        assert page.evaluate("() => Boolean(window.MeetingAbTestView)")

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/new",
    ) as page:
        page.wait_for_selector(".ab-new-form", state="attached")
        assert page.locator("#abSubmitBtn").count() == 1

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/ab_20260505-120000_abcdef12",
    ) as page:
        page.wait_for_selector(".ab-result-view", state="attached")
        assert page.locator("#abResultHeader").count() == 1
        assert page.locator(".ab-compare-tab").count() >= 2


def test_ab_test_list_card_navigation_and_delete(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """A/B 목록 카드 이동과 삭제 API 계약을 검증."""
    deleted: list[str] = []

    def ab_api(route: Route) -> None:
        url = route.request.url
        if "/api/ab-tests/ab_20260505-120000_abcdef12" in url and route.request.method == "DELETE":
            deleted.append(url)
            route.fulfill(status=204, body="")
            return
        if "/api/ab-tests" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "tests": [
                            {
                                "test_id": "ab_20260505-120000_abcdef12",
                                "test_type": "llm",
                                "status": "completed",
                                "source_meeting_id": "meeting-a",
                                "started_at": "2026-05-05T12:00:00",
                                "variant_a": {"label": "모델 A"},
                                "variant_b": {"label": "모델 B"},
                            }
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test",
        api_handler=ab_api,
    ) as page:
        page.wait_for_selector(".ab-test-card", state="attached")
        page.locator(".ab-test-card-title").click()
        page.wait_for_url("**/app/ab-test/ab_20260505-120000_abcdef12")

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test",
        api_handler=ab_api,
    ) as page:
        page.on("dialog", lambda dialog: dialog.accept())
        page.wait_for_selector(".ab-test-card-delete", state="attached")
        page.locator(".ab-test-card-delete").click()
        page.wait_for_function("() => true")
        assert deleted


def test_ab_test_new_form_posts_llm_and_stt_payloads(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """A/B 생성 폼의 LLM/STT payload와 query preselect를 검증."""
    payloads: list[dict] = []
    endpoints: list[str] = []

    def form_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {"meeting_id": "meeting-a", "status": "completed"},
                            {"meeting_id": "meeting-b", "status": "recorded"},
                        ]
                    }
                ),
            )
            return
        if "/api/stt-models" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"models": [{"id": "stt-a"}, {"id": "stt-b"}]}),
            )
            return
        if "/api/llm-models/available" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    [
                        {"label": "LLM A", "model_id": "llm-a", "available": True},
                        {"label": "LLM B", "model_id": "llm-b", "available": True},
                    ]
                ),
            )
            return
        if "/api/ab-tests/llm" in url or "/api/ab-tests/stt" in url:
            endpoints.append(url)
            payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"test_id": "ab_20260505-120000_abcdef12"}),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/new?source=meeting-a",
        api_handler=form_api,
    ) as page:
        page.wait_for_selector("#abModelASelect option[value='llm-a']", state="attached")
        page.select_option("#abModelASelect", "llm-a")
        page.select_option("#abModelBSelect", "llm-b")
        assert page.locator("#abSourceMeeting").input_value() == "meeting-a"
        page.locator("#abSubmitBtn").click()
        page.wait_for_url("**/app/ab-test/ab_20260505-120000_abcdef12")

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/new?source=meeting-b&type=stt",
        api_handler=form_api,
    ) as page:
        page.wait_for_selector("#abModelASelect option[value='stt-a']", state="attached")
        page.select_option("#abModelASelect", "stt-a")
        page.select_option("#abModelBSelect", "stt-b")
        assert page.locator("#abSourceMeeting").input_value() == "meeting-b"
        page.locator("#abSubmitBtn").click()
        page.wait_for_url("**/app/ab-test/ab_20260505-120000_abcdef12")

    assert "/api/ab-tests/llm" in endpoints[0]
    assert payloads[0]["source_meeting_id"] == "meeting-a"
    assert payloads[0]["variant_a"]["model_id"] == "llm-a"
    assert payloads[0]["variant_a"]["backend"] == "mlx"
    assert payloads[0]["scope"] == {"correct": True, "summarize": True}
    assert "/api/ab-tests/stt" in endpoints[1]
    assert payloads[1]["source_meeting_id"] == "meeting-b"
    assert payloads[1]["variant_a"]["model_id"] == "stt-a"
    assert payloads[1]["allow_diarize_rerun"] is True


def test_ab_test_result_cancel_summary_and_cleanup(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """결과 렌더, markdown summary, cancel, timer/listener cleanup smoke."""
    cancelled: list[str] = []

    def result_api(route: Route) -> None:
        url = route.request.url
        if "/api/ab-tests/ab_20260505-120000_abcdef12/cancel" in url:
            cancelled.append(url)
            route.fulfill(status=200, content_type="application/json", body='{"ok": true}')
            return
        if "/variant/a/summary" in url:
            route.fulfill(status=200, content_type="text/markdown", body="## A 요약\nSPEAKER_00")
            return
        if "/variant/b/summary" in url:
            route.fulfill(status=200, content_type="text/markdown", body="## B 요약\n정상")
            return
        if "/api/ab-tests/ab_20260505-120000_abcdef12" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_ab_test_detail("completed")),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/ab_20260505-120000_abcdef12",
        api_handler=result_api,
    ) as page:
        page.wait_for_selector(".ab-compare-tab", state="attached")
        assert "모델 A vs 모델 B" in page.locator("#abResultHeader").inner_text()
        assert "안녕하세요" in page.locator("#abCompareContent").inner_text()

        page.locator('.ab-compare-tab[data-tab="summary"]').click()
        page.wait_for_selector("#abSummaryA h2", state="attached")
        assert "로드 실패" not in page.locator("#abCompareContent").inner_text()
        assert page.locator("#abSummaryA mark.forbidden-pattern").count() == 1

        page.evaluate(
            """
            () => {
                window.__abRemoved = 0;
                const oldRemove = document.removeEventListener.bind(document);
                document.removeEventListener = function(type, fn, opts) {
                    if (type === 'ws:step_progress') window.__abRemoved += 1;
                    return oldRemove(type, fn, opts);
                };
            }
            """
        )
        page.evaluate("() => window.SPA.Router.navigate('/app/chat')")
        page.wait_for_url("**/app/chat")
        assert page.evaluate("() => window.__abRemoved") >= 1

    def running_api(route: Route) -> None:
        url = route.request.url
        if "/cancel" in url:
            cancelled.append(url)
            route.fulfill(status=200, content_type="application/json", body='{"ok": true}')
            return
        if "/api/ab-tests/ab_20260505-120000_abcdef12" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_ab_test_detail("running")),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/ab-test/ab_20260505-120000_abcdef12",
        api_handler=running_api,
    ) as page:
        page.wait_for_selector("#abCancelTestBtn", state="attached")
        page.locator("#abCancelTestBtn").click()
        page.wait_for_function("() => true")
        assert cancelled


# ============================================================
# T-102 dark-mode-tones
# ============================================================


def test_t102_dark_text_secondary_token(browser: Browser, spa_static_server: str) -> None:
    """다크 모드에서 --text-secondary 가 보강된 #98989D."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        scheme="dark",
    ) as page:
        text_sec = page.evaluate(
            "() => getComputedStyle(document.documentElement)"
            ".getPropertyValue('--text-secondary').trim().toLowerCase()"
        )
        text_muted = page.evaluate(
            "() => getComputedStyle(document.documentElement)"
            ".getPropertyValue('--text-muted').trim().toLowerCase()"
        )
        # 다크 모드 적용 시 #98989d / #8e8e93 (보강 토큰)
        assert text_sec == "#98989d", (
            f"--text-secondary 다크 토큰 불일치: {text_sec!r} (#98989d 기대)"
        )
        assert text_muted == "#8e8e93", (
            f"--text-muted 다크 토큰 불일치: {text_muted!r} (#8e8e93 기대)"
        )


def test_t102_theme_toggle_uses_shared_controller(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """theme button → ThemeController public boundary + localStorage 동기화."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.evaluate(
            "() => {"
            "  localStorage.setItem('theme', 'light');"
            "  document.documentElement.setAttribute('data-theme', 'light');"
            "}"
        )
        page.locator("#themeToggle").click()
        result = page.evaluate(
            "() => ({"
            "  theme: document.documentElement.getAttribute('data-theme'),"
            "  stored: localStorage.getItem('theme'),"
            "  hasController: Boolean(window.SPA && window.SPA.ThemeController)"
            "})"
        )
        assert result == {"theme": "dark", "stored": "dark", "hasController": True}


def test_t102_command_palette_theme_action_delegates_to_controller(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """Command Palette 의 theme.toggle 이 동일한 ThemeController 를 사용."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.evaluate(
            "() => {"
            "  localStorage.setItem('theme', 'light');"
            "  document.documentElement.setAttribute('data-theme', 'light');"
            "}"
        )
        page.keyboard.press("Meta+k")
        page.wait_for_selector("[data-command-id='theme.toggle']")
        page.locator("[data-command-id='theme.toggle']").click()
        result = page.evaluate(
            "() => ({"
            "  theme: document.documentElement.getAttribute('data-theme'),"
            "  stored: localStorage.getItem('theme')"
            "})"
        )
        assert result == {"theme": "dark", "stored": "dark"}


# ============================================================
# T-103 skeleton-shimmer
# ============================================================


def test_t103_skeleton_card_css_defined(browser: Browser, spa_static_server: str) -> None:
    """style.css 에 .skeleton-card 정의됨."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        has_skeleton = page.evaluate(
            "() => Array.from(document.styleSheets).some(s => {"
            "  try { return Array.from(s.cssRules).some(r => "
            "    r.cssText && r.cssText.includes('skeleton-card')); }"
            "  catch(e) { return false; }"
            "})"
        )
        assert has_skeleton, ".skeleton-card CSS 정의 부재"


def test_t103_search_loading_skeleton_markup(browser: Browser, spa_static_server: str) -> None:
    """검색 라우트의 #searchLoading 이 .skeleton-container + 3 .skeleton-card."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
    ) as page:
        page.wait_for_timeout(800)
        loading = page.locator("#searchLoading")
        if loading.count() == 0:
            pytest.fail("#searchLoading 마크업 부재 — search skeleton 미적용")
        klass = loading.first.get_attribute("class") or ""
        assert "skeleton-container" in klass, (
            f"#searchLoading 의 클래스에 'skeleton-container' 누락: {klass!r}"
        )
        cards = loading.first.locator(".skeleton-card")
        assert cards.count() == 3, (
            f"#searchLoading skeleton-card 개수 비정상: {cards.count()} (3 기대)"
        )


def test_t103_viewer_skeleton_markup(browser: Browser, spa_static_server: str) -> None:
    """viewer 라우트 → #viewerTranscriptLoading + #viewerSummaryLoading 마크업."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/test-id",
    ) as page:
        page.wait_for_timeout(800)
        # ViewerView 의 transcript / summary skeleton
        transcript_loading = page.locator("#viewerTranscriptLoading")
        summary_loading = page.locator("#viewerSummaryLoading")
        if transcript_loading.count() == 0 or summary_loading.count() == 0:
            pytest.fail(
                "viewer skeleton 마크업 부재 "
                f"(transcript={transcript_loading.count()}, "
                f"summary={summary_loading.count()})"
            )
        # 두 컨테이너 모두 skeleton-container 클래스 보유
        for sel in ("#viewerTranscriptLoading", "#viewerSummaryLoading"):
            klass = page.locator(sel).first.get_attribute("class") or ""
            assert "skeleton-container" in klass, (
                f"{sel} 클래스에 'skeleton-container' 누락: {klass!r}"
            )


# ============================================================
# T-201 focus-visible
# ============================================================


def test_t201_focus_ring_token_defined(browser: Browser, spa_static_server: str) -> None:
    """:root 에 --focus-ring 토큰 정의."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        focus_ring = page.evaluate(
            "() => getComputedStyle(document.documentElement)"
            ".getPropertyValue('--focus-ring').trim()"
        )
        assert focus_ring, "--focus-ring 토큰 미정의"
        # accent 컬러 또는 hex 포함 (예: 'var(--accent)' or '0 0 0 3px ...')
        assert "(" in focus_ring or "#" in focus_ring or "rgb" in focus_ring, (
            f"--focus-ring 값 비정상: {focus_ring!r}"
        )


def test_t201_first_interactive_focus_visible(browser: Browser, spa_static_server: str) -> None:
    """Tab → 첫 인터랙티브 요소에 box-shadow (focus ring) 적용."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(500)
        # Tab 으로 첫 활성 요소 도달
        page.keyboard.press("Tab")
        page.wait_for_timeout(100)

        info = page.evaluate(
            "() => { const el = document.activeElement; "
            "if (!el || el === document.body) return null; "
            "return { tag: el.tagName, id: el.id, "
            "boxShadow: getComputedStyle(el).boxShadow }; }"
        )
        if info is None:
            pytest.skip("Tab 으로 활성 요소 도달 못 함 (focusable 요소 부재)")
        # box-shadow 가 'none' 이 아니면 focus-visible 적용
        assert info["boxShadow"] != "none", (
            f"focus 요소({info['tag']}#{info['id']})에 box-shadow none — focus-visible 미적용"
        )


# ============================================================
# T-202 command-palette
# ============================================================


def test_t202_palette_dialog_in_dom_after_init(browser: Browser, spa_static_server: str) -> None:
    """SPA init → dialog.command-palette 요소 DOM 존재."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(800)  # CommandPalette 초기화 대기
        # init 시점에 DOM 에 미존재할 수도 있음 — open() 시 lazy create 가능
        # ⌘K 한 번 눌러서 lazy init 트리거
        page.keyboard.press("Meta+k")
        page.wait_for_timeout(300)
        dialog = page.locator("dialog.command-palette")
        if dialog.count() == 0:
            pytest.fail("dialog.command-palette 미존재 — Command Palette init 실패")
        assert dialog.count() == 1, f"command-palette dialog 중복: {dialog.count()}"


def test_t202_cmd_k_opens_palette(browser: Browser, spa_static_server: str) -> None:
    """⌘K (Meta+K) 또는 Ctrl+K → 팔레트 open 상태."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(800)
        page.keyboard.press("Meta+k")
        page.wait_for_timeout(300)
        is_open = page.evaluate(
            "() => { const d = document.querySelector('dialog.command-palette'); "
            "return d ? d.hasAttribute('open') : false; }"
        )
        if not is_open:
            # Mac 이외 환경 가정 — Ctrl+K 시도
            page.keyboard.press("Control+k")
            page.wait_for_timeout(300)
            is_open = page.evaluate(
                "() => { const d = document.querySelector('dialog.command-palette'); "
                "return d ? d.hasAttribute('open') : false; }"
            )
        assert is_open, "⌘K / Ctrl+K 단축키로 팔레트 open 실패"


# ============================================================
# SettingsView module boundary
# ============================================================


def test_settings_route_renders_tabs(browser: Browser, spa_static_server: str) -> None:
    """설정 라우트 진입 시 settings-view.js factory 결과가 렌더링된다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/settings/prompts",
    ) as page:
        page.wait_for_timeout(800)
        settings = page.locator(".settings-view")
        if settings.count() == 0:
            pytest.fail("설정 화면 미렌더 — .settings-view 부재")

        tabs = page.locator(".settings-tab")
        assert tabs.count() == 5
        prompts_tab = page.locator('.settings-tab[data-tab="prompts"]')
        assert prompts_tab.get_attribute("aria-selected") == "true"
        assert page.locator('.settings-tab[data-tab="wiki-backfill"]').count() == 1
        assert page.locator("#settingsPanelHost").count() == 1


def test_settings_auto_processing_gui_save_and_run_now(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """자동 전사/요약 설정 GUI 저장과 즉시 실행 경로를 E2E로 검증한다."""
    captured_settings: list[dict] = []
    run_now_calls: list[str] = []
    state = {"has_result": False}
    delayed_put: list[Route] = []

    def settings_api(route: Route) -> None:
        url = route.request.url
        method = route.request.method
        if "/api/settings" in url and method == "GET":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "llm_backend": "mlx",
                        "llm_mlx_model_name": "mlx-community/gemma-4-e4b-it-4bit",
                        "llm_temperature": 0.0,
                        "llm_mlx_max_tokens": 2000,
                        "llm_skip_steps": False,
                        "stt_language": "ko",
                        "stt_provider": "local",
                        "stt_openai_model": "gpt-4o-transcribe-diarize",
                        "hf_enabled": True,
                        "hf_no_speech_threshold": 0.9,
                        "hf_compression_ratio_threshold": 2.4,
                        "hf_repetition_threshold": 3,
                        "lifecycle_enabled": False,
                        "lifecycle_hot_days": 30,
                        "lifecycle_warm_days": 90,
                        "lifecycle_cold_action": "delete_audio",
                        "lifecycle_interval_hours": 24,
                        "lifecycle_run_on_startup": False,
                        "auto_processing_enabled": False,
                        "auto_processing_run_at": "02:00",
                        "auto_processing_recent_hours": 48,
                        "auto_processing_action": "full",
                        "auto_processing_max_items_per_run": 1,
                        "auto_processing_run_on_startup_if_missed": False,
                        "available_models": [
                            {
                                "id": "mlx-community/gemma-4-e4b-it-4bit",
                                "label": "Gemma 4 E4B",
                                "size": "~5.3GB",
                                "description": "테스트 모델",
                            }
                        ],
                    }
                ),
            )
            return
        if "/api/settings" in url and method == "PUT":
            payload = json.loads(route.request.post_data or "{}")
            captured_settings.append(payload)
            if state.get("hold_save"):
                delayed_put.append(route)
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "settings": payload,
                        "message": "설정이 저장되었습니다.",
                        "changed_fields": list(payload.keys()),
                    }
                ),
            )
            return
        if "/api/transcription-models" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "default_model_id": "local",
                        "openai_key": {"configured": False, "source": None},
                        "models": [
                            {
                                "id": "local",
                                "label": "이 Mac에서 처리 · Whisper Large-v3 Turbo",
                                "provider": "local",
                                "model": "mlx-community/whisper-large-v3-turbo",
                                "external_upload": False,
                                "available": True,
                                "unavailable_reason": None,
                                "is_default": True,
                            },
                            {
                                "id": "openai:gpt-4o-transcribe-diarize",
                                "label": (
                                    "OpenAI 서버에서 처리 · GPT-4o Transcribe Diarize · 외부 전송"
                                ),
                                "provider": "openai",
                                "model": "gpt-4o-transcribe-diarize",
                                "external_upload": True,
                                "available": False,
                                "unavailable_reason": "설정에서 OpenAI API 키를 등록하세요.",
                                "is_default": False,
                            },
                        ],
                    }
                ),
            )
            return
        if "/api/auto-processing/status" in url:
            body = {
                "enabled": True,
                "running": True,
                "processing": False,
                "run_at": "03:30",
                "recent_hours": 72,
                "action": "transcribe",
                "max_items_per_run": 1,
                "run_on_startup_if_missed": True,
                "next_run_at": "2026-05-21T03:30:00",
                "last_started_at": None,
                "last_completed_at": None,
                "last_error": None,
                "last_result": None,
            }
            if state["has_result"]:
                body["last_result"] = {
                    "action": "transcribe",
                    "recent_hours": 72,
                    "matched": 3,
                    "queued": 1,
                    "transcribed": 0,
                    "summarized": 0,
                    "skipped": 2,
                    "skipped_by_limit": 2,
                    "failed": 0,
                    "meeting_ids": ["m1"],
                    "errors": [],
                }
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
            return
        if "/api/auto-processing/run-now" in url:
            run_now_calls.append(url)
            state["has_result"] = True
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "ok",
                        "result": {
                            "action": "transcribe",
                            "recent_hours": 72,
                            "matched": 3,
                            "queued": 1,
                            "transcribed": 0,
                            "summarized": 0,
                            "skipped": 2,
                            "skipped_by_limit": 2,
                            "failed": 0,
                            "meeting_ids": ["m1"],
                            "errors": [],
                        },
                    }
                ),
            )
            return
        if "/api/stt-models" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"models": []}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/settings",
        api_handler=settings_api,
    ) as page:
        page.wait_for_selector("#settingsAutoProcessingEnabled", state="attached")
        assert page.locator("#settingsDiarizationEngine").input_value() == "senko"
        assert page.locator("#settingsDiarizationEngine option").evaluate_all(
            "options => options.map(option => option.value)"
        ) == ["senko", "community-1", "speakrs"]
        page.locator("#settingsDiarizationEngine").select_option("speakrs")
        page.evaluate(
            """() => {
                document.querySelector('#settingsAutoProcessingEnabled').checked = true;
                document.querySelector('#settingsAutoProcessingEnabled').dispatchEvent(new Event('change', { bubbles: true }));
            }"""
        )
        page.locator("#settingsAutoProcessingRunAt").fill("03:30")
        page.locator("#settingsAutoProcessingRecentHours").fill("72")
        page.locator("#settingsAutoProcessingMaxItems").fill("3")
        page.wait_for_function(
            "() => document.querySelector('#settingsSaveStatus').textContent.includes('저장되지 않은 변경')"
        )
        page.locator("#settingsAutoProcessingAction").select_option("transcribe")
        page.evaluate(
            """() => {
                document.querySelector('#settingsAutoProcessingRunOnStartup').checked = true;
                document.querySelector('#settingsAutoProcessingRunOnStartup').dispatchEvent(new Event('change', { bubbles: true }));
            }"""
        )
        page.locator("#settingsSaveBtn").click()
        page.wait_for_function(
            "() => document.querySelector('#settingsSaveStatus').textContent.includes('저장 완료')"
        )

        assert captured_settings
        payload = captured_settings[-1]
        assert payload["diarization_engine"] == "speakrs"
        assert payload["auto_processing_enabled"] is True
        assert payload["auto_processing_run_at"] == "03:30"
        assert payload["auto_processing_recent_hours"] == 72
        assert payload["auto_processing_action"] == "transcribe"
        assert payload["auto_processing_max_items_per_run"] == 3
        assert payload["auto_processing_run_on_startup_if_missed"] is True
        assert payload["stt_provider"] == "local"
        assert payload["stt_openai_model"] == "gpt-4o-transcribe-diarize"
        assert payload["external_upload_confirmed"] is False

        # 야간 실행이 다른 미저장 항목까지 적용하지 않는지 함께 확인한다.
        page.locator("#settingsDiarizationEngine").select_option("senko")
        page.locator("#settingsAutoProcessingMaxItems").fill("1")
        page.locator("#settingsAutoProcessingAction").select_option("summarize")
        assert "최대 1건" in page.locator("#settingsAutoProcessingPreview").inner_text()
        page.get_by_role("button", name="저장 후 실행", exact=True).click()
        page.wait_for_function(
            "() => document.querySelector('#settingsAutoProcessingStatus').textContent.includes('큐 등록 1건')"
        )
        status_text = page.locator("#settingsAutoProcessingStatus").inner_text()
        assert "상한 보류 2건" in status_text
        assert "실패 0건" not in status_text
        assert captured_settings[-1] == {
            "auto_processing_max_items_per_run": 1,
            "auto_processing_action": "summarize",
        }
        assert "저장되지 않은 변경" in page.locator("#settingsSaveStatus").inner_text()
        state["hold_save"] = True
        with page.expect_request(lambda r: r.method == "PUT" and "/api/settings" in r.url):
            page.locator("#settingsSaveBtn").click()
        page.locator("#settingsAutoProcessingMaxItems").fill("2")
        assert page.locator("#settingsSaveBtn").is_disabled()
        assert page.locator("#settingsAutoProcessingRunNow").is_disabled()
        delayed_put.pop().fulfill(status=200, json={"settings": captured_settings[-1]})
        page.wait_for_function("() => !document.querySelector('#settingsSaveBtn').disabled")
        assert page.locator("#settingsAutoProcessingRunNow").inner_text() == "저장 후 실행"
        assert "저장되지 않은 변경" in page.locator("#settingsSaveStatus").inner_text()
        for width in (1194, 390):
            page.set_viewport_size({"width": width, "height": 760})
            assert page.locator("#settingsEngineDescription").evaluate(
                """el => {
                  const text = document.createRange(); text.selectNodeContents(el);
                  const rect = text.getBoundingClientRect(), box = el.getBoundingClientRect();
                  return rect.width <= box.width + 1 && rect.height <= box.height + 1 &&
                    rect.bottom <= el.nextElementSibling.getBoundingClientRect().top;
                }"""
            )

    assert run_now_calls


def test_setup_route_renders_readiness_without_html_injection(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """Setup route는 readiness API 문자열을 HTML로 실행하지 않고 표시한다."""
    setup_requests: list[tuple[str, str]] = []

    def setup_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        if parsed.path == "/api/setup/readiness":
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_setup_readiness_payload()),
            )
            return
        if parsed.path.startswith("/api/setup/"):
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(status=500, content_type="application/json", body="{}")
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/setup",
        api_handler=setup_api,
    ) as page:
        page.wait_for_function("() => document.querySelectorAll('.setup-check').length === 6")

        assert page.locator("#navSetup").get_attribute("aria-current") == "page"
        assert page.locator("#navHome").get_attribute("aria-current") is None
        assert "확인이 필요한 항목" in page.locator(".setup-summary-title").inner_text()
        assert "Python 런타임" in page.locator(".setup-view").inner_text()
        assert "/tmp/runtime-python<script>" in page.locator(".setup-view").inner_text()
        assert page.locator(".setup-check-details script").count() == 0
        assert "실행 권한 없음" in page.locator(".setup-view").inner_text()
        assert "python3 --version" in page.locator(".setup-view").inner_text()
        assert "<script>bad()</script>" in page.locator(".setup-view").inner_text()
        assert "HuggingFace 토큰" in page.locator(".setup-view").inner_text()
        assert (
            '<img src=x onerror="window.__setupXss = true">'
            in page.locator(".setup-view").inner_text()
        )
        assert page.locator(".setup-check-message img").count() == 0
        assert page.locator(".setup-check-action script").count() == 0
        assert page.locator(".setup-check-actions-list script").count() == 0
        assert page.locator(".setup-check-actions-list img").count() == 0
        token_link = page.locator(
            '.setup-action-link[href="https://huggingface.co/settings/tokens"]'
        )
        assert token_link.count() == 1
        assert token_link.first.get_attribute("target") == "_blank"
        assert token_link.first.get_attribute("rel") == "noopener noreferrer"
        assert page.locator('.setup-action-link[href^="javascript:"]').count() == 0
        assert "악성 링크" not in page.locator(".setup-view").inner_text()
        assert "나쁜 설정 라우트" not in page.locator(".setup-view").inner_text()
        assert "export HUGGINGFACE_TOKEN=hf_xxxxx" in page.locator(".setup-view").inner_text()
        assert page.locator('[data-setup-route="/app/settings"]').count() == 1
        assert page.evaluate("() => window.__setupXss") is None

    assert setup_requests == [("GET", "/api/setup/readiness")]


def test_setup_route_refreshes_with_get_only_and_links_to_settings(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """새로고침은 readiness GET만 반복하고 설정 버튼은 설정 라우트로 이동한다."""
    setup_requests: list[tuple[str, str]] = []
    counter = {"count": 0}

    def setup_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        if parsed.path == "/api/setup/readiness":
            counter["count"] += 1
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_setup_readiness_payload(ready=counter["count"] > 1)),
            )
            return
        if parsed.path.startswith("/api/setup/"):
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(status=500, content_type="application/json", body="{}")
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/setup",
        api_handler=setup_api,
    ) as page:
        page.wait_for_function("() => document.querySelectorAll('.setup-check').length === 6")

        page.locator("#setupRefreshBtn").click()
        page.wait_for_function(
            "() => document.querySelector('.setup-summary-title')"
            "?.textContent.includes('첫 회의 처리 준비 완료')"
        )

        page.locator("#setupSettingsBtn").click()
        page.wait_for_url("**/app/settings")
        page.wait_for_selector(".settings-view")

    assert setup_requests == [
        ("GET", "/api/setup/readiness"),
        ("GET", "/api/setup/readiness"),
    ]


def test_setup_route_shows_readiness_error_without_mutation(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """readiness API 실패 시에도 inline error만 표시하고 setup mutation은 호출하지 않는다."""
    setup_requests: list[tuple[str, str]] = []

    def failing_setup_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        if parsed.path == "/api/setup/readiness":
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"detail": "readiness unavailable <b>bad</b>"}),
            )
            return
        if parsed.path.startswith("/api/setup/"):
            setup_requests.append((route.request.method, parsed.path))
            route.fulfill(status=500, content_type="application/json", body="{}")
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/setup",
        api_handler=failing_setup_api,
    ) as page:
        page.wait_for_function(
            "() => document.querySelector('.setup-summary-title')"
            "?.textContent.includes('준비 상태를 불러오지 못했습니다')"
        )

        assert (
            "readiness unavailable <b>bad</b>" in page.locator(".setup-summary-sub").inner_text()
        )
        assert page.locator(".setup-summary-sub b").count() == 0
        assert page.locator("#setupRefreshBtn").count() == 1
        assert page.locator("#setupSettingsBtn").count() == 1

    assert setup_requests == [("GET", "/api/setup/readiness")]


# ============================================================
# T-301 aria-sync
# ============================================================


def test_t301_active_nav_has_aria_current(browser: Browser, spa_static_server: str) -> None:
    """초기 라우트(/app)에서 활성 nav-btn 에 aria-current='page'."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(500)
        active_btn = page.locator("#nav-bar .nav-btn.active").first
        if active_btn.count() == 0:
            pytest.fail("#nav-bar .nav-btn.active 미존재")
        aria_current = active_btn.get_attribute("aria-current")
        assert aria_current == "page", (
            f"활성 nav-btn 에 aria-current='page' 누락 (실제: {aria_current!r})"
        )


def test_t301_inactive_nav_no_aria_current(browser: Browser, spa_static_server: str) -> None:
    """비활성 nav-btn 에 aria-current 속성 자체 없음 (removeAttribute 패턴)."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(500)
        # JS evaluate 로 모든 비활성 버튼의 aria-current 속성 존재 여부 확인
        result = page.evaluate(
            "() => { const btns = document.querySelectorAll("
            "  '#nav-bar .nav-btn:not(.active)'); "
            "return Array.from(btns).map(b => ({"
            "  id: b.id, "
            "  hasAttr: b.hasAttribute('aria-current'), "
            "  value: b.getAttribute('aria-current') "
            "})); }"
        )
        if not result:
            pytest.skip("비활성 nav-btn 없음")
        violations = [r for r in result if r["hasAttr"]]
        assert not violations, (
            f"비활성 nav-btn 에 aria-current 잔존 (removeAttribute 위반): {violations}"
        )


def test_t301_route_change_updates_aria_current(browser: Browser, spa_static_server: str) -> None:
    """라우트 변경 후 활성 nav-btn 의 aria-current 가 동기화됨."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_timeout(500)
        # /app/search 로 이동
        page.click("#navSearch")
        page.wait_for_timeout(500)
        # 새 활성 버튼은 #navSearch
        result = page.evaluate(
            "() => ({"
            "  search: document.querySelector('#navSearch')?.getAttribute('aria-current'), "
            "  home: document.querySelector('#navHome')?.getAttribute('aria-current'), "
            "  searchActive: document.querySelector('#navSearch')?.classList.contains('active'), "
            "  homeActive: document.querySelector('#navHome')?.classList.contains('active') "
            "})"
        )
        assert result["search"] == "page", (
            f"#navSearch 에 aria-current='page' 누락 (실제: {result['search']!r})"
        )
        assert result["home"] is None, f"#navHome 에 aria-current 잔존 (실제: {result['home']!r})"


def test_global_logo_click_navigates_home(browser: Browser, spa_static_server: str) -> None:
    """우측 상단 Recap 로고 클릭 시 홈(/app)으로 이동한다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/settings",
    ) as page:
        page.wait_for_selector("#globalHomeButton")
        assert page.locator("#brandHomeLink").get_attribute("href").endswith("/app")

        expect(page.locator("#settingsSaveStatus")).to_have_text("변경 전")
        page.click("#globalHomeButton")
        page.wait_for_function("() => window.location.pathname === '/app'")

        result = page.evaluate(
            "() => ({"
            "  path: window.location.pathname, "
            "  homeActive: document.querySelector('#navHome')?.classList.contains('active'), "
            "  homeCurrent: document.querySelector('#navHome')?.getAttribute('aria-current') "
            "})"
        )
        assert result["path"] == "/app"
        assert result["homeActive"] is True
        assert result["homeCurrent"] == "page"


def test_hidden_huds_are_removed_from_tab_order(browser: Browser, spa_static_server: str) -> None:
    """비활성 toast/recording HUD 내부 버튼이 tab order에 남지 않는다."""
    with _spa_page(browser, spa_static_server, {"width": 1024, "height": 768}) as page:
        page.wait_for_selector("#errorBanner", state="attached")
        state = page.evaluate(
            "() => ({"
            "  toastHidden: document.querySelector('#errorBanner').hidden,"
            "  toastInert: document.querySelector('#errorBanner').inert,"
            "  pillHidden: document.querySelector('#recordingStatus').hidden,"
            "  pillInert: document.querySelector('#recordingStatus').inert,"
            "  overlayHidden: document.querySelector('#recordingOverlay').hidden,"
            "  overlayInert: document.querySelector('#recordingOverlay').inert"
            "})"
        )
        assert state == {
            "toastHidden": True,
            "toastInert": True,
            "pillHidden": True,
            "pillInert": True,
            "overlayHidden": True,
            "overlayInert": True,
        }


def test_viewer_actions_are_grouped_by_risk(browser: Browser, spa_static_server: str) -> None:
    """viewer 액션바가 주요/보조/위험 작업 그룹으로 분리된다."""

    def viewer_api(route: Route) -> None:
        url = route.request.url
        if url.endswith("/api/meetings/meeting-a"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-a",
                        "audio_path": "/tmp/a.wav",
                        "created_at": "2026-05-05T10:00:00",
                        "status": "completed",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if url.endswith("/api/meetings/meeting-a/transcript"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "utterances": [
                            {"speaker": "SPEAKER_00", "start": 0, "end": 1, "text": "안녕하세요"}
                        ],
                        "speakers": ["SPEAKER_00"],
                        "num_speakers": 1,
                        "total_utterances": 1,
                    }
                ),
            )
            return
        if url.endswith("/api/meetings/meeting-a/summary"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-a",
                        "markdown": "# 안전한 회의록",
                        "num_speakers": 1,
                    }
                ),
            )
            return
        if url.endswith("/api/meetings/meeting-a/pipeline-state"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"missing","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-a",
        api_handler=viewer_api,
    ) as page:
        page.locator(".viewer-more-actions > summary").click()
        page.wait_for_selector(".viewer-more-panel .viewer-action-btn.copy")
        groups = page.evaluate(
            "() => ({"
            "  primary: Array.from(document.querySelectorAll('.viewer-action-group.primary button')).map(b => b.textContent.trim()),"
            "  secondary: Array.from(document.querySelectorAll('.viewer-action-group.secondary button')).map(b => b.textContent.trim()),"
            "  danger: Array.from(document.querySelectorAll('.viewer-action-group.danger button')).map(b => b.textContent.trim())"
            "})"
        )
        assert any("녹음 폴더" in text for text in groups["primary"])
        assert any("제목 자동 정리" in text for text in groups["primary"])
        assert any("복사" in text for text in groups["secondary"])
        assert any("다운로드" in text for text in groups["secondary"])
        assert any("A/B" in text for text in groups["secondary"])
        assert any("바꾸기" in text for text in groups["secondary"])
        assert any("삭제" in text for text in groups["danger"])
        assert any("다시 전사" in text for text in groups["danger"])
        page.keyboard.press("Escape")

        page.locator("#viewerTabSummary").click()
        page.wait_for_selector("#viewerSummaryContent .summary-toolbar")
        assert (
            page.locator("#viewerSummaryContent .summary-toolbar").get_by_text("편집").count() == 1
        )
        assert page.get_by_text("요약 재생성", exact=True).count() == 0


def test_decision_review_targets_the_right_speaker(
    browser: Browser, spa_static_server: str
) -> None:
    """같은 시각의 다른 화자나 예전 요약의 문장으로 검수가 넘어가지 않는다."""
    first = dict(speaker="SPEAKER_00", start=2, end=4, text="좋습니다.")
    target = dict(speaker="SPEAKER_01", start=2, end=4, text="계약은 잠정 합의했습니다.")
    warnings = [
        dict(target, index=0, reason="오래된 근거"),
        dict(target, index=1, reason="조건 확인"),
    ]
    responses = {
        "meeting-a": dict(meeting_id="meeting-a", status="completed", skipped_steps=[]),
        "transcript": dict(
            utterances=[first, target],
            speakers=["SPEAKER_00", "SPEAKER_01"],
            num_speakers=2,
            total_utterances=2,
            source_stage="correct",
            readonly=False,
        ),
        "summary": dict(meeting_id="meeting-a", markdown="# 회의", decision_warnings=warnings),
        "pipeline-state": dict(status="missing", step_results=[], skipped_steps=[]),
    }

    def viewer_api(route: Route) -> None:
        path = urlparse(route.request.url).path
        key = path.rsplit("/", 1)[-1]
        if path.startswith("/api/meetings/meeting-a") and key in responses:
            route.fulfill(json=responses[key])
        else:
            _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-a",
        api_handler=viewer_api,
    ) as page:
        page.locator(".utterance").nth(1).wait_for()
        page.locator("#viewerTabSummary").click()
        page.get_by_text("결정 확인 필요 · 2곳").click()
        page.locator(".listen-reason p").filter(has_text="오래된 근거").locator("button").click()
        expect(page.get_by_text("발화가 달라졌어요. 요약 새로고침")).to_be_visible()
        expect(page.locator(".utterance-textarea")).to_have_count(0)
        page.locator(".listen-reason p").filter(has_text="조건 확인").locator("button").click()
        expect(page.locator(".utterance").nth(1).locator("textarea")).to_have_value(target["text"])
        expect(page.get_by_role("button", name="원음 듣기", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="이대로 확인", exact=True)).to_be_disabled()


def test_recorded_viewer_can_choose_openai_for_only_this_meeting(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """전역 local 상태에서 한 회의만 OpenAI를 고르고 매번 동의한다."""
    transcribe_payloads: list[dict] = []
    settings_mutations: list[str] = []
    meeting_status = {"value": "recorded"}

    def viewer_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        method = route.request.method
        if path == "/api/meetings/meeting-oneoff/transcribe" and method == "POST":
            transcribe_payloads.append(json.loads(route.request.post_data or "{}"))
            meeting_status["value"] = "queued"
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "id": 1,
                        "meeting_id": "meeting-oneoff",
                        "audio_path": "/tmp/meeting-oneoff.wav",
                        "status": "queued",
                        "stt_provider": "openai",
                        "stt_model": "gpt-4o-transcribe-diarize",
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-oneoff" and method == "GET":
            provider = "openai" if meeting_status["value"] == "queued" else ""
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "id": 1,
                        "meeting_id": "meeting-oneoff",
                        "audio_path": "/tmp/meeting-oneoff.wav",
                        "created_at": "2026-08-24T16:27:00",
                        "status": meeting_status["value"],
                        "skipped_steps": [],
                        "stt_provider": provider,
                        "stt_model": ("gpt-4o-transcribe-diarize" if provider else ""),
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-oneoff/transcript":
            route.fulfill(
                status=404,
                content_type="application/json",
                body='{"detail":"not ready"}',
            )
            return
        if path == "/api/meetings/meeting-oneoff/summary":
            route.fulfill(
                status=404,
                content_type="application/json",
                body='{"detail":"not ready"}',
            )
            return
        if path == "/api/meetings/meeting-oneoff/pipeline-state":
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"missing","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        if path == "/api/transcription-models":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "default_model_id": "local",
                        "openai_key": {"configured": True, "source": "keychain"},
                        "models": [
                            {
                                "id": "local",
                                "label": "이 Mac에서 처리 · Whisper Large-v3 Turbo",
                                "provider": "local",
                                "model": "mlx-community/whisper-large-v3-turbo",
                                "external_upload": False,
                                "available": True,
                                "unavailable_reason": None,
                                "is_default": True,
                            },
                            {
                                "id": "openai:gpt-4o-transcribe-diarize",
                                "label": (
                                    "OpenAI 서버에서 처리 · GPT-4o Transcribe Diarize · 외부 전송"
                                ),
                                "provider": "openai",
                                "model": "gpt-4o-transcribe-diarize",
                                "external_upload": True,
                                "available": True,
                                "unavailable_reason": None,
                                "is_default": False,
                            },
                        ],
                    }
                ),
            )
            return
        if path == "/api/settings" and method != "GET":
            settings_mutations.append(method)
            route.fulfill(status=500, content_type="application/json", body="{}")
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-oneoff",
        api_handler=viewer_api,
    ) as page:
        trigger = page.locator(".viewer-action-btn.transcribe")
        trigger.wait_for()
        trigger.click()
        dialog = page.locator("dialog.start-transcription-dialog")
        dialog.wait_for(state="visible")

        assert (
            "이 회의에만 적용" in dialog.locator("#startTranscriptionDescription").text_content()
        )
        local_radio = dialog.locator('input[value="local"]')
        openai_radio = dialog.locator('input[value="openai:gpt-4o-transcribe-diarize"]')
        assert local_radio.is_checked()
        assert dialog.locator("#meetingExternalUploadWarning").is_hidden()
        assert dialog.locator(".transcription-dialog-submit").is_enabled()

        page.keyboard.press("Escape")
        # native <dialog> close 이벤트와 DOM cleanup은 다음 task에서 완료될 수 있다.
        # 즉시 count를 읽지 말고 실제 사용자 상태인 detached까지 기다린다.
        dialog.wait_for(state="detached")
        assert (
            page.evaluate("() => document.activeElement?.classList.contains('transcribe')") is True
        )

        trigger.click()
        dialog = page.locator("dialog.start-transcription-dialog")
        dialog.wait_for(state="visible")
        openai_radio = dialog.locator('input[value="openai:gpt-4o-transcribe-diarize"]')
        openai_radio.check()
        submit = dialog.locator(".transcription-dialog-submit")
        assert dialog.locator("#meetingExternalUploadWarning").is_visible()
        assert submit.is_disabled()

        dialog.locator("#meetingExternalUploadConsent").check()
        assert submit.is_enabled()
        submit.click()
        page.wait_for_function(
            "() => !document.querySelector('dialog.start-transcription-dialog')"
        )

        assert transcribe_payloads == [
            {
                "model_id": "openai:gpt-4o-transcribe-diarize",
                "external_upload_confirmed": True,
            }
        ]
        assert "api_key" not in json.dumps(transcribe_payloads)
        assert settings_mutations == []
        page.wait_for_selector("#viewerMetaTranscription:not([hidden])")
        assert "OpenAI 서버" in page.locator("#viewerMetaTranscription").text_content()


def test_recorded_viewer_blocks_openai_when_key_is_missing(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """키 미등록 상태는 OpenAI 선택과 전사 POST를 모두 차단한다."""
    mutation_requests: list[str] = []

    def viewer_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        if path == "/api/meetings/meeting-no-key/transcribe":
            mutation_requests.append(route.request.method)
            route.fulfill(status=500, content_type="application/json", body="{}")
            return
        if path == "/api/meetings/meeting-no-key":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "id": 2,
                        "meeting_id": "meeting-no-key",
                        "audio_path": "/tmp/meeting-no-key.wav",
                        "created_at": "2026-08-24T16:27:00",
                        "status": "recorded",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path.endswith("/transcript") or path.endswith("/summary"):
            route.fulfill(
                status=404,
                content_type="application/json",
                body='{"detail":"not ready"}',
            )
            return
        if path.endswith("/pipeline-state"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"missing","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        if path == "/api/transcription-models":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "default_model_id": "local",
                        "openai_key": {"configured": False, "source": None},
                        "models": [
                            {
                                "id": "local",
                                "label": "이 Mac에서 처리 · Whisper Large-v3 Turbo",
                                "provider": "local",
                                "model": "mlx-community/whisper-large-v3-turbo",
                                "external_upload": False,
                                "available": True,
                                "unavailable_reason": None,
                                "is_default": True,
                            },
                            {
                                "id": "openai:gpt-4o-transcribe-diarize",
                                "label": "OpenAI 서버에서 처리 · GPT-4o · 외부 전송",
                                "provider": "openai",
                                "model": "gpt-4o-transcribe-diarize",
                                "external_upload": True,
                                "available": False,
                                "unavailable_reason": "설정에서 OpenAI API 키를 등록하세요.",
                                "is_default": False,
                            },
                        ],
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-no-key",
        api_handler=viewer_api,
    ) as page:
        page.locator(".viewer-action-btn.transcribe").click()
        dialog = page.locator("dialog.start-transcription-dialog")
        dialog.wait_for(state="visible")
        assert dialog.locator('input[value="openai:gpt-4o-transcribe-diarize"]').is_disabled()
        assert dialog.locator("#meetingMissingOpenAIKey").is_visible()
        assert "API 키" in dialog.locator("#meetingMissingOpenAIKey").text_content()
        dialog.locator(".transcription-dialog-cancel").click()

    assert mutation_requests == []


def test_recorded_viewer_aborts_pending_transcribe_when_navigating_away(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """POST 대기 중 뷰를 떠나면 요청을 abort하고 폐기된 뷰를 reload하지 않는다."""

    def viewer_api(route: Route) -> None:
        path = urlparse(route.request.url).path
        if path == "/api/meetings/meeting-nav-abort":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "id": 3,
                        "meeting_id": "meeting-nav-abort",
                        "audio_path": "/tmp/meeting-nav-abort.wav",
                        "created_at": "2026-08-24T16:27:00",
                        "status": "recorded",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path.endswith("/transcript") or path.endswith("/summary"):
            route.fulfill(
                status=404,
                content_type="application/json",
                body='{"detail":"not ready"}',
            )
            return
        if path.endswith("/pipeline-state"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=(
                    '{"status":"missing","step_results":[],"skipped_steps":[],'
                    '"total_elapsed_seconds":0}'
                ),
            )
            return
        if path == "/api/transcription-models":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "default_model_id": "local",
                        "openai_key": {"configured": False, "source": None},
                        "models": [
                            {
                                "id": "local",
                                "label": "이 Mac에서 처리 · Whisper Large-v3 Turbo",
                                "provider": "local",
                                "model": "mlx-community/whisper-large-v3-turbo",
                                "external_upload": False,
                                "available": True,
                                "unavailable_reason": None,
                                "is_default": True,
                            }
                        ],
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-nav-abort",
        api_handler=viewer_api,
    ) as page:
        trigger = page.locator(".viewer-action-btn.transcribe")
        trigger.wait_for()
        page.evaluate(
            """
            () => {
                const app = window.MeetingApp;
                const originalRequest = app.apiRequest;
                const originalPost = app.apiPost;
                const endpoint = "/meetings/meeting-nav-abort/transcribe";
                const state = window.__pendingTranscribe = {
                    calls: 0,
                    signalProvided: false,
                    aborted: false,
                    meetingReloads: 0,
                    dashboardRefreshes: 0,
                    flushed: false,
                };

                function deferredRequest(signal) {
                    state.calls += 1;
                    state.signalProvided = !!signal;
                    if (signal) {
                        signal.addEventListener("abort", () => {
                            state.aborted = true;
                        }, { once: true });
                    }
                    return new Promise((resolve) => {
                        window.__resolvePendingTranscribe = () => {
                            resolve({ status: "queued" });
                            setTimeout(() => { state.flushed = true; }, 0);
                        };
                    });
                }

                app.apiRequest = (requestEndpoint, options) => {
                    if (requestEndpoint === endpoint && options?.method === "POST") {
                        return deferredRequest(options.signal);
                    }
                    if (requestEndpoint === "/meetings/meeting-nav-abort") {
                        state.meetingReloads += 1;
                    }
                    return originalRequest(requestEndpoint, options);
                };
                app.apiPost = (requestEndpoint, body) => {
                    if (requestEndpoint === endpoint) return deferredRequest(null);
                    return originalPost(requestEndpoint, body);
                };
                document.addEventListener("recap:dashboard-refresh", () => {
                    state.dashboardRefreshes += 1;
                });
            }
            """
        )

        trigger.click()
        dialog = page.locator("dialog.start-transcription-dialog")
        dialog.wait_for(state="visible")
        dialog.locator(".transcription-dialog-submit").click()
        page.wait_for_function("() => window.__pendingTranscribe.calls === 1")

        page.evaluate("() => window.SPA.Router.navigate('/app')")
        page.wait_for_url(f"{spa_static_server}/app")
        dialog.wait_for(state="detached")
        state_after_navigation = page.evaluate("() => window.__pendingTranscribe")
        assert state_after_navigation["signalProvided"] is True
        assert state_after_navigation["aborted"] is True

        page.evaluate("() => window.__resolvePendingTranscribe()")
        page.wait_for_function("() => window.__pendingTranscribe.flushed")
        final_state = page.evaluate("() => window.__pendingTranscribe")
        assert final_state["meetingReloads"] == 0
        assert final_state["dashboardRefreshes"] == 0


def test_viewer_draft_transcript_is_readonly_but_copyable(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """처리 중 transcribe 초안은 표시/검색/복사/다운로드 가능하지만 편집은 막는다."""
    mutation_requests: list[str] = []

    def draft_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        if path == "/api/meetings/meeting-draft/transcript":
            if route.request.method in {"PUT", "POST"}:
                mutation_requests.append(route.request.method + " " + path)
                route.fulfill(status=500, content_type="application/json", body="{}")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-draft",
                        "source_stage": "transcribe",
                        "readonly": True,
                        "utterances": [
                            {
                                "speaker": "UNKNOWN",
                                "start": 0,
                                "end": 2,
                                "text": "초안 전사입니다",
                                "original_text": "초안 전사입니다",
                                "was_corrected": False,
                            }
                        ],
                        "speakers": [],
                        "num_speakers": 0,
                        "total_utterances": 1,
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-draft":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-draft",
                        "audio_path": "/tmp/draft.wav",
                        "created_at": "2026-05-05T10:00:00",
                        "status": "diarizing",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-draft/summary":
            route.fulfill(status=404, content_type="application/json", body="{}")
            return
        if path == "/api/meetings/meeting-draft/pipeline-state":
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"running","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-draft",
        api_handler=draft_api,
    ) as page:
        page.wait_for_selector(".utterance")
        assert "전사 초안" in page.locator("#viewerTranscriptSourceStatus").inner_text()
        assert "화자 구분 전" in page.locator("#viewerMetaSpeakers").inner_text()
        assert page.locator("#viewerTranscriptSourceStatus").get_attribute("role") == "status"
        assert page.locator("#viewerTranscriptSourceStatus").get_attribute("aria-live") == "polite"
        assert page.locator(".viewer-action-btn.copy").count() == 1
        assert page.locator(".viewer-action-btn.download-txt").count() == 1
        assert page.locator(".viewer-action-btn.replace").count() == 0

        page.locator("#viewerSearchInput").fill("초안")
        page.wait_for_function(
            "() => document.querySelector('#viewerSearchInfo').textContent.includes('1 / 1')"
        )

        page.locator(".utterance-text").dblclick()
        page.wait_for_timeout(200)
        assert page.locator(".utterance-textarea").count() == 0
        assert mutation_requests == []


def test_viewer_polling_shows_draft_before_completion(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """전사 API가 처음 404여도 처리 중 polling으로 초안이 나타난다."""
    transcript_calls = {"count": 0}

    def polling_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        if path == "/api/meetings/meeting-poll/transcript":
            transcript_calls["count"] += 1
            if transcript_calls["count"] == 1:
                route.fulfill(status=404, content_type="application/json", body="{}")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-poll",
                        "source_stage": "transcribe",
                        "readonly": True,
                        "utterances": [
                            {
                                "speaker": "UNKNOWN",
                                "start": 0,
                                "end": 1,
                                "text": "폴링 초안",
                            }
                        ],
                        "speakers": [],
                        "num_speakers": 0,
                        "total_utterances": 1,
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-poll":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-poll",
                        "audio_path": "/tmp/poll.wav",
                        "created_at": "2026-05-05T10:00:00",
                        "status": "diarizing",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-poll/summary":
            route.fulfill(status=404, content_type="application/json", body="{}")
            return
        if path == "/api/meetings/meeting-poll/pipeline-state":
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"running","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-poll",
        api_handler=polling_api,
    ) as page:
        page.wait_for_selector(".utterance", timeout=5000)
        assert "폴링 초안" in page.locator(".utterance-text").inner_text()
        assert "전사 초안" in page.locator("#viewerTranscriptSourceStatus").inner_text()


def test_viewer_draft_upgrades_to_editable_correct_transcript(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """처리 중 초안이 이후 correct 응답으로 업그레이드되고 편집 액션이 열린다."""
    transcript_calls = {"count": 0}

    def upgrade_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        if path == "/api/meetings/meeting-upgrade/transcript":
            transcript_calls["count"] += 1
            if transcript_calls["count"] == 1:
                body = {
                    "meeting_id": "meeting-upgrade",
                    "source_stage": "transcribe",
                    "readonly": True,
                    "utterances": [{"speaker": "UNKNOWN", "start": 0, "end": 1, "text": "초안"}],
                    "speakers": [],
                    "num_speakers": 0,
                    "total_utterances": 1,
                }
            else:
                body = {
                    "meeting_id": "meeting-upgrade",
                    "source_stage": "correct",
                    "readonly": False,
                    "utterances": [
                        {
                            "speaker": "SPEAKER_00",
                            "start": 0,
                            "end": 1,
                            "text": "보정 전사",
                            "original_text": "초안",
                            "was_corrected": True,
                        }
                    ],
                    "speakers": ["SPEAKER_00"],
                    "num_speakers": 1,
                    "total_utterances": 1,
                }
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
            return
        if path == "/api/meetings/meeting-upgrade":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-upgrade",
                        "audio_path": "/tmp/upgrade.wav",
                        "created_at": "2026-05-05T10:00:00",
                        "status": "completed",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-upgrade/summary":
            route.fulfill(status=404, content_type="application/json", body="{}")
            return
        if path == "/api/meetings/meeting-upgrade/pipeline-state":
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"completed","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-upgrade",
        api_handler=upgrade_api,
    ) as page:
        page.wait_for_selector(".utterance")
        page.evaluate("() => document.dispatchEvent(new CustomEvent('ws:job_completed'))")
        page.wait_for_function(
            "() => document.querySelector('.utterance-text').textContent.includes('보정 전사')"
        )
        assert page.locator(".viewer-action-btn.replace").count() == 1
        page.locator(".utterance-text").dblclick()
        page.wait_for_selector(".utterance-textarea")


def test_viewer_correct_transcript_is_readonly_while_processing(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """correct 응답이어도 회의가 처리 중이면 표시만 하고 편집은 막는다."""
    mutation_requests: list[str] = []

    def processing_api(route: Route) -> None:
        parsed = urlparse(route.request.url)
        path = parsed.path
        if path == "/api/meetings/meeting-processing/transcript":
            if route.request.method in {"PUT", "POST"}:
                mutation_requests.append(route.request.method + " " + path)
                route.fulfill(status=500, content_type="application/json", body="{}")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-processing",
                        "source_stage": "correct",
                        "readonly": False,
                        "utterances": [
                            {
                                "speaker": "SPEAKER_00",
                                "start": 0,
                                "end": 2,
                                "text": "보정은 됐지만 아직 검색 준비 중입니다",
                                "original_text": "보정은 됐지만 아직 검색 준비 중입니다",
                                "was_corrected": False,
                            }
                        ],
                        "speakers": ["SPEAKER_00"],
                        "num_speakers": 1,
                        "total_utterances": 1,
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-processing":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meeting_id": "meeting-processing",
                        "audio_path": "/tmp/processing.wav",
                        "created_at": "2026-05-05T10:00:00",
                        "status": "embedding",
                        "skipped_steps": [],
                    }
                ),
            )
            return
        if path == "/api/meetings/meeting-processing/summary":
            route.fulfill(status=404, content_type="application/json", body="{}")
            return
        if path == "/api/meetings/meeting-processing/pipeline-state":
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"status":"running","step_results":[],"skipped_steps":[],"total_elapsed_seconds":0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/viewer/meeting-processing",
        api_handler=processing_api,
    ) as page:
        page.wait_for_selector(".utterance")
        assert "보정본" in page.locator("#viewerTranscriptSourceStatus").inner_text()
        assert "검색 준비 진행 중" in page.locator("#viewerTranscriptSourceStatus").inner_text()
        assert page.locator(".viewer-action-btn.copy").count() == 1
        assert page.locator(".viewer-action-btn.download-txt").count() == 1
        assert page.locator(".viewer-action-btn.replace").count() == 0

        page.locator(".utterance-text").dblclick()
        page.wait_for_timeout(200)
        assert page.locator(".utterance-textarea").count() == 0
        assert mutation_requests == []


def test_search_labels_and_suggestion_chip(browser: Browser, spa_static_server: str) -> None:
    """검색 필터 label과 추천 chip이 실제 검색 payload에 반영된다."""
    payloads: list[dict] = []

    def search_api(route: Route) -> None:
        url = route.request.url
        if "/api/meetings" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"meetings": [{"meeting_id": "meeting-a", "status": "completed"}]}',
            )
            return
        if "/api/search" in url:
            payloads.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"results": [], "vector_count": 0, "fts_count": 0}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/search",
        api_handler=search_api,
    ) as page:
        page.wait_for_selector(".suggestion-chip[data-query='결정사항']")
        assert page.locator("label[for='searchFilterDate']").inner_text() == "날짜"
        assert page.locator("#searchFilterDate").get_attribute("aria-label") == "검색 날짜 필터"
        page.locator(".suggestion-chip[data-query='결정사항']").click()
        page.wait_for_function(
            "() => document.querySelector('#searchEmpty').style.display === 'block'"
        )
        assert payloads[-1]["query"] == "결정사항"


def test_chat_prompt_chip_and_scope_status(browser: Browser, spa_static_server: str) -> None:
    """채팅 추천 질문은 입력창을 채우고 선택 회의 범위를 명확히 표시한다."""

    def chat_api(route: Route) -> None:
        url = route.request.url
        if urlparse(url).path == "/api/meetings":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {
                                "meeting_id": "meeting-a",
                                "status": "completed",
                                "created_at": "2026-05-05T10:00:00",
                            }
                        ]
                    }
                ),
            )
            return
        if "/api/reindex/status" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"indexed": 1}',
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/chat",
        api_handler=chat_api,
    ) as page:
        page.wait_for_selector("#chatMeetingFilter option[value='meeting-a']", state="attached")
        page.locator(".welcome-tip").first.click()
        assert "결정된 일정" in page.locator("#chatInput").input_value()
        _choose_chat_meeting(page, "meeting-a")
        assert "선택한 회의에서 검색" in page.locator("#chatScopeStatus").inner_text()


def test_settings_general_save_bar_tracks_dirty_state(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """일반 설정은 sticky 저장바와 저장되지 않은 변경 상태를 노출한다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 1024, "height": 768},
        path="/app/settings",
    ) as page:
        page.wait_for_selector("#settingsSaveBtn")
        position = page.evaluate(
            "() => getComputedStyle(document.querySelector('.settings-actions-sticky')).position"
        )
        assert position == "sticky"
        page.locator("#settingsTemp").fill("0.4")
        assert "저장되지 않은 변경" in page.locator("#settingsSaveStatus").inner_text()


# ============================================================
# T-302 mobile-responsive
# ============================================================


def test_t302_hamburger_visible_on_mobile(browser: Browser, spa_static_server: str) -> None:
    """375px viewport → 햄버거 버튼 보임."""
    with _spa_page(browser, spa_static_server, {"width": 375, "height": 667}) as page:
        page.wait_for_timeout(500)
        toggle = page.locator("#mobile-menu-toggle")
        assert toggle.count() == 1, "#mobile-menu-toggle 마크업 부재"
        # CSS display:none 인지 확인
        display = page.evaluate(
            "() => getComputedStyle(document.querySelector('#mobile-menu-toggle')).display"
        )
        assert display != "none", f"햄버거 버튼이 모바일에서 display={display!r} (미노출)"


def test_t302_hamburger_click_opens_drawer(browser: Browser, spa_static_server: str) -> None:
    """햄버거 클릭 → 사이드바 .is-open + aria-expanded='true'."""
    with _spa_page(browser, spa_static_server, {"width": 375, "height": 667}) as page:
        page.wait_for_timeout(500)
        toggle = page.locator("#mobile-menu-toggle")
        if toggle.count() == 0:
            pytest.fail("#mobile-menu-toggle 부재")
        toggle.click()
        page.wait_for_timeout(400)
        result = page.evaluate(
            "() => ({"
            "  ariaExpanded: document.querySelector('#mobile-menu-toggle')"
            "    ?.getAttribute('aria-expanded'), "
            "  panelOpen: document.querySelector('#list-panel')"
            "    ?.classList.contains('is-open') "
            "})"
        )
        assert result["ariaExpanded"] == "true", (
            f"햄버거 클릭 후 aria-expanded={result['ariaExpanded']!r} (true 기대)"
        )
        assert result["panelOpen"], "햄버거 클릭 후 #list-panel.is-open 미적용"


def test_t302_hamburger_opens_drawer_on_chat_mode_route(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """chat-mode route에서도 모바일 drawer가 display:none에 막히지 않는다."""
    with _spa_page(
        browser,
        spa_static_server,
        {"width": 375, "height": 667},
        path="/app/chat",
    ) as page:
        page.wait_for_selector("#list-panel.chat-mode", state="attached")
        display = page.evaluate(
            "() => getComputedStyle(document.querySelector('#list-panel')).display"
        )
        assert display != "none", "chat-mode 모바일 drawer 가 display:none 으로 숨겨짐"

        page.locator("#mobile-menu-toggle").click()
        page.wait_for_function(
            "() => document.querySelector('#list-panel')  ?.classList.contains('is-open')"
        )
        assert page.locator("#mobile-menu-toggle").get_attribute("aria-expanded") == "true"


def test_t302_escape_closes_drawer(browser: Browser, spa_static_server: str) -> None:
    """ESC → drawer 닫힘."""
    with _spa_page(browser, spa_static_server, {"width": 375, "height": 667}) as page:
        page.wait_for_timeout(500)
        toggle = page.locator("#mobile-menu-toggle")
        if toggle.count() == 0:
            pytest.fail("#mobile-menu-toggle 부재")
        toggle.click()
        page.wait_for_timeout(300)
        # 열린 상태 확인
        is_open = page.evaluate(
            "() => document.querySelector('#mobile-menu-toggle')"
            ".getAttribute('aria-expanded') === 'true'"
        )
        if not is_open:
            pytest.skip("drawer 가 열리지 않아 ESC 테스트 불가")
        # ESC
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        result = page.evaluate(
            "() => ({"
            "  ariaExpanded: document.querySelector('#mobile-menu-toggle')"
            "    ?.getAttribute('aria-expanded'), "
            "  panelOpen: document.querySelector('#list-panel')"
            "    ?.classList.contains('is-open') "
            "})"
        )
        assert result["ariaExpanded"] == "false", (
            f"ESC 후 aria-expanded={result['ariaExpanded']!r} (false 기대)"
        )
        assert not result["panelOpen"], "ESC 후 #list-panel.is-open 잔존"


def test_t302_mobile_meeting_selection_closes_drawer_and_restores_background(
    browser: Browser,
    spa_static_server: str,
) -> None:
    """모바일 drawer에서 회의 선택 시 route 이동 후 drawer가 닫히고 배경 inert가 해제된다."""

    def mobile_api(route: Route) -> None:
        url = route.request.url
        if urlparse(url).path == "/api/meetings":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "meetings": [
                            {
                                "meeting_id": "meeting-a",
                                "status": "completed",
                                "created_at": "2026-05-05T10:00:00",
                            }
                        ]
                    }
                ),
            )
            return
        _mock_api(route)

    with _spa_page(
        browser,
        spa_static_server,
        {"width": 375, "height": 667},
        api_handler=mobile_api,
    ) as page:
        page.wait_for_selector(".meeting-item[data-meeting-id='meeting-a']")
        page.locator("#mobile-menu-toggle").click()
        page.wait_for_function(
            "() => document.querySelector('#list-panel').classList.contains('is-open')"
        )
        assert page.evaluate("() => document.querySelector('#content').inert") is True
        assert (
            page.evaluate("() => document.querySelector('#bulkActionBar').closest('[inert]')")
            is None
        )

        page.locator(".meeting-item[data-meeting-id='meeting-a']").click()
        page.wait_for_url("**/app/viewer/meeting-a")
        page.wait_for_function(
            "() => !document.querySelector('#list-panel').classList.contains('is-open')"
        )

        state = page.evaluate(
            "() => ({"
            "  expanded: document.querySelector('#mobile-menu-toggle').getAttribute('aria-expanded'),"
            "  contentInert: document.querySelector('#content').inert,"
            "  navInert: document.querySelector('#nav-bar').inert"
            "})"
        )
        assert state == {"expanded": "false", "contentInert": False, "navInert": False}
