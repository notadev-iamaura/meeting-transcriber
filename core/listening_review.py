"""의미가 달라질 수 있는 교정을 보류하고 발화별 원음 검수 결과를 확인한다."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from config import AppConfig

from core.decision_facts import protected_facts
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
    "semantic_review_hold": "이름·담당·날짜나 결정의 의미가 달라질 수 있어요.",
    "context_review_hold": "이전에 확인한 표기와 쓰인 문맥이 다를 수 있어요.",
    "verbatim_review_hold": "가리키는 대상이나 단위, 실제로 말한 표현이 달라질 수 있어요.",
}


def facts_changed(before: str, after: str) -> bool:
    """단순 띄어쓰기를 제외하고 날짜·상태·질문 여부를 대조한다."""

    def signature(text: str) -> tuple[list[str], bool]:
        text = unicodedata.normalize("NFC", text)
        return [re.sub(r"\s+", "", s) for s in _FACT.findall(text)], bool(_QUESTION.search(text))

    return signature(before) != signature(after) or protected_facts(
        unicodedata.normalize("NFC", before)
    ) != protected_facts(unicodedata.normalize("NFC", after))


def _proof(index: int, row: dict[str, Any]) -> str:
    """원문·시각·화자·최종 표기가 모두 같을 때만 검수 상태를 유지한다."""
    return hashlib.sha256(
        json.dumps([index, row], sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()


def application_proof(before: str, after: str) -> dict[str, str]:
    """동일 발화의 자동 적용 직전과 직후를 본문 복제 없이 비교할 때 사용한다."""
    from core.correction_memory import _digest

    result = {
        k: hashlib.sha256(v.encode()).hexdigest()
        for k, v in (("before", before), ("after", after))
    }
    changes = suggest_vocabulary_edits(before, after)
    if len(changes) == 1:
        edit = changes[0]
        result["pair"] = _digest(edit.alias, edit.term)
        result["alias"] = _digest(edit.alias.casefold())
    return result


def review_for(source: dict[str, Any], index: int) -> dict[str, Any]:
    """이전 버전의 검수는 다른 발화에 적용하지 않는다."""
    reviews = source.get("listening_reviews")
    record = reviews.get(str(index)) if isinstance(reviews, dict) else None
    if isinstance(record, dict) and record.get("proof") == _proof(
        index, source["utterances"][index]
    ):
        return record
    return {}


def held_candidates(source: dict[str, Any]) -> dict[int, str]:
    """원문과 시각, 화자가 그대로 남아 있을 때만 폐기한 모델 제안을 보여 준다."""
    from steps.corrector import _DISPLAY_REASONS, correction_source_sha256
    from steps.merger import MergedUtterance

    result = {}
    rows = source.get("utterances", [])
    for failure in source.get("correction_failures", []):
        if not isinstance(failure, dict) or failure.get("reason") not in _DISPLAY_REASONS:
            continue
        i, candidate = failure.get("index"), failure.get("candidate")
        if type(i) is not int or not 0 <= i < len(rows) or not isinstance(candidate, str):
            continue
        row = rows[i]
        if (
            not {"text", "speaker", "start", "end"}.issubset(row)
            or review_for(source, i)
            or row.get("text") != row.get("original_text")
        ):
            continue
        original = MergedUtterance(row["text"], row["speaker"], row["start"], row["end"])
        if correction_source_sha256(original) == failure.get("source_sha256"):
            result[i] = candidate.strip()
    return result


def decision_warnings(
    config: AppConfig, meeting_id: str, source: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """저장된 회의록은 변경하지 않고 현재 발화와 원음 검수 상태를 다시 확인한다."""
    from config import AppConfig
    from core.decision_facts import decision_stage, uncertain_decision
    from core.io_utils import read_text_no_follow
    from core.mic_echo_review import find_mic_echo_review
    from core.search_revision import checkpoint_dir, read_source
    from steps.merger import MergedUtterance

    if not isinstance(config, AppConfig):
        return []
    try:
        if source is None:
            _, source = read_source(config, meeting_id)
        split = source.get("separate_mic_track") is True or bool(source.get("mic_retry_id"))
        try:
            raw = json.loads(
                read_text_no_follow(checkpoint_dir(config, meeting_id) / "transcribe.json")
            )
            segments = raw.get("segments") if isinstance(raw, dict) else None
            split = split or (isinstance(raw, dict) and raw.get("separate_mic_track") is True)
        except (OSError, ValueError):
            segments = None
        discrepancies = {}
        if split:
            rows = [
                MergedUtterance(u["text"], u.get("speaker", "UNKNOWN"), u["start"], u["end"])
                for u in source["utterances"]
            ]
            discrepancies = find_mic_echo_review(rows).number_disagreements
        requests = listening_requests(
            source,
            discrepancies,
            segments if isinstance(segments, list) else [],
            config.correction_memory.review_logprob,
        )
        result = []
        for i, row in enumerate(source["utterances"]):
            text = row["text"]
            reason = requests.get(i)
            if uncertain_decision(text):
                reason = ((reason + " ") if reason else "") + "조건이나 잠정 표현이 포함돼 있어요."
            elif not decision_stage(text) and not re.search(
                r"담당|승인|결정|확정|합의|취소|철회|완료|보류", text
            ):
                continue
            if reason:
                result.append(
                    {
                        "index": i,
                        "start": row.get("start"),
                        "end": row.get("end"),
                        "speaker": row.get("speaker"),
                        "text": text,
                        "reason": reason,
                    }
                )
        return result
    except (ValueError, OSError, KeyError, TypeError):
        return []


def mark_reviewed(
    source: dict[str, Any], index: int, before: str, elapsed_ms: int | None = None
) -> None:
    """사용자가 원음을 들었다고 명시한 경우에만 현재 발화와 검수 결과를 연결한다."""
    from core.correction_memory import _PARTICLES, _TOKEN, _digest, _pairs, _word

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
    # 원음 확인을 요청한 표기 쌍과 같은 문장에만 연결한다. 모델 출력은 단서로 승격하지 않는다.
    requested = source.get("context_checks", {}).get(str(index), {})
    if (
        requested
        and before == original
        and source.get("repeat_checks", {}).get(str(index)) == _digest(original)
        and str(index) not in source.get("spelling_audit", {})
        and not any(
            isinstance(f, dict) and f.get("index") == index
            for f in source.get("correction_failures", [])
        )
    ):
        if outcome == "confirmed":
            record["kept"] = requested
        elif outcome == "corrected" and len(edits := list(_pairs(row))) == 1:
            alias, term = edits[0]
            if requested.get(_digest(alias.casefold())) == _digest(alias, term) and _word(
                alias
            ).subn(term, original) == (text, 1):
                record["context_pair"] = _digest(alias, term)
    # 검수 직전과 정답에서 빈도가 달라진 단어의 지문만 남긴다. 나중에 등록한 용어도 대조 가능하다.
    if before != text:
        from collections import Counter

        def tokens(value: str) -> Counter[str]:
            counts: Counter[str] = Counter()
            words = list(_TOKEN.finditer(value))
            for j, word in enumerate(words):
                for end in words[j : j + 3]:
                    raw = value[word.start() : end.end()]
                    if len(raw) <= 38:
                        counts.update(
                            {
                                raw,
                                *(
                                    raw.removesuffix(s)
                                    for s in _PARTICLES.split("|")
                                    if raw.endswith(s)
                                ),
                            }
                        )
            return counts

        shown, confirmed = tokens(before), tokens(text)
        record["changed_terms"] = sorted(_digest(k) for k, n in confirmed.items() if shown[k] != n)
    else:
        record["changed_terms"] = []
    if elapsed_ms is not None:
        record["elapsed_ms"] = elapsed_ms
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
        if audit.get("pair") and audit.get("alias"):
            record["automatic_pair"] = audit["pair"]
            if record["impact"] == "regressed":
                rejected[audit["alias"]] = audit["pair"]
    source.setdefault("listening_reviews", {})[str(index)] = record
    failures = source.get("correction_failures", [])
    if isinstance(failures, list) and len(failures) == source.get("total_failed"):
        source["correction_failures"] = [
            f for f in failures if not isinstance(f, dict) or f.get("index") != index
        ]
        source["total_failed"] = len(source["correction_failures"])


REPEAT_PROMPT = "이전 회의에서 듣고 고친 표현이 다시 나왔어요."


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
    # 같은 구간의 숫자가 다르면 어느 채널이 맞는지 알 수 없다. 양쪽을 각각 확인한다.
    conflicting = set(discrepancies) | set(discrepancies.values())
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
        elif i in conflicting:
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
            result[i] = (
                "전에 고친 표현이 다른 뜻인지 확인해 주세요."
                if str(i) in source.get("context_checks", {})
                else REPEAT_PROMPT
            )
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
