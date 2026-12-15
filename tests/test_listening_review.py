"""원음 확인이 저장·검토·이후 회의·야간 복기에 반영되는 경계를 검증한다."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import router
from config import AppConfig, PathsConfig
from core import correction_memory as memory
from core import user_settings
from core.agenda_records import refresh_agenda_records
from core.listening_review import listening_requests, mark_reviewed, review_for
from steps.corrector import CorrectedResult, Corrector, _find_suspicious_correction_reason
from steps.merger import MergedUtterance
from tests.test_correction_memory import _seed
from tests.test_user_settings_integration import _make_merged, _RecordingBackend


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    """어떤 테스트도 운영 데이터 폴더를 사용하지 않는다."""
    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: config)
    return config


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("예산은 미정입니다", "예산은 확정입니다"),
        ("목요일에 출시할까요?", "목요일에 출시합니다."),
        ("이번 주 금요일", "다음 주 월요일"),
        ("배포 불가", "배포 가능"),
        ("해결 상태", "미해결 상태"),
        ("확인 사항", "미확인 사항"),
        ("시연은 10일", "시연은 10시"),
        ("변경이 가능합니다.", "변경이 불가능합니다."),
        ("이번 달 10만원", "이번 달 10억원"),
        ("오픈을 할 수도 있습니다.", "오픈을 하겠습니다."),
        ("담당자는 민수입니다.", "담당자는 민지입니다."),
        ("이번 건은 김민수 님이 맡습니다.", "이번 건은 박민지 님이 맡습니다."),
        ("기획팀에서 개발팀으로 이관합니다.", "운영팀에서 개발팀으로 이관합니다."),
        ("소속은 새봄입니다.", "소속은 한빛입니다."),
        ("배포는 잠정 확정입니다.", "배포는 확정입니다."),
        ("지금은 검토 중입니다.", "지금은 검토했습니다."),
        ("진행 중입니다.", "진행했습니다."),
        ("적용을 제안합니다.", "적용합니다."),
        ("잠시 보류합니다.", "철회합니다."),
        ("민수가 진행합니다.", "민지가 진행합니다."),
        ("담당자를 민수에서 지수로 바꿉니다.", "담당자를 민수에서 현우로 바꿉니다."),
        ("우리 회사는 새봄입니다.", "우리 회사는 한빛입니다."),
        ("새봄에서 주관합니다.", "한빛에서 주관합니다."),
    ],
)
def test_meaning_is_not_a_spelling(before: str, after: str) -> None:
    reason = _find_suspicious_correction_reason(
        [MergedUtterance(before, "S0", 0, 1)], idx=1, candidate=after
    )
    assert reason == "semantic_review_hold"
    assert not memory.spelling_refs([{"original_text": before, "text": after}])


def test_reasons_require_evidence_and_current_source() -> None:
    source = {
        "utterances": [
            dict(start=i, end=i + 1, text=t, original_text=t)
            for i, t in enumerate(
                [
                    "다시 확인합니다.",
                    "문제가 없습니다.",
                    "[청취 불가]",
                    "일정이 미정입니다.",
                    "올해 예산입니다.",
                    "다른 내용",
                ]
            )
        ],
        "correction_failures": [
            {"index": 3, "reason": "semantic_review_hold"},
            {"index": 5, "reason": "backend_failure"},
        ],
    }
    segments = [
        {"start": 1, "end": 2, "avg_logprob": -1.2},
        {"start": 0, "end": 1},
        {"start": 4, "end": 5, "avg_logprob": 0},
        {"start": 5, "end": 6, "avg_logprob": float("nan")},
    ]
    requests = listening_requests(source, {4: 5}, segments, -1)
    assert set(requests) == {1, 2, 3, 4, 5}
    assert "두 녹음" in requests[4] and requests[4] == requests[5]
    assert 5 not in listening_requests(source, {}, segments, -1)
    assert "신뢰도" in requests[1] and "의미" in requests[3]
    mark_reviewed(source, 3, "일정이 미정입니다.")
    assert 3 not in listening_requests(source, {}, [], -1)
    assert review_for(source, 3)["outcome"] == "confirmed"
    source["utterances"][3]["speaker"] = "S1"
    assert not review_for(source, 3)


def test_api_confirmation_uses_revision_and_only_reindexes_text_changes(cfg: AppConfig) -> None:
    mid = "meeting_20261214_123000"
    target = _seed(cfg, mid)
    job = SimpleNamespace(status="completed", audio_expired_at="")
    app = FastAPI()
    app.state.job_queue = SimpleNamespace(
        queue=SimpleNamespace(get_job_by_meeting_id=lambda _: job)
    )
    app.state.config = cfg
    app.include_router(router)
    client = TestClient(app, base_url="http://127.0.0.1")
    url = f"/api/meetings/{mid}/transcript"
    first = client.get(url).json()
    assert set(first["listening_requests"]) == {"0", "1"}
    edit = dict(
        utterance_index=0,
        before_text=first["utterances"][0]["text"],
        listened=True,
        expected_revision=first["self_speaker_revision"],
    )
    body = dict(utterances=first["utterances"], vocabulary_edit=edit)
    assert client.put(url, json=body, headers={"origin": "https://example.com"}).status_code == 403
    response = client.put(url, json=body)
    assert response.status_code == 200
    second = response.json()
    assert second["listened"] == [0] and set(second["listening_requests"]) == {"1"}
    assert "search_revision" not in json.loads(target.read_text())
    assert client.put(url, json=body).status_code == 409
    edit["expected_revision"] = second["self_speaker_revision"]
    edit["utterance_index"] = 1
    first["utterances"][1]["text"] = "   "
    assert client.put(url, json=body).status_code == 422
    first["utterances"][1]["text"] = "이번에는 파이선 관련 내용입니다."
    job.audio_expired_at = "2026-12-14"
    assert client.put(url, json=body).status_code == 410
    job.audio_expired_at = ""
    updated = client.put(url, json=body).json()
    assert updated["search_status"] == "pending" and updated["listened"] == [0, 1]
    assert not updated["listening_requests"]
    data = json.loads(target.read_text())
    assert review_for(data, 1)["outcome"] == "reverted"
    assert updated["utterances"][1]["original_text"] == first["utterances"][1]["text"]
    assert client.post(url + "/replace", json=dict(find="파이썬", replace="Python")).is_success
    assert client.get(url).json()["listened"] == [1]


def _confirm(cfg: AppConfig, mid: str, term: str, alias: str) -> None:
    """동일 회의 안의 여러 근거에서도 실제 확인한 쪽을 우선한다."""
    path = _seed(cfg, mid, term, alias)
    data = json.loads(path.read_text())
    mark_reviewed(data, 1, data["utterances"][1]["text"])
    path.write_text(json.dumps(data))
    refresh_agenda_records(cfg, mid)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("젠 데스크", "Zendesk"),
        ("패스트 에이피아이", "FastAPI"),
        ("비투비", "B2B"),
        ("씨에스", "C/S"),
    ],
)
def test_auto_application_requires_verified_sources_and_scope(
    cfg: AppConfig, a: str, b: str
) -> None:
    _confirm(cfg, "first", b, a)
    _seed(cfg, "second", b, a)
    (candidate,) = memory.patterns(cfg)
    with pytest.raises(memory.ReviewChangedError):
        memory.review(cfg, candidate.key, candidate.revision, "apply")
    _confirm(cfg, "second", b, a)
    (candidate,) = memory.patterns(cfg)
    memory.review(cfg, candidate.key, candidate.revision, "apply", "아우라")
    text = f"아우라 {a}는 금요일 5시에 배포합니다."
    hints, rules = memory.correction_plan(cfg, "third", [[text]])
    assert hints == [""] and len(rules) == 1
    assert memory.apply_verified(rules, text, text) == text.replace(a, b)
    for other in (f"{a}는 금요일", f"아우라 슈퍼{a}", f"아우라 {a}교육"):
        assert memory.apply_verified(rules, other, other) == other
    assert not memory.correction_plan(cfg, "first", [[text]])[1]
    assert memory.topic_spellings(cfg, f"아우라 {b} 배포") == ((b, a),)
    assert not memory.topic_spellings(cfg, f"{b} 배포")


@pytest.mark.asyncio
async def test_one_confirmation_prompts_next_meeting_without_rewriting(cfg: AppConfig) -> None:
    """두 번째 회의에서는 확정이 부족한 표기를 묻고, 이번 회의나 부분 단어는 건너뛴다."""
    _confirm(cfg, "first", "젠데스크", "잰데스크")
    texts = ["슈퍼잰데스크는 다릅니다.", "잰데스크는 어떨까요?", "잰데스크 배포"]
    assert memory.repeat_checks(cfg, "first", texts) == {}
    recorder = _RecordingBackend(lambda _: "\n".join(f"[{i}] {t}" for i, t in enumerate(texts, 1)))

    @asynccontextmanager
    async def acquire(*args: Any, **kwargs: Any) -> Any:
        yield recorder

    worker = Corrector(cfg, MagicMock(acquire=acquire))
    result = await worker.correct(_make_merged(texts), meeting_id="second")
    assert [u.text for u in result.utterances] == texts
    assert set(result.repeat_checks) == {"1"}
    assert "이전 회의" in listening_requests(result.to_dict(), {}, [], -1)[1]
    assert not memory.patterns(cfg)


@pytest.mark.asyncio
async def test_listening_outcome_stops_feedback_loop_and_measures_harm(cfg: AppConfig) -> None:
    """한 번이라도 잘못 자동 교정했다고 검수하면 이후 교정과 검색에서 보류한다."""
    for mid in ("first", "second"):
        _confirm(cfg, mid, "젠데스크", "잰데스크")
    (p,) = memory.patterns(cfg)
    memory.review(cfg, p.key, p.revision, "apply")
    original = "잰데스크 모듈 배포를 논의합니다."
    recorder = _RecordingBackend(lambda _: f"[1] {original}")

    @asynccontextmanager
    async def acquire(*args: Any, **kwargs: Any) -> Any:
        yield recorder

    corrector = Corrector(cfg, MagicMock(acquire=acquire))
    result = await corrector.correct(_make_merged([original]), meeting_id="third")
    assert result.utterances[0].text.startswith("젠데스크")
    assert result.utterances[0].original_text == original
    assert result.total_corrected == 1
    for mid, truth in [("third", result.utterances[0].text), ("fourth", original)]:
        path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
        result.save_checkpoint(path)
        data = CorrectedResult.from_checkpoint(path).to_dict()
        data["utterances"][0]["text"] = truth
        mark_reviewed(data, 0, result.utterances[0].text)
        path.write_text(json.dumps(data))
        refresh_agenda_records(cfg, mid)
    assert memory.nightly_review(cfg) == dict(
        pending=0, held=1, improved=1, regressed=1, neither=0
    )
    assert not memory.topic_spellings(cfg, "젠데스크 배포")
    assert not memory.correction_plan(cfg, "fifth", [[original]])[1]
    assert memory.patterns(cfg)[0].status == "reverted"
