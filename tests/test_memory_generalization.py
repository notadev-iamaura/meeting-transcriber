"""평가용 정답을 읽지 않고 승인 근거, 배치 독립성, 안건 분리 계약을 검증한다."""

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
from config import AppConfig
from core import correction_memory as memory
from core.agenda_records import refresh_agenda_records
from core.decision_facts import decision_stage, uncertain_decision
from core.listening_review import facts_changed, held_candidates, listening_requests, mark_reviewed
from evals.meeting_memory import _matches_term, isolated
from search.agenda_timeline import timeline
from search.topic_evidence import history_matcher
from steps.corrector import CorrectedResult, Corrector
from tests.test_topic_history import _timeline
from tests.test_user_settings_integration import _make_merged, _RecordingBackend


def _review(config: AppConfig, mid: str, pairs: list[tuple[str, str]]) -> Path:
    turns = [
        dict(text=after, original_text=before, speaker="S1", start=i * 2, end=i * 2 + 1)
        for i, (before, after) in enumerate(pairs)
    ]
    source = {"utterances": turns}
    for i, (before, _) in enumerate(pairs):
        mark_reviewed(source, i, before)
    path = config.paths.resolved_checkpoints_dir / mid / "correct.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(source))
    refresh_agenda_records(config, mid)
    return path


def _network(config: AppConfig) -> None:
    for mid, phrase in (
        ("one", "허브 네트워크 선입니다."),
        ("two", "네트워크 점검표 옆 허브 라벨이에요."),
    ):
        _review(config, mid, [(phrase, phrase.replace("허브", "Hub"))])
    (rule,) = memory.patterns(config)
    memory.review(config, rule.key, rule.revision, "apply")


def test_unrequested_edits_cannot_expand_approved_context() -> None:
    with isolated() as cfg:
        _network(cfg)
        for mid in ("extra", "extra2"):
            _review(cfg, mid, [("허브 정원", "Hub 정원")])
        text = "네트워크 허브를 교체하고, 정원 허브를 수확합니다."
        _, rules = memory.correction_plan(cfg, "future", [[text]])
        assert rules[0].cues == {"네트워크"}
        assert memory.apply_verified(rules, text, text) == text.replace("허브", "Hub", 1)
        assert not memory.correction_plan(cfg, "one", [[text]])[1]
        assert "네트워크" not in memory._review_path(cfg).read_text()
        assert memory.blocked_context_change(rules, text, text.replace("허브", "Hub"))
        assert not memory.blocked_context_change(rules, text, text.replace("허브", "Hub", 1))
        assert memory.blocked_context_change(rules, "허브 화분", "네트워크 Hub 화분")
        assert memory.blocked_context_change(rules, "네트워크 허브", "화분 Hub")


def test_no_cross_batch_support_and_unknown_context_enters_queue_once() -> None:
    with isolated() as cfg:
        pairs = [("리캡", "Recap"), ("파이선", "파이썬"), ("잰데스크", "젠데스크")]
        for mid in ("first", "second"):
            _review(
                cfg, mid, [(f"{a} 관련 내용입니다.", f"{b} 관련 내용입니다.") for a, b in pairs]
            )
        for p in memory.patterns(cfg):
            memory.review(cfg, p.key, p.revision, "apply")
        ambiguous = "내일까지 리캡 자료를 준비해요."
        unrelated = ["잰데스크", "파이선"]
        texts = ["리캡 경기 요약입니다.", ambiguous, ambiguous, "리캡 마이크를 연결합니다."]
        for batches in ([texts + unrelated], [unrelated, texts], [[t] for t in texts]):
            _, rules = memory.correction_plan(cfg, "new", batches)
            assert rules
            assert memory.apply_verified(rules, ambiguous, ambiguous) == ambiguous
            assert set(memory.uncertain_occurrences(rules, texts)) == {"1"}
            assert memory.apply_verified(rules, texts[-1], texts[-1]).startswith("Recap")


