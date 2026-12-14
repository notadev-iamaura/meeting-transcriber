"""의미가 달라질 수 있는 교정을 보류하고 발화별 원음 검수 결과를 확인한다."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Any

from core.vocabulary_suggestions import suggest_vocabulary_edits

_FACT = re.compile(
    r"(?:이번|다음|지난|다다음)\s*(?:주|달|분기|해)|[월화수목금토일]요일|"
    r"어제|오늘|내일|모레|금일|익일|오전|오후|올해|내년|작년|"
    r"(?<=\d)\s*(?:개월|시간|분기|만원|억원|일|주|월|년|시|분|초|원|명|건|개)|"
    r"불가능|불가|가능|미정|보류|취소|철회|거절|반려|거부|연기|금지|중단|실패|성공|"
    r"(?:미|비|불|무)?(?:확정|승인|완료|해결|확인|처리|결정|동의|지원|허용|적용|진행)|"
    r"아니|아닙|아닌|못(?=\s|했|하|합|한|할|해|되|됩)"
)
_QUESTION = re.compile(r"[?？]|(?:까요|나요|습니까|인가요|는지요|할래요|할까)[.!。\s]*$")
_UNCLEAR = re.compile(r"불명확|잘\s*안\s*들[리림]|청취\s*불가|음성\s*불명|inaudible|\?{2,}", re.I)
_REASONS = {
    "numeric_changed": "교정 중 숫자가 달라졌어요.",
    "negation_changed": "긍정과 부정이 바뀔 수 있어요.",
    "semantic_review_hold": "날짜나 결정의 의미가 달라질 수 있어요.",
}


def facts_changed(before: str, after: str) -> bool:
    """단순 띄어쓰기를 제외하고 날짜·상태·질문 여부를 대조한다."""

    def signature(text: str) -> tuple[list[str], bool]:
        text = unicodedata.normalize("NFC", text)
        return [re.sub(r"\s+", "", s) for s in _FACT.findall(text)], bool(_QUESTION.search(text))

    return signature(before) != signature(after)


def _proof(index: int, row: dict[str, Any]) -> str:
    """원문·시각·화자·최종 표기가 모두 같을 때만 검수 상태를 유지한다."""
    return hashlib.sha256(
        json.dumps([index, row], sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()


def application_proof(before: str, after: str) -> dict[str, str]:
    """동일 발화의 자동 적용 직전과 직후를 본문 복제 없이 비교할 때 사용한다."""
    return {
        k: hashlib.sha256(v.encode()).hexdigest()
        for k, v in (("before", before), ("after", after))
    }


def review_for(source: dict[str, Any], index: int) -> dict[str, Any]:
    """이전 버전의 검수는 다른 발화에 적용하지 않는다."""
    reviews = source.get("listening_reviews")
    record = reviews.get(str(index)) if isinstance(reviews, dict) else None
    if isinstance(record, dict) and record.get("proof") == _proof(
        index, source["utterances"][index]
    ):
        return record
    return {}


def mark_reviewed(source: dict[str, Any], index: int, before: str) -> None:
    """사용자가 원음을 들었다고 명시한 경우에만 현재 발화와 검수 결과를 연결한다."""
    from core.correction_memory import _digest

    row = source["utterances"][index]
    text = row["text"]
    if before == text and review_for(source, index):
        return
    original = row.get("original_text", before)
    outcome = "confirmed" if text == before else "reverted" if text == original else "corrected"
    rejected = {
        _digest(edit.alias.casefold()): _digest(edit.alias, edit.term)
        for edit in suggest_vocabulary_edits(original, before)
        if edit.term not in text and edit.alias in text
    }
    record: dict[str, Any] = {
        "proof": _proof(index, row),
        "outcome": outcome,
        "rejected": rejected,
    }
    audit = source.get("spelling_audit", {}).get(str(index))
    if audit and audit.get("after") == hashlib.sha256(before.encode()).hexdigest():
        truth = hashlib.sha256(text.encode()).hexdigest()
        record["impact"] = (
            "improved"
            if truth == audit["after"]
            else "regressed"
            if truth == audit["before"]
            else "neither"
        )
    source.setdefault("listening_reviews", {})[str(index)] = record
    failures = source.get("correction_failures", [])
    if isinstance(failures, list) and len(failures) == source.get("total_failed"):
        source["correction_failures"] = [
            f for f in failures if not isinstance(f, dict) or f.get("index") != index
        ]
        source["total_failed"] = len(source["correction_failures"])


def listening_requests(
    source: dict[str, Any],
    discrepancies: dict[int, int],
    segments: list[dict[str, Any]],
    threshold: float,
) -> dict[int, str]:
    """독립된 의심 근거가 있을 때만 요청한다. 신뢰도 미제공을 낮은 신뢰도로 보지 않는다."""
    from core.correction_memory import _digest

    failures = {
        f["index"]: f.get("reason")
        for f in source.get("correction_failures", [])
        if isinstance(f, dict) and type(f.get("index")) is int
    }
    weak = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        start, end, score = seg.get("start"), seg.get("end"), seg.get("avg_logprob")
        if (
            isinstance(start, (int, float))
            and isinstance(end, (int, float))
            and isinstance(score, (int, float))
            and all(math.isfinite(x) and not isinstance(x, bool) for x in (start, end, score))
            and score < threshold
            and 0 <= start < end
        ):
            weak.append((start, end))
    weak.sort()
    result: dict[int, str] = {}
    pos = 0
    for i, row in sorted(
        enumerate(source["utterances"]), key=lambda pair: pair[1].get("start", 0)
    ):
        start, end = row.get("start", 0), row.get("end", 0)
        text = row.get("text", "")
        if not text.strip() or not 0 <= start < end or review_for(source, i):
            continue
        while pos < len(weak) and weak[pos][1] <= start:
            pos += 1
        reason = failures.get(i)
        if reason in _REASONS:
            result[i] = _REASONS[reason]
        elif i in discrepancies:
            result[i] = "두 녹음에서 숫자가 다르게 들려요."
        elif reason and reason not in ("backend_failure", "missing_number"):
            result[i] = "자동 교정 결과와 원문이 크게 달라요."
        elif _UNCLEAR.search(text):
            result[i] = "소리가 불분명하다는 표시가 있어요."
        elif pos < len(weak) and weak[pos][0] < end:
            result[i] = "음성 인식 신뢰도가 낮은 구간이에요."
        elif str(i) in source.get("spelling_audit", {}):
            result[i] = "전에 확인한 표기를 자동으로 적용했어요."
        elif str(i) in source.get("repeat_checks", {}) and source["repeat_checks"][
            str(i)
        ] == _digest(row.get("original_text", text)):
            result[i] = "이전 회의에서 듣고 고친 표현이 다시 나왔어요."
        elif row.get("original_text") and row["original_text"] != text:
            from steps.corrector import _negation_signature, _numeric_signature

            raw = row["original_text"]
            if (
                facts_changed(raw, text)
                or _numeric_signature(raw) != _numeric_signature(text)
                or _negation_signature(raw) != _negation_signature(text)
            ):
                result[i] = "원문과 교정문의 숫자나 의미가 달라요."
            elif suggest_vocabulary_edits(raw, text):
                result[i] = "용어 표기가 바뀌었어요."
    return result
