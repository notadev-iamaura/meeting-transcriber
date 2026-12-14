"""다른 회의에서 바뀐 동일 안건의 일정만 현재 유효한 인용에 연결한다."""

from __future__ import annotations

import html
import re
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from config import AppConfig, PathsConfig
from core import user_settings
from core.agenda_records import refresh_agenda_records
from core.chat_scope import meeting_lookup_topic
from search.chat import ChatEngine, _render_topic_briefs, _topic_with_spellings
from search.topic_brief import MeetingBrief
from search.topic_updates import cross_meeting_updates
from tests.test_topic_brief_chat import _turn
from tests.test_topic_evidence import _meeting

TOPIC = "온실 차광막 설치"
FIRST = "온실 차광막 설치는 3월 15일에 진행하기로 했습니다."
LATER = "온실 차광막 설치는 3월 15일에서 3월 20일로 변경했습니다."
CANCEL = "온실 차광막 설치는 취소됐습니다."


def _brief(day: str, text: str) -> tuple[str, MeetingBrief]:
    row = _turn(1, text, f"meeting_{day.replace('-', '')}_130000")
    return day, MeetingBrief(row, {}, False)


@pytest.mark.parametrize(
    "query",
    ["온실 차광막 설치 일정이 어떻게 바뀌었어?", "온실 차광막 설치 일정 변경 이력 보여줘"],
)
def test_scope(query: str) -> None:
    assert meeting_lookup_topic(query) == TOPIC
    assert meeting_lookup_topic("그 일정이 어떻게 바뀌었어?") is None
    assert meeting_lookup_topic("위키에서 온실 차광막 설치 일정 변경 이력 보여줘") is None


@pytest.mark.parametrize(
    "later",
    [
        "온실 차광막 철거는 취소됐습니다.",
        "온실 차광막 설치 도면 제출은 취소됐습니다.",
        "온실 환풍기 설치는 취소됐습니다.",
        "온실 차광막 설치는 3월 16일에서 3월 20일로 변경했습니다.",
        "온실 차광막 설치는 3월 20일로 변경할까요?",
        "온실 차광막 설치가 취소되면 다음 주에 다시 회의합니다.",
        "온실 차광막 설치를 취소하지 않았습니다.",
        "만약 비가 오면 온실 차광막 설치는 취소하기로 했습니다.",
        "온실 차광막 설치는 취소 예정입니다.",
        "온실 차광막 설치는 3월 20일로 변경하기로 했다는 제안이 있었습니다.",
        "온실 차광막 설치는 취소했다가 취소를 철회했습니다.",
        "다음 안건은 다른 일입니다. 온실 차광막 설치는 취소했습니다.",
        "온실 차광막 설치는 3월 20일로 확정했습니다.",
    ],
)
def test_no_unjustified_connection(later: str) -> None:
    rows = [_brief("2026-03-01", FIRST), _brief("2026-03-02", later)]
    assert not cross_meeting_updates(TOPIC, rows)


def test_conflicting_occurrences_dates_and_same_day_do_not_guess() -> None:
    first = _brief("2026-03-01", FIRST)
    other = _brief("2026-03-02", FIRST.replace("15일", "16일"))
    assert not cross_meeting_updates(TOPIC, [first, other, _brief("2026-03-03", CANCEL)])
    assert not cross_meeting_updates(TOPIC, [first, _brief("", CANCEL)])
    assert not cross_meeting_updates(TOPIC, [first, _brief("2026-03-01", CANCEL)])
    assert not cross_meeting_updates(TOPIC, [first, _brief("2026-02-27", CANCEL)])
    assert not cross_meeting_updates(TOPIC, [first, _brief("2027-03-02", CANCEL)])
    for multiple in ("3월 15일과 3월 20일", "오후 3시", "내일"):
        assert not cross_meeting_updates(
            TOPIC,
            [
                _brief("2026-03-01", FIRST.replace("3월 15일", multiple)),
                _brief("2026-03-02", CANCEL),
            ],
        )
    assert not cross_meeting_updates(
        TOPIC,
        [_brief("2026-03-01", FIRST.replace("3월 15일", "금요일")), _brief("2026-03-09", CANCEL)],
    )
    changes = cross_meeting_updates(
        TOPIC, [first, other, _brief("2026-03-03", "온실 차광막 설치는 3월 15일만 취소됐습니다.")]
    )
    assert len(changes) == 1 and changes[0][0].row.quote.text == FIRST


