"""모델을 캐시한 Mac에서 스피커 발화 누락·무음 인사말·마이크 중복을 재현한다."""

from __future__ import annotations

import hashlib
import json
import platform
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

from config import AppConfig, PathsConfig
from core.model_manager import ModelLoadManager
from core.pipeline import PipelineManager
from core.recording_channels import RECORDING_TRACK_COMMENT, SELF_SPEAKER
from core.stt_model_registry import get_manual_import_dir
from steps.transcriber import TranscriptResult

pytestmark = pytest.mark.native

_SCRIPT = (
    "다음 주 화요일에는 이용자 조사 계획을 정리해 보겠습니다. "
    "먼저 고객에게 필요한 화면과 보고서에 담길 내용을 같이 살펴보면 좋겠습니다. "
    "담당자가 검토한 뒤에 자료를 공유하겠습니다."
)


@pytest.fixture
def local_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AppConfig, Path]:
    """이미 설치한 한국어 음성과 모델만 사용한다."""
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        pytest.skip("Apple Silicon Mac용 로컬 음성 검증")
    from huggingface_hub import try_to_load_from_cache

    config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path.resolve())))
    config.stt.model_name = "mlx-community/whisper-large-v3-turbo"
    weights = try_to_load_from_cache(config.stt.model_name, "weights.safetensors")
    if not isinstance(weights, str) or not Path(weights).is_file():
        pytest.skip("로컬 Whisper 모델 캐시가 필요합니다.")
    voices = subprocess.check_output(["say", "-v", "?"], text=True)
    if not re.search(r"^Yuna\s+ko_KR\b", voices, re.MULTILINE):
        pytest.skip("설치된 한국어 Yuna 음성이 필요합니다.")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    from core.preflight import run_preflight

    if not run_preflight().can_use_mlx:
        pytest.skip("로컬 MLX 추론을 실행할 수 없습니다.")

    config.paths.resolved_audio_input_dir.mkdir()
    return config, Path(weights).parent


def _synthesize(spoken: Path, script: str) -> np.ndarray:
    subprocess.run(["say", "-v", "Yuna", "-r", "175", "-o", str(spoken), script], check=True)
    pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(spoken),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ]
    )
    samples = np.frombuffer(pcm, dtype="<i2")
    assert len(samples), "한국어 음성 합성 결과가 비어 있습니다."
    return samples


@pytest.mark.parametrize("model_id", ["cohere-transcribe-2-bf16", "large-v3-turbo"])
@pytest.mark.asyncio
async def test_cached_models_keep_words_across_speaker_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    """실제 로컬 가중치와 시각을 아는 합성 발화로 단어별 배정 및 체크포인트를 검사한다."""
    from core.preflight import run_preflight
    from core.stt_model_registry import get_by_id
    from core.stt_model_status import ModelStatus, get_model_status
    from steps.diarizer import DiarizationResult, DiarizationSegment
    from steps.merger import Merger
    from steps.transcriber import Transcriber

    if platform.system() != "Darwin" or platform.machine() != "arm64":
        pytest.skip("Apple Silicon 전용 검증")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    # 공용 단위 테스트가 격리한 경로 대신, 이 읽기 전용 실기기 테스트에서만 설치본을 조회한다.
    monkeypatch.setattr("core.stt_model_status.get_manual_import_dir", get_manual_import_dir)
    spec = get_by_id(model_id)
    assert spec is not None
    if get_model_status(spec) != ModelStatus.READY or not run_preflight().can_use_mlx:
        pytest.skip("설치된 로컬 모델과 Metal이 필요합니다.")
    if not re.search(
        r"^Yuna\s+ko_KR\b", subprocess.check_output(["say", "-v", "?"], text=True), re.M
    ):
        pytest.skip("설치된 한국어 Yuna 음성이 필요합니다.")

    rate = 16000
    samples = np.zeros(34 * rate, dtype=np.int16)
    for second, script in [
        (1, "다음 주 일정을 먼저 확인하겠습니다."),
        (16, "올해 예산은 내일 결정합니다."),
    ]:
        pcm = _synthesize(tmp_path / f"voice-{second}.aiff", script)
        start = second * rate
        samples[start : start + len(pcm)] = pcm
    audio = tmp_path / "meeting.wav"
    sf.write(audio, samples, rate)
    config = AppConfig()
    config.stt.model_name = spec.model_path
    manager = ModelLoadManager()
    result = await Transcriber(config, manager).transcribe(audio)
    assert manager.current_model_name is None
    assert result.model == spec.model_path and any(s.words for s in result.segments)
    checkpoint = tmp_path / "transcribe.json"
    result.save_checkpoint(checkpoint)
    restored = TranscriptResult.from_checkpoint(checkpoint)
    assert restored == result
    dia = DiarizationResult(
        [DiarizationSegment("A", 0, 14), DiarizationSegment("B", 14, 34)], 2, str(audio)
    )
    merged = await Merger().merge(restored, dia)
    text_by_speaker = {
        speaker: " ".join(u.text for u in merged.utterances if u.speaker == speaker)
        for speaker in merged.speakers
    }
    assert "일정" in text_by_speaker["A"] and "예산" in text_by_speaker["B"]
    assert merged.unknown_count == 0
    assert "".join("".join(u.text.split()) for u in merged.utterances) == "".join(
        "".join(s.text.split()) for s in restored.segments
    )


