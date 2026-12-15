"""소유자 전용 평가표를 시간순으로 재생한다. 원본과 사용자의 검수·검색 저장소는 변경하지 않는다."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from config import AppConfig
from core import correction_memory as memory
from core.agenda_records import refresh_agenda_records
from core.listening_review import application_proof, mark_reviewed
from core.model_manager import ModelLoadManager, await_native_inference
from core.spelling_semantics import load_cached, resolve_contexts
from core.stt_quality_metrics import calculate_text_error_rates
from core.verbatim_guard import verbatim_risk
from evals.meeting_memory import isolated
from search.hybrid_search import SearchResult, _combine_rrf, _search_fts
from search.source_answers import build_source_candidates
from search.topic_evidence import history_evidence
from steps.chunker import Chunker
from steps.corrector import CorrectedResult
from steps.embedder import EmbeddedChunk, _ensure_fts_table, _store_chunks_fts

Row = dict[str, Any]


def _checksum(path: Path) -> str:
    """원음은 메모리에 복사하지 않고 읽기만 한다."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("원본 파일을 확인할 수 없습니다.")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(gold: Row, base: Path) -> None:
    """날짜 역전, 전사 변경, 평가 중복, 미래 출처 또는 원문과 불일치하는 정답을 거부한다."""
    names = [r["name"] for r in gold["meetings"]]
    if gold["schema"] != 1 or not names or sorted(set(names)) != names:
        raise ValueError("회의 정렬 또는 중복 오류")
    turns = []
    for record in gold["meetings"]:
        mid = record["name"]
        if not re.fullmatch(r"meeting_\d{8}_\d{6}", mid):
            raise ValueError("회의 ID 형식 오류")
        datetime.strptime(mid, "meeting_%Y%m%d_%H%M%S")
        folder = base / "checkpoints" / mid
        if (
            folder.is_symlink()
            or (base / "checkpoints").is_symlink()
            or (base / "audio_input").is_symlink()
        ):
            raise ValueError("연결된 경로는 사용하지 않습니다.")
        sources = {
            "raw": folder / "transcribe.json",
            "source": folder / "correct.json",
            "audio": base / "audio_input" / f"{mid}.wav",
        }
        if any(_checksum(p) != record[key] for key, p in sources.items()):
            raise ValueError("고정한 원문 또는 원음이 변경되었습니다.")
        raw = json.loads(sources["raw"].read_text(encoding="utf-8"))
        rows = json.loads(sources["source"].read_text(encoding="utf-8"))["utterances"]
        if (raw.get("model") or "unknown") != record["model"] or any(
            (x["start"], x["end"]) != (y["start"], y["end"])
            for x, y in zip(rows, raw["segments"], strict=True)
        ):
            raise ValueError("모델 또는 발화 경계 불일치")
        turns.append(rows)
    for group in ("speech", "terms"):
        seen = set()
        for row in gold[group]:
            i, j = row["i"], row["j"]
            if not 0 <= i < len(turns) or not 0 <= j < len(turns[i]) or (i, j) in seen:
                raise ValueError("발화 표본 중복 또는 위치 오류")
            seen.add((i, j))
            if group == "speech" and not row["text"].strip():
                raise ValueError("빈 원음 정답")
            if (
                group == "terms"
                and len(memory._word(row["alias"]).findall(turns[i][j]["text"])) != 1
            ):
                raise ValueError("표기 적용 위치가 모호합니다.")
    questions = set()
    for q in gold["queries"]:
        if (
            not q["topic"].strip()
            or q["topic"] not in q["question"]
            or not q["refs"]
            or q["question"] in questions
            or len(set(map(tuple, q["refs"]))) != len(q["refs"])
        ):
            raise ValueError("중복 또는 잘못된 안건 질문")
        questions.add(q["question"])
        for (i, j), quote in zip(q["refs"], q["quotes"], strict=True):
            if (
                not 0 <= i <= q["cut"] < len(turns)
                or not 0 <= j < len(turns[i])
                or turns[i][j]["text"] != quote
            ):
                raise ValueError("미래 근거나 인용 불일치")


def _review(cfg: AppConfig, mid: str, rows: list[Row]) -> None:
    """현재 회의를 모두 채점한 뒤에만 모의 검수와 승인 절차를 실행한다."""
    if not rows:
        return
    source = {"utterances": rows}
    for j, row in enumerate(rows):
        mark_reviewed(source, j, row["original_text"])
    _save(cfg, mid, source)
    refresh_agenda_records(cfg, mid)
    for rule in memory.patterns(cfg):
        if (
            rule.status == "review"
            and sum(e.listened for e in rule.examples) >= cfg.correction_memory.min_meetings
        ):
            memory.review(cfg, rule.key, rule.revision, "apply")


