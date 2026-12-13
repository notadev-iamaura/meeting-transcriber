"""Cohere Transcribe 2 BF16의 MLX 출력을 로컬 전사 형식으로 변환한다."""

from __future__ import annotations

import logging
from typing import Any

from core.stt_model_registry import COHERE_MODEL, get_by_id
from core.stt_words import aligned_words

logger = logging.getLogger(__name__)


class CohereBackend:
    """모델 로드와 호출은 MLX 전용 스레드에서 수행한다."""

    def __init__(self, model_path: str) -> None:
        """준비된 로컬 경로를 우선 사용하고 첫 다운로드는 검증한 리비전으로 고정한다."""
        from mlx_audio.stt import load

        if model_path == COHERE_MODEL:
            from huggingface_hub import snapshot_download

            spec = get_by_id("cohere-transcribe-2-bf16")
            assert spec is not None
            model_path = snapshot_download(
                repo_id=model_path,
                revision=spec.revision,
                allow_patterns=list(spec.required_files),
            )
        self.model = load(model_path)

    def transcribe(
        self, audio: Any, *, language: str, word_timestamps: bool, temperature: float = 0.0
    ) -> dict[str, Any]:
        """파일 또는 분리 녹음 PCM을 전사하고 잘린 구간에서도 원문 공백을 보존한다."""
        lang = language.lower().split("-", 1)[0]
        try:
            result = self.model.generate(
                audio, language=lang, transcript_mode="verbatim", word_timestamps=word_timestamps
            )
        except ValueError as exc:
            if (
                not word_timestamps
                or str(exc) != "Not enough audio frames for the transcript's CTC labels"
            ):
                raise
            # 짧은 PCM의 정렬 실패가 회의 전체를 막지 않게 한다. 가짜 단어 시각은 만들지 않는다.
            logger.warning(
                "Cohere 단어 정렬에 필요한 프레임 부족. 같은 입력을 구간 시각으로 재시도합니다."
            )
            result = self.model.generate(
                audio, language=lang, transcript_mode="verbatim", word_timestamps=False
            )
        segments = []
        for segment in result.segments or []:
            if "words" in segment:
                segment = {**segment, "words": aligned_words(segment["text"], segment["words"])}
            segments.append(segment)
        return {"text": result.text, "segments": segments, "language": result.language or language}
