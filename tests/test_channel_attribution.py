"""분리 녹음의 중복, 겹말, 지연 변화와 보관 안전성 회귀 검사."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from config import AppConfig, PathsConfig, SplitTrackProcessingConfig
from core.agenda_records import _fact_ref, _restore_fact
from core.channel_attribution import REVIEW_SPEAKER, replay_windows, stable_short_path
from core.cohere_backend import CohereBackend
from core.mic_transcription import _new_mic_rows
from core.recording_channels import prepare_recording_track
from core.wiki.person_identity import is_named_person_identity
from steps.diarizer import DiarizationResult, DiarizationSegment
from steps.merger import MergedResult, Merger
from steps.recorder import AudioDevice, AudioRecorder
from steps.transcriber import TranscriptResult, TranscriptSegment
from steps.zoom_capture_session import ChannelActivity


def _segment(text: str, t: float, speaker: str | None = None) -> TranscriptSegment:
    """한 단어를 200ms씩 차지하도록 만든다."""
    words = [
        {"word": word, "start": t + i / 5, "end": t + (i + 1) / 5}
        for i, word in enumerate(text.split())
    ]
    return TranscriptSegment(text, t, t + len(words) / 5, speaker=speaker, words=words)


def _inputs() -> tuple[TranscriptResult, DiarizationResult]:
    segments = [
        _segment("금요일 오전까지 자료를", 0),
        _segment("전달해 드리겠습니다", 0.6),
        _segment("금요일 오전까지 자료를 전달해 드리겠습니다 네 제가 확인할게요", 0.03, "나"),
    ]
    return (
        TranscriptResult(
            segments, "", "ko", "test", separate_mic_track=True, echo_windows=[(0.0, 1.0, 0.03)]
        ),
        DiarizationResult(
            [DiarizationSegment("A", 0, 0.6), DiarizationSegment("B", 0.6, 1.0)], 2, "test"
        ),
    )


async def test_cross_row_echo_preserves_overlap_and_checkpoint(tmp_path: Path) -> None:
    """내 발화 한 행과 상대 두 행을 비교한 뒤 내 대답과 원문 모두 보존한다."""
    tx, dia = _inputs()
    before = tx.to_dict()
    path = tmp_path / "stt.json"
    tx.save_checkpoint(path)
    merged = await Merger().merge(TranscriptResult.from_checkpoint(path), dia)
    assert tx.to_dict() == before
    assert [(u.speaker, u.text) for u in merged.utterances] == [
        ("A", "금요일 오전까지 자료를"),
        ("B", "전달해 드리겠습니다"),
        ("나", "네 제가 확인할게요"),
    ]
    assert merged.echo_folds[0]["text"] == "금요일 오전까지 자료를 전달해 드리겠습니다"
    saved = tmp_path / "merge.json"
    merged.save_checkpoint(saved)
    assert MergedResult.from_checkpoint(saved) == merged
    assert not _new_mic_rows(
        merged.to_dict(), [{"start": 0.2, "end": 0.5, "text": "또 넣지 않기"}], 0
    )


@pytest.mark.parametrize("case", ["unmarked", "legacy", "no_alignment", "unrelated", "late"])
async def test_never_hide_unproven_speech(case: str) -> None:
    tx, dia = _inputs()
    if case == "unmarked":
        tx.separate_mic_track = False
    if case == "legacy":
        tx.echo_windows = None
    if case == "no_alignment":
        tx.segments[-1].words = []
    if case == "unrelated":
        tx.echo_windows = []
    if case == "late":
        tx.segments[-1] = _segment(tx.segments[-1].text, 2, "나")
    merged = await Merger().merge(tx, dia)
    assert not merged.echo_folds
    if case == "unrelated":
        assert merged.utterances[1].speaker == REVIEW_SPEAKER
        assert not is_named_person_identity(REVIEW_SPEAKER)
    assert sum("확인할게요" in u.text for u in merged.utterances) == 1


async def test_different_amount_and_short_agreement_survive() -> None:
    tx, dia = _inputs()
    tx.segments = [
        _segment("네 금요일 오전까지 자료를 전달해 드리겠습니다 13명", 0),
        _segment("네 금요일 오전까지 자료를 전달해 드리겠습니다 30명", 0.03, "나"),
    ]
    merged = await Merger().merge(tx, dia)
    assert [u.text for u in merged.utterances if u.speaker == "나"] == ["네", "30명"]
    assert all("30명" not in row["text"] for row in merged.echo_folds)


@pytest.mark.parametrize(
    ("remote", "local"),
    [("15배", "1.5배"), ("10%", "-10%"), ("10", "10%"), ("13명", "3명"), ("1.5배", "15배")],
)
async def test_quantity_correction_is_not_echo(remote: str, local: str) -> None:
    """숫자·부호가 다른 마이크 쪽 정정 발언은 긴 공통 문장 옆에서도 남긴다."""
    tx, dia = _inputs()
    common = "다음 분기 매출 성장 목표를 확인했습니다"
    tx.segments = [_segment(f"{remote} {common}", 0), _segment(f"{local} {common}", 0.03, "나")]
    result = await Merger().merge(tx, dia)
    assert [row.text for row in result.utterances if row.speaker == "나"] == [local]
    assert [row["text"] for row in result.echo_folds] == [common]


@pytest.mark.parametrize("windows", [[[]], [["0", 1, 0]], [[0, 1, -1]], [[0, 80, 0]], [None]])
async def test_invalid_waveform_evidence_keeps_original(tmp_path: Path, windows: list) -> None:
    """체크포인트의 파형 정보가 손상되면 기존 전사문을 그대로 보존한다."""
    tx, dia = _inputs()
    tx.echo_windows = windows
    path = tmp_path / "stt.json"
    tx.save_checkpoint(path)
    restored = TranscriptResult.from_checkpoint(path)
    result = await Merger().merge(restored, dia)
    assert not result.echo_folds
    assert [row.text for row in result.utterances if row.speaker == "나"] == [tx.segments[-1].text]


async def test_invalid_remote_word_times_do_not_support_folding() -> None:
    tx, dia = _inputs()
    tx.segments[0].start = 10
    tx.segments[0].end = 11
    result = await Merger().merge(tx, dia)
    assert not result.echo_folds
    assert [row.text for row in result.utterances if row.speaker == "나"] == [tx.segments[-1].text]


async def test_split_speaker_accumulation_and_ambiguous_word() -> None:
    tx, dia = _inputs()
    tx.segments = [_segment("자료 말씀", 0)]
    dia.segments = [
        DiarizationSegment("A", 0, 0.07),
        DiarizationSegment("B", 0.07, 0.16),
        DiarizationSegment("A", 0.16, 0.2),
        DiarizationSegment("B", 0.2, 0.4),
        DiarizationSegment("C", 0.2, 0.4),
    ]
    merged = await Merger().merge(tx, dia)
    assert [(u.text, u.speaker) for u in merged.utterances] == [("자료", "A"), ("말씀", "UNKNOWN")]


def test_clock_evidence_uses_real_delay_and_tracks_changes() -> None:
    rate = 8000
    far = np.random.default_rng(4).normal(0, 0.02, rate * 7).astype("float32")
    x = far[rate - 240 : -240]
    windows = replay_windows(x, far, rate, 0)
    assert len(windows) == 6 and stable_short_path(windows, 0.28)
    assert windows[0][2] == pytest.approx(0.03)
    assert not stable_short_path(windows + [(10.0, 11.0, 0.5)], 0.28)
    assert not stable_short_path(windows[:1], 0.28)
    assert not replay_windows(np.zeros_like(x), far, rate, 0)


def test_residual_gain_is_local_and_does_not_change_source(tmp_path: Path) -> None:
    file = tmp_path / "mic.wav"
    sf.write(file, np.full(32000, 0.002), 16000)
    before = file.read_bytes()
    result = prepare_recording_track(
        file, SplitTrackProcessingConfig(speech_verification=False), -36, gain_guard=[(0.0, 1.0)]
    )
    assert result is not None
    samples = sf.read(result.path)[0]
    assert samples[0] == sf.read(file)[0][0] and samples[-1] > samples[0] * 5
    assert before == file.read_bytes()


def test_ctc_retry_only_for_frame_shortage() -> None:
    backend = CohereBackend.__new__(CohereBackend)
    backend.model = MagicMock()
    response = SimpleNamespace(
        segments=[{"text": "확인", "start": 0.0, "end": 0.3}], text="확인", language="ko"
    )
    backend.model.generate.side_effect = [
        ValueError("Not enough audio frames for the transcript's CTC labels"),
        response,
    ]
    result = backend.transcribe("x", language="ko", word_timestamps=True)
    assert result["segments"] == response.segments
    assert [call.kwargs["word_timestamps"] for call in backend.model.generate.call_args_list] == [
        True,
        False,
    ]
    backend.model.generate.side_effect = ValueError("invalid file")
    with pytest.raises(ValueError, match="invalid file"):
        backend.transcribe("x", language="ko", word_timestamps=True)


def test_reviewed_first_person_is_not_assigned_to_me() -> None:
    """화자 확인 전까지 일인칭 후속 업무의 담당자를 추정하지 않는다."""
    text = "제가 확인할게요."
    ref = _fact_ref("action", text, 1, "spoken")
    assert _restore_fact(ref, text, speaker="나").owner == "나"
    assert _restore_fact(ref, text, speaker=REVIEW_SPEAKER).owner is None
    assert _restore_fact(ref, text, speaker="UNKNOWN").owner is None


def test_weak_channel_and_input_mode(tmp_path: Path) -> None:
    activity = ChannelActivity()
    for t in range(1, 130):
        activity.observe(t * 0.25, -75, -32)
    assert activity.weak == "mic" and activity.quiet is None
    activity.observe(33, -17, -18)
    assert activity.weak is None
    rec = AudioRecorder(AppConfig(paths=PathsConfig(base_dir=str(tmp_path))))
    rec._current_device = AudioDevice(1, "Built-in")
    assert rec.get_status()["capture_mode"] == "mic"
    rec._current_device = AudioDevice(2, "BlackHole", is_blackhole=True)
    assert rec.get_status()["capture_mode"] == "system"
    rec._current_device = AudioDevice(3, "Aggregate", is_aggregate=True)
    assert rec.get_status()["capture_mode"] == "mixed"
    rec._split_level_meter = True
    assert rec.get_status()["capture_mode"] == "split"