@pytest.mark.asyncio
async def test_model_cannot_bypass_learned_context_or_hide_the_candidate() -> None:
    with isolated() as cfg:
        _network(cfg)
        original = "오늘은 허브 잎으로 차를 우렸어요."
        candidate = original.replace("허브", "Hub")
        recorder = _RecordingBackend(lambda _: f"[1] {candidate}")

        @asynccontextmanager
        async def acquire(*args: Any, **kwargs: Any) -> Any:
            yield recorder

        worker = Corrector(cfg, MagicMock(acquire=acquire))
        result = await worker.correct(_make_merged([original]), meeting_id="new")
        assert result.total_failed == 1 and result.total_corrected == 0
        assert result.utterances[0].text == original
        assert not result.spelling_audit and len(recorder.calls) == 1
        path = cfg.paths.resolved_checkpoints_dir / "new" / "correct.json"
        result.save_checkpoint(path)
        saved = CorrectedResult.from_checkpoint(path)
        assert saved.failed_indices == [0]
        source = saved.to_dict()
        assert held_candidates(source) == {0: candidate}
        assert "문맥" in listening_requests(source, {}, [], -1)[0]
        mark_reviewed(source, 0, original)
        assert not held_candidates(source)
        assert "kept" not in source["listening_reviews"]["0"]


@pytest.mark.asyncio
async def test_confirming_the_original_stops_only_that_context_while_proofs_remain() -> None:
    with isolated() as cfg:
        _network(cfg)
        target = "화분 허브를 골랐어요."
        unrelated = "허브 색상을 봅니다."

        @asynccontextmanager
        async def acquire(*args: Any, **kwargs: Any) -> Any:
            yield recorder

        worker = Corrector(cfg, MagicMock(acquire=acquire))
        for mid, line in (("keep1", "화분 허브 잎입니다."), ("keep2", "허브 화분 물을 줍니다.")):
            recorder = _RecordingBackend(lambda _, line=line: f"[1] {line}")
            result = await worker.correct(_make_merged([line]), meeting_id=mid)
            path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
            result.save_checkpoint(path)
            source = CorrectedResult.from_checkpoint(path).to_dict()
            assert "다른 뜻" in listening_requests(source, {}, [], -1)[0]
            mark_reviewed(source, 0, line)
            path.write_text(json.dumps(source))
            refresh_agenda_records(cfg, mid)
            _, rules = memory.correction_plan(cfg, "next", [[target]])
            assert bool(memory.uncertain_occurrences(rules, [target])) == (mid == "keep1")

        (rule,) = rules
        assert rule.keep_cues == {"화분"}
        assert rule.status == "active" and not rule.rejected_meetings
        assert len(rule.examples) == 2
        assert set(memory.uncertain_occurrences(rules, [target, unrelated])) == {"1"}
        assert not memory.repeat_checks(cfg, "other", [target])
        assert memory.apply_verified(rules, target, target) == target
        assert not memory.spelling_links(cfg, "화분 허브")
        assert not memory.spelling_links(cfg, "화분 Hub")
        assert memory.spelling_links(cfg, "네트워크 Hub")
        positive = "네트워크 허브 단자"
        assert memory.apply_verified(rules, positive, positive) == "네트워크 Hub 단자"
        assert "화분" not in memory._review_path(cfg).read_text()
        # 이전 발화의 검수 지문은 화자가 바뀐 원문에 적용되지 않는다.
        source["utterances"][0]["speaker"] = "Edited"
        path.write_text(json.dumps(source))
        refresh_agenda_records(cfg, mid)
        _, rules = memory.correction_plan(cfg, "next", [[target]])
        assert set(memory.uncertain_occurrences(rules, [target])) == {"0"}


def test_expired_or_mismatched_checks_cannot_expand_a_rule() -> None:
    with isolated() as cfg:
        _network(cfg)
        line = "허브 화분"
        _, rules = memory.correction_plan(cfg, "next", [[line]])
        for digest, pair in [
            (memory._digest("다른 문장"), rules[0].key),
            (memory._digest(line), memory._digest("허브", "Herb")),
        ]:
            source: dict[str, Any] = {
                "utterances": [{"original_text": line, "text": "Hub 화분"}],
                "repeat_checks": {"0": digest},
                "context_checks": {"0": {memory._digest("허브"): pair}},
            }
            mark_reviewed(source, 0, line)
            assert "context_pair" not in source["listening_reviews"]["0"]


