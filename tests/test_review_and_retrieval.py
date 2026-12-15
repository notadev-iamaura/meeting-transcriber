"""원음 보존, 반복 검수 제안, 승인된 표기의 근거 검색을 공개용 사례로 검증한다."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import router
from core import correction_memory as memory
from core.listening_review import held_candidates, listening_requests, mark_reviewed
from core.spelling_context import context_words
from core.spelling_semantics import _Comparison, _resolve
from core.verbatim_guard import verbatim_risk
from evals.meeting_memory import isolated
from search.hybrid_search import _combine_rrf, _search_fts
from steps.corrector import CorrectedResult, Corrector
from steps.embedder import EmbeddedChunk, _ensure_fts_table, _store_chunks_fts
from tests.test_memory_generalization import _review
from tests.test_user_settings_integration import _make_merged, _RecordingBackend


@pytest.mark.parametrize(
    ("before", "after", "risk"),
    [
        ("저희가 배송합니다.", "제가 배송합니다.", True),
        ("누가 접수했나요?", "접수했나요?", True),
        ("지점 12곳을 방문했어요.", "지점 12개를 방문했어요.", True),
        ("점검이 됐어요.", "점검이 되었어요.", True),
        ("제안서를 작성하였습니다.", "제안서를 작성했습니다.", True),
        ("우리나라의 내부 절차", "국내 내부 절차", False),
        ("작업 3 건을 마쳤어요", "작업 3건을 마쳤어요.", False),
        ("고객상담용 앱이에요", "고객 상담용 앱이에요.", False),
        ("저희가 우쳬국에 가요", "저희가 우체국에 가요.", False),
    ],
)
def test_verbatim_holds_only_risky_changes(before: str, after: str, risk: bool) -> None:
    assert verbatim_risk(before, after) is risk


async def _correct(cfg: Any, mid: str, before: str, after: str) -> CorrectedResult:
    @asynccontextmanager
    async def acquire(*args: Any, **kwargs: Any) -> Any:
        yield _RecordingBackend(lambda _: f"[1] {after}")

    return await Corrector(cfg, MagicMock(acquire=acquire)).correct(
        _make_merged([before]), meeting_id=mid
    )


@pytest.mark.asyncio
async def test_review_preserves_both_texts_and_stops_after_confirming(tmp_path: Path) -> None:
    with isolated() as cfg:
        text = "저희가 전시회 입장권을 발송했어요."
        changed = text.replace("저희가", "제가")
        result = await _correct(cfg, "current", text, changed)
        assert result.utterances[0].text == text
        assert result.correction_failures[0].reason == "verbatim_review_hold"
        file = tmp_path / "correct.json"
        result.save_checkpoint(file)
        source = json.loads(file.read_bytes())
        assert held_candidates(source) == {0: changed}
        assert "대상" in listening_requests(source, {}, [], -1.0)[0]
        mark_reviewed(source, 0, text)
        assert not held_candidates(source)
        assert not listening_requests(source, {}, [], -1.0)


@pytest.mark.asyncio
async def test_spoken_option_holds_insertions_and_deletions_but_keeps_spelling_fixes() -> None:
    with isolated() as cfg:
        text = "다음 분기에 한 번 더 검토해요."
        shorter = text.replace("한 번 ", "")
        assert not verbatim_risk(text, shorter)
        cfg.correction_memory.preserve_spoken_length = True
        for before, proposed in [(text, shorter), (shorter, text)]:
            result = await _correct(cfg, "later", before, proposed)
            assert result.utterances[0].text == before
            assert result.correction_failures[0].candidate == proposed
            assert result.correction_failures[0].reason == "verbatim_review_hold"
            assert result.failure_tracking_complete
        schedule = await _correct(cfg, "later", text.replace("분기", "붕기"), text)
        assert schedule.correction_failures[0].reason == "semantic_review_hold"
        organization = await _correct(cfg, "later", "우쳬국으로 가요.", "우체국으로 가요.")
        assert organization.correction_failures[0].reason == "semantic_review_hold"
        result = await _correct(cfg, "later", "의자를 가저와요.", "의자를 가져와요.")
        assert result.utterances[0].text == "의자를 가져와요."
        assert not verbatim_risk("무선 단말", "무선단말.", preserve_spoken_length=True)
        assert not verbatim_risk("버스 정류장", "Bus 정류장", preserve_spoken_length=True)


@pytest.mark.asyncio
async def test_one_review_suggests_only_locally_and_only_with_live_proof() -> None:
    with isolated() as cfg:
        mid = "meeting_20260112_110000"
        prior = _review(cfg, "one", [("네트워크 허브 목록입니다.", "네트워크 Hub 목록입니다.")])
        text = "네트워크 허브 위치입니다."
        result = await _correct(cfg, mid, text, text)
        assert result.utterances[0].text == text and not memory.patterns(cfg)
        file = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
        result.save_checkpoint(file)
        assert "Hub" not in file.read_text()
        assert "0" in CorrectedResult.from_checkpoint(file).repeat_proofs
        saved = json.loads(file.read_bytes())
        saved["utterances"][0]["speaker"] = "S2"
        assert not memory.current_suggestions(cfg, mid, saved)
        assert not memory.current_suggestions(cfg, "elsewhere", json.loads(file.read_bytes()))

        app = FastAPI()
        app.state.config = cfg
        job = SimpleNamespace(status="completed", audio_expired_at="")
        app.state.job_queue = SimpleNamespace(
            queue=SimpleNamespace(get_job_by_meeting_id=lambda _: job)
        )
        app.include_router(router)
        url = f"/api/meetings/{mid}/transcript"
        with TestClient(app, base_url="http://127.0.0.1") as client:
            local = client.get(url).json()
            assert local["held_candidates"] == {"0": text.replace("허브", "Hub")}
            assert "직접 고친" in local["listening_requests"]["0"]
            assert local["utterances"][0]["text"] == text
            external = client.get(url, headers={"origin": "https://example.org"})
            assert "Hub" not in external.text
            prior.write_text(json.dumps({"utterances": []}))
            stale = client.get(url).json()
            assert not stale["held_candidates"] and not stale["listening_requests"]


def test_repeat_suggestion_needs_unambiguous_local_evidence() -> None:
    with isolated() as cfg:
        _review(cfg, "one", [("네트워크 허브 목록입니다.", "네트워크 Hub 목록입니다.")])
        for cue in [
            "허브 화분",
            "허브 네트워크 허브",
            "화분 허브, 네트워크 사용",
            "네트워크 허브 말고",
        ]:
            assert not _suggestions(cfg, [cue])
        assert len(_suggestions(cfg, ["네트워크 허브", "네트워크 허브 위치"])) == 1
        _review(cfg, "two", [("네트워크 허브 목록입니다.", "네트워크 Herb 목록입니다.")])
        assert not _suggestions(cfg, ["네트워크 허브"])


def _suggestions(cfg: Any, texts: list[str]) -> dict[int, memory.RepeatSuggestion]:
    suggestions: dict[int, memory.RepeatSuggestion] = {}
    memory.repeat_checks(cfg, "later", texts, suggestions=suggestions)
    return suggestions


def test_predicates_and_particles_cannot_fake_two_cues() -> None:
    args = ("가든", "Garden")
    assert context_words("가든 토양보다", *args, for_similarity=True) == {"토양"}
    assert context_words("가든 토양에서만 측정했습니다", *args, for_similarity=True) == {
        "토양",
        "측정",
    }
    assert context_words("가든 토양에서만 측정했습니다", *args) == {"토양"}
    assert context_words("가든 온도가", *args, for_similarity=True) == {"온도"}


def test_background_adjustment_does_not_override_custom_threshold_or_negative() -> None:
    with isolated() as cfg:
        row = _Comparison(
            "rule", "clause", frozenset(["종자"]), frozenset(), frozenset(["파종", "식물"])
        )
        model = MagicMock()

        def encode(texts: list[str], **kwargs: Any) -> Any:
            return np.array(
                [
                    [0.6, 0.8]
                    if s == "query: 종자"
                    else [-0.6, 0.8]
                    if s in ("query: 식물 파종", "query: 꽃")
                    else [0.0, -1.0]
                    for s in texts
                ]
            )

        model.encode.side_effect = encode
        assert _resolve(model, cfg, [row]) == {"rule": {"clause"}}
        blocked = _Comparison(row.key, row.clause, row.positive, frozenset(["꽃"]), row.words)
        assert not _resolve(model, cfg, [blocked])
        cfg.correction_memory.semantic_min_similarity = 0.98
        assert not _resolve(model, cfg, [row])
        assert len(model.encode.call_args.args[0]) == 2


def test_fts_keeps_direct_and_only_adds_verified_spellings(tmp_path: Path) -> None:
    db = tmp_path / "index.sqlite"
    _ensure_fts_table(db)
    lines = [
        "허브 위치",
        "사내 네트워크 Hub 위치",
        "사내 정원 Hub 화분",
        "외부 네트워크 Hub 위치",
        "사내 네트워크 Hub 말고",
        "OR",
        "C/S 상담",
    ]
    chunks = [
        EmbeddedChunk(str(i), text, [], "a", "2026-01-01", ["S1"], i, i + 1, i)
        for i, text in enumerate(lines)
    ]
    _store_chunks_fts(chunks, db, "a")
    assert [r["text"] for r in _search_fts("OR", db, 8, strict=True)] == ["OR"]
    links = (memory.SpellingLink("허브", "Hub", "사내", keep_cues=frozenset(["정원"])),)
    results = _search_fts("허브", db, 8, strict=True, spelling=links)
    assert {r["text"] for r in results} == set(lines[:2])
    assert _search_fts("허브", db, 1, spelling=links)[0]["text"] == lines[0]
    assert len(_search_fts("허브", db, 8, spelling=links, meeting_id_filter="a")) == 1
    assert len(_search_fts("허브", db, 8, spelling=links, speaker_filter="S1")) == 1
    assert len(_search_fts("허브", db, 8, spelling=links, date_filter="2026-01-01")) == 1
    for alias, term in [("대안", "OR"), ("씨에스", "C/S")]:
        link = memory.SpellingLink(alias, term, manual=True)
        assert len(_search_fts(alias, db, 8, strict=True, spelling=(link,))) == 1
    assert not _search_fts(
        "'대안'", db, 8, spelling=(memory.SpellingLink("대안", "OR", manual=True),)
    )


def test_topic_support_counts_unique_terms_and_keeps_filtered_order() -> None:
    results = [
        dict(chunk_id="a", text="행사 행사 행사"),
        dict(chunk_id="b", text="행사 예산 장소 변경"),
    ]
    query = "행사 예산 장소 변경"
    assert _combine_rrf(results, results, 0.6, 0.4, 60, 1, query=query)[0].chunk_id == "b"
    assert (
        _combine_rrf(results, results, 0.6, 0.4, 60, 1, query=query, speaker_label_filter="직원")[
            0
        ].chunk_id
        == "a"
    )
    assert _combine_rrf(results, results, 0.6, 0.4, 60, 1, query="행사")[0].chunk_id == "a"
