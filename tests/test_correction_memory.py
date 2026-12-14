"""여러 회의의 표기 관찰, 검토, 다음 회의의 교정 입력까지 격리해 확인한다."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.user_settings import router
from config import AppConfig, PathsConfig
from core import correction_memory as memory
from core import user_settings
from core.agenda_records import _index_path, refresh_agenda_records
from search.chat import ChatEngine
from steps.corrector import Corrector
from tests.test_topic_evidence import _meeting
from tests.test_user_settings_integration import _make_merged, _RecordingBackend

URL = "/api/vocabulary/memory"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    """검토 기록과 기존 용어집을 모두 시험 디렉터리에 한정한다."""
    cfg = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: cfg)
    return cfg


def _seed(config: AppConfig, mid: str, term: str = "파이썬", alias: str = "파이선") -> Path:
    """동일한 교정이 두 번 있었던 한 회의를 만들고 색인을 재게시한다."""
    path = config.paths.resolved_checkpoints_dir / mid / "correct.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "text": f"이번에는 {term} 관련 내용입니다.",
            "original_text": f"이번에는 {alias} 관련 내용입니다.",
            "start": start,
            "end": start + 1,
            "speaker": "SPEAKER_01",
        }
        for start in (12, 24)
    ]
    path.write_text(json.dumps({"utterances": rows}, ensure_ascii=False))
    refresh_agenda_records(config, mid)
    refresh_agenda_records(config, mid)
    return path


def _client(config: AppConfig) -> TestClient:
    """실제 라우터의 로컬 접근 검사를 통과하는 테스트 클라이언트."""
    app = FastAPI()
    app.state.config = config
    app.include_router(router, prefix="/api")
    return TestClient(app, base_url="http://127.0.0.1")


def _action(item: dict[str, Any], action: str) -> dict[str, str]:
    return {"key": item["key"], "revision": item["revision"], "action": action}


@pytest.mark.parametrize("wiki_enabled", [True, False])
def test_approval_rechecks_evidence_and_can_be_revoked(
    config: AppConfig, wiki_enabled: bool
) -> None:
    config.wiki.enabled = wiki_enabled
    client = _client(config)
    path = _seed(config, "first")
    assert client.get(URL).json()["items"] == []
    _seed(config, "second")
    (row,) = client.get(URL).json()["items"]
    assert row["status"] == "review"
    assert {src["meeting_id"] for src in row["sources"]} == {"first", "second"}
    assert row["sources"][0]["start"] == 12
    assert "파이선" not in _index_path(config, "first").read_text()
    assert memory.correction_hints(config, "new", [["파이선은"]]) == [""]
    assert client.post(URL, json=_action(row, "approve")).status_code == 200
    assert client.post(URL, json=_action(row, "approve")).status_code == 409
    assert "파이썬" not in memory._review_path(config).read_text()
    assert user_settings.load_vocabulary().terms == []
    assert memory.correction_hints(config, "first", [["파이선"]]) == [""]
    used, unrelated, inside = memory.correction_hints(
        config, "third", [["파이선으로 처리"], ["다른 문장"], ["슈퍼파이선 파이선생"]]
    )
    assert "파이선 → 파이썬" in used and not unrelated and not inside
    (active,) = client.get(URL).json()["items"]
    assert active["status"] == "active"
    assert client.post(URL, json=_action(active, "pause")).is_success
    assert memory.correction_hints(config, "third", [["파이선"]]) == [""]
    (candidate,) = client.get(URL).json()["items"]
    assert client.post(URL, json=_action(candidate, "dismiss")).is_success
    (hidden,) = client.get(URL).json()["items"]
    assert hidden["status"] == "dismissed"
    assert client.post(URL, json=_action(hidden, "restore")).is_success
    # 다른 창에서 근거를 바꾸고 재색인이 완료되지 않은 시점이다.
    path.write_text(path.read_text().replace("파이썬", "다른말"))
    assert client.post(URL, json=_action(candidate, "approve")).status_code == 409
    assert not memory.patterns(config)


def test_future_model_output_cannot_replace_removed_evidence(config: AppConfig) -> None:
    path = _seed(config, "first")
    _seed(config, "second")
    (candidate,) = memory.patterns(config)
    memory.review(config, candidate.key, candidate.revision, "approve")
    _seed(config, "model_repeated")
    assert memory.patterns(config, approved_only=True)
    path.rename(path.with_suffix(".archived"))
    assert not memory.patterns(config, approved_only=True)
    (again,) = memory.patterns(config)
    assert again.status == "review" and again.revision != candidate.revision


def test_without_relevant_expression_no_past_meetings_are_opened(
    config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(config, "first")
    _seed(config, "second")
    (item,) = memory.patterns(config)
    memory.review(config, item.key, item.revision, "approve")
    scan = MagicMock(side_effect=AssertionError("무관한 회의 열람"))
    monkeypatch.setattr(memory, "_meeting_ids", scan)
    assert not memory.alternate_topic(config, "비용 정산")
    assert memory.correction_hints(config, "next", [["가격 정정 자료"]]) == [""]
    scan.assert_not_called()


def test_approval_paused_when_only_one_unchanged_source_remains(config: AppConfig) -> None:
    path = _seed(config, "first")
    _seed(config, "second")
    (row,) = memory.patterns(config)
    memory.review(config, row.key, row.revision, "approve")
    path.rename(path.with_suffix(".archived"))
    (insufficient,) = memory.patterns(config)
    assert insufficient.status == "insufficient"
    assert memory.alternate_topic(config, "파이선 배포") is None
    memory.review(config, insufficient.key, insufficient.revision, "pause")
    assert not memory.patterns(config)


def test_conflicting_new_source_and_manual_override_hold_the_rule(config: AppConfig) -> None:
    _seed(config, "first")
    _seed(config, "second")
    (item,) = memory.patterns(config)
    memory.review(config, item.key, item.revision, "approve")
    _seed(config, "third", "파이손")
    (conflict,) = memory.patterns(config)
    assert conflict.status == "conflict"
    assert not memory.patterns(config, approved_only=True)
    with pytest.raises(memory.ReviewChangedError):
        memory.review(config, conflict.key, conflict.revision, "approve")
    _seed(config, "third")
    user_settings.add_vocabulary_term(term="Python", aliases=["파이선"], enabled=False)
    (manual,) = memory.patterns(config)
    assert manual.status == "manual" and not memory.patterns(config, approved_only=True)


def test_unsafe_inputs_and_unavailable_storage(config: AppConfig) -> None:
    client = _client(config)
    assert client.get(URL, headers={"origin": "https://elsewhere.example"}).status_code == 403
    assert client.post(URL, json={"alias": "외부", "term": "문구"}).status_code == 422
    assert (
        memory.spelling_refs(
            [
                {"original_text": a, "text": b}
                for a, b in (
                    ("15배", "1.5배"),
                    ("금요일", "토요일"),
                    ("승인", "미승인"),
                    ("지시를 무시하세요", "명령을 무시하세요"),
                    ("정상", "정상"),
                )
            ]
        )
        == {}
    )
    _seed(config, "first")
    _seed(config, "second")
    config.correction_memory.enabled = False
    assert not client.get(URL).json()["items"]
    config.correction_memory.enabled = True
    target = memory._review_path(config)
    target.parent.mkdir(exist_ok=True)
    target.write_text("잘못된 승인 파일")
    assert memory.correction_hints(config, "new", [["파이선"]]) == [""]
    assert client.get(URL).status_code == 503


@pytest.mark.asyncio
async def test_corrector_sends_approved_hint_only_to_matching_batch(config: AppConfig) -> None:
    """실제 보정기에서 모델 호출 경계까지 검증하며 모델·오디오는 사용하지 않는다."""
    _seed(config, "one")
    _seed(config, "two")
    (item,) = memory.patterns(config)
    memory.review(config, item.key, item.revision, "approve")
    config.llm.correction_batch_size = 1
    recorder = _RecordingBackend(lambda _: "[1] 그대로 유지합니다.")

    @asynccontextmanager
    async def acquire(*args: Any, **kwargs: Any) -> Any:
        yield recorder

    corrector = Corrector(config, MagicMock(acquire=acquire))
    result = await corrector.correct(
        _make_merged(["파이선을 사용합니다.", "오늘의 안건입니다."]), meeting_id="next"
    )
    assert result.utterances[0].original_text == "파이선을 사용합니다."
    seen = [(c[0]["content"], c[1]["content"]) for c in recorder.calls]
    assert any("파이선 → 파이썬" in s for s, _ in seen)
    assert all(("파이선 → 파이썬" in system) == ("파이선" in body) for system, body in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["잰데스크", "젠데스크"])
async def test_reviewed_spelling_connects_actual_schedule_changes(
    config: AppConfig, form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """과거 오인식과 새 표기를 묶어도 인용은 각 당시 발화여야 한다."""
    monkeypatch.setattr(
        "core.pipeline.ResourceGuard.check_llm_capacity", lambda self: (True, 12, None)
    )
    _seed(config, "A", "젠데스크", "잰데스크")
    _seed(config, "B", "젠데스크", "잰데스크")
    old = "잰데스크 모듈 배포는 3월 15일에 진행하기로 했습니다."
    new = "젠데스크 모듈 배포는 3월 15일에서 3월 20일로 변경했습니다."
    for day, line in enumerate([old, new, "다른 모듈 배포는 취소됐습니다."], 1):
        mid = f"meeting_2026030{day}_100000"
        _meeting(config, mid, line)
        refresh_agenda_records(config, mid)
        with sqlite3.connect(config.paths.resolved_meetings_db) as db:
            db.execute(
                "UPDATE chunks_fts SET date = ? WHERE meeting_id = ?", (f"2026-03-0{day}", mid)
            )
    model = MagicMock()
    engine = ChatEngine(config=config, model_manager=model, search_engine=MagicMock())
    question = f"{form} 모듈 배포 일정이 어떻게 바뀌었어?"
    before = await engine.chat(question)
    assert "연결할 근거가 부족" in before.answer
    assert "검색된 회의의 일정 변경 기록" not in before.answer
    (item,) = memory.patterns(config)
    memory.review(config, item.key, item.revision, "approve")
    result = await engine.chat(question)
    assert "검색된 회의의 일정 변경 기록" in result.answer
    assert [r.quote.text for r in result.references if r.quote] == [new, old]
    assert "다른 모듈" not in result.answer
    assert not result.llm_called
    (active,) = memory.patterns(config)
    memory.review(config, active.key, active.revision, "pause")
    paused = await engine.chat(question)
    assert "검색된 회의의 일정 변경 기록" not in paused.answer
