"""회의별 안건명을 비교해 통합할 후보와 서로 다른 확정 값을 제시한다."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from config import AppConfig
from core.agenda_records import current_source, spelling_index
from core.correction_memory import _meeting_ids
from core.decision_facts import decision_stage, uncertain_decision
from core.listening_review import decision_warnings
from core.search_revision import meeting_date, revision_status
from search.agenda_timeline import subject

_SYNONYMS = (
    ("배포", "릴리스", "출시", "런칭", "론칭"),
    ("일자", "일정", "스케줄", "날짜"),
    ("기한", "마감일", "데드라인"),
    ("교체", "대체", "변경"),
    ("로그인", "로그온"),
    ("고객지원", "고객상담", "고객센터", "고객응대"),
    ("담당자", "오너", "책임자"),
    ("이관", "이전", "마이그레이션"),
    ("취소", "철회", "백지화"),
)
_CHANGE = {"재확정", "결정 변경", "일정 변경"}
_CONFIRMED = _CHANGE | {"최종 확정", "결정 철회", "완료"}
_VALUE = re.compile(
    r"(?P<month>\d{1,2})\s*월\s*(?P<day>\d{1,2})\s*일|"
    r"(?P<period>오전|오후)?\s*(?P<hour>\d{1,2})\s*시(?!간)(?:\s*(?P<minute>\d{1,2})\s*분|\s*(?P<half>반))?|"
    r"(?P<number>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>만원|억원|원|일|%|명|건|주)|"
    r"(?P<weekday>[월화수목금토일]요일)"
)
_OPTION = re.compile(
    r"(?:^|[\s:])([\w./-]+?)(?:으로|로)\s*(?:(?:최종|다시)\s*)?(?:결정|채택|합의|확정|변경|재확정|정했)"
)


def _normalize(key: str) -> str:
    name = re.sub(r"\s+", "", key.casefold())
    for canonical, *other in _SYNONYMS:
        for word in other:
            name = name.replace(word, canonical)
    return name


def _fields(body: str) -> dict[str, str]:
    """날짜와 시각을 따로 비교한다. 한 문장에 여러 값이 열거된 항목은 보류한다."""
    values: dict[str, set[str]] = defaultdict(set)
    for m in _VALUE.finditer(body):
        if m["month"]:
            values["날짜"].add(f"{int(m['month'])}/{int(m['day'])}")
        elif m["hour"]:
            hour = int(m["hour"])
            if m["period"]:
                hour = hour % 12 + (12 if m["period"] == "오후" else 0)
            minute = 30 if m["half"] else int(m["minute"] or 0)
            values["시각"].add(f"{hour}:{minute:02}")
        elif m["weekday"]:
            values["요일"].add(m["weekday"])
        else:
            number = Decimal(m["number"].replace(",", ""))
            unit = m["unit"]
            if unit in {"만원", "억원"}:
                number *= 10_000 if unit == "만원" else 100_000_000
                unit = "원"
            values[unit].add(str(number.normalize()))
    if not values and (match := _OPTION.search(body)):
        return {"선택": _normalize(match[1])}
    return {k: next(iter(v)) for k, v in values.items() if len(v) == 1}


def _different(before: dict[str, str], after: dict[str, str]) -> bool:
    return any(before[k] != after[k] for k in before.keys() & after.keys())


def suggestions(config: AppConfig) -> list[dict[str, Any]]:
    """제목이 가깝더라도 원문을 합치지 않는다. 두 원문과 시각은 조회 시점에 복원한다."""
    if not config.correction_memory.enabled:
        return []
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for mid in _meeting_ids(config):
        try:
            digest, _ = spelling_index(config, mid)
            if not digest or revision_status(config, mid) not in {"legacy", "current"}:
                continue
            source = current_source(config, mid, digest)
            day = meeting_date(config, mid, source)
            if not day:
                continue
        except (OSError, ValueError):
            continue
        weak = {w["index"] for w in decision_warnings(config, mid, source)}
        for index, row in enumerate(source["utterances"]):
            text = row.get("text", "")
            if index in weak or not isinstance(text, str) or not (stage := decision_stage(text)):
                continue
            key = subject(text)
            if len(key) < 3 or not isinstance(row.get("start"), (int, float)):
                continue
            group = _normalize(key)
            groups[group].append(
                dict(
                    meeting_id=mid, day=day, start=row["start"], title=key, text=text, stage=stage
                )
            )
    results = []
    for events in groups.values():
        previous = None
        names: dict[str, dict[str, Any]] = {}
        for event in sorted(events, key=lambda e: (e["day"], e["meeting_id"], e["start"])):
            name = event["title"]
            if names and name not in names:
                other = next(
                    (e for e in names.values() if e["meeting_id"] != event["meeting_id"]), None
                )
                if other:
                    results.append({"kind": "merge", "before": other, "after": event})
            names[name] = event
            if event["stage"] not in _CONFIRMED or uncertain_decision(event["text"]):
                continue
            if event["stage"] in {"결정 철회", "완료"}:
                previous = None
                continue
            body = event["text"].partition(name)[-1]
            parts = re.split(r"에서|대신|→|->", body, maxsplit=1)
            value = _fields(parts[-1])
            if not value:
                continue
            if previous and previous[0]["day"] < event["day"]:
                # 의도한 변경은 이력에만 남긴다. 명시한 변경 전 값이 다르면 확인을 요청한다.
                expected = value
                if event["stage"] in _CHANGE or len(parts) == 2:
                    expected = _fields(parts[0]) if len(parts) == 2 else {}
                    if len(parts) == 2 and "선택" in value and not expected:
                        expected = (
                            {"선택": _normalize(parts[0].strip().split()[-1])}
                            if parts[0].strip()
                            else {}
                        )
                if _different(previous[1], expected):
                    results.append({"kind": "conflict", "before": previous[0], "after": event})
            previous = (event, value)
    return sorted(results, key=lambda r: r["after"]["day"], reverse=True)
