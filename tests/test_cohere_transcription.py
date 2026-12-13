"""로컬 모델 선택부터 단어별 화자 병합까지 확인한다."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.stt_models import router
from config import AppConfig, PathsConfig
from core.cohere_backend import CohereBackend
from core.recording_channels import SELF_SPEAKER
from core.stt_model_registry import COHERE_MODEL, get_default, local_stt_engine
from core.stt_model_status import resolve_hf_cached_snapshot
from steps.diarizer import DiarizationResult, DiarizationSegment
from steps.merger import UNKNOWN_SPEAKER, Merger
from steps.transcriber import Transcriber, TranscriptResult, TranscriptSegment


def test_cohere_model_files_and_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """미완성 모델을 거부하고 Cohere와 Whisper를 왕복 활성화한다."""
    spec = get_default()
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.config = AppConfig(paths=PathsConfig(base_dir=str(tmp_path / "data")))
    app.state.config_path = tmp_path / "config.yaml"
    app.state.config_path.write_text("stt:\n  provider: local\n")
    client = TestClient(app)
    assert client.get("/api/stt-models").json()["active_model_id"] == spec.id
    src = tmp_path / "download"
    src.mkdir()
    base = f"/api/stt-models/{spec.id}"
    urls = client.get(f"{base}/manual-download-info").json()["files"]
    assert {f["name"] for f in urls} == set(spec.required_files)
    assert all(spec.revision in f["url"] for f in urls)
    for name in spec.required_files:
        if name != "tokenizer.json":
            (src / name).write_text('{"model_type":"cohere_asr_v2"}')
    assert client.post(f"{base}/import-manual", json={"source_dir": str(src)}).status_code == 400
    assert client.post(f"{base}/activate").status_code == 400
    (src / "tokenizer.json").write_text("{}")
    assert client.post(f"{base}/import-manual", json={"source_dir": str(src)}).status_code == 200
    (src / "weights.safetensors").touch()
    whisper = "/api/stt-models/large-v3-turbo"
    (src / "config.json").write_text("{}")
    assert (
        client.post(f"{whisper}/import-manual", json={"source_dir": str(src)}).status_code == 200
    )
    assert client.post(f"{whisper}/activate").status_code == 200
    assert app.state.config.stt.model_name == "mlx-community/whisper-large-v3-turbo"
    assert local_stt_engine(app.state.config.stt.model_name) == "whisper"
    assert client.post(f"{base}/activate").status_code == 200
    assert app.state.config.stt.model_name == COHERE_MODEL
    assert COHERE_MODEL in app.state.config_path.read_text()
    assert local_stt_engine(app.state.config.stt.resolve_model_path(tmp_path / "data")) == "cohere"


def test_cache_requires_complete_pinned_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """다른 revision 또는 토크나이저가 누락된 캐시는 활성화하지 않는다."""
    spec = get_default()
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    snapshots = tmp_path / ("models--" + COHERE_MODEL.replace("/", "--")) / "snapshots"
    for rev in ("different", spec.revision):
        path = snapshots / rev
        path.mkdir(parents=True)
        for name in spec.required_files:
            if rev == "different" or name != "processor_config.json":
                (path / name).touch()
    assert resolve_hf_cached_snapshot(COHERE_MODEL) is None
    (path / "processor_config.json").touch()
    assert resolve_hf_cached_snapshot(COHERE_MODEL) == str(path)


@pytest.mark.parametrize("prefix", ["", " "], ids=["cohere", "whisper"])
async def test_word_turns_survive_checkpoint(tmp_path: Path, prefix: str) -> None:
    """두 엔진의 공백 표기 차이, 화자 전환, 무배정 단어와 마이크 시간순을 검증한다."""
    text = "네,  확인했습니다. 내일 할게요! 끝"
    tokens = ["네,", "확인했습니다.", "내일", "할게요!", "끝"]
    words = [{"word": prefix + word, "start": i, "end": i + 0.8} for i, word in enumerate(tokens)]
    raw = {"segments": [{"text": text, "start": 0, "end": 30, "words": words}]}
    segments = Transcriber(AppConfig())._parse_segments(raw)
    segments.append(TranscriptSegment("제 마이크", 1.5, 2, speaker=SELF_SPEAKER))
    transcript = TranscriptResult(segments, text, "ko", "clip.wav", separate_mic_track=True)
    path = tmp_path / "transcript.json"
    transcript.save_checkpoint(path)
    dia = [
        DiarizationSegment(label, a, b)
        for label, a, b in [(SELF_SPEAKER, 0, 8), ("A", 0, 2), ("B", 2, 4)]
    ]
    result = await Merger().merge(
        TranscriptResult.from_checkpoint(path), DiarizationResult(dia, 3, "clip.wav")
    )
    assert [(r.speaker, r.text, r.start, r.end) for r in result.utterances] == [
        ("A", "네,  확인했습니다.", 0, 1.8),
        (SELF_SPEAKER, "제 마이크", 1.5, 2),
        ("B", "내일 할게요!", 2, 3.8),
        (UNKNOWN_SPEAKER, "끝", 4, 4.8),
    ]
    assert result.unknown_count == 1


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        [{}],
        [{"word": "기존", "start": 0, "end": 1}],
        [{"word": "기존 문장", "start": 2, "end": 2}],
        [{"word": "기존 문장", "start": 0, "end": float("nan")}],
        [{"word": "기존", "start": 1, "end": 2}, {"word": "문장", "start": 0.5, "end": 3}],
    ],
)
async def test_missing_or_invalid_alignment_keeps_whole_text(bad: object) -> None:
    """구형 체크포인트나 불완전한 단어 목록은 문장 전체와 원래 시간을 보존한다."""
    raw = {"segments": [{"text": "기존 문장", "start": 0, "end": 9, "words": bad}]}
    segment = Transcriber(AppConfig())._parse_segments(raw)[0]
    assert "words" not in segment.to_dict()
    transcript = TranscriptResult([segment], segment.text, "ko", "clip.wav")
    merged = await Merger().merge(
        transcript,
        DiarizationResult(
            [DiarizationSegment("A", 0, 3), DiarizationSegment("B", 3, 9)], 2, "clip.wav"
        ),
    )
    assert [u.to_dict() for u in merged.utterances] == [
        {"speaker": "B", "text": "기존 문장", "start": 0, "end": 9}
    ]


def test_repetitions_inside_a_cohere_block_preserve_other_speech() -> None:
    """응답이 반복되어도 앞뒤 발언을 남기고 구간 전체가 반복인 환각은 제거한다."""
    from steps.hallucination_filter import filter_hallucinations

    sample = TranscriptSegment("네 네 네. 다음 일정은 내일입니다.", 0, 25)
    noise = TranscriptSegment("네, 네, 네.", 25, 30)
    kept, removed = filter_hallucinations(
        [sample, noise], AppConfig(), whole_segment_repetition_only=True
    )
    assert kept == [sample]
    assert [s["text"] for s in removed] == [noise.text]


def test_cohere_verbatim_and_word_timestamps() -> None:
    """Cohere 전용 인자만 전달하고, 잘린 단어를 이어도 원문의 띄어쓰기를 보존한다."""
    backend = CohereBackend.__new__(CohereBackend)
    backend.model = MagicMock()
    backend.model.generate.return_value = SimpleNamespace(
        text="네 맞아요.",
        language="ko",
        segments=[
            {
                "text": "네 맞아요.",
                "start": 0,
                "end": 9,
                "words": [
                    {"word": "네", "start": 0, "end": 1},
                    {"word": "맞아요.", "start": 1, "end": 2},
                ],
            }
        ],
    )
    result = backend.transcribe("local.wav", language="ko-KR", word_timestamps=True)
    backend.model.generate.assert_called_once_with(
        "local.wav", language="ko", transcript_mode="verbatim", word_timestamps=True
    )
    assert "".join(w["word"] for w in result["segments"][0]["words"]) == result["text"]