def _save(cfg: AppConfig, mid: str, source: Row) -> None:
    """격리한 임시 폴더에 한 번만 쓴다."""
    path = cfg.paths.resolved_checkpoints_dir / mid / "correct.json"
    path.parent.mkdir(parents=True, exist_ok=False, mode=0o700)
    with path.open("x", encoding="utf-8") as f:
        json.dump(source, f, ensure_ascii=False)


def _count(counter: Counter[str], reference: str, output: str) -> None:
    """회의별 비율을 평균하지 않고 편집 거리와 분모를 합친다."""
    metric = calculate_text_error_rates(reference, output)
    counter.update(
        n=1,
        chars=metric.reference_chars,
        edits=round(metric.cer * metric.reference_chars),
        words=metric.reference_words,
        word_edits=round(metric.wer * metric.reference_words),
    )


def _rank(
    cfg: AppConfig,
    query: str,
    chunks: list[Row],
    vectors: dict[str, Any],
    spelling: memory.Spellings = (),
) -> list[SearchResult]:
    """현재 시점까지만 정확 코사인 순위와 앱의 FTS5·RRF 결합을 적용한다."""
    s = cfg.search
    fetch = s.top_k * 3
    query_vector = vectors[cfg.embedding.query_prefix + query]
    dense = sorted(
        chunks,
        key=lambda c: float(vectors[cfg.embedding.passage_prefix + c["text"]] @ query_vector),
        reverse=True,
    )
    sparse = _search_fts(
        query, cfg.paths.resolved_meetings_db, fetch, strict=True, spelling=spelling
    )
    return _combine_rrf(
        dense[:fetch],
        sparse,
        s.vector_weight,
        s.fts_weight,
        s.rrf_k,
        s.top_k,
        query=query,
        spelling=spelling,
    )


def _hits(
    cfg: AppConfig,
    query: str,
    chunks: list[Row],
    vectors: dict[str, Any],
    spelling: memory.Spellings = (),
) -> list[set[tuple[str, int]]]:
    """정답을 받아 순위를 바꾸지 않는다. 실제로 연결 가능한 발화만 회수한다."""
    ranked = _rank(cfg, query, chunks, vectors, spelling)
    return [
        {
            (row.meeting_id, row.source_index)
            for row in build_source_candidates(cfg, [chunk])
            if not row.context_only
        }
        for chunk in ranked
    ]


def _score(target: set[tuple[str, int]], ranked: list[set[tuple[str, int]]]) -> Row:
    """첫 근거의 순위와 모든 근거를 찾은 경우를 구분한다."""
    rank = next((j for j, items in enumerate(ranked, 1) if items & target), 0)
    found = set().union(*ranked) & target
    return dict(
        rank=rank,
        hit1=int(rank == 1),
        hit5=int(bool(rank)),
        rr=1 / rank if rank else 0,
        found=len(found),
        needed=len(target),
        full=int(found == target),
    )


async def _vectors(
    cfg: AppConfig,
    manager: ModelLoadManager,
    cache: dict[str, Any],
    current: list[EmbeddedChunk],
    queries: list[Row],
) -> None:
    """모든 조건에 같은 모델을 쓰고 접두사가 붙은 동일 입력만 재사용한다."""
    texts = [cfg.embedding.query_prefix + q["question"] for q in queries]
    texts.extend(cfg.embedding.passage_prefix + c.text for c in current)
    missing = list(dict.fromkeys(t for t in texts if t not in cache))
    if missing:
        async with manager.acquire(
            "e5", lambda: load_cached(cfg), reuse_key="correction-context-cpu"
        ) as model:
            vectors = await await_native_inference(
                model.encode,
                missing,
                normalize_embeddings=True,
                batch_size=cfg.embedding.batch_size,
                show_progress_bar=False,
            )
            cache.update(zip(missing, vectors, strict=True))


def _predict(row: Row, plan: list[memory.Pattern], held: bool) -> str:
    """보류된 발화를 제외하고 원래 교정 결과에 기억만 추가로 적용한다."""
    original = str(row["original_text"])
    before = str(row["text"])
    if held:
        return before
    if memory.blocked_context_change(plan, original, before):
        return original
    return memory.apply_verified(plan, original, before)


