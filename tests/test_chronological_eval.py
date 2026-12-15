"""운영 회의를 열지 않고 시간 누설, 출처 변경, 표본 중복과 기억 조건을 검사한다."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from evals import chronological as study
from steps.corrector import CorrectedResult, CorrectedUtterance


@pytest.fixture
def corpus(tmp_path: Path) -> study.Row:
    """같은 날 세 차례 회의에서 뒤의 한 건만 두 선행 검수를 이용할 수 있다."""
    gold: study.Row = dict(schema=1, meetings=[], speech=[], terms=[], queries=[])
    for i, word in enumerate(["단자", "장비", "점검"]):
        mid = f"meeting_20260101_{i + 1:02d}0000"
        cp = tmp_path / "checkpoints" / mid
        cp.mkdir(parents=True)
        line = f"네트워크 허브 {word}입니다."
        t = CorrectedUtterance(line, line, "A", 0.0, 2.5)
        utterance = CorrectedResult([t], 1, "recording.wav")
        source = cp / "correct.json"
        utterance.save_checkpoint(source)
        raw = cp / "transcribe.json"
        raw.write_text(json.dumps(dict(segments=[t.to_dict()])))
        wav = tmp_path / "audio_input" / f"{mid}.wav"
        wav.parent.mkdir(exist_ok=True)
        wav.write_bytes(bytes([i]))
        gold["meetings"].append(
            dict(
                name=mid,
                raw=study._checksum(raw),
                source=study._checksum(source),
                audio=study._checksum(wav),
                model="unknown",
            )
        )
        gold["speech"].append(dict(i=i, j=0, text=line, kind="random", blind=True))
        gold["terms"].append(dict(i=i, j=0, alias="허브", term="Hub"))
        gold["queries"].append(
            dict(
                id=f"q{i}",
                topic="네트워크",
                question=f"네트워크 {word} 내용",
                cut=i,
                refs=[[i, 0]],
                quotes=[line],
                kind="single",
            )
        )
    return gold


@pytest.mark.parametrize(
    "defect", ["future", "negative", "quote", "order", "duplicate", "audio", "leak", "timing"]
)
def test_reject_untrustworthy_gold(tmp_path: Path, corpus: study.Row, defect: str) -> None:
    study.verify(corpus, tmp_path)
    q = corpus["queries"][0]
    if defect == "future":
        q.update(refs=[[1, 0]], quotes=corpus["queries"][1]["quotes"])
    elif defect == "negative":
        q.update(refs=[[-1, 0]], quotes=corpus["queries"][-1]["quotes"])
    elif defect == "quote":
        q["quotes"][0] += "!"
    elif defect == "order":
        corpus["meetings"].reverse()
    elif defect == "duplicate":
        corpus["terms"].append(corpus["terms"][0])
    elif defect == "audio":
        next((tmp_path / "audio_input").glob("*.wav")).write_bytes(b"changed")
    elif defect == "leak":
        q["topic"] = "정답에서 고른 단어"
    elif defect == "timing":
        first = corpus["meetings"][0]
        raw = tmp_path / "checkpoints" / first["name"] / "transcribe.json"
        raw.write_text(json.dumps(dict(segments=[dict(start=0.25, end=2.5)])))
        first["raw"] = study._checksum(raw)
    with pytest.raises(ValueError):
        study.verify(corpus, tmp_path)


@pytest.mark.asyncio
async def test_no_current_feedback_or_cross_condition_index(
    tmp_path: Path,
    corpus: study.Row,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Encoder:
        def encode(self, texts: list[str], **kwargs: Any) -> Any:
            return np.ones((len(texts), 1))

    monkeypatch.setattr(study, "load_cached", lambda _: Encoder())
    observed = []
    real = study._hits

    def hits(
        cfg: Any, query: str, chunks: list[study.Row], vectors: dict[str, Any], spelling: Any
    ) -> Any:
        observed.append(len({c["meeting_id"] for c in chunks}))
        return real(cfg, query, chunks, vectors, spelling)

    monkeypatch.setattr(study, "_hits", hits)
    results = await study.run(corpus, tmp_path)
    assert observed == [1, 2, 3] * len(results)
    assert [r["hit"] for r in results["rolling"]["style"]] == [0, 0, 1]
    assert [r["verified_suggestion"] for r in results["rolling"]["style"]] == [0, 1, 0]
    assert all(not r["offered"] for r in results["none"]["style"])
    assert all(not x["hit"] for x in results["none"]["style"])
    assert results["none"]["search"] == results["speech_only"]["search"]
    assert results["rolling"]["speech"] == results["none"]["speech"]
    assert [v["changed"] for v in results["rolling"]["trace"]] == [0, 0, 1]
    study.verify(corpus, tmp_path)


@pytest.mark.asyncio
async def test_spoken_comparison_does_not_change_gold_or_lose_baseline(
    tmp_path: Path, corpus: study.Row, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Encoder:
        def encode(self, texts: list[str], **kwargs: Any) -> Any:
            return np.ones((len(texts), 1))

    monkeypatch.setattr(study, "load_cached", lambda _: Encoder())
    first = corpus["meetings"][0]
    cp = tmp_path / "checkpoints" / first["name"] / "correct.json"
    result = CorrectedResult.from_checkpoint(cp)
    row = result.utterances[0]
    row.text = row.text.replace("단자", "단자용")
    row.was_corrected = True
    result.save_checkpoint(cp)
    first["source"] = study._checksum(cp)
    corpus["queries"][0]["quotes"] = [row.text]
    results = await study.run(corpus, tmp_path, compare_spoken=True)
    assert set(results) == {"rolling", "spoken"}
    assert results["rolling"]["speech"]["random/memory"]["edits"] == 1
    assert results["spoken"]["speech"]["random/memory"]["edits"] == 0
    assert results["spoken"]["speech"]["random/baseline"]["edits"] == 1
    assert results["spoken"]["trace"][0]["protected"] == 1
    study.verify(corpus, tmp_path)


def test_mrr_requires_evidence_and_full_requires_every_source() -> None:
    target = {("A", 0), ("B", 1)}
    out = study._score(target, [{("A", 1)}, {("B", 1)}, {("B", 1)}])
    assert out == dict(hit1=0, hit5=1, rr=0.5, found=1, needed=2, full=0, rank=2)
    assert study._score(target, [])["rr"] == 0
