"""분리 녹음의 본전사 저장과 보조 검사 시간 예산을 검증한다."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
import soundfile as sf

from config import AppConfig, PathsConfig
from core.model_manager import ModelLoadManager
from core.pipeline import InvalidInputError, PipelineManager
from core.recording_channels import RECORDING_TRACK_COMMENT, PreparedRecordingTrack
from steps.transcriber import Transcriber, TranscriptResult, TranscriptSegment


@pytest.fixture
def recording(tmp_path: Path) -> tuple[PipelineManager, Path, Path]:
    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path.resolve())))
    config.audio_quality.enabled = False
    config.recording.split_track_processing.echo_suppression = False
    audio = config.paths.resolved_audio_input_dir / "meeting.wav"
    audio.parent.mkdir(parents=True)
    with sf.SoundFile(audio, "w", 16000, 2, subtype="PCM_16") as output:
        output.comment = RECORDING_TRACK_COMMENT
        output.write(np.full((32000, 2), 4000, dtype=np.int16))
    cp = config.paths.resolved_checkpoints_dir / "meeting" / "transcribe.json"
    cp.parent.mkdir(parents=True)
    return PipelineManager(config, ModelLoadManager()), audio, cp


@pytest.mark.parametrize("problem", ["cancel", "report", "source_changed"])
async def test_completed_tracks_survive_optional_check(
    recording: tuple[PipelineManager, Path, Path], monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    pipeline, audio, cp = recording
    model = pipeline._config.stt.model_name
    monkeypatch.setattr(
        "core.pipeline.prepare_recording_track",
        lambda path, *_: PreparedRecordingTrack(path, (0, 2), -24, ((0, 2),), ((0, 2),)),
    )
    monkeypatch.setattr("core.mic_transcription.mic_caption_edge_candidates", lambda *_: [[1, 2]])

    async def transcribe(path: Path, **_kwargs: object) -> TranscriptResult:
        text = "내 발화" if path.stem == "channel-0" else "상대 발화"
        if problem == "source_changed" and path.stem == "channel-1":
            # mtime 해상도와 관계없이 변경된 원음을 구분한다.
            with audio.open("ab") as changed:
                changed.write(b"changed")
        return TranscriptResult(
            [TranscriptSegment(text, 0, 1)], text, "ko", str(path), model=model
        )

    primary = AsyncMock(side_effect=transcribe)
    save = Mock(wraps=pipeline._save_result_checkpoint)
    monkeypatch.setattr(pipeline, "_transcribe_wav", primary)
    monkeypatch.setattr(pipeline, "_save_result_checkpoint", save)

    async def verify(*_args: object, **_kwargs: object) -> list[list[float]]:
        assert cp.is_file()
        assert TranscriptResult.from_checkpoint(cp).full_text == "내 발화 상대 발화"
        if problem == "cancel":
            raise asyncio.CancelledError
        return []

    # _transcribe_recording_tracks가 시작할 때 가져간 함수도 같은 실패를 관측한다.
    from core.mic_transcription import write_mic_status

    def report(*args: object, **kwargs: object) -> None:
        if problem == "report" and kwargs.get("short_speech_checked") is True:
            raise OSError("test report write failure")
        write_mic_status(*args, **kwargs)

    monkeypatch.setattr("core.mic_transcription.write_mic_status", report)
    optional = AsyncMock(side_effect=verify)
    monkeypatch.setattr(pipeline, "_verify_short_mic_gaps", optional)
    if problem == "source_changed":
        with pytest.raises(InvalidInputError):
            await pipeline._run_step_transcribe(audio, cp)
        assert not cp.exists()
        optional.assert_not_awaited()
        return
    if problem == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await pipeline._run_step_transcribe(audio, cp)
    else:
        result = await pipeline._run_step_transcribe(audio, cp)
        assert result.full_text == "내 발화 상대 발화"
    restored = await pipeline._run_step_transcribe(audio, cp)
    assert restored.full_text == "내 발화 상대 발화" and restored.separate_mic_track
    assert primary.await_count == 2 and optional.await_count == 1 and save.call_count == 1


async def test_probe_timeout_uses_only_batch_duration_and_leaves_normal_stt_unchanged(
    recording: tuple[PipelineManager, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline, audio, _ = recording
    config = pipeline._config
    measure = Mock(return_value=7200.0)
    monkeypatch.setattr("core.pipeline.measure_audio_duration", measure)
    backend = AsyncMock(return_value=TranscriptResult([], "", "ko", str(audio)))
    monkeypatch.setattr(Transcriber, "transcribe", backend)
    track = PreparedRecordingTrack(audio, (), -24)
    candidates = [[i * 8.0, i * 8.0 + 5] for i in range(10)]
    await pipeline._verify_short_mic_gaps(
        track,
        [],
        config.recording.split_track_processing,
        config.stt.model_name,
        candidates=candidates,
    )
    assert [call.kwargs["timeout_override"] for call in backend.await_args_list] == [120, 60]
    measure.assert_not_called()
    await pipeline._transcribe_wav(
        audio, selected_provider="local", selected_model=config.stt.model_name
    )
    measure.assert_called_once_with(audio)
    assert (
        backend.await_args.kwargs["timeout_override"]
        == config.pipeline.dynamic_timeout_max_seconds
    )
