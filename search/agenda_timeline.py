"""날짜와 현재 전사 인용을 대조해 안건의 진행 과정과 후속 질문을 처리한다."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date

from config import AppConfig
from core.correction_memory import Spellings, as_queried, spelling_links
from core.decision_facts import decision_stage
from core.listening_review import decision_warnings
from search.hybrid_search import SearchResult
from search.source_answers import SourceCandidate, build_source_candidates, escape_source_markdown
from search.source_recall import _readonly_index
from search.topic_evidence import _COLUMNS, _rows, history_evidence, history_matcher

_AGREED = {"최종 확정", "재확정", "일정 변경", "결정 변경"}
_OPEN = {"미결", "가능성", "잠정", "잠정 합의", "신규 제안", "검토 중", "재논의", "보류"}
_SENTENCE = re.compile(r"(?<=[.!?。！？])\s+")
_CAUSE = re.compile(
    r"때문|사유(?:는|로)|이유(?:는|로)|탓에|부족으로|문제로|지연으로|관계로|우려로|어려워서|해서|돼서|부족해|불가해"
)


@dataclass
class Event:
    """검색된 부모 청크와 인용문을 분리하지 않는다."""

    day: str
    stage: str
    row: SourceCandidate
    parent: SearchResult
    weak: bool


def subject(text: str) -> str:
    """결정 내용과 분리 가능한 명시적 주어가 있을 때만 안건명으로 쓴다."""
    match = re.match(r"^([\w /.+-]{2,60}?)(?:은|는|을|를|이|가)\s+", text.strip())
    if not match:
        return ""
    key = re.sub(r"^(?:그리고|이번에|이번|다음|우선|오늘|그럼|이제)\s+", "", match[1]).strip()
    if re.fullmatch(
        r"이|그|기존|우리|저희|오늘|이번|지금|그것|이것|(?:이|그|해당)\s*(?:건|안건|업무)", key
    ):
        return ""
    return key


def _current(
    config: AppConfig,
    group: list[SearchResult],
    turns: list[SourceCandidate],
    *,
    topic: str = "",
    aliases: Spellings = (),
) -> list[Event]:
    """원문이나 게시한 검색 버전이 달라지면 답변을 중단한다."""
    weak = {w["index"] for w in decision_warnings(config, group[0].meeting_id)}
    current = set(build_source_candidates(config, group))
    matches = history_matcher(topic, aliases)
    result = []
    for row in turns:
        if row not in current:
            raise ValueError("안건 확인 중 전사문이 변경되었습니다.")
        parent = group[row.parent_index]
        try:
            day = date.fromisoformat(parent.date).isoformat()
        except (ValueError, TypeError):
            day = ""
        # 한 발화에 여러 안건이 있어도 타 안건의 결정을 빌리지 않는다.
        # 원문에서 잘라 낸 연속 문장만 인용하고 발화 시각과 화자는 그대로 둔다.
        for part in _SENTENCE.split(row.quote.text):
            if topic and not matches(as_queried(part, aliases)):
                continue
            cited = replace(row, quote=replace(row.quote, text=part))
            stage = decision_stage(part) or "언급"
            result.append(Event(day, stage, cited, parent, row.source_index in weak))
    return result


def _reason_after(config: AppConfig, event: Event) -> Event | None:
    """바로 다음 발화가 번복 사유를 명시하면 별도 원문으로 인용한다."""
    from core.search_revision import read_source

    mid = event.row.meeting_id
    _, source = read_source(config, mid)
    i = event.row.source_index + 1
    if i >= len(source["utterances"]):
        return None
    adjacent = source["utterances"][i]
    reason = adjacent.get("text", "")
    if not re.match(
        r"^(?:(?:그|취소|철회|번복|변경)\s*)?(?:이유|사유|원인)(?:는|은|가|란)\s+", reason
    ) or re.search(r"[?？]|모르|없습니다|미정|불명|아닙니다|않습니다|확인\s*필요", reason):
        return None
    with _readonly_index(config) as db:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM chunks_fts WHERE meeting_id=? AND CAST(start_time AS REAL)<=? AND CAST(end_time AS REAL)>=?",
            (mid, adjacent["start"], adjacent["end"]),
        ).fetchall()
        parents = _rows(config, rows)
    matching = [
        row
        for row in build_source_candidates(config, parents)
        if row.source_index == i and not row.context_only and row.quote.text == reason.strip()
    ]
    if not matching:
        return None
    cause = _current(config, parents, matching)[0]
    cause.stage = "사유"
    return cause


def _forgotten(config: AppConfig, topic: str) -> tuple[str, list[Event]]:
    """직전과 최신 회의 전체를 대조한다. 모호한 순서, 누락된 원문으로 미이행을 추측하지 않는다."""
    uncertain = "직전과 최신 회의의 순서 또는 검색 근거가 부족합니다."
    try:
        with _readonly_index(config) as db:
            meetings = db.execute(
                "SELECT meeting_id,MAX(date) AS stamp FROM chunks_fts GROUP BY meeting_id ORDER BY stamp DESC LIMIT 3"
            ).fetchall()
            if (
                len(meetings) < 2
                or len({m[1] for m in meetings}) != len(meetings)
                or not all(m[1] for m in meetings)
            ):
                return uncertain, []
            groups = []
            for mid, _ in meetings[:2]:
                rows = db.execute(
                    f"SELECT {_COLUMNS} FROM chunks_fts WHERE meeting_id=? ORDER BY CAST(chunk_index AS INTEGER)",
                    (mid,),
                ).fetchall()
                parents = _rows(config, rows)
                if not parents or len(parents) != len(rows):
                    return uncertain, []
                groups.append(parents)
    except (OSError, sqlite3.Error, ValueError):
        return uncertain, []
    from core.search_revision import read_source
    from search.topic_minutes import _terms

    recent, previous = groups
    _, source = read_source(config, recent[0].meeting_id)
    latest = [s for t in source["utterances"] for s in _SENTENCE.split(t["text"])]
    turns = [t for t in build_source_candidates(config, previous) if not t.context_only]
    events = _current(config, previous, turns)
    requested = history_matcher(topic)
    found = []
    for event in events:
        text = event.row.quote.text
        key = subject(text)
        if (
            not key
            or event.stage not in {"후속 업무", "최종 확정", "재확정"}
            or not re.search(r"하기로|하겠|할게|맡겠|담당|제출|전달|작성|준비|공유|발송", text)
        ):
            continue
        if not requested(text):
            continue
        aliases = spelling_links(config, key)
        terms = _terms(key)
        mentions = history_matcher(key, aliases)
        after = latest + [
            other.row.quote.text
            for other in events
            if other.row.source_index > event.row.source_index
            and other.stage in {"완료", "결정 철회", "보류"}
        ]
        # 여러 무관한 문장에서 모은 단어를 한 업무의 후속 언급으로 세지 않는다.
        if terms and not any(mentions(as_queried(line, aliases)) for line in after):
            found.append(event)
    if not found:
        return "직전 회의에서 약속하고 최신 회의에 언급이 없는 업무를 확인하지 못했습니다.", []
    return (
        f"{recent[0].date} 회의에서 후속 언급을 찾지 못한 직전 회의의 업무입니다. 이행 여부는 확인이 필요합니다.",
        found,
    )


def timeline(config: AppConfig, topic: str, kind: str) -> tuple[str, list[Event]]:
    """최초 기록과 최신 상태, 폐기 사유를 구분하고 없는 조건을 만들어 내지 않는다."""
    if kind == "silent":
        return _forgotten(config, topic)
    if not topic:
        return (
            "안건 이름을 함께 적어 주세요. 예를 들어 ‘온실 차광막 설치의 마지막 합의 내용은 뭐야?’처럼 질문할 수 있어요.",
            [],
        )
    aliases = spelling_links(config, topic)
    events = []
    for parents, turns in history_evidence(config, topic, aliases):
        for event in _current(config, parents, turns, topic=topic, aliases=aliases):
            text = as_queried(event.row.quote.text, aliases)
            key = subject(text)
            if (
                key
                and key.casefold().startswith(topic.casefold() + " ")
                and not re.fullmatch(
                    r"(?:일정|시기|기한|계획|결정|안건|제안|관련|건|조건|담당자|예산|비용|방식|대상|기준|범위)",
                    key[len(topic) :].strip(),
                )
            ):
                continue
            events.append(event)
    events.sort(key=lambda e: (e.day, e.row.meeting_id, e.row.source_index))
    name = escape_source_markdown(topic)
    if not events:
        return f"‘{name}’ 안건의 현재 전사 근거를 찾지 못했습니다.", []
    if any(not e.day for e in events) or len({(e.day, e.row.meeting_id) for e in events}) != len(
        {e.day for e in events}
    ):
        return f"‘{name}’ 회의 날짜나 같은 날의 순서 확인 필요", events
    if kind == "first":
        return f"‘{name}’ 검색 범위에서 처음 나온 날은 {events[0].day}입니다.", events[:1]
    if kind == "why":
        changes = [e for e in events if e.stage in {"일정 변경", "결정 변경", "결정 철회"}]
        if not changes:
            return f"‘{name}’ 안건에서 결정을 번복한 근거를 확인하지 못했습니다.", []
        event = changes[-1]
        if not event.weak and not _CAUSE.search(event.row.quote.text):
            cause = _reason_after(config, event)
            if cause is not None:
                return "결정을 바꾼 발언과 바로 이어서 설명한 사유입니다.", [event, cause]
        if (
            event.weak
            or not _CAUSE.search(event.row.quote.text)
            or re.search(r"(?:이유|사유).{0,10}(?:없|모르|미정|불명)", event.row.quote.text)
        ):
            return "번복 사유를 원문에서 확인할 수 없습니다. 확인된 변경 발언입니다.", [event]
        return "번복 사유가 함께 언급된 발언입니다.", [event]
    decisions = [e for e in events if e.stage in _AGREED and not e.weak]
    last = next((e for e in reversed(events) if e.stage != "언급"), events[-1])
    if kind in {"latest", "compare"}:
        if not decisions:
            return "확정된 합의를 찾지 못했습니다. 마지막 발언을 확인해 주세요.", [last]
        selected = [decisions[0]] if kind == "compare" else []
        if not selected or selected[0] != decisions[-1]:
            selected.append(decisions[-1])
        label = "처음 결정과 마지막 합의" if kind == "compare" else "마지막으로 확인한 합의"
        if len(decisions) == 1 and kind == "compare":
            label = "확인된 결정은 한 건입니다."
        if last != decisions[-1]:
            later = events[events.index(decisions[-1]) + 1 :]
            retracted = next(
                (e for e in reversed(later) if e.stage == "결정 철회" and not e.weak), None
            )
            if retracted:
                label = "마지막 합의는 이후 철회됐습니다. 기존 결정과 후속 발언을 함께 표시합니다."
                if retracted != last:
                    selected.append(retracted)
            else:
                label += " · 이전 합의가 현재 유효한지는 후속 발언을 확인해 주세요."
            selected.append(last)
        return label, selected
    if kind == "open":
        pending: dict[str, Event] = {}
        for event in events:
            key = subject(as_queried(event.row.quote.text, aliases)) or topic
            if event.stage in _OPEN or event.weak:
                pending[key] = event
            elif event.stage in _AGREED | {"결정 철회", "완료"}:
                pending.pop(key, None)
        if pending:
            return "후속 확정을 찾지 못한 항목입니다.", list(pending.values())
        return "검색된 발언에서 남은 미결 사항을 확인하지 못했습니다.", [last]
    return f"‘{name}’ 안건의 논의 과정", events