@pytest.mark.parametrize(
    "update",
    [
        "젠데스크 로그인 방식은 인증서에서 패스키로 변경했습니다.",
        "젠데스크 로그인 방식은 패스키로 변경했습니다.",
        "젠데스크 로그인 방식은 비밀번호에서 패스키로 바꿀까요?",
        "젠데스크 로그인 방식은 승인되면 비밀번호에서 패스키로 변경하기로 했습니다.",
        "젠데스크 결제 방식은 비밀번호에서 패스키로 변경했습니다.",
        "젠데스크 로그인 방식은 비밀번호에서 패스키로 변경하지 않았습니다.",
    ],
)
def test_choice_requires_matching_old_value_and_unconditional_commitment(update: str) -> None:
    rows = [
        _brief("2026-03-01", "젠데스크 로그인 방식은 비밀번호로 확정했습니다."),
        _brief("2026-03-02", update),
    ]
    assert not cross_meeting_updates("젠데스크 로그인 방식", rows)


@pytest.mark.asyncio
async def test_decision_change_lists_both_original_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """선택지 변경은 일정과 분리하고, 불일치한 후속 발표로 이전 선택을 되살리지 않는다."""
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(
        "core.pipeline.ResourceGuard.check_llm_capacity", lambda self: (True, 12, None)
    )
    first = "젠데스크 로그인 방식은 비밀번호로 확정했습니다."
    later = "젠데스크 로그인 방식은 비밀번호에서 패스키로 변경했습니다."
    for i, line in enumerate((first, later), 1):
        mid = f"meeting_2026030{i}_100000"
        _meeting(cfg, mid, line)
        with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
            db.execute(
                "UPDATE chunks_fts SET date = ? WHERE meeting_id = ?", (f"2026-03-0{i}", mid)
            )
        refresh_agenda_records(cfg, mid)
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    result = await engine.chat("젠데스크 로그인 방식은 어떻게 바뀌었어?")
    assert result.topic_brief and not result.llm_called
    assert "결정 변경 기록" in result.answer and "일정" not in result.answer
    assert [r.quote.text for r in result.references if r.quote] == [later, first]
    rows = [
        _brief("2026-03-01", first),
        _brief("2026-03-02", later),
        _brief("2026-03-03", later.replace("패스키", "지문인증")),
    ]
    assert len(cross_meeting_updates("젠데스크 로그인 방식", rows)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("wiki_enabled", [False, True])
async def test_current_index_revision_and_cited_change_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wiki_enabled: bool
) -> None:
    """통합 검색에서 변경·취소를 시간순으로 연결하고 편집 후 옛 인용은 재사용하지 않는다."""
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    cfg.wiki.enabled = wiki_enabled
    monkeypatch.setattr(
        "core.pipeline.ResourceGuard.check_llm_capacity", lambda self: (True, 12, None)
    )
    model, search = MagicMock(), MagicMock()
    engine = ChatEngine(config=cfg, model_manager=model, search_engine=search)
    for key, line in [(2, LATER), (1, FIRST), (3, CANCEL)]:
        mid = f"meeting_2026030{key}_130000"
        _meeting(cfg, mid, line)
        with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
            db.execute(
                "UPDATE chunks_fts SET date = ? WHERE meeting_id = ?", (f"2026-03-0{key}", mid)
            )
        refresh_agenda_records(cfg, mid)

    query = f"{TOPIC} 일정이 어떻게 바뀌었어?"
    response = await engine.chat(query)
    assert response.topic_brief and not response.llm_called
    text = html.unescape(response.answer)
    history = text.split("\n\n")[1]
    assert "일정 변경 기록" in history and text.count(LATER) == 1
    assert "이후 일정 변경" in (await engine.chat(TOPIC)).answer
    markers = [int(x) for x in re.findall(r"\[참조 (\d+)\]", history)]
    cited = [response.references[i - 1] for i in markers]
    assert [r.quote.text for r in cited if r.quote] == [CANCEL, LATER, FIRST]
    assert all(r.quote and r.quote.start_time == 10 for r in cited)
    assert [r.date for r in cited] == ["2026-03-03", "2026-03-02", "2026-03-01"]
    model.acquire.assert_not_called()
    search.search.assert_not_called()
    src = cfg.paths.resolved_checkpoints_dir / "meeting_20260303_130000" / "correct.json"
    src.write_text('{"search_revision":"edited","utterances":[]}')
    updated = await engine.chat(query)
    assert "취소" not in updated.answer and "3월 20일" in updated.answer
    assert len(updated.references) == 2


