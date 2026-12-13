"""짧은 발화의 음향 근거, 채널 혼동 방지와 체크포인트를 검사한다."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
import soundfile as sf

from core.channel_attribution import REVIEW_SPEAKER
from core.short_replies import ReplyClip, _gaps, find_reply_clips, recognize_reply
from steps.diarizer import DiarizationResult, DiarizationSegment
from steps.merger import Merger
from steps.transcriber import TranscriptResult, TranscriptSegment


def _dialogue() -> TranscriptResult:
    """동일 단어가 재생된 사이에 짧은 응답이 들어갈 수 있는 분리 녹음이다."""
    segments = []
    for speaker, lag in [(None, 0.0), ("나", 0.03)]:
        words = [
            {"word": "마감일까지", "start": 1.0 + lag, "end": 1.5 + lag},
            {"word": "검토하고", "start": 1.5 + lag, "end": 2.0 + lag},
            {"word": "결과를", "start": 3.0 + lag, "end": 3.5 + lag},
            {"word": "알려주세요", "start": 3.5 + lag, "end": 4.0 + lag},
        ]
        segments.append(
            TranscriptSegment(
                "마감일까지 검토하고 결과를 알려주세요",
                1.0 + lag,
                4.0 + lag,
                speaker=speaker,
                words=words,
            )
        )
    return TranscriptResult(
        segments,
        "",
        "ko",
        "test",
        separate_mic_track=True,
        echo_windows=[(i, i + 1, 0.03) for i in range(5)],
    )


@pytest.mark.parametrize("kind", ["voice", "remote", "quiet", "click", "disabled", "missing"])
def test_replay_alone_cannot_create_a_reply(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """전사 모델이 항상 대답을 반환해도 원음 근거가 없으면 후보조차 만들지 않는다."""
    rate = 16000
    tx = _dialogue()
    far = np.random.default_rng(73).normal(0, 0.06, rate * 5)
    if kind != "remote":
        far[2 * rate : 3 * rate] = 0
    mic = np.pad(far[:-480], (480, 0)) * 0.8
    if kind == "voice":
        tx.segments.append(tx.segments[-1])
    if kind in {"voice", "disabled", "missing"}:
        mic[39000:42200] += 0.08 * np.hanning(3200) * np.sin(np.arange(3200) * 0.24)
    if kind == "click":
        mic[41000] = 0.9
    if kind == "missing":
        tx.echo_windows = None
    a, b = tmp_path / "mic.wav", tmp_path / "far.wav"
    sf.write(a, mic, rate)
    sf.write(b, far, rate)
    before = a.read_bytes(), b.read_bytes()
    monkeypatch.setattr("silero_vad.load_silero_vad", lambda: object())
    monkeypatch.setattr("core.short_replies._voiced", lambda *_: True)
    clips = find_reply_clips(tx, a, b, 0 if kind == "disabled" else 2)
    assert (a.read_bytes(), b.read_bytes()) == before
    if kind == "voice":
        assert len(clips) == 1 and not clips[0].remote_speech
        assert 2.03 <= clips[0].start < 2.5 < clips[0].end <= 3.03
    else:
        assert not clips


def _clip(overlap: bool = False) -> ReplyClip:
    samples = np.ones(3200, dtype=np.float32) * 0.1
    return ReplyClip(2.3, 2.5, samples, samples, overlap)


@pytest.mark.parametrize(
    "speaker, recovered", [("나", False), ("나", True), (REVIEW_SPEAKER, True)]
)
def test_existing_caption_blocks_repeated_probe(speaker: str, recovered: bool) -> None:
    """같은 시각에 이미 존재하는 응답은 긴 행 안의 미전사 공백에서 제외한다."""
    tx = _dialogue()
    assert len(list(_gaps(tx))) == 1
    tx.segments.append(
        TranscriptSegment("네", 2.3, 2.5, speaker=speaker, recovered_reply=recovered)
    )
    assert not list(_gaps(tx))


async def test_replay_without_word_alignment_preserves_text_for_review() -> None:
    """단어 정렬이 실패해도 원음상 재생음인 문구를 나에게 귀속하지 않는다."""
    tx = _dialogue()
    tx.segments[1].words = []
    tx.segments[1].replay_dominant = True
    result = await Merger().merge(
        tx, DiarizationResult([DiarizationSegment("A", 0, 5)], 1, "test")
    )
    assert not result.echo_folds
    assert [(u.speaker, u.text) for u in result.utterances] == [
        ("A", tx.segments[0].text),
        (REVIEW_SPEAKER, tx.segments[1].text),
    ]


@pytest.mark.parametrize(
    "outputs",
    [("",), ("네가",), ("네", "예"), ("네", "네", "음"), ("네 네",), ("감사합니다",)],
)
def test_recovery_requires_independent_matching_decodes(outputs: tuple[str, ...]) -> None:
    backend = Mock()
    backend.transcribe.side_effect = [{"text": s} for s in outputs]
    assert recognize_reply(backend, _clip()) is None


@pytest.mark.parametrize("overlap", [False, True])
async def test_reply_inside_one_long_row_survives_merge_and_resume(
    tmp_path: Path, overlap: bool
) -> None:
    backend = Mock()
    backend.transcribe.side_effect = [{"text": s} for s in ("네.", " 네", "네,")]
    reply = recognize_reply(backend, _clip(overlap))
    assert reply is not None and reply.recovered_reply and not reply.words
    tx = _dialogue()
    tx.segments.append(reply)
    path = tmp_path / "tx.json"
    tx.save_checkpoint(path)
    restored = TranscriptResult.from_checkpoint(path)
    assert restored == tx
    result = await Merger().merge(
        restored, DiarizationResult([DiarizationSegment("A", 0, 5)], 1, "test")
    )
    assert [(u.speaker, u.text) for u in result.utterances] == [
        ("A", tx.segments[0].text),
        (REVIEW_SPEAKER if overlap else "나", "네"),
    ]
    assert len(result.echo_folds) == 2
    assert result.echo_folds[0]["end"] < reply.start < reply.end < result.echo_folds[1]["start"]
    assert REVIEW_SPEAKER not in result.speakers


async def test_reply_cancellation_releases_model() -> None:
    from config import AppConfig
    from core.model_manager import ModelLoadManager
    from steps.transcriber import Transcriber

    manager = ModelLoadManager()
    worker = Transcriber(AppConfig(), manager)
    backend = Mock()
    worker._load_backend = Mock(return_value=backend)
    with pytest.raises(asyncio.CancelledError):
        await worker.recognize_short_replies([_clip()], lambda: True)
    backend.transcribe.assert_not_called()
    assert manager.current_model_name is None