@pytest.mark.asyncio
async def test_context_learning_round_trip_through_transcript_api() -> None:
    with isolated() as cfg:
        _network(cfg)
        app = FastAPI()
        app.state.config = cfg
        job = SimpleNamespace(status="completed", audio_expired_at="")
        app.state.job_queue = SimpleNamespace(
            queue=SimpleNamespace(get_job_by_meeting_id=lambda _: job)
        )
        app.include_router(router)

        @asynccontextmanager
        async def acquire(*args: Any, **kwargs: Any) -> Any:
            yield _RecordingBackend(lambda _: f"[1] {line}")

        worker = Corrector(cfg, MagicMock(acquire=acquire))
        samples = [
            ("서버 허브 위치입니다.", "서버 Hub 위치입니다."),
            ("허브 서버 교체입니다.", "Hub 서버 교체입니다."),
            ("화분 허브 색상입니다.", "화분 허브 색상입니다."),
            ("허브 화분 향기입니다.", "허브 화분 향기입니다."),
        ]
        with TestClient(app, base_url="http://127.0.0.1") as client:
            for i, (line, answer) in enumerate(samples, 1):
                mid = f"meeting_202612{i:02d}_133000"
                result = await worker.correct(_make_merged([line]), meeting_id=mid)
                result.save_checkpoint(cfg.paths.resolved_checkpoints_dir / mid / "correct.json")
                url = f"/api/meetings/{mid}/transcript"
                current = client.get(url).json()
                assert "다른 뜻" in current["listening_requests"]["0"]
                assert current["utterances"][0]["text"] == line
                current["utterances"][0]["text"] = answer
                body = dict(
                    utterances=current["utterances"],
                    vocabulary_edit=dict(
                        utterance_index=0,
                        before_text=line,
                        listened=True,
                        expected_revision=current["self_speaker_revision"],
                    ),
                )
                response = client.put(url, json=body)
                assert response.status_code == 200 and response.json()["listened"] == [0]
                assert client.put(url, json=body).status_code == 409

        line = "서버 허브 점검, 화분 허브 관리"
        result = await worker.correct(_make_merged([line]), meeting_id="next")
        assert result.utterances[0].text == "서버 Hub 점검, 화분 허브 관리"
        assert not result.context_checks and "0" in result.spelling_audit


def test_new_expressions_are_corrected_or_queued_and_never_silently_discarded() -> None:
    from evals.memory_generalization import TRANSFER, _approve, evaluate

    # 정반대 뜻의 원문 보존과 올바른 교정을 따로 검사한다.
    scores = evaluate()
    for metric, (passed, total) in scores.items():
        if metric != "paraphrase":
            assert passed == total > 0, metric
    for usage in TRANSFER:
        with isolated() as cfg:
            _approve(cfg, (usage,))
            text = usage.paraphrase
            _, rules = memory.correction_plan(cfg, "next", [[text]])
            prediction = memory.apply_verified(rules, text, text)
            if prediction != text.replace(usage.alias, usage.term):
                assert prediction == text
                assert "0" in memory.uncertain_occurrences(rules, [text])


def test_alias_expansion_carries_the_condition_through_to_the_quote() -> None:
    with isolated() as cfg:
        _network(cfg)
        lines = ["네트워크 허브는 6월 1일로 확정했습니다.", "화단 허브는 6월 2일로 확정했습니다."]
        _timeline(cfg, lines, [1, 0])
        _, events = timeline(cfg, "Hub", "latest")
        assert [e.row.quote.text for e in events] == lines[:1]
        assert events[0].row.meeting_id == "meeting_20260301_130000"