async def replay(
    gold: Row,
    base: Path,
    cap: int,
    manager: ModelLoadManager,
    cache: dict[str, Any],
    *,
    semantic: bool = True,
    speech_search: bool = False,
    protect_speech: bool = True,
    preserve_spoken_length: bool = False,
) -> Row:
    """같은 회의열에서 검수 범위와 원음 보존 방식을 지정해 재생한다."""
    speech: dict[str, Counter[str]] = {}
    style = []
    search = []
    chunks: list[Row] = []
    meetings = gold["meetings"]
    trace = []
    # 원음 그대로의 검수와 영문 표기 통일 선호 실험은 독립시킨다.
    with isolated() as heard, isolated() as preferred, isolated() as cfg:
        heard.correction_memory.semantic_context = semantic
        preferred.correction_memory.semantic_context = semantic
        _ensure_fts_table(cfg.paths.resolved_meetings_db)
        for i, meeting in enumerate(meetings):
            mid = meeting["name"]
            folder = base / "checkpoints" / mid
            stamp = datetime.strptime(mid, "meeting_%Y%m%d_%H%M%S").date().isoformat()
            raw = json.loads((folder / "transcribe.json").read_text(encoding="utf-8"))["segments"]
            corrected = CorrectedResult.from_checkpoint(folder / "correct.json")
            rows = [r.to_dict() for r in corrected.utterances]
            held = set(corrected.failed_indices)
            stored = [r["text"] for r in rows]
            if protect_speech:
                for j, r in enumerate(rows):
                    if (
                        j not in held
                        and r["was_corrected"]
                        and verbatim_risk(
                            r["original_text"],
                            r["text"],
                            preserve_spoken_length=preserve_spoken_length,
                        )
                    ):
                        r["text"] = r["original_text"]
                        held.add(j)
            texts = [r["original_text"] for r in rows]
            ordinary: list[memory.Pattern] = []
            personal: list[memory.Pattern] = []
            for profile, plan in [(heard, ordinary), (preferred, personal)]:
                _, rules = memory.correction_plan(profile, mid, [texts])
                plan.extend(await resolve_contexts(profile, manager, rules, texts))

            a_feedback = []
            t_feedback = []
            suggestions: dict[int, memory.RepeatSuggestion] = {}
            memory.repeat_checks(preferred, mid, texts, suggestions=suggestions)
            offered = {
                j: item.candidate
                for j, item in suggestions.items()
                if j not in held
                and rows[j]["text"] == texts[j]
                and _predict(rows[j], personal, False) == texts[j]
            }
            improved = worsened = 0
            for sample in gold["speech"]:
                if sample["i"] != i:
                    continue
                j = sample["j"]
                row = rows[j]
                ref = sample["text"]
                predicted = _predict(row, ordinary, j in held)
                before_error = calculate_text_error_rates(ref, stored[j]).cer
                after_error = calculate_text_error_rates(ref, predicted).cer
                improved += int(after_error < before_error)
                worsened += int(after_error > before_error)
                groups = [
                    sample["kind"],
                    f"{sample['kind']}/block{0 if i < 5 else 1 if i < 10 else 2}",
                ]
                if sample["blind"]:
                    groups.append(sample["kind"] + "/double_blind")
                if meeting["model"] != "unknown":
                    groups.append(sample["kind"] + "/model/" + meeting["model"])
                for group in groups:
                    for label, output in (
                        ("raw", raw[j]["text"]),
                        ("baseline", stored[j]),
                        ("memory", predicted),
                    ):
                        _count(speech.setdefault(f"{group}/{label}", Counter()), ref, output)
                a_feedback.append(dict(row, text=ref, original_text=row["text"]))
            for sample in gold["terms"]:
                if sample["i"] != i:
                    continue
                row = rows[sample["j"]]
                before = row["text"]
                target = memory._word(sample["alias"]).sub(sample["term"], stored[sample["j"]])
                j = sample["j"]
                style.append(
                    dict(
                        cut=i,
                        hit=int(_predict(row, personal, j in held) == target),
                        offered=int(j in offered),
                        verified_suggestion=int(offered.get(j) == target),
                    )
                )
                t_feedback.append(dict(row, original_text=before, text=target))

            # 검수 답으로 검색 본문을 덮어쓰지 않는다. 원음과 표기 선호 조건은 분리한다.
            for j, utterance in enumerate(corrected.utterances):
                utterance.text = _predict(
                    rows[j], ordinary if speech_search else personal, j in held
                )
                utterance.was_corrected = utterance.text != utterance.original_text
                if utterance.text != rows[j]["text"] and utterance.was_corrected:
                    corrected.spelling_audit[str(j)] = application_proof(
                        rows[j]["text"], utterance.text
                    )
            changed = sum(
                x.text != r["text"] for x, r in zip(corrected.utterances, rows, strict=True)
            )
            trace.append(
                dict(
                    cut=i,
                    heard_rules=len(ordinary),
                    style_rules=len(personal),
                    changed=changed,
                    protected=len(held) - len(corrected.failed_indices),
                    improved=improved,
                    worsened=worsened,
                    suggestions=len(offered),
                )
            )
            _save(cfg, mid, {"utterances": [u.to_dict() for u in corrected.utterances]})
            current = [
                EmbeddedChunk(
                    f"{mid}_chunk_{c.chunk_index}",
                    c.text,
                    [],
                    mid,
                    stamp,
                    c.speakers,
                    c.start_time,
                    c.end_time,
                    c.chunk_index,
                )
                for c in Chunker(cfg)._create_chunks(corrected, mid, stamp)
            ]
            _store_chunks_fts(current, cfg.paths.resolved_meetings_db, mid)
            chunks.extend(c.to_dict() for c in current)
            queries = [q for q in gold["queries"] if q["cut"] == i]
            await _vectors(cfg, manager, cache, current, queries)
            for q in queries:
                query_links = memory.spelling_links(
                    heard if speech_search else preferred, q["question"]
                )
                ranked = _hits(cfg, q["question"], chunks, cache, query_links)
                links = memory.spelling_links(heard if speech_search else preferred, q["topic"])
                history = [
                    {(r.meeting_id, r.source_index)}
                    for _, turns in history_evidence(cfg, q["topic"], links)
                    for r in turns
                ]
                expected = {(meetings[n]["name"], j) for n, j in q["refs"]}
                search.append(
                    dict(
                        id=q["id"],
                        cut=i,
                        kind=q["kind"],
                        hybrid=_score(expected, ranked),
                        history=_score(expected, history[: cfg.search.top_k]),
                    )
                )
            if i < cap:
                _review(heard, mid, a_feedback)
                _review(preferred, mid, t_feedback)
    return dict(speech=speech, style=style, search=search, trace=trace, chunks=len(chunks))


