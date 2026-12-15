"""고정한 합성 음성의 전사 결과로 복기 효과를 격리 재생한다. 모델이나 개인 자료는 열지 않는다."""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import permutations
from pathlib import Path
from typing import Any
from unittest.mock import patch

from config import AppConfig, PathsConfig
from core import correction_memory as memory
from core import user_settings
from core.agenda_records import refresh_agenda_records
from core.listening_review import mark_reviewed
from core.stt_quality_metrics import calculate_text_error_rates
from tests.test_topic_history import _history, _timeline


@contextmanager
def isolated() -> Iterator[AppConfig]:
    """표기 근거와 검색 DB를 매 조건마다 새로 만든다."""
    with tempfile.TemporaryDirectory() as root:
        cfg = AppConfig(paths=PathsConfig(base_dir=str(Path(root).resolve())))
        with patch.object(user_settings, "get_config", return_value=cfg):
            user_settings.invalidate_cache()
            try:
                yield cfg
            finally:
                user_settings.invalidate_cache()


def observe(cfg: AppConfig, case: dict[str, Any], count: int) -> None:
    """앞선 회의의 대본으로만 검수를 모사한다. 평가 회의는 근거로 쓰지 않는다."""
    assert count <= case["history"]
    for i in range(count):
        mid = f"meeting_202601{i + 1:02d}_130000"
        rows = [
            dict(
                original_text=hyp,
                text=case["templates"][i].replace("{}", term),
                speaker="S1",
                start=j * 5.0,
                end=j * 5.0 + 4.0,
            )
            for j, (term, hyp) in enumerate(zip(case["terms"], case["asr"][i], strict=True))
        ]
        source = {"utterances": rows}
        for j, row in enumerate(rows):
            mark_reviewed(source, j, row["original_text"])
        path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        refresh_agenda_records(cfg, mid)
        for item in memory.patterns(cfg):
            if item.status == "review":
                memory.review(cfg, item.key, item.revision, "apply")


def _matches_term(term: str, text: str) -> bool:
    """제품명의 일부가 우연히 포함된 경우를 제외하고 대소문자도 대조한다."""
    return any(m[0] == term for m in memory._word(term).finditer(text))


def compare(cfg: AppConfig, case: dict[str, Any], mode: str = "replay") -> dict[str, Any]:
    """같은 평가 회의에서 문자·어절 오류와 제품 표기 실패를 별도로 센다."""
    errors = chars = word_errors = words = exact = spoiled = samples = diffs = 0
    requests = sentences = 0
    for i in range(case["history"], len(case["asr"])):
        asr = case["asr"][i]
        _, rules = memory.correction_plan(cfg, f"meeting_202601{i + 1:02d}_130000", [asr])
        pending = memory.uncertain_occurrences(rules, asr) if mode == "replay" else {}
        for j, (term, raw) in enumerate(zip(case["terms"], asr, strict=True)):
            key = f"{i + 1}-{j + 1}"
            truth = case["templates"][i].replace("{}", term)
            baseline = case["unassisted"].get(key, raw)
            if mode == "replay":
                hold = memory.blocked_context_change(rules, raw, baseline)
                output = raw if hold else memory.apply_verified(rules, raw, baseline)
                requests += hold or str(j) in pending
            else:
                output = case.get(mode, {}).get(key, raw)
            diffs += output != case["verified"].get(key, raw)
            metric = calculate_text_error_rates(truth, output)
            chars += metric.reference_chars
            errors += round(metric.cer * metric.reference_chars)
            words += metric.reference_words
            word_errors += round(metric.wer * metric.reference_words)
            exact += _matches_term(term, output)
            spoiled += _matches_term(term, baseline) and not _matches_term(term, output)
            sentences += truth == output
            samples += 1
    return dict(
        chars=chars,
        errors=errors,
        cer=round(errors / chars * 100, 2),
        wer=round(word_errors / words * 100, 2),
        exact=exact,
        samples=samples,
        spoiled=spoiled,
        context_review=requests,
        exact_sentences=sentences,
        diffs_vs_recorded=diffs,
    )


def progression(case: dict[str, Any], *, agenda: bool) -> list[dict[str, Any]]:
    """같은 네 가지 표기 조합을 쓴 안건을 표기 승인 전후에 조회한다."""
    lines = [
        "리캡 노션 배포는 3월 11일에 진행하기로 했습니다.",
        "Recap 노션 배포는 3월 11일에서 3월 12일로 변경했습니다.",
        "리캡 Notion 배포는 3월 12일에서 3월 13일로 변경했습니다.",
        "Recap Notion 배포는 3월 13일에서 3월 14일로 변경했습니다.",
    ]
    result = []
    for count in range(case["history"] + 1):
        with isolated() as cfg:
            observe(cfg, case, count)
            row = dict(
                prior=count,
                active=len(memory.patterns(cfg, approved_only=True)),
                **compare(cfg, case),
            )
            if agenda:
                _timeline(cfg, lines, [1, 3, 0, 2])
                answer, quotes = _history(cfg, "Recap Notion 배포")
                row["cited"] = len(set(quotes) & set(lines))
                row["full_history"] = quotes == lines[::-1] and "일정 변경 기록" in answer
            result.append(row)
    return result


def order_study(cancel: bool) -> dict[str, int]:
    """6회분의 날짜를 유지하고 임시 FTS에 넣는 순서만 720가지로 바꾼다."""
    topic = "젠데스크 모듈 배포"
    lines = [f"{topic}는 3월 11일에 진행하기로 했습니다."] + [
        f"{topic}는 3월 {n}일에서 3월 {n + 1}일로 변경했습니다." for n in range(11, 16)
    ]
    if cancel:
        lines[-1] = f"{topic}는 취소됐습니다."
    latest = full = total = 0
    with isolated() as cfg:
        _timeline(cfg, lines, list(range(len(lines))))
        with sqlite3.connect(cfg.paths.resolved_meetings_db) as db:
            rows = db.execute("SELECT * FROM chunks_fts ORDER BY meeting_id").fetchall()
            assert len(rows) == 6
            for order in permutations(rows):
                db.execute("DELETE FROM chunks_fts")
                db.executemany("INSERT INTO chunks_fts VALUES(?,?,?,?,?,?,?,?)", order)
                db.commit()
                answer, quotes = _history(cfg, topic)
                latest += lines[-1] in quotes
                full += quotes == lines[::-1] and "일정 변경 기록" in answer
                total += 1
    return dict(total=total, latest=latest, full=full)


def main() -> str:
    """외부 전송 없이 집계 결과만 반환한다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", action="store_true", help="두 시나리오의 전체 색인 순서 검사")
    args = parser.parse_args()
    cases = json.loads(
        Path(__file__).with_name("meeting_memory_cases.json").read_text(encoding="utf-8")
    )
    output: dict[str, Any] = {}
    for name, case in cases.items():
        with isolated() as cfg:
            observed = {
                k: compare(cfg, case, k)
                for k in ("raw", "unassisted", "hints", "verified")
                if k == "raw" or k in case
            }
        output[name] = dict(recorded=observed, replay=progression(case, agenda=name == "mixed"))
    if args.orders:
        output["change"] = order_study(False)
        output["cancel"] = order_study(True)
    return json.dumps(output, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    import sys

    sys.stdout.write(main() + "\n")