def _write_tracks(path: Path, microphone: np.ndarray, remote: np.ndarray) -> None:
    with sf.SoundFile(path, "w", 16000, 2, subtype="PCM_16") as recording:
        recording.comment = RECORDING_TRACK_COMMENT
        recording.write(np.column_stack((microphone, remote)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "playback_times"),
    [(_SCRIPT, (1.0, 17.0)), ("맞아요.", (10.05,))],
    ids=["repeated-across-whisper-window", "isolated-short-room-echo"],
)
async def test_only_the_remote_track_transcribes_loudspeaker_speech(
    tmp_path: Path,
    local_model: tuple[AppConfig, Path],
    script: str,
    playback_times: tuple[float, ...],
) -> None:
    """반복 재생과 고립된 한마디의 반사음이 마이크로 들어와도 상대 트랙에만 전사한다."""
    config, model = local_model
    samples = _synthesize(tmp_path / "remote.aiff", script)
    rate = 16000
    remote = np.zeros(34 * rate, dtype=np.int16)
    for second in playback_times:
        start = round(second * rate)
        remote[start : start + len(samples)] = samples
    if len(playback_times) == 1:
        # 350ms 뒤 스피커 음색이 변한 직접음과 두 번의 반사가 같은 마이크에 들어온다.
        rendered = np.convolve(remote, np.array([1, 2, 3, 5, 3, 2, 1]) / 17)[: len(remote)]
        echo = np.zeros_like(rendered)
        for extra, gain in ((0, 0.62), (256, -0.19), (675, 0.09)):
            delay = round(0.350 * rate) + extra
            echo[delay:] += gain * rendered[:-delay]
        microphone = np.rint(echo).astype(np.int16)
    else:
        microphone = np.zeros_like(remote)
        microphone[640:] = remote[:-640] // 2  # 상대 소리만 40ms 늦게 마이크로 돌아온다.
    source = config.paths.resolved_audio_input_dir / "synthetic.wav"
    _write_tracks(source, microphone, remote)
    expected = re.sub(r"[\s.]", "", script)
    pipeline = PipelineManager(config, ModelLoadManager())
    for attempt in range(2):
        checkpoint = config.paths.resolved_checkpoints_dir / f"run-{attempt}" / "transcribe.json"
        checkpoint.parent.mkdir(parents=True)
        result = await pipeline._run_step_transcribe(
            source, checkpoint, stt_provider="local", stt_model=str(model)
        )
        assert result.separate_mic_track and all(s.speaker is None for s in result.segments)
        intervals = ((0, 34),) if len(playback_times) == 1 else ((0, 16), (16, 34))
        for left, right in intervals:
            actual = "".join(s.text for s in result.segments if left <= s.start < right)
            assert re.sub(r"[\s.,!?]", "", actual) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("ppm", [150, -150])
