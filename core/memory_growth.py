"""원음 확인과 직접 남긴 검색 평가로만 같은 조건의 초기·최근 회의를 비교한다."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config import AppConfig
from core import user_settings
from core.agenda_records import _turns_digest, reviewed_source
from core.correction_memory import _digest, _meeting_ids, _pairs, _word
from core.io_utils import atomic_write_json_pinned, read_text_no_follow
from core.listening_review import review_for
from core.search_revision import checkpoint_dir, meeting_date, read_source, revision_status

_VOTE_LOCK = threading.Lock()
_PENDING: dict[str, tuple[float, Path, str, str, dict[str, str]]] = {}
_SIZE = 10


def _path(config: AppConfig) -> Path:
    return Path(config.paths.base_dir).expanduser().absolute() / "user_data" / "search_votes.json"


def _votes(config: AppConfig) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(read_text_no_follow(_path(config)))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("검색 평가 파일 형식을 확인해 주세요.")
    return data


def _seal(config: AppConfig, mid: str) -> str:
    _, source = read_source(config, mid)
    if revision_status(config, mid) not in {"legacy", "current"}:
        raise ValueError("편집된 전사문이 아직 검색에 반영되지 않았습니다.")
    return _digest(mid, _turns_digest(source["utterances"]), source.get("search_revision"))


def offer_vote(config: AppConfig, query: str, meeting_ids: list[str]) -> str | None:
    """검색 당시 최신 회의를 기준으로 고정해 결과가 0건인 검색도 평가할 수 있게 한다."""
    from search.source_recall import _readonly_index

    if not isinstance(config, AppConfig) or not config.correction_memory.enabled:
        return None
    try:
        with _readonly_index(config) as db:
            latest = db.execute(
                "SELECT meeting_id FROM chunks_fts WHERE date<>'' ORDER BY date DESC, meeting_id DESC LIMIT 1"
            ).fetchone()
        if not latest:
            return None
        anchor = latest[0]
        sources = {mid: _seal(config, mid) for mid in {*meeting_ids, anchor}}
    except (OSError, ValueError, sqlite3.Error, KeyError):
        return None
    token = secrets.token_hex(24)
    with _VOTE_LOCK:
        while len(_PENDING) >= 256:
            _PENDING.pop(next(iter(_PENDING)))
        _PENDING[token] = (
            time.monotonic(),
            _path(config),
            _digest(anchor),
            _digest(" ".join(query.casefold().split())),
            sources,
        )
    return token


def record_vote(config: AppConfig, token: str, success: bool) -> None:
    """질문과 회의명은 저장하지 않는다. 같은 시점의 같은 질문은 마지막 한 표만 센다."""
    with _VOTE_LOCK:
        item = _PENDING.get(token)
        if (
            not item
            or not config.correction_memory.enabled
            or item[1] != _path(config)
            or time.monotonic() - item[0] > 3600
        ):
            raise ValueError("검색 결과를 다시 열어 평가해 주세요.")
        _, path, anchor, query, sources = item
        if any(_seal(config, mid) != seal for mid, seal in sources.items()):
            raise ValueError("전사 근거가 바뀌어 평가를 저장하지 않았습니다.")
        data = _votes(config)
        data[_digest(anchor, query)] = {
            "anchor": anchor,
            "query": query,
            "success": success,
            "sources": list(sources.values()),
        }
        atomic_write_json_pinned(path, data)
        _PENDING.pop(token)


@dataclass
class _Meeting:
    day: str
    key: str
    model: str
    reviewed: list[tuple[dict[str, Any], dict[str, Any]]]
    votes: dict[str, bool] = field(default_factory=dict)


def _sample(config: AppConfig) -> tuple[list[_Meeting], int]:
    meetings = []
    excluded = 0
    votes = _votes(config)
    seals = set()
    for mid in _meeting_ids(config):
        try:
            if votes:
                # 검색 반영을 기다리는 회의의 평가만 보류한다. 원음 검수는 이미 유효하다.
                try:
                    seals.add(_seal(config, mid))
                except (ValueError, OSError, KeyError):
                    pass
            source = reviewed_source(config, mid)
            if not source:
                continue
            reviews = [
                (row, check)
                for i, row in enumerate(source["utterances"])
                if (check := review_for(source, i))
            ]
            if not reviews:
                continue
            day = meeting_date(config, mid, source)
            raw = json.loads(read_text_no_follow(checkpoint_dir(config, mid) / "transcribe.json"))
            model = raw.get("model") if isinstance(raw, dict) else None
            if not day or not isinstance(model, str) or not model.strip():
                excluded += 1
                continue
            meetings.append(_Meeting(day, mid, model, reviews))
        except (ValueError, OSError, KeyError):
            excluded += 1
    meetings.sort(key=lambda m: (m.day, m.key))
    if not meetings:
        return [], excluded
    result = [m for m in meetings if m.model == meetings[-1].model]
    anchors = {_digest(m.key): m for m in result}
    for vote in votes.values():
        sources = vote.get("sources")
        anchor = vote.get("anchor")
        if (
            isinstance(anchor, str)
            and anchor in anchors
            and isinstance(vote.get("query"), str)
            and type(vote.get("success")) is bool
            and isinstance(sources, list)
            and sources
            and all(isinstance(s, str) and s in seals for s in sources)
        ):
            anchors[anchor].votes[vote["query"]] = vote["success"]
    return result, excluded + len(meetings) - len(result)


def _matched(series: list[dict[str, list[bool]]]) -> dict[str, Any]:
    """기간별 관측 수가 다르면 처음 쪽은 가장 이른 표본, 최근 쪽은 가장 늦은 표본을 고른다."""
    totals = [0, 0]
    count = 0
    for key in series[0].keys() & series[1].keys():
        n = min(len(s[key]) for s in series)
        count += n
        if n:
            totals[0] += sum(series[0][key][:n])
            totals[1] += sum(series[1][key][-n:])
    return {
        "n": count,
        "first": totals[0] if count else None,
        "recent": totals[1] if count else None,
    }


def dashboard(config: AppConfig) -> dict[str, Any]:
    """중복 회의, 모델 불명, 자동 추정 정답과 검수되지 않은 관측은 제외한다."""
    if not config.correction_memory.enabled:
        return {"count": 0, "required": 2 * _SIZE, "metrics": {}}
    meetings, excluded = _sample(config)
    data: dict[str, Any] = {
        "count": len(meetings),
        "excluded": excluded,
        "required": 2 * _SIZE,
        "metrics": {},
    }
    if len(meetings) < 2 * _SIZE:
        return data
    windows = (meetings[:_SIZE], meetings[-_SIZE:])
    data["dates"] = [[w[0].day, w[-1].day] for w in windows]
    data["reviewed"] = [sum(len(m.reviewed) for m in w) for w in windows]
    terms = {item.term for item in user_settings.load_vocabulary().terms if item.enabled}
    first_seen: dict[tuple[str, str], str] = {}
    for m in meetings:
        for row, _ in m.reviewed:
            for pair in _pairs(row):
                terms.add(pair[1])
                first_seen.setdefault(pair, m.day)
    patterns = {term: _word(term) for term in terms}
    samples: dict[str, list[dict[str, list[bool]]]] = {
        name: [defaultdict(list), defaultdict(list)]
        for name in ("terms", "repeat", "harm", "search")
    }
    times: list[float | None] = []
    timed = []
    for i, window in enumerate(windows):
        durations = []
        for m in window:
            for query, success in m.votes.items():
                samples["search"][i][query].append(success)
            for row, check in m.reviewed:
                durations.append(check.get("elapsed_ms"))
                changed = check.get("changed_terms")
                if isinstance(changed, list):
                    for term, pattern in patterns.items():
                        if not any(match[0] == term for match in pattern.finditer(row["text"])):
                            continue
                        wrong = _digest(term) in changed
                        samples["terms"][i][term].append(not wrong)
                        if any(t == term and day < m.day for (_, t), day in first_seen.items()):
                            samples["repeat"][i][term].append(
                                wrong
                                and any(
                                    t == term
                                    and day < m.day
                                    and _word(a).search(row.get("original_text", ""))
                                    for (a, t), day in first_seen.items()
                                )
                            )
                if check.get("automatic_pair") and check.get("impact") in (
                    "improved",
                    "regressed",
                ):
                    samples["harm"][i][check["automatic_pair"]].append(
                        check["impact"] == "regressed"
                    )
        times.append(
            round(sum(d for d in durations if isinstance(d, int)) / (_SIZE * 1000), 1)
            if all(type(d) is int and d > 0 for d in durations)
            else None
        )
        timed.append(sum(type(d) is int and d > 0 for d in durations))
    data["coverage"] = {
        key: [sum(len(rows) for rows in window.values()) for window in sample]
        for key, sample in samples.items()
    }
    data["coverage"]["seconds"] = timed
    data["metrics"] = {key: _matched(value) for key, value in samples.items()}
    data["metrics"]["seconds"] = {
        "first": times[0],
        "recent": times[1],
        "n": _SIZE if None not in times else 0,
    }
    return data
