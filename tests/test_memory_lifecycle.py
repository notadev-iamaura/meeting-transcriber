"""모델 없이 실제 원문·색인·승인 저장소로 보호와 안건 생애주기를 재현한다."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from config import AppConfig, PathsConfig
from core import correction_memory as memory
from core import user_settings
from core.agenda_records import refresh_agenda_records
from core.listening_review import decision_warnings, held_candidates, mark_reviewed
from search.chat import ChatEngine, _topic_with_spellings
from steps.corrector import Corrector, _find_suspicious_correction_reason
from steps.merger import MergedUtterance
from tests.test_listening_review import _confirm
from tests.test_topic_evidence import _meeting
from tests.test_topic_history import TOPIC, _history, _timeline


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    """임시 회의와 표기만 사용한다."""
    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path)))
    monkeypatch.setattr(user_settings, "get_config", lambda: config)
    return config


def test_held_candidate_is_bound_to_the_source(cfg: AppConfig) -> None:
    original, wrong = "담당자는 민수입니다.", "담당자는 민지입니다."
    worker = Corrector(cfg, MagicMock())
    failures = []
    rows, *_ = worker._materialize_corrections(
        [MergedUtterance(original, "S0", 0, 1)],
        {1: wrong},
        used_mode="full",
        batch_failed=False,
        failure_details=failures,
    )
    from dataclasses import asdict

    source = {
        "utterances": [rows[0].to_dict()],
        "correction_failures": [asdict(failures[0])],
        "total_failed": 1,
    }
    assert source["utterances"][0]["text"] == original and held_candidates(source) == {0: wrong}
    source["utterances"][0]["speaker"] = "S1"
    assert not held_candidates(source)
    source["utterances"][0]["speaker"] = "S0"
    mark_reviewed(source, 0, original)
    assert not held_candidates(source) and source["total_failed"] == 0


@pytest.mark.parametrize(
    ("alias", "term", "positive", "negative"),
    [
        ("CS", "C/S", "고객 문의 상담 티켓", "전공자에게 자료구조를 가르칩니다"),
        ("CS", "C/S", "상담팀의 요청", "알고리즘 강의"),
        ("리캡", "Recap", "전사와 녹음", "지난 경기 방송 영상"),
        ("리캡", "Recap", "애플리케이션 배포", "방송 하이라이트"),
    ],
)
def test_context_after_approval(
    cfg: AppConfig, alias: str, term: str, positive: str, negative: str
) -> None:
    for mid in ("one", "two"):
        _confirm(cfg, mid, term, alias)
    (p,) = memory.patterns(cfg)
    memory.review(cfg, p.key, p.revision, "apply")
    good, bad = f"{alias} {positive}", f"{alias} {negative}"
    _, rules = memory.correction_plan(cfg, "three", [[good, bad]])
    mixed = f"{good}. {bad}."
    assert memory.apply_verified(rules, mixed, mixed) == mixed.replace(alias, term, 1)
    assert memory.apply_verified(rules, bad, bad) == bad
    assert not memory.topic_spellings(cfg, bad)
    assert _find_suspicious_correction_reason(
        [MergedUtterance(bad, "S1", 0, 1)], idx=1, candidate=bad.replace(alias, term)
    )
    if alias == "리캡":
        ambiguous = "이건 리캡 앱이 아니라 지난 방송의 리캡 영상입니다."
        assert memory.apply_verified(rules, ambiguous, ambiguous) == ambiguous


@pytest.mark.asyncio
async def test_eight_stages_and_followups(cfg: AppConfig) -> None:
    lines = [
        f"{TOPIC}는 {s}"
        for s in [
            "신규 제안입니다.",
            "검토 중입니다.",
            "잠정 합의입니다.",
            "3월 10일로 최종 확정했습니다.",
            "3월 12일로 일정을 변경했습니다.",
            "예산 부족으로 철회했습니다.",
            "재논의합니다.",
            "4월 2일로 재확정했습니다.",
        ]
    ]
    _timeline(cfg, lines, [5, 7, 4, 2, 1, 3, 6, 0])
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    answer = await engine.chat(f"{TOPIC} 안건 생애주기 보여줘", session_id="a")
    assert [ref.quote.text for ref in answer.references] == lines
    assert "확인 필요 · 잠정 합의" in answer.answer and not answer.llm_called
    for question, expected in [
        ("이 안건이 처음 나온 게 언제야?", [0]),
        ("처음 결정과 지금 결정이 어떻게 달라졌어?", [3, 7]),
        ("왜 기존 결정을 번복했어?", [5]),
        ("마지막으로 합의한 내용이 뭐야?", [7]),
        ("아직 결정되지 않은 부분은 뭐야?", [7]),
    ]:
        reply = await engine.chat(question, session_id="a")
        assert [ref.quote.text for ref in reply.references] == [lines[i] for i in expected]
    unrelated = await engine.chat("마지막으로 합의한 내용이 뭐야?", session_id="b")
    assert not unrelated.references and "안건 이름" in unrelated.answer
    events = [
        e async for e in engine.stream_chat("이 안건이 처음 나온 게 언제야?", session_id="a")
    ]
    assert "2026-03-01" in next(e["data"] for e in events if e["type"] == "token")


@pytest.mark.asyncio
async def test_no_inferred_reason_and_latest_retraction(cfg: AppConfig) -> None:
    lines = [f"{TOPIC}는 3월 15일에 진행하기로 했습니다.", f"{TOPIC}는 없던 걸로 하기로 했습니다."]
    _timeline(cfg, lines, [0, 1])
    assert set(_history(cfg, TOPIC)[1]) == set(lines)
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    answer = await engine.chat(f"{TOPIC} 마지막 합의 내용은 뭐야?")
    assert "결정 철회" in answer.answer and "이후 철회" in answer.answer
    answer = await engine.chat("왜 기존 결정을 번복했어?")
    assert "확인할 수 없" in answer.answer


@pytest.mark.asyncio
async def test_unmentioned_follow_up(cfg: AppConfig) -> None:
    lines = ["온실 견적서는 금요일까지 제출하기로 했습니다.", "방충망 준비는 진행 중입니다."]
    _timeline(cfg, lines, [1, 0])
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    question = "지난번에 하기로 했는데 이후 언급이 없는 업무는 뭐야?"
    answer = await engine.chat(question)
    assert [r.quote.text for r in answer.references] == lines[:1]
    assert "이행 여부" in answer.answer
    await engine.chat("방충망 준비 논의 과정")
    assert not (await engine.chat(f"이 안건 {question}")).references
    assert [r.quote.text for r in (await engine.chat(question)).references] == lines[:1]


@pytest.mark.asyncio
async def test_low_confidence_is_not_an_agreement(cfg: AppConfig) -> None:
    line = f"{TOPIC}는 3월 15일로 확정했습니다."
    _timeline(cfg, [line], [0])
    mid = "meeting_20260301_130000"
    path = cfg.paths.resolved_checkpoints_dir / mid
    (path / "transcribe.json").write_text(
        json.dumps({"segments": [dict(start=0, end=90, avg_logprob=-2)]})
    )
    assert decision_warnings(cfg, mid)[0]["text"] == line
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    answer = await engine.chat(f"{TOPIC} 마지막 합의 내용은 뭐야?")
    assert "확인 필요" in answer.answer and "확정된 합의를 찾지 못" in answer.answer
    source = json.loads((path / "correct.json").read_text())
    mark_reviewed(source, 0, line)
    (path / "correct.json").write_text(json.dumps(source))
    refresh_agenda_records(cfg, mid)
    assert not decision_warnings(cfg, mid)


def test_history_rollback_and_archive(cfg: AppConfig) -> None:
    mids = ["meeting_20010301_130000", "meeting_20010302_130000"]
    for mid in mids:
        _confirm(cfg, mid, "젠데스크", "잰데스크")
    (p,) = memory.patterns(cfg)
    assert p.stale
    memory.review(cfg, p.key, p.revision, "apply")
    memory.review(cfg, p.key, memory.patterns(cfg)[0].revision, "pause")
    snapshot = memory.history(cfg)
    memory.rollback(cfg, 1, snapshot["revision"])
    assert memory.patterns(cfg)[0].automatic
    with pytest.raises(memory.ReviewChangedError):
        memory.rollback(cfg, 0, snapshot["revision"])
    for mid in mids:
        src = cfg.paths.resolved_checkpoints_dir / mid
        src.rename(cfg.paths.resolved_base_dir / mid)
    memory.nightly_review(cfg)
    hist = memory.history(cfg)
    assert hist["changes"][0]["action"] == "archive" and not memory._reviews(cfg)
    with pytest.raises(memory.ReviewChangedError):
        memory.rollback(cfg, hist["changes"][0]["id"], hist["revision"])


def test_disagreeing_tracks_require_separate_confirmation(cfg: AppConfig) -> None:
    mid = "meeting_20260301_130000"
    rows = [
        dict(start=1, end=5, speaker=person, text=f"새봄 모듈 배포는 3월 {day}일로 확정했습니다.")
        for person, day in (("나", 15), ("SPEAKER_00", 16))
    ]
    source = {"utterances": rows}
    # '나'라는 이름만으로는 분리 녹음인지 알 수 없다.
    assert not decision_warnings(cfg, mid, source)
    path = cfg.paths.resolved_checkpoints_dir / mid
    path.mkdir(parents=True)
    (path / "transcribe.json").write_text(json.dumps({"separate_mic_track": True}))
    warnings = decision_warnings(cfg, mid, source)
    assert [w["index"] for w in warnings] == [0, 1]
    assert all("두 녹음" in w["reason"] for w in warnings)
    mark_reviewed(source, 0, rows[0]["text"])
    assert [w["speaker"] for w in decision_warnings(cfg, mid, source)] == ["SPEAKER_00"]
    mark_reviewed(source, 1, rows[1]["text"])
    assert not decision_warnings(cfg, mid, source)


@pytest.mark.asyncio
async def test_reason_must_be_explicit_and_cited_separately(cfg: AppConfig) -> None:
    lines = [
        f"{TOPIC}는 철회했습니다.",
        "철회 이유는 방풍 규격 미달입니다.",
        "영수증은 도착했습니다.",
    ]
    _meeting(cfg, "meeting_20260101_120000", *lines)
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    reply = await engine.chat(f"{TOPIC} 왜 기존 결정을 번복했어?")
    assert [ref.quote.text for ref in reply.references] == lines[:2]
    assert reply.references[0].quote.start_time != reply.references[1].quote.start_time


@pytest.mark.asyncio
async def test_open_facet_and_retraction_survive_rediscussion(cfg: AppConfig) -> None:
    lines = [
        f"{TOPIC}는 3월 10일에 하기로 했습니다.",
        f"{TOPIC}는 취소했습니다.",
        f"{TOPIC}는 재논의합니다.",
        f"{TOPIC} 예산은 결정되지 않았습니다.",
        f"{TOPIC} 도면 제출은 최종 확정했습니다.",
    ]
    _timeline(cfg, lines, [4, 2, 0, 3, 1])
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    answer = await engine.chat(f"{TOPIC} 마지막으로 합의한 내용이 뭐야?")
    assert "이후 철회" in answer.answer
    assert [ref.quote.text for ref in answer.references] == [lines[0], lines[1], lines[3]]
    answer = await engine.chat("아직 결정되지 않은 부분은 뭐야?")
    assert [ref.quote.text for ref in answer.references] == lines[2:4]


def test_do_not_archive_during_partial_reindex(cfg: AppConfig) -> None:
    for mid in ("one", "two"):
        _confirm(cfg, mid, "젠데스크", "잰데스크")
    (p,) = memory.patterns(cfg)
    memory.review(cfg, p.key, p.revision, "apply")
    for mid in ("one", "two"):
        path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
        path.write_text(json.dumps({"utterances": []}))
    memory.nightly_review(cfg)
    assert p.key in memory._reviews(cfg)
    for mid in ("one", "two"):
        refresh_agenda_records(cfg, mid)
    memory.nightly_review(cfg)
    assert p.key not in memory._reviews(cfg)


def test_benchmark_guardrails() -> None:
    from evals.memory_safety import evaluate

    assert all(actual == expected for actual, expected in evaluate().values())


@pytest.mark.asyncio
async def test_short_qualifier_must_not_mix_two_products(cfg: AppConfig) -> None:
    lines = ["새봄 앱 배포는 3월 7일로 확정했습니다.", "새봄 웹 배포는 3월 10일로 확정했습니다."]
    _timeline(cfg, lines, [0, 1])
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    response = await engine.chat("새봄 앱 배포 마지막으로 합의한 내용이 뭐야?")
    assert [r.quote.text for r in response.references] == lines[:1]


def test_alias_expansion_verifies_the_found_sentence(cfg: AppConfig) -> None:
    user_settings.add_vocabulary_term(term="Recap", aliases=["리캡"])
    lines = [
        "리캡 방송 영상은 3월 1일에 공개하기로 했습니다.",
        "Recap 전사 기능은 3월 3일로 확정했습니다.",
        "리캡 녹음 기능은 3월 4일로 확정했습니다.",
    ]
    _timeline(cfg, lines, [0, 1, 2])
    result, _ = _topic_with_spellings(cfg, "Recap", 8200, allow_partial=True)
    assert result and {b.anchor.quote.text for _, b in result[0]} == set(lines[1:])


def test_scope_is_checked_per_occurrence_and_on_both_versions(cfg: AppConfig) -> None:
    for mid in ("one", "two"):
        _confirm(cfg, mid, "젠데스크", "잰데스크")
    (p,) = memory.patterns(cfg)
    memory.review(cfg, p.key, p.revision, "apply", "아우라")
    text = "아우라 잰데스크는 배포합니다. 다른 잰데스크는 그대로 둡니다."
    _, rules = memory.correction_plan(cfg, "third", [[text]])
    assert memory.apply_verified(rules, text, text) == text.replace("잰데스크", "젠데스크", 1)
    moved = "아우라를 배포합니다. 잰데스크는 그대로 두고 잰데스크는 확인합니다."
    assert memory.apply_verified(rules, text, moved) == moved
    assert memory.apply_verified(rules, moved, text) == text
    assert not memory.topic_spellings(cfg, "아우라 정산, 잰데스크")


def test_review_requests_respect_domain_and_allow_partial_fix(cfg: AppConfig) -> None:
    from core.spelling_context import blocked_rewrite

    _confirm(cfg, "one", "Recap", "리캡")
    texts = ["리캡 방송을 봤어요.", "리캡 녹음을 확인합니다."]
    assert set(memory.repeat_checks(cfg, "two", texts)) == {"1"}
    mixed = " ".join(texts)
    assert not blocked_rewrite(mixed, texts[0] + " Recap 녹음을 확인합니다.")
    assert blocked_rewrite(mixed, mixed.replace("리캡", "Recap", 1))


@pytest.mark.asyncio
async def test_last_syllable_of_product_is_part_of_the_quote_filter(cfg: AppConfig) -> None:
    lines = ["새봄페이는 승인했습니다.", "새봄페는 철회했습니다."]
    _timeline(cfg, lines, [1, 0])
    engine = ChatEngine(config=cfg, model_manager=MagicMock(), search_engine=MagicMock())
    answer = await engine.chat("새봄페이 마지막 합의 내용은?")
    assert [r.quote.text for r in answer.references] == lines[:1]
    stream = [e async for e in engine.stream_chat("왜 기존 결정을 번복했어?")]
    assert stream[-1]["data"]["grounding_status"] == "no_results"
    assert engine.get_session().last_topic == "새봄페이"


@pytest.mark.parametrize(
    ("later", "missed"),
    [
        (["새봄 웹 견적서는 완료했습니다."], True),
        (["새봄 앱 디자인을 정했습니다.", "다른 견적서는 확인했습니다."], True),
        (["새봄 앱 견적서를 제출했습니다."], False),
    ],
)
def test_silent_task_needs_one_matching_utterance(
    cfg: AppConfig, later: list[str], missed: bool
) -> None:
    from search.agenda_timeline import timeline

    _timeline(cfg, ["새봄 앱 견적서는 제출하기로 했습니다."], [0])
    mid = "meeting_20260302_130000"
    _meeting(cfg, mid, *later)
    import sqlite3

    with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
        db.execute("UPDATE chunks_fts SET date='2026-03-02' WHERE meeting_id=?", (mid,))
    refresh_agenda_records(cfg, mid)
    label, events = timeline(cfg, "", "silent")
    assert bool(events) == missed, label
