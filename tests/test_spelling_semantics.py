"""의역 확인은 해당 절의 승인 범위 안에서만 실행하고 기존 검수 경로를 보존한다."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from core import correction_memory as memory
from core.model_manager import ModelLoadManager
from core.spelling_semantics import resolve_contexts
from evals.meeting_memory import isolated
from steps.corrector import Corrector
from tests.test_memory_generalization import _network
from tests.test_user_settings_integration import _make_merged, _RecordingBackend


def _encoder(score: float = 1.0) -> MagicMock:
    """임계값과 보류만 검사한다. 의미 성능은 별도 로컬 모델 평가에서 확인한다."""
    encoder = MagicMock()

    def encode(inputs: list[str], **options: Any) -> Any:
        assert all(s.startswith("query: ") and "허브" not in s and "hub" not in s for s in inputs)
        assert options["normalize_embeddings"]
        return np.array([[1.0, 0.0] if s == "query: 네트워크" else [score, 0.0] for s in inputs])

    encoder.encode.side_effect = encode
    return encoder


@pytest.mark.asyncio
async def test_semantic_confirmation_is_local_and_cannot_create_a_new_cue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with isolated() as cfg:
        _network(cfg)
        line = "라우터 허브 통신, 허브 향기"
        _, rules = memory.correction_plan(cfg, "later", [[line]])
        encoder = _encoder()
        monkeypatch.setattr("core.spelling_semantics.load_cached", lambda _: encoder)
        manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
        extra = await resolve_contexts(cfg, manager, rules, [line])
        assert memory.apply_verified(extra, line, line) == "라우터 Hub 통신, 허브 향기"
        assert memory.apply_verified(rules, line, line) == line
        assert memory.blocked_context_change(extra, line, "라우터 Hub 통신, Hub 향기")
        assert memory.blocked_context_change(extra, line, "통신 Hub 라우터, 허브 향기")
        assert not memory.blocked_context_change(extra, line, "라우터 Hub 통신, 허브 향기")
        assert memory.uncertain_occurrences(extra, [line])
        assert memory.patterns(cfg)[0].cues == {"네트워크"}
        assert "라우터" not in memory._review_path(cfg).read_text()
        encoder.encode.assert_called_once()
        cfg.correction_memory.semantic_context = False
        assert await resolve_contexts(cfg, manager, extra, [line]) == rules


@pytest.mark.asyncio
async def test_do_not_load_for_scope_direct_rejections_or_unqualified_evidence() -> None:
    with isolated() as cfg:
        _network(cfg)
        texts = [
            "허브 통신",
            "광통신 허브 연결?",
            "네트워크 허브 점검",
            "허브 말고 다른 연결 장치",
            "통신 허브 허브 장비",
        ]
        _, rules = memory.correction_plan(cfg, "new", [texts])
        manager = MagicMock()
        assert await resolve_contexts(cfg, manager, rules, texts) == rules
        changes: list[dict[str, Any]] = [
            dict(automatic=False),
            dict(scope="별도"),
            dict(status="disabled"),
            dict(keep_cues=frozenset(["광통신"])),
            dict(cues=frozenset()),
        ]
        for change in changes:
            restricted = [replace(rules[0], **change)]
            await resolve_contexts(cfg, manager, restricted, ["광통신 허브 연결"])
        cfg.correction_memory.semantic_context = False
        await resolve_contexts(cfg, manager, rules, ["광통신 허브 연결"])
        cfg.correction_memory.semantic_context = True
        cfg.embedding.model_name = "other"
        await resolve_contexts(cfg, manager, rules, ["광통신 허브 연결"])
        manager.acquire.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [0.1, float("nan"), float("inf"), 1.0])
async def test_bad_scores_and_competing_keep_evidence_abstain(
    monkeypatch: pytest.MonkeyPatch, score: float
) -> None:
    with isolated() as cfg:
        _network(cfg)
        line = "광통신 허브 연결"
        _, rules = memory.correction_plan(cfg, "new", [[line]])
        if score == 1:
            rules = [replace(rules[0], keep_cues=frozenset(["정원"]))]
        monkeypatch.setattr("core.spelling_semantics.load_cached", lambda _: _encoder(score))
        manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
        result = await resolve_contexts(cfg, manager, rules, [line])
        assert result == rules
        assert set(memory.uncertain_occurrences(result, [line])) == {"0"}


@pytest.mark.asyncio
async def test_missing_cache_keeps_prompt_but_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with isolated() as cfg:
        _network(cfg)
        line = "광통신 허브 연결"
        _, rules = memory.correction_plan(cfg, "new", [[line]])
        manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
        monkeypatch.setattr("core.spelling_semantics.load_cached", MagicMock(side_effect=OSError))
        assert await resolve_contexts(cfg, manager, rules, [line]) == rules

        @asynccontextmanager
        async def cancel(*args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError
            yield

        with pytest.raises(asyncio.CancelledError):
            await resolve_contexts(cfg, MagicMock(acquire=cancel), rules, [line])


@pytest.mark.asyncio
async def test_embedding_lease_ends_before_llm_and_automatic_change_has_audit() -> None:
    with isolated() as cfg:
        _network(cfg)
        line = "광통신 허브 연결"
        order = []
        llm = _RecordingBackend(lambda _: f"[1] {line}")

        @asynccontextmanager
        async def acquire(name: str, *args: Any, **kwargs: Any) -> Any:
            order.append(name)
            try:
                yield _encoder() if name == "e5" else llm
            finally:
                order.append("end")

        worker = Corrector(cfg, MagicMock(acquire=acquire))
        out = await worker.correct(_make_merged([line]), meeting_id="next")
        assert out.utterances[0].text == "광통신 Hub 연결"
        assert order == ["e5", "end", "exaone", "end"]
        assert "0" in out.spelling_audit and not out.context_checks
