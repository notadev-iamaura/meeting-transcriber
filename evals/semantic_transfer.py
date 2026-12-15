"""검수 회의와 겹치지 않는 의역·동음이의어에 동일한 운영 판정 경로를 적용한다."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from core import correction_memory as memory
from core.model_manager import ModelLoadManager
from core.spelling_semantics import resolve_contexts
from evals.meeting_memory import isolated
from evals.memory_generalization import TRANSFER, Usage, _approve


async def evaluate(cases: tuple[Usage, ...], manager: ModelLoadManager) -> dict[str, int]:
    """표기마다 별도 저장소에서 과거 두 건을 승인한다. 두 조건의 입력과 판정 기준은 같다."""
    counts = dict(
        total=len(cases),
        active=0,
        before=0,
        after=0,
        preserved_before=0,
        preserved_after=0,
        review=0,
        new_false_edits=0,
        literal_before=0,
        literal_after=0,
    )
    for u in cases:
        with isolated() as cfg:
            _approve(cfg, (u,))
            texts = [u.paraphrase, u.different] + ([u.same] if u.same else [])
            _, rules = memory.correction_plan(cfg, "future", [texts])
            counts["active"] += int(any(p.alias == u.alias and p.term == u.term for p in rules))
            expanded = await resolve_contexts(cfg, manager, rules, texts)
            counts["new_false_edits"] += int(
                memory.apply_verified(rules, u.different, u.different) == u.different
                and memory.apply_verified(expanded, u.different, u.different) != u.different
            )
            for key, current in [("before", rules), ("after", expanded)]:
                source, other = texts[:2]
                expected = source.replace(u.alias, u.term)
                if source == expected or u.alias not in other:
                    raise ValueError("대조 쌍에 표기가 없습니다.")
                counts[key] += int(memory.apply_verified(current, source, source) == expected)
                counts[f"preserved_{key}"] += int(
                    memory.apply_verified(current, other, other) == other
                )
                if u.same:
                    counts[f"literal_{key}"] += int(
                        memory.apply_verified(current, u.same, u.same)
                        == u.same.replace(u.alias, u.term)
                    )
            counts["review"] += int("0" in memory.uncertain_occurrences(expanded, [u.paraphrase]))
    return counts


async def main() -> None:
    """개발 표본과 분리한 두 시험군을 실행한다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blind", type=Path)
    args = parser.parse_args()
    groups: dict[str, tuple[Usage, ...]] = {"regression": TRANSFER}
    paths = (
        {"independent": args.blind}
        if args.blind
        else {
            "challenge": Path(__file__).with_name("semantic_challenge.json"),
            "holdout": Path(__file__).with_name("semantic_holdout.json"),
        }
    )
    for group, path in paths.items():
        rows = json.loads(path.read_text(encoding="utf-8"))
        groups[group] = tuple(
            Usage(r["alias"], r["term"], tuple(r["history"]), "", r["different"], r["same"])
            for r in rows
        )
    manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
    async with manager.residency_scope("e5", reuse_key="correction-context-cpu"):
        result = {key: await evaluate(cases, manager) for key, cases in groups.items()}
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