def test_adjacent_sentences_and_similar_names_cannot_supply_a_decision() -> None:
    with isolated() as cfg:
        first = "운하 기지는 4월 3일로 확정했습니다."
        other = "운하 기지국은 철회했습니다."
        _timeline(cfg, [first + " " + other, other], [0, 1])
        _, events = timeline(cfg, "운하 기지", "latest")
        assert [(e.stage, e.row.quote.text, e.row.source_index) for e in events] == [
            ("최종 확정", first, 0)
        ]
        assert not timeline(cfg, "운하 기지", "why")[1]
        assert history_matcher("마당 공사")("마당 공사하기로 했습니다.")
        assert not history_matcher("마당 공사")("마당 공사비가 올랐습니다.")


@pytest.mark.parametrize(
    ("text", "stage"),
    [
        ("보류함 검사는 처리했습니다.", "완료"),
        ("가정식 수업은 다음 주로 확정했습니다.", "최종 확정"),
        ("제안서 평가는 진행 중입니다.", "진행 중"),
        ("행사 진행을 제안했습니다.", "신규 제안"),
        ("개통 계획은 취소했습니다.", "결정 철회"),
        ("개통 계획은 취소하지 않았습니다.", ""),
    ],
)
def test_state_comes_from_the_predicate(text: str, stage: str) -> None:
    assert decision_stage(text) == stage
    assert uncertain_decision(text) == ("않" in text)


@pytest.mark.parametrize(
    ("predicate", "expected", "weak"),
    [
        ("마쳤습니다", "완료", False),
        ("철회했습니다", "결정 철회", False),
        ("수정 중입니다", "진행 중", False),
        ("취소할 수도 있습니다", "가능성", True),
        ("정식으로 채택했습니다", "최종 확정", False),
        ("다음 달로 연기했습니다", "일정 변경", False),
        ("보류했습니다", "보류", False),
        ("계속 검토하고 있습니다", "검토 중", False),
        ("검토 중입니다", "검토 중", False),
        ("검토하자고 제안했습니다", "신규 제안", False),
    ],
)
def test_agenda_title_cannot_override_explicit_predicates(
    predicate: str, expected: str, weak: bool
) -> None:
    for title in (
        "접수안",
        "보류 명단",
        "제안서 접수안",
        "승인 요청안",
        "변경 접수안",
        "취소 접수안",
    ):
        sentence = f"{title}은 {predicate}."
        assert decision_stage(sentence) == expected, sentence
        assert uncertain_decision(sentence) == weak, sentence


@pytest.mark.parametrize(
    "text",
    [
        "주문 담당자를 변경했습니다.",
        "주차권 사용법은 바꿨습니다.",
        "담당은 박주연으로 변경했습니다.",
        "집합 장소는 광주로 변경했습니다.",
    ],
)
def test_shared_syllable_is_not_a_schedule(text: str) -> None:
    assert decision_stage(text) == "결정 변경"


@pytest.mark.parametrize(
    "text",
    [
        "개통 일정은 변경했습니다.",
        "전달일은 다음 주로 변경했습니다.",
        "전달일은 금요일로 변경했습니다.",
        "대면 회의는 4월 3일로 변경했습니다.",
    ],
)
def test_schedule_signals_on_either_side_of_topic_marker(text: str) -> None:
    assert decision_stage(text) == "일정 변경"


def test_punctuation_is_not_a_change_of_owner_and_substrings_are_not_hits() -> None:
    original = "담당자는 고유나입니다"
    assert not facts_changed(original, original + ".")
    assert facts_changed(original, "담당자는 고유미입니다.")
    assert _matches_term("안개", "안개를 만났습니다")
    assert not _matches_term("안개", "안개꽃을 샀습니다")
    assert not _matches_term("SQL", "PostgreSQL")


def test_duplicate_turns_cannot_supply_a_shared_cue_or_a_second_approval() -> None:
    with isolated() as cfg:
        a = ("항만 XR 서류", "항만 X/R 서류")
        b = ("학교 XR 운영", "학교 X/R 운영")
        _review(cfg, "one", [a, a, a])
        assert not memory.patterns(cfg)
        _review(cfg, "two", [b])
        (p,) = memory.patterns(cfg)
        memory.review(cfg, p.key, p.revision, "apply")
        _, rules = memory.correction_plan(cfg, "future", [[a[0]]])
        assert len(rules) == 1 and not rules[0].cues
        assert memory.apply_verified(rules, a[0], a[0]) == a[0]
        assert set(memory.uncertain_occurrences(rules, [a[0]])) == {"0"}