async def test_clock_drift_keeps_only_local_words_on_the_mic(
    tmp_path: Path, local_model: tuple[AppConfig, Path], ppm: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """양쪽 트랙의 클록 속도가 달라도 동시 발화와 마이크 단독 발화가 대조군과 일치한다."""
    config, model = local_model
    rate = 16000
    remote = np.zeros(36 * rate, dtype=np.int16)
    near = np.zeros_like(remote)
    remote_phrase = _synthesize(tmp_path / "far.aiff", _SCRIPT)
    near_phrase = _synthesize(tmp_path / "near.aiff", "도시락은 제가 준비하겠습니다.")
    remote[rate : rate + len(remote_phrase)] = remote_phrase
    # 같은 내 문장을 상대가 말하는 도중과 상대가 잠잠해진 뒤에 한 번씩 말한다.
    for second in (5, 23):
        near[second * rate : second * rate + len(near_phrase)] = near_phrase
    index = np.arange(len(remote))
    playback = np.interp(index * (1 + ppm * 1e-6) - 0.082 * rate, index, remote)
    mixed = np.clip(np.rint(near + playback * 0.55), -32768, 32767).astype(np.int16)

    pipeline = PipelineManager(config, ModelLoadManager())
    events: list[dict[str, Any]] = []

    async def on_mic_status(event: dict[str, Any]) -> None:
        events.append(event)

    async def transcribe(name: str, mic: np.ndarray) -> TranscriptResult:
        source = config.paths.resolved_audio_input_dir / f"{name}.wav"
        _write_tracks(source, mic, remote)
        checkpoint = config.paths.resolved_checkpoints_dir / name / "transcribe.json"
        checkpoint.parent.mkdir(parents=True)
        return await pipeline._run_step_transcribe(
            source,
            checkpoint,
            stt_provider="local",
            stt_model=str(model),
            on_mic_status=on_mic_status,
        )

    control = await transcribe("clean", near)
    actual = await transcribe("leaked", mixed)

    def words(result: TranscriptResult, speaker: str | None, start: float, end: float) -> str:
        text = "".join(
            s.text for s in result.segments if s.speaker == speaker and start <= s.start < end
        )
        return re.sub(r"[\s.,!?]", "", text)

    assert actual.separate_mic_track and control.separate_mic_track
    assert {s.speaker for s in actual.segments} == {None, SELF_SPEAKER}
    assert (
        words(actual, None, 0, 36) == words(control, None, 0, 36) == re.sub(r"[\s.]", "", _SCRIPT)
    )
    for start, end in ((0, 18), (18, 36)):
        expected = words(control, SELF_SPEAKER, start, end)
        assert expected == "도시락은제가준비하겠습니다"
        assert words(actual, SELF_SPEAKER, start, end) == expected

    def mic_status(name: str) -> dict[str, Any]:
        path = config.paths.resolved_checkpoints_dir / name / "mic_transcription.json"
        return json.loads(path.read_text(encoding="utf-8"))

    for name in ("clean", "leaked"):
        state = mic_status(name)
        assert state["status"] == "complete" and not state.get("uncovered_intervals")
    assert events == []

    # 같은 음원과 실제 MLX 인식 결과를 재사용하고 마지막 마이크 응답만 누락시킨다.
    async def omit_last_mic_turn(
        _path: Path, *, remote_recording_track: bool, **_kwargs: Any
    ) -> TranscriptResult:
        speaker = None if remote_recording_track else SELF_SPEAKER
        rows = [
            segment
            for segment in actual.segments
            if segment.speaker == speaker and (remote_recording_track or segment.start < 18)
        ]
        return replace(actual, segments=rows, full_text=" ".join(row.text for row in rows))

    monkeypatch.setattr(pipeline, "_transcribe_wav", omit_last_mic_turn)
    incomplete = await transcribe("missing", mixed)
    assert not words(incomplete, SELF_SPEAKER, 18, 36)
    state = mic_status("missing")
    assert state["status"] == "partial"
    assert state["speech_detected"]
    intervals = state["uncovered_intervals"]
    assert len(intervals) == 1
    start, end = intervals[0]
    assert 18 < start <= 23.75 <= end
    assert events == []


def _bundled_voice_sample(filename: str, digest: str) -> np.ndarray:
    """기준 발음과 버전이 같은 macOS 미리듣기 음원만 읽는다."""
    directory = Path("/System/Library/AssetsV2/com_apple_MobileAsset_TTSAXResourceModelAssets")
    for path in directory.glob(f"*/AssetData/Contents/{filename}"):
        if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            data = subprocess.check_output(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-f",
                    "f32le",
                    "-",
                ]
            )
            return np.frombuffer(data, dtype="<f4")
    pytest.skip(f"검증용 macOS 음성 미리듣기가 필요합니다: {filename}")


