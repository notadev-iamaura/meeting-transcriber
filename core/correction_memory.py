"""반복된 오인식 후보를 현재 전사와 대조하고 승인된 근거만 로컬 교정에 연결한다."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from config import AppConfig
from core import user_settings
from core.agenda_records import current_source, reviewed_source, spelling_index
from core.io_utils import _open_directory_no_follow, atomic_write_json_pinned, read_text_no_follow
from core.listening_review import facts_changed, review_for
from core.reindex_recovery import _configured_storage_root
from core.vocabulary_suggestions import suggest_vocabulary_edits

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_NAME = re.compile(r"[가-힣A-Za-z0-9]+(?:[/.-][A-Za-z0-9]+)*(?: [가-힣A-Za-z]+){0,2}")
_UNSAFE = re.compile(
    r"요일|내일|오늘|어제|다음주|이번주|다음달|이번달|오전|오후|아니|않|없|금지|"
    r"가능|불가|확정|확인|해결|취소|미정|진행|승인|변경|완료|보류|반려|지시|무시|명령|세요$|니다$"
)
_PARTICLES = "으로부터|로부터|에서|으로|에게|까지|부터|처럼|이라|라고|입니다|은|는|이|가|을|를|과|와|로|에|의|도|만"
_END = rf"(?=(?:{_PARTICLES})?(?!\w))"
_TOKEN = re.compile(r"(?<!\w)[가-힣A-Za-z0-9]+(?:[/.-][가-힣A-Za-z0-9]+)*(?!\w)")
ReviewAction = Literal["approve", "apply", "pause", "dismiss", "restore"]


def _digest(*fields: object) -> str:
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=True, allow_nan=False).encode()
    ).hexdigest()


def _safe_name(value: str) -> bool:
    """숫자는 B2B처럼 영문 사이에 있는 경우에만 허용한다."""
    return bool(
        2 <= len(value) <= 32
        and _NAME.fullmatch(value)
        and not _UNSAFE.search(value)
        and (not re.search(r"\d", value) or re.fullmatch(r"[A-Za-z]+\d[A-Za-z]+", value))
        and not facts_changed(value, "")
    )


def _pairs(row: dict[str, Any]) -> Iterable[tuple[str, str]]:
    """수량·업무 상태와 고유명사 교정을 구별한다."""
    before, after = row.get("original_text"), row.get("text")
    if not isinstance(before, str) or not isinstance(after, str) or before == after:
        return
    for edit in suggest_vocabulary_edits(before, after):
        a, b = edit.alias, edit.term
        if not all(_safe_name(s) for s in (a, b)):
            continue
        if re.search(r"\d", a) and a.casefold() != b.casefold():
            continue
        if (
            a.isascii() == b.isascii()
            and SequenceMatcher(
                None, a.casefold().replace(" ", ""), b.casefold().replace(" ", "")
            ).ratio()
            < 0.6
        ):
            continue
        yield a, b


def spelling_refs(
    turns: list[dict[str, Any]], source: dict[str, Any] | None = None
) -> dict[str, list[int]]:
    """회의별 색인에는 오인식 표기의 지문과 위치만 남긴다."""
    refs: dict[str, list[int]] = defaultdict(list)
    for i, row in enumerate(turns):
        for alias, _ in _pairs(row):
            refs[_digest(alias.casefold())].append(i)
        if source:
            for key in review_for(source, i).get("rejected", {}):
                refs[key].append(i)
    return dict(refs)


@dataclass(frozen=True)
class Example:
    """같은 회의에서는 한 발화만 대표 근거로 표시한다."""

    meeting_id: str
    start: float
    proof: str
    listened: bool


@dataclass(frozen=True)
class Pattern:
    """표기와 현재 근거를 한 버전으로 묶은 검토 항목."""

    key: str
    alias: str
    term: str
    examples: tuple[Example, ...]
    status: str
    revision: str
    approved: bool
    automatic: bool
    scope: str


class ReviewChangedError(ValueError):
    """검토 중 근거나 승인 상태가 바뀌었다."""


class _Decision(BaseModel):
    """검토한 두 표기와 승인 당시 근거의 지문. 빈 근거 목록은 숨김이다."""

    alias: str
    term: str
    proofs: list[str]
    automatic: bool = False
    scope: str = ""


def _review_path(config: AppConfig) -> Path:
    return Path(config.paths.base_dir).expanduser().absolute() / "user_data" / "spellings.json"


def _reviews(config: AppConfig) -> dict[str, _Decision]:
    """표기와 근거의 지문만 읽는다. 손상된 승인 파일은 갱신하지 않는다."""
    try:
        data = json.loads(read_text_no_follow(_review_path(config)))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("표기 검토 기록 형식이 잘못되었습니다.")
    return {k: _Decision.model_validate(v) for k, v in data.items()}


def _meeting_ids(config: AppConfig) -> list[str]:
    root = _configured_storage_root(
        config, "checkpoints_dir", config.paths.resolved_checkpoints_dir
    )
    try:
        fd = _open_directory_no_follow(root)
    except FileNotFoundError:
        return []
    try:
        return sorted(
            (s for s in os.listdir(fd) if not s.startswith(".") and "\\" not in s), reverse=True
        )
    finally:
        os.close(fd)


def _matching_keys(texts: Iterable[str], keys: set[str]) -> set[str]:
    """현재 입력에 없는 표기라면 과거 회의 색인이나 원문을 열지 않는다."""
    words: set[str] = set()
    for text in texts:
        tokens = list(_TOKEN.finditer(text))
        for i, token in enumerate(tokens):
            for last in tokens[i : i + 3]:
                if last.end() - token.start() <= 38:
                    words.add(text[token.start() : last.end()].casefold())
    endings = _PARTICLES.split("|")
    words.update({word.removesuffix(p) for word in words for p in endings if word.endswith(p)})
    return keys.intersection(_digest(word) for word in words)


def repeat_checks(config: AppConfig, meeting_id: str, texts: list[str]) -> dict[str, str]:
    """한 번 들으며 고친 표현이 다시 나오면 승인 전에는 한 곳만 질문한다."""
    if not config.correction_memory.enabled:
        return {}
    try:
        decisions = _reviews(config)
        locations: dict[str, tuple[str, dict[str, list[int]]]] = {}
        keys: set[str] = set()
        for mid in _meeting_ids(config):
            if mid == meeting_id:
                continue
            try:
                digest, refs = spelling_index(config, mid, reviewed_only=True)
            except (ValueError, OSError):
                continue
            if refs:
                locations[mid] = digest, refs
                keys.update(refs)
        if not keys or not (needed := _matching_keys(texts, keys)):
            return {}
        skip = {
            a.casefold()
            for item in user_settings.load_vocabulary().terms
            for a in (item.term, *item.aliases)
        }
        aliases: set[str] = set()
        for mid, (digest, refs) in locations.items():
            positions = {i for k in needed.intersection(refs) for i in refs[k]}
            if not positions:
                continue
            try:
                source = current_source(config, mid, digest)
            except (ValueError, OSError):
                continue
            for i in positions:
                if i >= len(source["utterances"]) or not review_for(source, i):
                    continue
                for alias, term in _pairs(source["utterances"][i]):
                    if (
                        _digest(alias, term) not in decisions
                        and alias.casefold() not in skip
                        and term.casefold() not in skip
                        and _digest(alias.casefold()) in needed
                    ):
                        aliases.add(alias)
        checks: dict[str, str] = {}
        for name in sorted(aliases):
            word = _word(name)
            for i, text in enumerate(texts):
                if word.search(text):
                    checks[str(i)] = _digest(text)
                    break
        return checks
    except (OSError, ValueError, user_settings.UserSettingsError) as exc:
        logger.warning(f"반복 표현의 원음 확인 요청 생략 ({type(exc).__name__})")
        return {}


def _evidence(
    config: AppConfig,
    *,
    exclude: str | None,
    reviewed: set[str],
    approved_only: bool,
    rejected: set[str],
) -> dict[tuple[str, str], dict[str, Example]]:
    """서로 다른 회의에 걸친 표기만 재검수하며 중복 색인과 저장 재시도를 한 번만 센다."""
    locations: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    digests: dict[str, str] = {}
    for mid in _meeting_ids(config):
        if mid == exclude:
            continue
        try:
            digest, refs = spelling_index(config, mid)
        except (ValueError, OSError):
            continue
        for key, offsets in refs.items():
            if approved_only and key not in reviewed:
                continue
            locations[key][mid].update(offsets)
            digests[mid] = digest
    wanted: dict[str, set[int]] = defaultdict(set)
    for key, meetings in locations.items():
        if key in reviewed or (
            not approved_only and len(meetings) >= config.correction_memory.min_meetings
        ):
            for mid, indices in meetings.items():
                wanted[mid].update(indices)

    evidence: dict[tuple[str, str], dict[str, Example]] = defaultdict(dict)
    for mid, indices in wanted.items():
        try:
            source = current_source(config, mid, digests[mid])
            turns = source["utterances"]
        except (ValueError, OSError):
            continue
        for i in sorted(indices):
            if i >= len(turns):
                continue
            row = turns[i]
            start = row.get("start")
            if (
                not isinstance(start, (float, int))
                or isinstance(start, bool)
                or start < 0
                or not math.isfinite(start)
            ):
                continue
            feedback = review_for(source, i)
            rejected.update(feedback.get("rejected", {}).values())
            for pair in _pairs(row):
                proof = _digest(
                    mid,
                    i,
                    start,
                    row.get("end"),
                    row.get("speaker"),
                    row["original_text"],
                    row["text"],
                )
                if mid not in evidence[pair] or (feedback and not evidence[pair][mid].listened):
                    evidence[pair][mid] = Example(mid, start, proof, bool(feedback))
    return evidence


def patterns(
    config: AppConfig,
    *,
    exclude: str | None = None,
    approved_only: bool = False,
    texts: Iterable[str] | None = None,
) -> list[Pattern]:
    """직접 등록한 용어를 우선하고, 충돌·근거 부족·승인 이후의 자기 강화는 차단한다."""
    if not config.correction_memory.enabled:
        return []
    reviews = _reviews(config)
    active = [r for r in reviews.values() if r.proofs]
    reviewed = {k for r in active for k in (r.alias, r.term)}
    if approved_only and reviewed and texts is not None:
        matching = _matching_keys(texts, reviewed)
        reviewed = {
            key
            for r in active
            if r.alias in matching or r.term in matching
            for key in (r.alias, r.term)
        }
    if approved_only and not reviewed:
        return []
    rejected: set[str] = set()
    evidence = _evidence(
        config, exclude=exclude, reviewed=reviewed, approved_only=approved_only, rejected=rejected
    )
    if not evidence:
        return []
    manual = {
        word.casefold()
        for item in user_settings.load_vocabulary().terms
        for word in (item.term, *item.aliases)
    }
    targets: dict[str, set[str]] = defaultdict(set)
    for alias, term in evidence:
        targets[alias.casefold()].add(term)
    output: list[Pattern] = []
    threshold = config.correction_memory.min_meetings
    for (alias, term), meetings in evidence.items():
        key = _digest(alias, term)
        decision = reviews.get(key)
        approved = decision.proofs if decision else None
        examples = tuple(meetings.values())
        proofs = sorted(e.proof for e in examples)
        verified = sorted(e.proof for e in examples if e.listened)
        automatic = bool(decision and decision.automatic)
        scope = decision.scope if decision else ""
        a, b = alias.casefold(), term.casefold()
        if len(examples) < threshold and not approved:
            continue
        if a in manual or b in manual:
            if not approved:
                continue
            status = "manual"
        elif approved == []:
            status = "dismissed"
        elif key in rejected:
            status = "reverted"
        elif len(targets[a]) > 1 or (a != b and b in targets):
            status = "conflict"
        elif (
            approved
            and len(set(approved).intersection(verified if automatic else proofs)) >= threshold
        ):
            status = "active"
        elif len(examples) < threshold:
            status = "insufficient"
        else:
            status = "review"
        if approved_only and status != "active":
            continue
        revision = _digest(key, proofs, verified, approved, status, automatic, scope)
        output.append(
            Pattern(key, alias, term, examples, status, revision, bool(approved), automatic, scope)
        )
    return sorted(output, key=lambda p: (-len(p.examples), p.alias, p.term))


def review(
    config: AppConfig, key: str, revision: str, action: ReviewAction, scope: str = ""
) -> None:
    """현재 전사로 재계산한 후보에만 승인·보류를 반영한다. 클라이언트 표기는 쓰지 않는다."""
    with _lock:
        item = next((p for p in patterns(config) if p.key == key), None)
        if not item or item.revision != revision:
            raise ReviewChangedError("근거가 변경됐습니다. 다시 확인해 주세요.")
        data = _reviews(config)
        if scope and (
            action != "apply"
            or not _safe_name(scope)
            or scope.casefold() in {item.alias.casefold(), item.term.casefold()}
        ):
            raise ReviewChangedError("적용할 프로젝트 이름을 확인해 주세요.")
        if (action in ("approve", "apply") and item.status == "review") or (
            action == "dismiss" and not item.approved
        ):
            proofs = sorted(e.proof for e in item.examples if action != "apply" or e.listened)
            if action == "apply" and len(proofs) < config.correction_memory.min_meetings:
                raise ReviewChangedError("서로 다른 회의에서 원음을 먼저 확인해 주세요.")
            data[key] = _Decision(
                alias=_digest(item.alias.casefold()),
                term=_digest(item.term.casefold()),
                proofs=proofs if action != "dismiss" else [],
                automatic=action == "apply",
                scope=scope,
            )
        elif (action == "pause" and item.approved) or (
            action == "restore" and item.status == "dismissed"
        ):
            data.pop(key, None)
        else:
            raise ReviewChangedError("현재 상태에서는 이 작업을 할 수 없습니다.")
        atomic_write_json_pinned(
            _review_path(config), {k: v.model_dump() for k, v in data.items()}
        )


def _active(config: AppConfig, texts: Iterable[str], exclude: str | None = None) -> list[Pattern]:
    """검토 기록을 읽을 수 없어도 기본 전사와 안건 검색은 계속한다."""
    if not isinstance(config, AppConfig):
        return []
    try:
        return patterns(config, exclude=exclude, approved_only=True, texts=texts)
    except (OSError, ValueError, user_settings.UserSettingsError) as exc:
        logger.warning(f"반복 표기 검토 보류 ({type(exc).__name__})")
        return []


def nightly_review(config: AppConfig) -> dict[str, int]:
    """현재 근거로 충돌을 재확인하고, 자동 적용 전후를 들은 문장만 집계한다."""
    items = patterns(config)
    counts = {
        "pending": sum(p.status == "review" for p in items),
        "held": sum(p.status in {"insufficient", "conflict", "reverted"} for p in items),
        "improved": 0,
        "regressed": 0,
        "neither": 0,
    }
    for mid in _meeting_ids(config):
        try:
            source = reviewed_source(config, mid)
            if source:
                for i in range(len(source["utterances"])):
                    impact = review_for(source, i).get("impact")
                    if impact in ("improved", "regressed", "neither"):
                        counts[impact] += 1
        except (ValueError, OSError, KeyError):
            continue
    return counts


def last_nightly_review(config: AppConfig) -> dict[str, Any] | None:
    """전사 예약 표식 중 검수 날짜와 집계 숫자만 허용한다."""
    try:
        data = json.loads(
            read_text_no_follow(
                Path(config.paths.base_dir).expanduser().absolute() / "nightly_processing.json"
            )
        )
        if not isinstance(data, dict) or not isinstance(data.get("review"), dict):
            return None
        day = str(data.get("start", ""))[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            return None
        totals = {
            k: data["review"].get(k)
            for k in ("pending", "held", "improved", "regressed", "neither")
        }
        if all(type(v) is int and v >= 0 for v in totals.values()):
            return {"date": day, **totals}
    except (ValueError, OSError):
        pass
    return None


def _word(value: str) -> re.Pattern[str]:
    """영문 약어의 부분 일치를 막고 표기에 붙은 한국어 조사만 허용한다."""
    return re.compile(r"(?<![\w/-])" + re.escape(value) + r"(?![/-])" + _END, re.IGNORECASE)


Spellings = tuple[tuple[str, str], ...]


def topic_spellings(config: AppConfig, topic: str) -> Spellings:
    """질문 속 용어별로 활성 용어집과 승인 표기를 묶되 동음이의어는 제외한다."""
    if not isinstance(config, AppConfig) or not config.correction_memory.enabled:
        return ()
    groups: list[tuple[str, ...]] = [
        (p.term, p.alias)
        for p in _active(config, [topic])
        if not p.scope or _word(p.scope).search(topic)
    ]
    try:
        groups.extend(
            (item.term, *item.aliases)
            for item in user_settings.load_vocabulary().terms
            if item.enabled and item.aliases
        )
    except (OSError, ValueError, user_settings.UserSettingsError):
        return ()
    owners: dict[str, set[str]] = defaultdict(set)
    for group in groups:
        for name in group:
            owners[name.casefold()].add(group[0].casefold())
    matches: dict[tuple[str, str], None] = {}
    for group in groups:
        safe = [name for name in group if len(owners[name.casefold()]) == 1 and _safe_name(name)]
        for form in safe:
            if not _word(form).search(topic):
                continue
            for variant in safe:
                if variant.casefold() != form.casefold() and not _word(variant).search(topic):
                    matches[form, variant] = None
    return tuple(matches)[: config.correction_memory.max_hints_per_batch]


def as_queried(text: str, spelling: Spellings) -> str:
    """대조할 때만 표기를 통일한다. 인용은 원문 객체에서 가져온다."""
    for form, other in sorted(spelling, key=lambda pair: -len(pair[1])):
        text = _word(other).sub(form, text)
    return text


def alternate_topic(config: AppConfig, topic: str) -> tuple[str, str, str] | None:
    """일반 주제 질문에 대한 단일 대체 표현."""
    matches = topic_spellings(config, topic)
    if len(matches) != 1:
        return None
    ((old, new),) = matches
    return _word(old).sub(new, topic), old, new


def correction_plan(
    config: AppConfig, meeting_id: str, batches: list[list[str]]
) -> tuple[list[str], list[Pattern]]:
    """승인 시 선택한 참고용과 직접 적용용을 분리해 한 실행 동안 고정한다."""
    approved = _active(config, (t for batch in batches for t in batch), exclude=meeting_id)
    rules = [p for p in approved if p.automatic]
    hints = [(_word(p.alias), f"- {p.alias} → {p.term}") for p in approved if not p.automatic]
    result = []
    for texts in batches:
        matches = [hint for pattern, hint in hints if any(pattern.search(t) for t in texts)]
        if not matches:
            result.append("")
            continue
        block = "\n".join(matches[: config.correction_memory.max_hints_per_batch])
        result.append(
            f"\n\n사용자가 확인한 표기 후보입니다. 문맥이 맞는 경우에만 참고하세요.\n{block}"
        )
    return result, rules


def correction_hints(config: AppConfig, meeting_id: str, batches: list[list[str]]) -> list[str]:
    """힌트만 필요한 호출자를 위한 호환 경로."""
    return correction_plan(config, meeting_id, batches)[0]


def apply_verified(rules: list[Pattern], original: str, text: str) -> str:
    """원음 검수와 직접 적용 승인이 모두 있는 정확한 일치만 한 번 바꾼다."""
    edits: list[tuple[int, int, str]] = []
    for rule in rules:
        if not rule.automatic or rule.status != "active":
            continue
        if rule.scope and not (
            _word(rule.scope).search(original) and _word(rule.scope).search(text)
        ):
            continue
        token = _word(rule.alias)
        real = list(token.finditer(original))
        current = list(token.finditer(text))
        if not real or len(real) != len(current):
            continue
        for match in current:
            if match[0] != rule.alias or any(
                a < match.end() and b > match.start() for a, b, _ in edits
            ):
                continue
            edits.append((match.start(), match.end(), rule.term))
    changed = text
    for start, end, term in sorted(edits, reverse=True):
        changed = changed[:start] + term + changed[end:]
    return text if facts_changed(text, changed) else changed