def test_scoped_alias_in_a_different_clause_does_not_connect_two_sources() -> None:
    with isolated() as cfg:
        pair = ("신설 허브 위치", "신설 Hub 위치")
        for mid in ("one", "two"):
            _review(cfg, mid, [pair])
        (p,) = memory.patterns(cfg)
        memory.review(cfg, p.key, p.revision, "apply", "동쪽")
        links = memory.spelling_links(cfg, "동쪽 Hub")
        assert memory.as_queried("동쪽 허브, 서쪽 허브", links) == "동쪽 Hub, 서쪽 허브"
        assert memory.as_queried("동쪽 회의. 허브 잎차", links) == "동쪽 회의. 허브 잎차"


def test_ambiguous_known_forms_ignore_substrings_in_longer_words() -> None:
    from core.spelling_context import allows_context

    for alias, term, body in [
        ("리캡", "Recap", "리캡 운전사 이야기"),
        ("CS", "C/S", "CS 논문의 초록"),
    ]:
        assert not allows_context(alias, term, body, 0)
    assert allows_context("리캡", "Recap", "리캡 녹음 운영상 문제", 0)


# 이전 평가의 용어와 겹치지 않는 새 회의다. 각 시점에 같은 세 번째 문장만 평가한다.
@pytest.mark.parametrize(
    ("alias", "term", "first", "later", "control"),
    [
        ("배지", "Badge", "회원", "인증서", "미생물"),
        ("바람", "Wind", "기상", "풍속", "소원"),
        ("체리", "Cherry", "과수원", "수확", "키보드"),
        ("카드", "Card", "여신", "청구", "축하"),
        ("링크", "Link", "웹주소", "브라우저", "빙상장"),
        ("드럼", "Drum", "악기", "타악기", "세탁기"),
    ],
)
def test_growth_after_independent_human_reviews(
    alias: str, term: str, first: str, later: str, control: str
) -> None:
    with isolated() as cfg:
        for i, line in enumerate(
            (f"{first} {alias} 안내문입니다.", f"{alias} {first} 목록입니다.")
        ):
            _review(cfg, f"prior{i}", [(line, line.replace(alias, term))])
        (rule,) = memory.patterns(cfg)
        memory.review(cfg, rule.key, rule.revision, "apply")
        target = f"내일은 {later} 관련 {alias} 자료를 읽습니다."
        other = f"{control} {alias} 자료입니다."
        results = []
        for i, line in enumerate((f"{later} {alias} 항목입니다.", f"{alias} {later} 예시입니다.")):
            mid = f"more{i}"
            _, rules = memory.correction_plan(cfg, mid, [[line, target, other]])
            results.append(memory.apply_verified(rules, target, target))
            assert memory.apply_verified(rules, other, other) == other
            checks = memory.uncertain_occurrences(rules, [line])
            assert "0" in checks
            source: dict[str, Any] = {
                "utterances": [
                    dict(
                        text=line.replace(alias, term),
                        original_text=line,
                        start=0,
                        end=2,
                        speaker="A",
                    )
                ],
                "repeat_checks": {"0": memory._digest(line)},
                "context_checks": checks,
            }
            mark_reviewed(source, 0, line)
            path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(source))
            refresh_agenda_records(cfg, mid)
        _, rules = memory.correction_plan(cfg, "future", [[target, other]])
        results.append(memory.apply_verified(rules, target, target))
        assert memory.apply_verified(rules, other, other) == other
        assert results == [target, target, target.replace(alias, term)]
        # 현재 회의와 사라진 근거로는 문맥을 넓히지 않는다.
        _, rules = memory.correction_plan(cfg, "more1", [[target]])
        assert memory.apply_verified(rules, target, target) == target
        path.write_text(json.dumps({"utterances": []}))
        refresh_agenda_records(cfg, "more1")
        _, rules = memory.correction_plan(cfg, "future", [[target]])
        assert memory.apply_verified(rules, target, target) == target
