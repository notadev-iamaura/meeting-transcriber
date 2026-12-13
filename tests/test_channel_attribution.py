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
from core.recording_channels import (
    RECORDING_TRACK_COMMENT,
    _replay_dominates,
    dominant_mic_rows,
    prepare_recording_track,
)
from core.wiki.person_identity import is_named_person_identity
from steps.diarizer import DiarizationResult, DiarizationSegment
from steps.merger import MergedResult, Merger
from steps.recorder import AudioDevice, AudioRecorder
from steps.transcriber import TranscriptResult, TranscriptSegment, inspect_audio_path_no_symlinks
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


def _boundary_input() -> tuple[TranscriptResult, DiarizationResult]:
    """한 행만 보면 짧지만 경계를 넘으면 이어지는 상대 재생음이다."""
    tx, dia = _inputs()
    tx.segments = [
        _segment("발표 자료를", 0),
        _segment("보내 주시겠습니다", 0.9),
        _segment("발표 자료를", 0.03, "나"),
        _segment("보내 주시겠습니다", 0.93, "나"),
    ]
    tx.mic_boundary_seconds = 0.5
    tx.echo_windows = [(0, 0.6, 0.03), (0.9, 1.6, 0.03)]
    return tx, dia


async def test_boundary_keeps_gap_outside_both_folds(tmp_path: Path) -> None:
    """두 행을 대조해도 그 사이 원음과 짧은 대답을 한 덩어리로 접지 않는다."""
    tx, dia = _boundary_input()
    path = tmp_path / "transcribe.json"
    tx.save_checkpoint(path)
    result = await Merger().merge(TranscriptResult.from_checkpoint(path), dia)
    assert [part["text"] for part in result.echo_folds] == ["발표 자료를", "보내 주시겠습니다"]
    assert result.echo_folds[0]["end"] == pytest.approx(0.43)
    assert result.echo_folds[1]["start"] == pytest.approx(0.93)
    assert all(row.speaker != "나" for row in result.utterances)
    tx.segments.append(_segment("네", 0.55, "나"))
    result = await Merger().merge(tx, dia)
    assert not result.echo_folds
    assert [u.text for u in result.utterances if u.speaker == "나"] == [
        "발표 자료를",
        "네",
        "보내 주시겠습니다",
    ]


@pytest.mark.parametrize("reason", ["old", "delay", "gap", "number", "unverified", "edited"])
async def test_uncertain_boundary_never_extends_fold(reason: str) -> None:
    tx, dia = _boundary_input()
    if reason == "old":
        tx.mic_boundary_seconds = 0
    elif reason == "delay":
        tx.echo_windows = [(0, 0.6, 0.03), (0.9, 1.6, 0.09)]
    elif reason == "gap":
        tx.segments[-1] = _segment("보내 주시겠습니다", 0.94, "나")
    elif reason == "number":
        tx.segments[0] = _segment("발표 15배", 0)
        tx.segments[2] = _segment("발표 1.5배", 0.03, "나")
    elif reason == "unverified":
        tx.echo_windows = [(0, 0.6, 0.03)]
    elif reason == "edited":
        tx.segments[2].text = "제가 정정합니다"
    result = await Merger().merge(tx, dia)
    assert not result.echo_folds
    assert [u.text for u in result.utterances if u.speaker == "나"] == [
        s.text for s in tx.segments if s.speaker == "나"
    ]


async def test_recovered_reply_does_not_break_original_mic_adjacency() -> None:
    """독립 응답을 복원하면서, 앞뒤 원래 행에 걸친 중복 비교도 유지한다."""
    tx, dia = _boundary_input()
    tx.segments.append(TranscriptSegment("네", 0.5, 0.65, speaker="나", recovered_reply=True))
    result = await Merger().merge(tx, dia)
    assert [(u.start, u.text) for u in result.utterances if u.speaker == "나"] == [(0.5, "네")]
    assert len(result.echo_folds) == 2
    assert result.echo_folds[0]["end"] < 0.5 < 0.65 < result.echo_folds[1]["start"]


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


def test_replay_check_does_not_average_away_short_overlap() -> None:
    """평균 상관이 높더라도 80ms 동안 다른 목소리가 섞이면 일괄 화자 변경을 막는다."""
    rng = np.random.default_rng(33)
    ref = rng.normal(0, 0.04, 16000 * 8).astype("float32")
    mic = ref * 0.75
    assert _replay_dominates(mic, ref, 1280)
    mic[12800:14080] += rng.normal(0, 0.08, 1280)
    assert np.corrcoef(mic, ref)[0, 1] > 0.92
    assert not _replay_dominates(mic, ref, 1280)
    assert not _replay_dominates(mic, np.zeros_like(ref), 1280)


@pytest.mark.parametrize("delay", [0.12, 0.374, 0.85])
async def test_distorted_playback_preserves_uncertain_words_for_review(
    tmp_path: Path, delay: float
) -> None:
    """압축된 재생음에 다른 전사가 붙으면 '나'로 확정하지 않고 가시적인 원문을 남긴다."""
    rate = 16000
    far = np.random.default_rng(19).normal(0, 0.06, rate * 5)
    shifted = np.pad(far, (round(delay * rate), 0))[: len(far)]
    reflected = np.pad(shifted, (40, 0))[: len(far)] * 0.18
    mic = np.tanh((shifted + reflected) * 3) * 0.4
    file = tmp_path / "recording.wav"
    with sf.SoundFile(file, "w", rate, 2, subtype="PCM_16") as audio:
        audio.comment = RECORDING_TRACK_COMMENT
        audio.write(np.column_stack([mic, far]))
    before = file.read_bytes()
    tx, dia = _inputs()
    tx.segments = [
        _segment("보고서의 숫자를 확인해 주세요", 1.5),
        _segment("마감 기한은 1.5개월 더 남았어요", 1.5 + delay, "나"),
    ]
    tx.echo_windows = [(i - delay, i + 1 - delay, delay) for i in range(5)]
    identity = inspect_audio_path_no_symlinks(file)
    assert not dominant_mic_rows(file, identity, tx.segments, tx.echo_windows[:1])
    assert dominant_mic_rows(file, identity, tx.segments, tx.echo_windows) == [1]
    tx.segments[1].replay_dominant = True
    path = tmp_path / "stt.json"
    tx.save_checkpoint(path)
    merged = await Merger().merge(TranscriptResult.from_checkpoint(path), dia)
    assert not merged.echo_folds
    assert all(row.speaker != "나" for row in merged.utterances)
    assert [u.text for u in merged.utterances if u.speaker == REVIEW_SPEAKER] == [
        tx.segments[1].text
    ]
    assert file.read_bytes() == before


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
