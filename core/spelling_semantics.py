"""현재 승인된 표기의 낯선 문맥만 설치된 로컬 임베딩으로 대조한다."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, replace
from typing import Any

from config import AppConfig, CorrectionMemoryConfig, EmbeddingConfig
from core.correction_memory import Pattern, _clause_key, _eligible, _word
from core.model_manager import ModelLoadManager, NativeCleanupPendingError, await_native_inference
from core.spelling_context import allows_context, context_words, local_clause

logger = logging.getLogger(__name__)

# 실제 회의나 평가 쌍을 읽지 않고 한국어 문구에 공통된 성분을 추정한다.
# 단어와 짧은 어구를 같은 수로 고정한다. 변경하면 별도 개발 대조군으로 재보정한다.
BACKGROUND = (
    "하늘",
    "바람",
    "사과",
    "신발",
    "달력",
    "우산",
    "라디오",
    "주차장",
    "치약",
    "수건",
    "소나기",
    "연필",
    "나이테",
    "기념일",
    "벽지",
    "전화기",
    "모래시계",
    "소풍",
    "도시락",
    "간판",
    "쿠키",
    "거울",
    "장갑",
    "지도",
    "아침 산책",
    "약속 장소",
    "사진 촬영",
    "동네 공원",
    "낮은 언덕",
    "가족 모임",
    "저녁 식사",
    "버스 정류장",
    "계절 변화",
    "학교 친구",
    "종이 상자",
    "오래된 시계",
    "우체국 소포",
    "나무 의자",
    "목욕 용품",
    "편지 봉투",
    "햇빛 가리개",
    "실내 장식",
    "여름 방학",
    "주말 나들이",
    "박물관 관람",
    "거리 풍경",
    "장난감 가게",
    "분실물 보관",
)


def centered_vectors(vectors: Any, background: Any) -> Any:
    """배경 평균을 빼고 재정규화한다. 방향이 사라지면 추가 승인 근거로 쓰지 않는다."""
    import numpy as np

    centered = np.asarray(vectors) - np.mean(background, axis=0)
    lengths = np.linalg.norm(centered, axis=1, keepdims=True)
    return np.divide(
        centered,
        lengths,
        out=np.zeros_like(centered),
        where=lengths > np.finfo(centered.dtype).eps,
    )


@dataclass(frozen=True)
class _Comparison:
    """다른 표기나 다른 절의 단서를 섞지 않는 비교 단위."""

    key: str
    clause: str
    positive: frozenset[str]
    negative: frozenset[str]
    words: frozenset[str]


def _pending(rules: list[Pattern], texts: list[str]) -> list[_Comparison]:
    """활성·자동·범위 미지정이며 단서가 반복된 표기만 추가 판단한다."""
    requests: dict[_Comparison, None] = {}
    for rule in rules:
        if (
            rule.status != "active"
            or not rule.automatic
            or rule.scope
            or not rule.cues
            or rule.cues & rule.keep_cues
        ):
            continue
        word = _word(rule.alias)
        for text in texts:
            for hit in word.finditer(text):
                if hit[0] != rule.alias or _eligible(rule, text, hit.start()):
                    continue
                if not allows_context(
                    rule.alias, rule.term, text, hit.start(), lookup=True, keep_cues=rule.keep_cues
                ):
                    continue
                clause = local_clause(text, hit.start())
                if len(word.findall(clause)) != 1 or text.rstrip().endswith(("?", "？")):
                    continue
                words = context_words(clause, rule.alias, rule.term, for_similarity=True)
                # 개발 대조군은 서로 다른 두 내용어의 조합이다. 한 단어만 남으면
                # 동작이나 대상이 생략돼 다른 뜻을 구분하기 어려우므로 확인을 요청한다.
                if len(words) >= 2:
                    key = _clause_key(rule, text, hit.start())
                    requests[_Comparison(rule.key, key, rule.cues, rule.keep_cues, words)] = None
    return list(requests)


def load_cached(config: AppConfig) -> Any:
    """최초 다운로드를 일으키지 않는다. 보정 중 사용한 CPU 모델은 LLM보다 먼저 내린다."""
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(config.embedding.model_name, device="cpu", local_files_only=True)


def _resolve(model: Any, config: AppConfig, requests: list[_Comparison]) -> dict[str, set[str]]:
    """표기 자체를 제외한 두 문맥을 대칭 비교한다. 원문 유지에 가까워도 보류한다."""
    groups = list(
        dict.fromkeys(
            words for row in requests for words in (row.positive, row.negative, row.words) if words
        )
    )
    # E5의 대칭 유사도 규약에 따라 양쪽 모두 query 접두사를 사용한다.
    texts = [config.embedding.query_prefix + " ".join(sorted(words)) for words in groups]
    threshold = config.correction_memory.semantic_min_similarity
    extra = config.correction_memory.semantic_centered_min_similarity
    # 직접 조정한 임곗값을 다른 기준으로 우회하지 않는다.
    if threshold != CorrectionMemoryConfig().semantic_min_similarity:
        extra = None
    if extra is not None:
        texts.extend(config.embedding.query_prefix + word for word in BACKGROUND)
    vectors = model.encode(
        texts,
        batch_size=config.embedding.batch_size,
        normalize_embeddings=True,
        show_progress_bar=False,
    )
    if len(vectors) != len(texts):
        raise ValueError("문맥 임베딩 개수 불일치")
    current = vectors[: len(groups)]
    by_words = dict(zip(groups, current, strict=True))
    relative = {}
    if extra is not None:
        centered = centered_vectors(current, vectors[len(groups) :])
        relative = dict(zip(groups, centered, strict=True))

    def similar(left: frozenset[str], right: frozenset[str]) -> bool | None:
        """비정상 값은 원문 유지와 교정 양쪽 모두에서 자동 판정을 막는다."""
        score = float(by_words[left] @ by_words[right])
        if not math.isfinite(score):
            return None
        if score >= threshold:
            return True
        if extra is None:
            return False
        residual = float(relative[left] @ relative[right])
        return residual >= extra if math.isfinite(residual) else None

    allowed: dict[str, set[str]] = {}
    for row in requests:
        if not similar(row.words, row.positive):
            continue
        if row.negative and similar(row.words, row.negative) is not False:
            continue
        allowed.setdefault(row.key, set()).add(row.clause)
    return allowed


async def resolve_contexts(
    config: AppConfig, manager: ModelLoadManager, rules: list[Pattern], texts: list[str]
) -> list[Pattern]:
    """이번 교정에 한정해 판정한다. 단서가 모자라거나 추론이 불가능하면 원음 확인을 유지한다."""
    # 재시도나 설정 변경 시 이전 실행에서 얻은 임시 판정은 가져오지 않는다.
    rules = [
        replace(rule, semantic_contexts=frozenset()) if rule.semantic_contexts else rule
        for rule in rules
    ]
    defaults = EmbeddingConfig()
    if (
        not config.correction_memory.enabled
        or not config.correction_memory.semantic_context
        or config.embedding.model_name != defaults.model_name
        or config.embedding.query_prefix != defaults.query_prefix
    ):
        return rules
    requests = await asyncio.to_thread(_pending, rules, texts)
    if not requests:
        return rules
    try:
        async with manager.acquire(
            "e5", lambda: load_cached(config), reuse_key="correction-context-cpu"
        ) as model:
            if not callable(getattr(model, "encode", None)):
                return rules
            allowed = await await_native_inference(_resolve, model, config, requests)
    except NativeCleanupPendingError:
        raise
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        logger.warning(f"표기 문맥 대조를 생략하고 원음 확인 유지 ({type(exc).__name__})")
        return rules
    return [
        replace(rule, semantic_contexts=frozenset(allowed[rule.key]))
        if rule.key in allowed
        else rule
        for rule in rules
    ]