def _timeline(cfg: AppConfig, lines: list[str], order: list[int]) -> None:
    """저장 순서와 발언 날짜를 독립적으로 고정한다."""
    for n in order:
        mid = f"meeting_202603{n + 1:02d}_130000"
        _meeting(cfg, mid, lines[n])
        with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
            db.execute(
                "UPDATE chunks_fts SET date = ? WHERE meeting_id = ?",
                (f"2026-03-{n + 1:02d}", mid),
            )
        refresh_agenda_records(cfg, mid)


def _history(cfg: AppConfig, topic: str) -> tuple[str, list[str]]:
    result, aliases = _topic_with_spellings(
        cfg, topic, 8200, allow_partial=False, history_only=True
    )
    assert result is not None
    answer, references = _render_topic_briefs(
        topic, result[0], result[1], history_only=True, spelling=aliases
    )
    return answer, [r.quote.text for r in references if r.quote]


@pytest.mark.parametrize("cancel", [False, True])
def test_changes_use_dates_not_insert_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: cfg)
    lines = ["젠데스크 배포는 3월 11일로 정했어요."] + [
        f"젠데스크 배포는 3월 {n}일에서 3월 {n + 1}일로 바꾸기로 했습니다." for n in range(11, 16)
    ]
    if cancel:
        lines[-1] = "젠데스크 배포는 취소됐습니다."
    _timeline(cfg, lines, [3, 5, 2, 1, 4, 0])
    answer, quotes = _history(cfg, "젠데스크 배포")
    assert "일정 변경 기록" in answer and quotes == lines[::-1]
    cfg.chat.history_max_meetings = 3
    answer, quotes = _history(cfg, "젠데스크 배포")
    assert quotes == [lines[-1], lines[-2], lines[0]]
    if cancel:
        # 중간 변경이 누락된 두 회차 중 어느 쪽의 취소인지 특정할 수 없다.
        assert "연결할 근거가 부족" in answer and "· 취소 ·" not in answer
    else:
        assert "이전 경위 확인 필요" in answer and "연결 확인 필요" in answer


def test_approved_concepts_and_tentative_tail_keep_original_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: cfg)
    user_settings.add_vocabulary_term(term="Zendesk", aliases=["젠 데스크"])
    user_settings.add_vocabulary_term(term="FastAPI", aliases=["패스트 에이피아이"])
    lines = [
        "젠 데스크 패스트 에이피아이 배포는 3월 13일에 진행하기로 했습니다.",
        "Zendesk 패스트 에이피아이 배포는 3월 13일에서 3월 16일로 변경했습니다.",
        "젠 데스크 FastAPI 배포는 3월 16일에서 3월 18일로 변경했습니다.",
        "Zendesk FastAPI 배포는 취소할까요?",
        "Zendesk 보안 모듈 배포는 취소됐습니다.",
    ]
    _timeline(cfg, lines, [3, 0, 4, 2, 1])
    answer, quotes = _history(cfg, "Zendesk FastAPI 배포")
    assert "일정 변경 기록" in answer and "연결 확인 필요" in answer
    assert quotes == lines[:4][::-1] and "보안 모듈" not in answer
    assert answer.count("취소할까요?") == 1 and "· 취소 ·" not in answer


def test_spoken_choice_and_gap_are_distinguished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: cfg)
    lines = [
        "젠데스크 로그인 방식은 비밀번호로 정했어요.",
        "젠데스크 로그인 방식은 비밀번호에서 패스키로 바꾸기로 했습니다.",
        "젠데스크 로그인 방식은 인증서에서 이메일로 변경했습니다.",
    ]
    _timeline(cfg, lines, [1, 0, 2])
    answer, quotes = _history(cfg, "젠데스크 로그인 방식")
    assert set(quotes) == set(lines) and "결정 변경 기록" in answer
    assert "연결 확인 필요 · 젠데스크 로그인 방식은 인증서" in answer
