"""반복된 오인식 후보를 현재 전사와 대조하고 승인된 근거만 로컬 교정에 연결한다."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from config import AppConfig
from core import user_settings
from core.agenda_records import current_source, reviewed_source, spelling_index
from core.io_utils import _open_directory_no_follow, atomic_write_json_pinned, read_text_no_follow
from core.listening_review import facts_changed, review_for
from core.reindex_recovery import _configured_storage_root
from core.search_revision import meeting_date
from core.spelling_context import allows_context, context_words, local_clause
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
    if (
        not isinstance(before, str)
        or not isinstance(after, str)
        or before == after
        or facts_changed(before, after)
    ):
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
            feedback = review_for(source, i)
            for key in feedback.get("rejected", {}).keys() | feedback.get("kept", {}).keys():
                refs[key].append(i)
    return dict(refs)


@dataclass(frozen=True)
class Example:
    """같은 회의에서는 한 발화만 대표 근거로 표시한다."""

    meeting_id: str
    start: float
    proof: str
    listened: bool
    day: str = ""
    context: frozenset[str] = field(default_factory=frozenset, repr=False)
    confirmed_context: bool = False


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
    stale: bool = False
    rejected_meetings: int = 0
    cues: frozenset[str] = field(default_factory=frozenset, repr=False)
    keep_cues: frozenset[str] = field(default_factory=frozenset, repr=False)
    # 이 교정 실행에서만 사용하는 절별 판정이다. 검수 근거로 저장하지 않는다.
    semantic_contexts: frozenset[str] = field(default_factory=frozenset, repr=False)


class ReviewChangedError(ValueError):
    """검토 중 근거나 승인 상태가 바뀌었다."""


class _Decision(BaseModel):
    """검토한 두 표기와 승인 당시 근거의 지문. 빈 근거 목록은 숨김이다."""

    alias: str
    term: str
    proofs: list[str]
    automatic: bool = False
    scope: str = ""
    disabled: bool = False
    sources: list[str] = Field(default_factory=list)


class _Change(BaseModel):
    """전사·용어 원문을 복제하지 않고 각 판정의 이전 값만 남긴다."""

    at: str
    key: str
    action: str
    before: _Decision | None
    after: _Decision | None


class _Store(BaseModel):
    """현재 상태와 변경 이력을 한 번의 원자적 저장으로 게시한다."""

    decisions: dict[str, _Decision]
    history: list[_Change]


def _review_path(config: AppConfig) -> Path:
    return Path(config.paths.base_dir).expanduser().absolute() / "user_data" / "spellings.json"


def _store(config: AppConfig) -> _Store:
    """표기와 근거의 지문만 읽는다. 손상된 승인 파일은 갱신하지 않는다."""
    try:
        data = json.loads(read_text_no_follow(_review_path(config)))
    except FileNotFoundError:
        return _Store(decisions={}, history=[])
    if not isinstance(data, dict):
        raise ValueError("표기 검토 기록 형식이 잘못되었습니다.")
    if "decisions" in data:
        return _Store.model_validate(data)
    return _Store(decisions={k: _Decision.model_validate(v) for k, v in data.items()}, history=[])


def _reviews(config: AppConfig) -> dict[str, _Decision]:
    return _store(config).decisions


def _record(store: _Store, key: str, action: str, after: _Decision | None) -> None:
    """한 표기의 변경만 기록해 다른 표기의 이후 결정을 보존한다."""
    store.history.append(
        _Change(
            at=datetime.now().astimezone().isoformat(timespec="seconds"),
            key=key,
            action=action,
            before=store.decisions.get(key),
            after=after,
        )
    )
    if after is None:
        store.decisions.pop(key, None)
    else:
        store.decisions[key] = after


def history(config: AppConfig) -> dict[str, Any]:
    """검토 화면에 근거 지문과 범위 문자열을 노출하지 않는다."""
    store = _store(config)
    return {
        "revision": _digest(store.model_dump()),
        "changes": [
            {
                "id": i,
                "at": item.at,
                "key": item.key,
                "action": item.action,
                "previous": "review"
                if not item.before
                else "disabled"
                if item.before.disabled
                else "dismissed"
                if not item.before.proofs
                else "apply"
                if item.before.automatic
                else "approve",
                "restorable": item.before != store.decisions.get(item.key),
            }
            for i, item in reversed(list(enumerate(store.history)))
        ],
    }


def rollback(config: AppConfig, change: int, revision: str) -> None:
    """되돌리기도 새 이력으로 남긴다. 근거가 사라진 승인은 부활시키지 않는다."""
    with _lock:
        store = _store(config)
        if (
            not config.correction_memory.enabled
            or revision != _digest(store.model_dump())
            or not 0 <= change < len(store.history)
        ):
            raise ReviewChangedError("검토 이력이 변경됐습니다. 새로고침해 주세요.")
        entry = store.history[change]
        decision = entry.before
        if decision == store.decisions.get(entry.key):
            raise ReviewChangedError("이미 같은 상태입니다.")
        if decision and decision.proofs and not decision.disabled:
            item = next((p for p in patterns(config) if p.key == entry.key), None)
            if (
                not item
                or item.status in {"manual", "conflict", "reverted"}
                or item.rejected_meetings
                or len(
                    {
                        e.proof
                        for e in item.examples
                        if (e.listened or not decision.automatic) and e.proof in decision.proofs
                    }
                )
                < config.correction_memory.min_meetings
            ):
                raise ReviewChangedError(
                    "원음 근거가 부족하거나 충돌해 승인을 복원할 수 없습니다."
                )
        _record(store, entry.key, "rollback", decision)
        atomic_write_json_pinned(_review_path(config), store.model_dump())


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


@dataclass(frozen=True)
class RepeatSuggestion:
    """한 번 직접 고친 표기를 원음 검수에만 제시한다."""

    candidate: str
    evidence: str

    def proof(self, meeting_id: str, index: int, row: dict[str, Any]) -> str:
        """제안과 과거 근거, 현재 화자와 구간을 함께 확인한다."""
        return _digest(
            meeting_id,
            index,
            row.get("speaker"),
            row.get("start"),
            row.get("end"),
            row.get("original_text"),
            self.evidence,
            self.candidate,
        )


def repeat_checks(
    config: AppConfig,
    meeting_id: str,
    texts: list[str],
    *,
    suggestions: dict[int, RepeatSuggestion] | None = None,
) -> dict[str, str]:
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
        aliases: set[tuple[str, str]] = set()
        proofs: dict[tuple[str, str], list[tuple[str, frozenset[str]]]] = defaultdict(list)
        targets: dict[str, set[str]] = defaultdict(set)
        rejected: set[str] = set()
        for mid, (digest, refs) in locations.items():
            positions = {i for k in needed.intersection(refs) for i in refs[k]}
            if not positions:
                continue
            try:
                source = current_source(config, mid, digest)
            except (ValueError, OSError):
                continue
            for i in positions:
                if not 0 <= i < len(source["utterances"]) or not (
                    feedback := review_for(source, i)
                ):
                    continue
                row = source["utterances"][i]
                for field_name in ("rejected", "kept"):
                    rejected.update(feedback.get(field_name, {}).values())
                for alias, term in _pairs(row):
                    targets[alias.casefold()].add(term)
                    if (
                        _digest(alias, term) not in decisions
                        and alias.casefold() not in skip
                        and term.casefold() not in skip
                        and _digest(alias.casefold()) in needed
                    ):
                        aliases.add((alias, term))
                        if suggestions is None or feedback.get("outcome") != "corrected":
                            continue
                        raw = row["original_text"]
                        hit = _word(alias).search(raw)
                        if (
                            not hit
                            or hit[0] != alias
                            or str(i) in source.get("spelling_audit", {})
                            or _word(alias).subn(term, raw) != (row["text"], 1)
                        ):
                            continue
                        cues = context_words(local_clause(raw, hit.start()), alias, term)
                        proofs[alias, term].append((_digest(mid, i, feedback["proof"]), cues))
        checks: dict[str, str] = {}
        offered: dict[int, list[RepeatSuggestion]] = defaultdict(list)
        for name, term in sorted(aliases):
            if _digest(name, term) in rejected:
                continue
            word = _word(name)
            for i, text in enumerate(texts):
                if any(
                    allows_context(name, term, text, m.start(), lookup=True)
                    for m in word.finditer(text)
                ):
                    checks[str(i)] = _digest(text)
                    records = proofs[name, term]
                    hits = list(word.finditer(text))
                    if (
                        records
                        and len(targets[name.casefold()]) == 1
                        and len(hits) == 1
                        and hits[0][0] == name
                    ):
                        pos = hits[0].start()
                        candidate = word.sub(term, text)
                        supported = sorted(
                            proof
                            for proof, cues in records
                            if cues and allows_context(name, term, text, pos, cues=cues)
                        )
                        if supported and not facts_changed(text, candidate):
                            offered[i].append(RepeatSuggestion(candidate, _digest(supported)))
                    break
        if suggestions is not None:
            suggestions.update({i: values[0] for i, values in offered.items() if len(values) == 1})
        return checks
    except (OSError, ValueError, user_settings.UserSettingsError) as exc:
        logger.warning(f"반복 표현의 원음 확인 요청 생략 ({type(exc).__name__})")
        return {}


def current_suggestions(
    config: AppConfig, meeting_id: str, source: dict[str, Any]
) -> dict[int, str]:
    """전사 조회 때 검수 근거가 여전히 유효한 후보만 복원한다."""
    saved = source.get("repeat_proofs")
    if not isinstance(saved, dict) or not saved:
        return {}
    rows = source.get("utterances", [])
    candidates: dict[int, RepeatSuggestion] = {}
    texts = [row.get("original_text", row["text"]) for row in rows]
    checks = repeat_checks(config, meeting_id, texts, suggestions=candidates)
    result = {}
    for i, item in candidates.items():
        key = str(i)
        row = rows[i]
        if (
            row["text"] == row.get("original_text")
            and not review_for(source, i)
            and key not in source.get("context_checks", {})
            and key not in source.get("spelling_audit", {})
            and checks.get(key) == source.get("repeat_checks", {}).get(key)
            and item.proof(meeting_id, i, row) == saved.get(key)
        ):
            result[i] = item.candidate
    return result


def _evidence(
    config: AppConfig,
    *,
    exclude: str | None,
    reviewed: set[str],
    approved_only: bool,
    rejected: dict[str, set[str]],
    kept: dict[str, dict[str, str]],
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
        try:
            day = meeting_date(config, mid, source)
        except (ValueError, OSError):
            day = ""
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
            for key in feedback.get("rejected", {}).values():
                rejected[key].add(mid)
            for key in feedback.get("kept", {}).values():
                kept[key].setdefault(mid, row["text"])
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
                    context: frozenset[str] = frozenset()
                    if feedback and _digest(pair[0].casefold()) in reviewed:
                        raw = row["original_text"]
                        matches = list(_word(pair[0]).finditer(raw))
                        # 같은 표기가 여러 곳에 있으면 어느 위치를 고친 것인지 단정하지 않는다.
                        if len(matches) == 1:
                            context = context_words(local_clause(raw, matches[0].start()), *pair)
                    evidence[pair][mid] = Example(
                        mid,
                        start,
                        proof,
                        bool(feedback),
                        day,
                        context,
                        feedback.get("context_pair") == _digest(*pair),
                    )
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
    rejected: dict[str, set[str]] = defaultdict(set)
    kept: dict[str, dict[str, str]] = defaultdict(dict)
    evidence = _evidence(
        config,
        exclude=exclude,
        reviewed=reviewed,
        approved_only=approved_only,
        rejected=rejected,
        kept=kept,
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
        elif (decision and decision.disabled) or len(
            rejected[key]
        ) >= config.correction_memory.disable_after_meetings:
            status = "disabled"
        elif rejected[key]:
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
        newest = max((e.day for e in examples), default="")
        stale = bool(
            newest
            and (date.today() - date.fromisoformat(newest)).days
            >= config.correction_memory.stale_days
        )
        revision = _digest(
            key,
            proofs,
            verified,
            approved,
            status,
            automatic,
            scope,
            sorted(rejected[key]),
            sorted(kept[key].items()),
        )
        # 추가로 검수한 문맥은 원래 승인 근거를 대신하지 않는다. 자동 적용 결과도 제외한다.
        support = Counter(
            word
            for example in examples
            if approved
            and example.listened
            and (example.proof in approved or (automatic and example.confirmed_context))
            for word in example.context
        )
        preserve: Counter[str] = Counter()
        for untouched in kept[key].values():
            found = list(_word(alias).finditer(untouched))
            if len(found) == 1:
                preserve.update(
                    context_words(local_clause(untouched, found[0].start()), alias, term)
                )
        output.append(
            Pattern(
                key,
                alias,
                term,
                examples,
                status,
                revision,
                bool(approved),
                automatic,
                scope,
                stale,
                len(rejected[key]),
                frozenset(word for word, count in support.items() if count >= threshold),
                frozenset(word for word, count in preserve.items() if count >= threshold),
            )
        )
    return sorted(output, key=lambda p: (p.stale, -len(p.examples), p.alias, p.term))


def review(
    config: AppConfig, key: str, revision: str, action: ReviewAction, scope: str = ""
) -> None:
    """현재 전사로 재계산한 후보에만 승인·보류를 반영한다. 클라이언트 표기는 쓰지 않는다."""
    with _lock:
        item = next((p for p in patterns(config) if p.key == key), None)
        if not item or item.revision != revision:
            raise ReviewChangedError("근거가 변경됐습니다. 다시 확인해 주세요.")
        store = _store(config)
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
            decision = _Decision(
                alias=_digest(item.alias.casefold()),
                term=_digest(item.term.casefold()),
                proofs=proofs if action != "dismiss" else [],
                automatic=action == "apply",
                scope=scope,
                sources=sorted(_digest(e.meeting_id) for e in item.examples if e.proof in proofs),
            )
            _record(store, key, action, decision)
        elif (action == "pause" and item.approved) or (
            action == "restore" and item.status == "dismissed"
        ):
            _record(store, key, action, None)
        else:
            raise ReviewChangedError("현재 상태에서는 이 작업을 할 수 없습니다.")
        atomic_write_json_pinned(_review_path(config), store.model_dump())


def _active(config: AppConfig, texts: Iterable[str], exclude: str | None = None) -> list[Pattern]:
    """검토 기록을 읽을 수 없어도 기본 전사와 안건 검색은 계속한다."""
    if not isinstance(config, AppConfig):
        return []
    try:
        return patterns(config, exclude=exclude, approved_only=True, texts=texts)
    except (OSError, ValueError, user_settings.UserSettingsError) as exc:
        logger.warning(f"반복 표기 검토 보류 ({type(exc).__name__})")
        return []


def _lost_evidence(config: AppConfig, decision: _Decision, present: dict[str, str]) -> bool:
    """색인 누락·읽기 실패와 실제 원문 삭제·수정을 구별한다."""
    if not decision.sources:
        return False
    for source_id in decision.sources:
        mid = present.get(source_id)
        if mid is None:
            continue
        try:
            digest, refs = spelling_index(config, mid)
            if not digest:
                return False
            source = current_source(config, mid, digest)
            # 같은 오인식의 새 표현도 재검토할 수 있게 보류한다.
            if refs.get(decision.alias) and source["utterances"]:
                return False
        except (ValueError, OSError, KeyError):
            return False
    return True


def nightly_review(config: AppConfig) -> dict[str, int]:
    """현재 근거로 충돌을 재확인하고, 자동 적용 전후를 들은 문장만 집계한다."""
    if not config.correction_memory.enabled:
        return dict(pending=0, held=0, improved=0, regressed=0, neither=0)
    with _lock:
        items = patterns(config)
        store = _store(config)
        previous_count = len(store.history)
        migrated = False
        present = {_digest(mid): mid for mid in _meeting_ids(config)}
        by_key = {p.key: p for p in items}
        for key, decision in list(store.decisions.items()):
            item = by_key.get(key)
            if item and item.status == "disabled" and not decision.disabled:
                _record(store, key, "disable", decision.model_copy(update={"disabled": True}))
            elif not item and _lost_evidence(config, decision, present):
                _record(store, key, "archive", None)
            elif item and decision.proofs and not decision.sources:
                # 기존 승인을 읽을 때도 현재 원문과 같은 근거만 새 정리 기준에 연결한다.
                matching = sorted(
                    _digest(e.meeting_id) for e in item.examples if e.proof in decision.proofs
                )
                if len(matching) == len(decision.proofs):
                    store.decisions[key] = decision.model_copy(update={"sources": matching})
                    migrated = True
        if len(store.history) != previous_count or migrated:
            atomic_write_json_pinned(_review_path(config), store.model_dump())
    counts = {
        "pending": sum(p.status == "review" for p in items),
        "held": sum(
            p.status in {"insufficient", "conflict", "reverted", "disabled"} for p in items
        ),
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


@dataclass(frozen=True)
class SpellingLink:
    """질문에서 찾은 대체 표기와 원문에서 다시 확인해야 할 문맥을 함께 전달한다."""

    form: str
    variant: str
    scope: str = ""
    cues: frozenset[str] = field(default_factory=frozenset, repr=False)
    keep_cues: frozenset[str] = field(default_factory=frozenset, repr=False)
    manual: bool = False

    def alternate(self, topic: str) -> str:
        return _word(self.form).sub(self.variant, topic)


Spellings = tuple[SpellingLink, ...]


def _in_scope(rule: Pattern | SpellingLink, text: str, pos: int) -> bool:
    """프로젝트 제한은 표기 하나마다 원문과 교정문 양쪽에서 확인한다."""
    return not rule.scope or bool(_word(rule.scope).search(local_clause(text, pos)))


def spelling_links(config: AppConfig, topic: str) -> Spellings:
    """질문 속 용어별로 활성 용어집과 승인 표기를 묶되 동음이의어는 제외한다."""
    if not isinstance(config, AppConfig) or not config.correction_memory.enabled:
        return ()
    rules = {
        (p.term, p.alias): p
        for p in _active(config, [topic])
        if not p.scope
        or all(
            _in_scope(p, topic, match.start())
            for name in (p.alias, p.term)
            for match in _word(name).finditer(topic)
        )
    }
    groups: list[tuple[str, ...]] = list(rules)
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
    matches: dict[tuple[str, str], SpellingLink] = {}
    for group in groups:
        rule = rules.get((group[0], group[1])) if len(group) == 2 else None
        safe = [name for name in group if len(owners[name.casefold()]) == 1 and _safe_name(name)]
        for form in safe:
            if not _word(form).search(topic):
                continue
            for variant in safe:
                if (
                    variant.casefold() != form.casefold()
                    and not _word(variant).search(topic)
                    and all(
                        allows_context(
                            form,
                            variant,
                            topic,
                            m.start(),
                            lookup=True,
                            keep_cues=rule.keep_cues if rule else frozenset(),
                        )
                        for m in _word(form).finditer(topic)
                    )
                ):
                    matches[form, variant] = SpellingLink(
                        form,
                        variant,
                        rule.scope if rule else "",
                        rule.cues if rule else frozenset(),
                        rule.keep_cues if rule else frozenset(),
                        manual=rule is None,
                    )
    return tuple(matches.values())[: config.correction_memory.max_hints_per_batch]


def topic_spellings(config: AppConfig, topic: str) -> tuple[tuple[str, str], ...]:
    """표기쌍만 조회하는 호출자에게 기존 형식을 제공한다."""
    return tuple((link.form, link.variant) for link in spelling_links(config, topic))


def as_queried(text: str, spelling: Spellings) -> str:
    """대조할 때만 표기를 통일한다. 인용은 원문 객체에서 가져온다."""
    edits: list[tuple[int, int, str]] = []
    for link in sorted(spelling, key=lambda item: -len(item.variant)):
        for match in _word(link.variant).finditer(text):
            if not _in_scope(link, text, match.start()) or not allows_context(
                link.form,
                link.variant,
                text,
                match.start(),
                scoped=bool(link.scope),
                cues=link.cues,
                keep_cues=link.keep_cues,
                lookup=link.manual,
            ):
                continue
            if not any(a < match.end() and b > match.start() for a, b, _ in edits):
                edits.append((match.start(), match.end(), link.form))
    for start, end, form in sorted(edits, reverse=True):
        text = text[:start] + form + text[end:]
    return text


def alternate_topic(config: AppConfig, topic: str) -> tuple[str, str, str] | None:
    """일반 주제 질문에 대한 단일 대체 표현."""
    matches = spelling_links(config, topic)
    if len(matches) != 1:
        return None
    link = matches[0]
    return link.alternate(topic), link.form, link.variant


def correction_plan(
    config: AppConfig, meeting_id: str, batches: list[list[str]]
) -> tuple[list[str], list[Pattern]]:
    """승인 시 선택한 참고용과 직접 적용용을 분리해 한 실행 동안 고정한다."""
    approved = _active(config, (t for batch in batches for t in batch), exclude=meeting_id)
    # 배치 크기나 무관한 다른 발화에 따라 한 문장의 직접 교정 여부가 달라지지 않게 한다.
    rules = [p for p in approved if p.automatic]
    hints = [p for p in approved if not p.automatic]
    result = []
    for texts in batches:
        matches = []
        for p in hints:
            occurrences = [(t, m.start()) for t in texts for m in _word(p.alias).finditer(t)]
            if occurrences and all(
                allows_context(p.alias, p.term, t, pos, cues=p.cues, keep_cues=p.keep_cues)
                for t, pos in occurrences
            ):
                matches.append(f"- {p.alias} → {p.term}")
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


def _clause_key(rule: Pattern, text: str, pos: int) -> str:
    """같은 단어들을 재배열한 다른 절에 판정이 넘어가지 않게 표기만 통일한다."""
    clause = local_clause(text, pos).strip()
    return _digest(_word(rule.alias).sub(rule.term, clause), text.rstrip().endswith(("?", "？")))


def _eligible(rule: Pattern, text: str, pos: int) -> bool:
    related = (
        bool(rule.semantic_contexts) and _clause_key(rule, text, pos) in rule.semantic_contexts
    )
    return _in_scope(rule, text, pos) and allows_context(
        rule.alias,
        rule.term,
        text,
        pos,
        scoped=bool(rule.scope),
        semantic=related,
        cues=rule.cues,
        keep_cues=rule.keep_cues,
    )


def uncertain_occurrences(rules: list[Pattern], texts: list[str]) -> dict[str, dict[str, str]]:
    """근거가 모자란 첫 사례만 원음 확인으로 넘긴다. 명시적인 다른 분야는 건너뛴다."""
    checks: dict[str, dict[str, str]] = {}
    for rule in rules:
        if rule.scope or not rule.automatic or rule.status != "active":
            continue
        word = _word(rule.alias)
        for i, text in enumerate(texts):
            if any(
                m[0] == rule.alias
                and not _eligible(rule, text, m.start())
                and allows_context(
                    rule.alias, rule.term, text, m.start(), lookup=True, keep_cues=rule.keep_cues
                )
                for m in word.finditer(text)
            ):
                checks.setdefault(str(i), {})[_digest(rule.alias.casefold())] = rule.key
                break
    return checks


def _positions(rule: Pattern, text: str) -> list[tuple[int, bool]]:
    """원래 맞았던 표기와 오인식이 섞인 경우에도 등장 순서를 비교한다."""
    same = rule.alias.casefold() == rule.term.casefold()
    return sorted(
        (m.start(), correct)
        for form, correct in ((rule.alias, False), (rule.term, True))
        for m in _word(form).finditer(text)
        if not same or m[0] == form
    )


def blocked_context_change(rules: list[Pattern], original: str, candidate: str) -> bool:
    """모델이 먼저 바꾼 표기도 원문의 같은 위치와 결과 양쪽에서 문맥을 확인한다."""
    if original == candidate:
        return False
    for rule in rules:
        if not rule.automatic or rule.status != "active":
            continue
        alias, term = _word(rule.alias), _word(rule.term)
        if not alias.search(original) or not term.search(candidate):
            continue
        before, after = _positions(rule, original), _positions(rule, candidate)
        if len(before) != len(after):
            if sum(ok for _, ok in after) > sum(ok for _, ok in before):
                return True
            continue
        for (i, was_term), (j, is_term) in zip(before, after, strict=True):
            if (
                not was_term
                and is_term
                and (not _eligible(rule, original, i) or not _eligible(rule, candidate, j))
            ):
                return True
    return False


def apply_verified(rules: list[Pattern], original: str, text: str) -> str:
    """원음 검수와 직접 적용 승인이 모두 있는 정확한 일치만 한 번 바꾼다."""
    edits: list[tuple[int, int, str]] = []
    for rule in rules:
        if not rule.automatic or rule.status != "active":
            continue
        token = _word(rule.alias)
        real = list(token.finditer(original))
        current = list(token.finditer(text))
        if not real or len(real) != len(current):
            continue
        for raw, match in zip(real, current, strict=True):
            if not _eligible(rule, original, raw.start()) or not _eligible(
                rule, text, match.start()
            ):
                continue
            if match[0] != rule.alias or any(
                a < match.end() and b > match.start() for a, b, _ in edits
            ):
                continue
            edits.append((match.start(), match.end(), rule.term))
    changed = text
    for start, end, term in sorted(edits, reverse=True):
        changed = changed[:start] + term + changed[end:]
    return text if facts_changed(text, changed) else changed