@pytest.mark.asyncio
@pytest.mark.parametrize("speaker_echo", [False, True], ids=["clean", "overlap-and-echo"])
async def test_short_korean_phrase_between_captions(
    tmp_path: Path, local_model: tuple[AppConfig, Path], speaker_echo: bool
) -> None:
    """동일한 짧은 음성이 누락됐을 때와 이미 인접 자막에 있을 때를 구분한다."""
    from core.mic_transcription import mic_caption_edge_candidates, verified_mic_caption_edges
    from core.recording_channels import extract_recording_tracks, prepare_recording_track

    config, model = local_model
    rate = 16000
    voice = _bundled_voice_sample(
        "com.apple.voice.compact.ko-KR.Yuna.caf",
        "2b14139408584d4b8832c07c92c32ddbd3feab3cb5d45f8f4543c08b3b603775",
    )
    far = _bundled_voice_sample(
        "com.apple.ttsbundle.gryphon_jinsoo_ko-KR_premium.caf",
        "9b187fb0edd9546c60055f0ac72acdfd21a1c0a81d64733e8698783bf7bab7fd",
    )
    first = np.trim_zeros(voice[: round(0.90 * rate)], trim="b")
    spoken = voice[round(1.15 * rate) : round(2.50 * rate)]
    final = voice[round(2.77 * rate) : round(4.33 * rate)]
    # '제 이름은 유나입니다'를 1.47초로 맞추고 문장 안의 짧은 쉼을 보존한다.
    sped = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-i",
            "-",
            "-af",
            "atempo=1.05",
            "-f",
            "f32le",
            "-",
        ],
        input=spoken.tobytes(),
    )
    middle = np.frombuffer(sped, dtype="<f4")
    cut = round(0.48 * rate)
    middle = np.concatenate((middle[:cut], np.zeros(round(0.18 * rate)), middle[cut:]))
    near = np.zeros(36 * rate, dtype=np.float32)
    remote = np.zeros_like(near)
    first_at = 10 * rate
    mid_at = first_at + len(first) + round(0.06 * rate)
    final_at = mid_at + len(middle) + round(0.18 * rate)
    for index, words in ((first_at, first), (mid_at, middle), (final_at, final)):
        near[index : index + len(words)] = words
    for second in (3.0, 6.2, 10.5, 13.8, 20.0):
        index = round(second * rate)
        remote[index : index + len(far)] = far * 0.65
    if speaker_echo:
        lag = round(0.082 * rate)
        near[lag:] += 0.40 * remote[:-lag]
    source = config.paths.resolved_audio_input_dir / "short-korean.wav"
    _write_tracks(source, near, remote)

    pipeline = PipelineManager(config, ModelLoadManager())
    settings = config.recording.split_track_processing
    tracks = extract_recording_tracks(
        source, tmp_path, (0,), pipeline._validate_input(source), echo_settings=settings
    )
    track = prepare_recording_track(tracks[0], settings, config.audio_quality.min_mean_volume_db)
    assert track is not None
    rows = [
        {
            "start": first_at / rate,
            "end": (first_at + len(first) - 350) / rate,
            "text": "안녕하세요",
        },
        {
            "start": (final_at + 400) / rate,
            "end": (final_at + len(final)) / rate,
            "text": "저는 한국어 음성입니다.",
        },
    ]
    candidates = mic_caption_edge_candidates(track, rows, settings)
    assert len(candidates) == 1
    left, right = candidates[0]
    assert left <= mid_at / rate < right <= rows[1]["start"]
    clip = replace(track, speech_intervals=((left, right),), clip_timestamps=(left, right))
    recognized = await pipeline._transcribe_wav(
        track.path, selected_provider="local", selected_model=str(model), prepared_track=clip
    )
    phrase = "제 이름은 유나입니다."
    assert re.sub(r"[\W_]", "", recognized.full_text) == "제이름은유나입니다"
    assert verified_mic_caption_edges(candidates, rows, recognized.segments) == candidates
    for index, text in ((0, f"{rows[0]['text']} {phrase}"), (1, f"{phrase} {rows[1]['text']}")):
        written = [dict(row) for row in rows]
        written[index]["text"] = text
        assert not verified_mic_caption_edges(candidates, written, recognized.segments)
