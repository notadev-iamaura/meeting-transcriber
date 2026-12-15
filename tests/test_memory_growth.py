"""비교 조건이 맞는 두 기간, 표본 부족, 중복·오래된 검수와 검색 평가를 검사한다."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import router
from config import AppConfig, PathsConfig
from core import correction_memory as memory
from core import memory_growth, user_settings
from core.agenda_records import refresh_agenda_records
from core.agenda_review import suggestions
from core.listening_review import application_proof, mark_reviewed
from search.chat import ChatEngine
from tests.test_listening_review import _confirm
from tests.test_topic_evidence import _meeting
from tests.test_topic_history import _timeline


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    """평가마다 저장소와 용어집을 분리한다."""
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: cfg)
    return cfg


def _client(cfg: AppConfig) -> TestClient:
    app = FastAPI()
    app.state.config = cfg
    app.state.chat_engine = ChatEngine(
        config=cfg, model_manager=MagicMock(), search_engine=MagicMock()
    )
    app.include_router(router)
    return TestClient(app, base_url="http://127.0.0.1")


def _sample(cfg: AppConfig, n: int, model: str = "local", *, timed: bool = True) -> str:
    mid = f"meeting_202602{n:02d}_130000"
    alias, term = "잰데스크 검토입니다.", "젠데스크 검토입니다."
    old = n <= 10
    _meeting(cfg, mid, term, alias if old else term)
    with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
        db.execute("UPDATE chunks_fts SET date=? WHERE meeting_id=?", (f"2026-02-{n:02d}", mid))
    path = cfg.paths.resolved_checkpoints_dir / mid
    file = path / "correct.json"
    source = json.loads(file.read_text())
    source["spelling_audit"] = {"1": application_proof(alias, term)}
    for i, row in enumerate(source["utterances"]):
        row["original_text"] = alias
        mark_reviewed(
            source,
            i,
            alias if i == 0 and old else term,
            (3000 if old else 1000) if timed else None,
        )
    file.write_text(json.dumps(source))
    (path / "transcribe.json").write_text(json.dumps({"model": model}))
    refresh_agenda_records(cfg, mid)
    return mid


def test_matched_twenty_and_five_metrics(cfg: AppConfig) -> None:
    for n in range(1, 21):
        _sample(cfg, n)
        if n == 19:
            assert memory_growth.dashboard(cfg)["metrics"] == {}
        token = memory_growth.offer_vote(cfg, "공통 질문", [])
        assert token
        memory_growth.record_vote(cfg, token, n > 10)
        unique = memory_growth.offer_vote(cfg, f"다른 질문 {n}", [])
        assert unique
        memory_growth.record_vote(cfg, unique, True)
    data = memory_growth.dashboard(cfg)
    assert data["count"] == 20 and data["dates"][0][1] == "2026-02-10"
    assert data["reviewed"] == [20, 20]
    assert data["coverage"]["search"] == [20, 20]
    assert data["coverage"]["seconds"] == [20, 20]
    assert data["metrics"] == {
        "terms": {"first": 0, "recent": 10, "n": 10},
        "repeat": {"first": 9, "recent": 0, "n": 9},
        "harm": {"first": 10, "recent": 0, "n": 10},
        "seconds": {"first": 6.0, "recent": 2.0, "n": 10},
        "search": {"first": 0, "recent": 10, "n": 10},
    }
    assert "공통 질문" not in memory_growth._path(cfg).read_text()
    _sample(cfg, 21, model="other")
    assert memory_growth.dashboard(cfg)["count"] == 1


def test_match_extremes_with_unequal_counts() -> None:
    rows = [
        {"a": [True, False], "b": [False], "c": [True]},
        {"a": [False], "b": [True, True, False], "d": [True]},
    ]
    assert memory_growth._matched(rows) == {"first": 1, "recent": 0, "n": 2}


def test_pending_search_cannot_receive_a_vote(cfg: AppConfig) -> None:
    mid = _sample(cfg, 1)
    path = cfg.paths.resolved_checkpoints_dir / mid
    file = path / "correct.json"
    source = json.loads(file.read_text())
    source["search_revision"] = "one"
    file.write_text(json.dumps(source))
    assert memory_growth.offer_vote(cfg, "아직 반영 전", [mid]) is None
    receipt = path / "search_receipt.json"
    receipt.write_text(json.dumps({"revision": "one"}))
    token = memory_growth.offer_vote(cfg, "반영 후", [mid])
    assert token
    receipt.write_text(json.dumps({"revision": "one", "state": "running"}))
    with pytest.raises(ValueError, match="반영"):
        memory_growth.record_vote(cfg, token, True)
    assert memory_growth._votes(cfg) == {}


def test_insufficient_time_and_changed_sources_never_count_as_zero(cfg: AppConfig) -> None:
    for n in range(1, 21):
        _sample(cfg, n, timed=n != 20)
    data = memory_growth.dashboard(cfg)
    assert not data["metrics"]["seconds"]["n"] and data["metrics"]["search"]["recent"] is None
    file = cfg.paths.resolved_checkpoints_dir / "meeting_20260220_130000" / "correct.json"
    file.write_text(file.read_text().replace("SPEAKER_00", "X").replace("SPEAKER_01", "Y"))
    assert not memory_growth.dashboard(cfg)["metrics"]


def test_local_search_feedback_bound_to_question_and_not_assumed(cfg: AppConfig) -> None:
    cfg.wiki.router_enabled = True
    _timeline(cfg, ["온실 차광막 설치는 5월 1일로 확정했습니다."], [0])
    client = _client(cfg)
    endpoint = "/api/vocabulary/memory/search-vote"
    for question in ["온실 차광막 설치 마지막 합의 내용은?", "단풍 가로수 마지막 합의 내용은?"]:
        response = client.post("/api/chat", json={"query": question})
        assert response.is_success, response.text
        token = response.json()["vote_token"]
        assert token
        payload = {"token": token, "success": response.json()["has_context"]}
        assert (
            client.post(
                endpoint, json=payload, headers={"origin": "https://example.com"}
            ).status_code
            == 403
        )
        assert client.post(endpoint, json=payload).is_success
        assert client.post(endpoint, json=payload).status_code == 409
    assert {v["success"] for v in memory_growth._votes(cfg).values()} == {True, False}
    assert client.get("/api/vocabulary/memory/insights").json()["growth"]["metrics"] == {}
    assert (
        client.get(
            "/api/vocabulary/memory/insights", headers={"origin": "https://example.com"}
        ).status_code
        == 403
    )
    stale = memory_growth.offer_vote(cfg, "another", [])
    file = cfg.paths.resolved_checkpoints_dir / "meeting_20260301_130000" / "correct.json"
    file.write_text(json.dumps({"utterances": []}))
    assert client.post(endpoint, json={"token": stale, "success": True}).status_code == 409


def test_repeated_undo_disables_and_persists(cfg: AppConfig) -> None:
    for mid in ("one", "two"):
        _confirm(cfg, mid, "젠데스크", "잰데스크")
    (p,) = memory.patterns(cfg)
    memory.review(cfg, p.key, p.revision, "apply")
    for n in (1, 2):
        _sample(cfg, n)
        assert not memory.patterns(cfg, approved_only=True)
    assert memory.patterns(cfg)[0].status == "disabled"
    memory.nightly_review(cfg)
    memory.nightly_review(cfg)
    assert [x["action"] for x in memory.history(cfg)["changes"]] == ["disable", "apply"]
    assert memory._reviews(cfg)[p.key].disabled
    assert "젠데스크" not in memory._review_path(cfg).read_text()


def test_failed_followup_still_has_a_topic_and_a_vote(cfg: AppConfig) -> None:
    lines = ["새봄 앱 배포는 5월 1일로 확정했습니다.", "구름 웹 배포는 6월 2일로 확정했습니다."]
    _timeline(cfg, lines, [0, 1])
    client = _client(cfg)

    def ask(question: str) -> dict:
        response = client.post("/api/chat", json={"query": question, "session_id": "test"})
        assert response.is_success
        return response.json()

    why = "왜 기존 결정을 번복했어?"
    assert not ask(why)["vote_token"]
    for i, topic in enumerate(["새봄 앱 배포", "구름 웹 배포"]):
        assert ask(f"{topic} 논의 과정")["has_context"]
        result = ask(why)
        assert not result["has_context"] and result["vote_token"]
        assert client.post(
            "/api/vocabulary/memory/search-vote",
            json={"token": result["vote_token"], "success": False},
        ).is_success
        latest = ask("마지막으로 합의한 내용이 뭐야?")
        assert [ref["quote"]["text"] for ref in latest["references"]] == lines[i : i + 1]
    assert len(memory_growth._votes(cfg)) == 2


def test_similar_and_conflicting_topics_need_both_current_sources(cfg: AppConfig) -> None:
    lines = [
        "새봄 앱 배포는 3월 1일로 확정했습니다.",
        "새봄 앱 출시는 3월 8일로 확정했습니다.",
        "새봄 앱 출시는 3월 10일로 잠정 합의했습니다.",
        "새봄 웹 출시는 3월 15일로 확정했습니다.",
    ]
    _timeline(cfg, lines, [1, 2, 0, 3])
    items = suggestions(cfg)
    assert {r["kind"] for r in items} == {"merge", "conflict"}
    assert all(r["after"]["text"] == lines[1] for r in items)
    file = cfg.paths.resolved_checkpoints_dir / "meeting_20260301_130000" / "correct.json"
    file.write_text(json.dumps({"utterances": []}))
    assert not suggestions(cfg)


@pytest.mark.parametrize(
    ("title", "statements", "alerts"),
    [
        (
            "앱 배포",
            [
                "4월 1일로 확정했습니다.",
                "4월 1일에서 4월 10일로 변경했습니다.",
                "4월 20일로 확정했습니다.",
            ],
            [2],
        ),
        (
            "앱 배포",
            [
                "4월 1일로 확정했습니다.",
                "철회했습니다.",
                "재논의합니다.",
                "4월 20일로 재확정했습니다.",
            ],
            [],
        ),
        (
            "앱 배포",
            ["4월 1일 오후 3시로 확정했습니다.", "4월 10일 오후 3시로 확정했습니다."],
            [1],
        ),
        ("앱 배포", ["4월 1일로 확정했습니다.", "4월 7일에서 4월 1일로 변경했습니다."], [1]),
        (
            "승인 담당자",
            [
                "김민수로 확정했습니다.",
                "김민수에서 이수현으로 변경했습니다.",
                "김진수로 확정했습니다.",
            ],
            [2],
        ),
        ("배송 예산", ["10만원으로 확정했습니다.", "100,000원으로 확정했습니다."], []),
        (
            "행사 일정",
            ["오후 3시로 확정했습니다.", "15시로 확정했습니다.", "15시 반으로 확정했습니다."],
            [2],
        ),
        ("운영 계획", ["5명으로 확정했습니다.", "5건으로 확정했습니다."], []),
    ],
)
def test_only_incompatible_active_decisions_are_flagged(
    cfg: AppConfig, title: str, statements: list[str], alerts: list[int]
) -> None:
    lines = [f"새봄 {title}는 {s}" for s in statements]
    _timeline(cfg, lines, list(reversed(range(len(lines)))))
    assert [r["after"]["text"] for r in suggestions(cfg) if r["kind"] == "conflict"] == [
        lines[i] for i in alerts
    ]