async def run(gold: Row, base: Path, *, compare_spoken: bool = False) -> Row:
    """전체 검수량 실험 또는 원음 우선 설정만 바꾼 짝비교를 수행한다."""
    verify(gold, base)
    cache: dict[str, Any] = {}
    manager = ModelLoadManager(gpu_cache_cleanup_enabled=False)
    async with manager.residency_scope("e5", reuse_key="correction-context-cpu"):
        count = len(gold["meetings"])
        if compare_spoken:
            results = {
                name: await replay(
                    gold, base, count, manager, cache, preserve_spoken_length=enabled
                )
                for name, enabled in (("rolling", False), ("spoken", True))
            }
        else:
            results = {
                name: await replay(gold, base, n, manager, cache)
                for name, n in [("none", 0), ("first5", 5), ("rolling", count)]
            }
            results["lexical"] = await replay(gold, base, count, manager, cache, semantic=False)
            results["speech_only"] = await replay(
                gold, base, count, manager, cache, speech_search=True
            )
            results["without_guard"] = await replay(
                gold, base, count, manager, cache, protect_speech=False
            )
    verify(gold, base)
    return results


def main() -> None:
    """콘솔에는 전사문, 질의, 원음 경로를 출력하지 않는다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gold", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--base", type=Path, default=Path.home() / ".meeting-transcriber")
    parser.add_argument("--compare-spoken", action="store_true", help="원음 우선 검수 전후만 비교")
    args = parser.parse_args()
    if (
        args.gold.parent.is_symlink()
        or not stat.S_ISDIR(args.gold.parent.stat().st_mode)
        or any(
            p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o077
            for p in [args.gold, args.gold.parent]
        )
        or args.gold.is_symlink()
    ):
        parser.error("소유자 전용 파일과 폴더가 필요합니다.")
    content = args.gold.read_bytes()
    if hashlib.sha256(content).hexdigest() != args.sha256:
        parser.error("고정된 평가표의 해시가 아닙니다.")
    results = asyncio.run(run(json.loads(content), args.base, compare_spoken=args.compare_spoken))
    sys.stdout.write(json.dumps(results, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
