"""
설정 관리 모듈 (Configuration Management Module)

목적: config.yaml에서 모든 시스템 설정을 로드하고 환경변수 오버라이드를 지원.
주요 기능: YAML 파싱, 기본값 적용, 환경변수 오버라이드, 경로 확장, 검증
의존성: pydantic, pyyaml
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, field_validator, model_validator

from core.huggingface_credentials import read_huggingface_cli_token
from core.stt_model_registry import COHERE_MODEL

logger = logging.getLogger(__name__)

# 설정 파일 기본 경로 (프로젝트 루트의 config.yaml)
_DEFAULT_CONFIG_PATH = Path(__file__).parent / "config.yaml"


def resolve_config_path(config_path: Path | None = None) -> Path:
    """실제 설정 파일 경로를 한 곳에서 결정한다.

    명시적인 CLI 경로가 환경변수보다 우선하며, 상대 경로도 이후 API 쓰기와
    일치하도록 절대 경로로 정규화한다.
    """
    if config_path is not None:
        return config_path.expanduser().resolve()
    if env_config := os.environ.get("MT_CONFIG_PATH"):
        return Path(env_config).expanduser().resolve()
    return _DEFAULT_CONFIG_PATH.resolve()


class PathsConfig(BaseModel):
    """파일 시스템 경로 설정"""

    base_dir: str = "~/.meeting-transcriber"
    audio_input_dir: str = "audio_input"
    outputs_dir: str = "outputs"
    checkpoints_dir: str = "checkpoints"
    chroma_db_dir: str = "chroma_db"
    pipeline_db: str = "pipeline.db"
    meetings_db: str = "meetings.db"
    recordings_temp_dir: str = "recordings_temp"
    audio_quarantine_subdir: str = Field(
        default="audio_quarantine",
        description="거부/삭제된 오디오 파일 격리 서브디렉토리 (base_dir 하위)",
    )

    def resolve_path(self, relative: str) -> Path:
        """base_dir 기준 상대 경로를 절대 경로로 변환한다.

        Args:
            relative: base_dir 하위의 상대 경로 문자열

        Returns:
            확장된 절대 경로 (Path 객체)
        """
        return Path(self.base_dir).expanduser().resolve() / relative

    @property
    def resolved_base_dir(self) -> Path:
        """확장된 base_dir 절대 경로"""
        return Path(self.base_dir).expanduser().resolve()

    @property
    def resolved_audio_input_dir(self) -> Path:
        """오디오 입력 폴더 절대 경로"""
        return self.resolve_path(self.audio_input_dir)

    @property
    def short_recordings_dir(self) -> Path:
        """자동 전사에서 제외한 짧은 녹음의 보관 폴더."""
        return self.resolved_audio_input_dir / "짧은 녹음"

    @property
    def resolved_outputs_dir(self) -> Path:
        """출력 폴더 절대 경로"""
        return self.resolve_path(self.outputs_dir)

    @property
    def resolved_checkpoints_dir(self) -> Path:
        """체크포인트 폴더 절대 경로"""
        return self.resolve_path(self.checkpoints_dir)

    @property
    def resolved_chroma_db_dir(self) -> Path:
        """ChromaDB 저장소 절대 경로"""
        return self.resolve_path(self.chroma_db_dir)

    @property
    def resolved_pipeline_db(self) -> Path:
        """파이프라인 DB 절대 경로"""
        return self.resolve_path(self.pipeline_db)

    @property
    def resolved_meetings_db(self) -> Path:
        """회의 DB 절대 경로"""
        return self.resolve_path(self.meetings_db)

    @property
    def resolved_recordings_temp_dir(self) -> Path:
        """녹음 임시 폴더 절대 경로"""
        return self.resolve_path(self.recordings_temp_dir)

    @property
    def resolved_audio_quarantine_dir(self) -> Path:
        """거부/삭제된 오디오 파일 격리 디렉토리 절대 경로"""
        return self.resolve_path(self.audio_quarantine_subdir)


class VADConfig(BaseModel):
    """VAD (Voice Activity Detection) 설정.

    Silero VAD를 사용하여 오디오에서 음성 구간만 감지한다.
    감지된 구간을 Whisper의 clip_timestamps로 전달하여
    무음 구간에서의 환각(hallucination)을 방지한다.
    """

    enabled: bool = False
    mode: str = Field(
        default="off",
        pattern="^(off|on|auto)$",
        description=(
            "VAD 실행 모드. off=미사용, on=항상 clip_timestamps 적용, "
            "auto=음성 구간 병합/절감률 게이트를 통과할 때만 적용. "
            "하위 호환을 위해 enabled=True 이면 mode=off 여도 on처럼 동작한다."
        ),
    )
    threshold: float = Field(default=0.5, ge=0.0, le=1.0, description="음성 확률 임계값")
    min_speech_duration_ms: int = Field(
        default=250, ge=50, le=2000, description="최소 음성 구간 길이(ms)"
    )
    min_silence_duration_ms: int = Field(
        default=100, ge=30, le=2000, description="최소 무음 구간 길이(ms)"
    )
    speech_pad_ms: int = Field(default=30, ge=0, le=500, description="음성 구간 전후 패딩(ms)")
    merge_gap_seconds: float = Field(
        default=2.0,
        ge=0.0,
        le=30.0,
        description="가까운 VAD 음성 구간을 하나로 병합할 최대 무음 간격(초)",
    )
    max_clip_segments: int = Field(
        default=80,
        ge=1,
        le=2000,
        description="clip_timestamps로 넘길 최대 음성 구간 수. 초과 시 전체 오디오로 폴백",
    )
    min_silence_saved_ratio: float = Field(
        default=0.15,
        ge=0.0,
        le=0.95,
        description="auto 모드에서 VAD를 적용할 최소 무음 절감 비율",
    )

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        """VAD mode 값을 소문자로 정규화한다."""
        return v.lower()


class HallucinationFilterConfig(BaseModel):
    """환각 필터링 설정.

    Whisper 모델이 무음/잡음 구간에서 생성하는 환각(hallucination) 세그먼트를
    compression_ratio, avg_logprob, no_speech_prob, 반복 패턴 기준으로 필터링한다.
    """

    enabled: bool = True
    compression_ratio_threshold: float = Field(
        default=2.4,
        ge=1.0,
        le=10.0,
        description="압축비 임계값 (초과 시 환각으로 판정)",
    )
    logprob_threshold: float = Field(
        default=-1.0,
        ge=-5.0,
        le=0.0,
        description="평균 로그 확률 임계값 (미만 시 저신뢰도)",
    )
    no_speech_threshold: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description=(
            "무음 확률 임계값 (초과 시 무음 세그먼트 제거). "
            "0.6은 너무 공격적이라 실제 발화도 대량 삭제되는 문제가 있어 0.9로 상향. "
            "더 공격적으로 환각을 제거하려면 0.8, 보수적으로는 0.95 이상을 사용한다."
        ),
    )
    repetition_threshold: int = Field(
        default=3,
        ge=2,
        le=10,
        description="반복 감지 임계값 (동일 패턴 N회 이상 반복 시 환각)",
    )


class AudioQualityConfig(BaseModel):
    """오디오 품질 게이트 설정.

    큐잉 시점에 저볼륨/극단적으로 짧은 파일을 차단하여
    STT 디코더 루프와 MLX Metal 크래시를 예방한다.

    근거: 2026-04-21 meeting_20260420_100536.wav (mean_volume=-48.6dB) 크래시.
         실측 정상 113건 중 최저 -32.1dB 기준 8dB 마진으로 -40dB 임계값 설정.
    """

    enabled: bool = Field(default=True, description="품질 게이트 활성화")
    min_mean_volume_db: float = Field(
        default=-40.0,
        description="허용 최소 mean_volume (dB)",
    )
    min_duration_seconds: float = Field(
        default=30.0, ge=1.0, description="허용 최소 재생 시간 (초)"
    )
    decode_timeout_base_seconds: float = Field(
        default=60.0,
        gt=0.0,
        le=3600.0,
        description="ffmpeg full-decode 최소 timeout (초)",
    )
    decode_timeout_factor: float = Field(
        default=0.25,
        ge=0.0,
        le=10.0,
        description="ffprobe duration에 곱할 full-decode timeout 계수",
    )
    decode_timeout_cap_seconds: float = Field(
        default=900.0,
        gt=0.0,
        le=14400.0,
        description="ffmpeg full-decode timeout 상한 (초)",
    )

    @model_validator(mode="after")
    def validate_decode_timeout_range(self) -> AudioQualityConfig:
        """full-decode timeout 상한이 최소값보다 작지 않은지 검증한다."""
        if self.decode_timeout_cap_seconds < self.decode_timeout_base_seconds:
            raise ValueError("decode_timeout_cap_seconds must be >= decode_timeout_base_seconds")
        return self


class TextPostprocessingConfig(BaseModel):
    """텍스트 후처리 설정.

    Whisper 출력 텍스트의 공백 정규화, 줄바꿈 정리 등을 수행한다.
    """

    enabled: bool = True


class NumberNormalizationConfig(BaseModel):
    """한국어 숫자 정규화 설정.

    한글 숫자(삼십, 이백오십 등)를 아라비아 숫자(30, 250)로 변환한다.
    안전한 단위어가 동반될 때만 변환하여 고유명사 오변환을 방지한다.
    """

    enabled: bool = True
    level: int = Field(
        default=1,
        ge=0,
        le=2,
        description="변환 수준: 0=비활성, 1=보수적(단위어 동반만), 2=중간(복합 수)",
    )


class STTConfig(BaseModel):
    """STT (Speech-to-Text) 모델 설정"""

    provider: Literal["local", "openai"] = Field(
        default="local",
        description="전사 처리 위치. local은 Mac 내부, openai는 명시적 외부 전송.",
    )
    model_name: str = COHERE_MODEL
    openai_model: Literal["gpt-4o-transcribe-diarize"] = Field(
        default="gpt-4o-transcribe-diarize",
        description="회의 타임스탬프를 보존하는 OpenAI 전사 모델.",
    )
    openai_timeout_seconds: int = Field(
        default=600,
        ge=60,
        le=3600,
        description="OpenAI 전사 요청 1회 타임아웃 (초)",
    )
    openai_chunk_seconds: int = Field(
        default=3600,
        ge=60,
        le=3600,
        description="외부 업로드 전 로컬에서 나누는 오디오 청크 길이 (초)",
    )
    openai_audio_bitrate_kbps: int = Field(
        default=48,
        ge=24,
        le=128,
        description="OpenAI 업로드용 mono MP3 비트레이트 (kbps)",
    )
    openai_max_upload_bytes: int = Field(
        default=24_000_000,
        ge=1_000_000,
        le=25_000_000,
        description="OpenAI 25MB 제한보다 여유를 둔 청크별 최대 바이트 수",
    )
    language: str = "ko"
    beam_size: int = Field(default=5, ge=1, le=20)
    batch_size: int = Field(
        default=12,
        ge=1,
        le=64,
        description=(
            "mlx_whisper.transcribe가 batch_size를 명시 지원하는 버전에서만 전달한다. "
            "0.4.x 계열처럼 **decode_options만 받는 버전에는 전달하지 않는다."
        ),
    )
    word_timestamps: bool = Field(
        default=True,
        description=(
            "True이면 단어 단위 타임스탬프를 요청해 세밀한 segment boundary를 사용한다. "
            "False이면 segment-level timestamp만 사용해 STT 비용을 줄이는 실험 경로로 쓴다."
        ),
    )
    auto_detect_chipset: bool = False  # True: 칩셋 기반 batch_size 자동 설정
    initial_prompt: str | None = Field(
        default=None,
        description="전사 컨텍스트 힌트 (고유명사, 전문용어). None이면 비활성화.",
    )
    # 전사 작업 타임아웃 (초) — 무한 대기 방지 (STAB)
    transcribe_timeout_seconds: int = Field(
        default=1800, ge=60, description="전사 타임아웃 (초, 기본 30분)"
    )
    # 이전 윈도우 텍스트 전파 제어 (False: 각 윈도우 독립 전사, 오류 전파 방지)
    condition_on_previous_text: bool = Field(
        default=False,
        description="True: 이전 윈도우 텍스트를 다음 윈도우 prompt로 전달. "
        "False: 각 윈도우 독립 전사 (오류 전파 방지, 위원회 권장).",
    )

    @field_validator("initial_prompt")
    @classmethod
    def normalize_initial_prompt(cls, v: str | None) -> str | None:
        """빈 문자열을 None으로 정규화한다.

        Args:
            v: initial_prompt 값

        Returns:
            정규화된 값 (빈 문자열/공백만 있으면 None)
        """
        if v is not None and v.strip() == "":
            return None
        return v

    def resolve_model_path(self, base_dir: str | Path | None = None) -> str:
        """모델 경로를 해석한다.

        tilde(~) 확장 및 로컬 경로 존재 확인을 수행한다.
        로컬 경로가 존재하면 확장된 절대 경로를 반환하고,
        존재하지 않으면 HuggingFace 모델 ID로 간주하여 원본을 반환한다.

        Returns:
            해석된 모델 경로 문자열 (절대 경로 또는 HF 모델 ID)
        """
        expanded = Path(self.model_name).expanduser()
        if expanded.exists():
            resolved = str(expanded.resolve())
            logger.debug(f"로컬 모델 경로 해석: {self.model_name} → {resolved}")
            return resolved
        # tilde가 포함된 경우 로컬 경로로 의도된 것이므로 경고
        if "~" in self.model_name:
            logger.warning(
                f"로컬 모델 경로가 존재하지 않습니다: {self.model_name} "
                f"(확장: {expanded}). HuggingFace에서 다운로드를 시도합니다."
            )
        try:
            from core.stt_model_registry import STT_MODELS
            from core.stt_model_status import get_effective_hf_model_path, get_effective_model_path

            for spec in STT_MODELS:
                if self.model_name in {spec.model_path, spec.hf_source}:
                    effective_spec = get_effective_model_path(spec, base_dir=base_dir)
                    if effective_spec != spec.model_path:
                        logger.debug(
                            f"등록 STT 모델 경로 해석: {self.model_name} → {effective_spec}"
                        )
                        return effective_spec
            effective = get_effective_hf_model_path(self.model_name)
        except Exception as e:
            logger.debug(f"HF 캐시 모델 경로 해석 건너뜀: {e}")
            effective = self.model_name
        if effective != self.model_name:
            logger.debug(f"HF 캐시 모델 경로 해석: {self.model_name} → {effective}")
            return effective
        return self.model_name


class DiarizationConfig(BaseModel):
    """화자분리 모델 설정"""

    engine: Literal["senko", "community-1", "speakrs"] = "senko"
    speakrs_binary: str = "recap-speakrs"
    model_name: str = "pyannote/speaker-diarization-community-1"
    device: str = "cpu"  # pyannote MPS 버그 회피: 런타임은 CPU 강제
    output_mode: str = Field(
        default="auto",
        pattern="^(regular|exclusive|auto)$",
        description=(
            "pyannote DiarizeOutput 파싱 모드. regular=speaker_diarization, "
            "exclusive=exclusive_speaker_diarization, auto=exclusive가 있으면 우선 사용."
        ),
    )
    min_speakers: int | None = Field(default=2, ge=1)
    max_speakers: int | None = Field(default=4, ge=1, le=20)
    huggingface_token: str | None = None
    timeout_seconds: int = Field(
        default=1800,
        ge=60,
        description="화자분리 실행 타임아웃 하한 (초)",
    )
    dynamic_timeout_enabled: bool = Field(
        default=True,
        description="오디오 길이에 비례해 화자분리 실행 타임아웃을 늘린다.",
    )
    dynamic_timeout_multiplier: float = Field(
        default=1.25,
        ge=0.1,
        le=10.0,
        description="화자분리 동적 타임아웃에 적용할 오디오 길이 배수",
    )
    dynamic_timeout_max_seconds: int = Field(
        default=10800,
        ge=60,
        description="화자분리 동적 연장분의 타임아웃 상한 (초)",
    )
    protect_zoom_meetings: bool = True
    zoom_protection_mode: str = Field(default="pause", pattern="^(pause|off)$")
    zoom_protection_poll_seconds: float = Field(default=1.0, ge=0.5, le=10.0)
    silence_compression_enabled: bool = Field(
        default=True,
        description="화자분리 입력에서 긴 무음만 조건부 압축한다. STT 원본 타임라인은 유지된다.",
    )
    silence_compression_min_duration_seconds: float = Field(default=10.0, ge=1.0)
    silence_compression_threshold_db: float = Field(default=-40.0, le=0.0)
    silence_compression_keep_seconds: float = Field(default=0.75, ge=0.0)
    silence_compression_min_saved_seconds: float = Field(default=60.0, ge=0.0)
    silence_compression_min_saved_ratio: float = Field(default=0.05, ge=0.0, le=1.0)

    @field_validator("device")
    @classmethod
    def validate_device(cls, v: str) -> str:
        """디바이스 값을 검증한다. auto/mps/cpu만 허용.

        Args:
            v: 장치 문자열

        Returns:
            검증된 장치 문자열 (소문자)

        Raises:
            ValueError: 허용되지 않은 디바이스 값
        """
        allowed = {"auto", "mps", "cpu"}
        if v.lower() not in allowed:
            raise ValueError(f"device는 {allowed} 중 하나여야 합니다: '{v}'")
        return v.lower()

    @field_validator("output_mode")
    @classmethod
    def validate_output_mode(cls, v: str) -> str:
        """화자분리 출력 모드를 소문자로 정규화한다."""
        return v.lower()

    @model_validator(mode="after")
    def validate_speaker_range(self) -> DiarizationConfig:
        """화자 수 제한값이 둘 다 있으면 순서를 검증한다."""
        if (
            self.min_speakers is not None
            and self.max_speakers is not None
            and self.min_speakers > self.max_speakers
        ):
            raise ValueError("min_speakers는 max_speakers보다 클 수 없습니다.")
        return self


class LLMConfig(BaseModel):
    """LLM 백엔드 설정 (MLX 기본, Ollama 선택 가능)

    MLX 지원 모델:
        - mlx-community/gemma-4-e4b-it-4bit (Google Gemma 4, 다국어, 기본값)
        - mlx-community/EXAONE-3.5-7.8B-Instruct-4bit (한국어 특화)
        - mlx-community/gemma-4-e2b-it-4bit (경량, 저사양용)
    """

    # 백엔드 선택: "mlx" (기본, in-process Apple Silicon) 또는 "ollama" (외부 서버)
    backend: str = Field(default="mlx")

    # Ollama 전용 설정 (backend: "ollama" 시 사용)
    model_name: str = "exaone3.5:7.8b-instruct-q4_K_M"
    host: str = "http://127.0.0.1:11434"

    # MLX 전용 설정 (backend: "mlx" 시 사용)
    mlx_model_name: str = "mlx-community/gemma-4-e4b-it-4bit"
    mlx_max_tokens: int = Field(default=2000, ge=100)
    correction_max_tokens: int = Field(
        default=800,
        ge=100,
        description="전사문 교정 단계 응답 토큰 상한. None이 아닌 경우 mlx_max_tokens보다 우선한다.",
    )
    correction_mode: str = Field(
        default="changed_only",
        pattern="^(full|changed_only|auto)$",
        description=(
            "전사문 교정 출력 모드. full=모든 줄 재출력, changed_only=수정된 줄만 출력, "
            "auto=changed_only 시도 후 필요 시 full 폴백."
        ),
    )
    correction_adaptive_max_tokens: bool = Field(
        default=True,
        description="교정 배치 크기와 입력 길이에 맞춰 max_tokens를 동적으로 낮춘다.",
    )
    correction_changed_only_fallback: bool = Field(
        default=True,
        description="changed_only 응답 파싱 또는 guard 폐기가 불안정하면 full 모드로 재시도한다.",
    )
    summarize_max_tokens: int = Field(
        default=1200,
        ge=100,
        description="회의록 요약 단계 응답 토큰 상한. None이 아닌 경우 mlx_max_tokens보다 우선한다.",
    )
    chat_max_tokens: int = Field(
        default=1000,
        ge=100,
        description="RAG 채팅 응답 토큰 상한. None이 아닌 경우 mlx_max_tokens보다 우선한다.",
    )
    title_max_tokens: int = Field(default=160, ge=64, le=512)
    title_input_chars: int = Field(default=6000, ge=300, le=12000)
    title_max_chars: int = Field(default=80, ge=20, le=180)

    # 공통 설정
    max_context_tokens: int = Field(default=6144, ge=1024)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    correction_batch_size: int = Field(default=5, ge=1, le=50)
    request_timeout_seconds: int = Field(default=120, ge=10)

    @field_validator("backend")
    @classmethod
    def validate_backend(cls, v: str) -> str:
        """백엔드 값을 검증한다.

        Args:
            v: 백엔드 문자열

        Returns:
            검증된 백엔드 문자열

        Raises:
            ValueError: 지원하지 않는 백엔드 값
        """
        allowed = {"ollama", "mlx"}
        if v not in allowed:
            raise ValueError(f"backend는 {allowed} 중 하나여야 합니다: '{v}'")
        return v

    @field_validator("correction_mode")
    @classmethod
    def validate_correction_mode(cls, v: str) -> str:
        """교정 출력 모드를 소문자로 정규화한다."""
        return v.lower()


class EmbeddingConfig(BaseModel):
    """임베딩 모델 설정"""

    model_name: str = "intfloat/multilingual-e5-small"
    dimension: int = 384
    device: str = "mps"  # Apple Silicon MPS 가속
    query_prefix: str = "query: "
    passage_prefix: str = "passage: "
    batch_size: int = Field(default=64, ge=1, le=128)


class ChunkingConfig(BaseModel):
    """텍스트 청크 분할 설정"""

    max_tokens: int = Field(default=300, ge=50, le=1000)
    min_tokens: int = Field(default=50, ge=10, le=200)
    time_gap_threshold_seconds: int = Field(default=30, ge=5)
    overlap_tokens: int = Field(default=30, ge=0, le=100)


class SearchConfig(BaseModel):
    """하이브리드 검색 설정"""

    vector_weight: float = Field(default=0.6, ge=0.0, le=1.0)
    fts_weight: float = Field(default=0.4, ge=0.0, le=1.0)
    rrf_k: int = Field(default=60, ge=1)
    top_k: int = Field(default=5, ge=1, le=20)
    fts_tokenizer: str = "unicode61"


class CorrectionMemoryConfig(BaseModel):
    """여러 회의에서 반복된 표기 차이의 검토와 승인된 교정 힌트 예산."""

    enabled: bool = True
    min_meetings: int = Field(default=2, ge=2, le=50, strict=True)
    max_hints_per_batch: int = Field(default=8, ge=1, le=30, strict=True)
    review_logprob: float = Field(default=-1.0, ge=-10.0, lt=0)
    stale_days: int = Field(default=90, ge=1, le=3650, strict=True)
    disable_after_meetings: int = Field(default=2, ge=2, le=50, strict=True)
    semantic_context: bool = True
    semantic_min_similarity: float = Field(default=0.855, ge=0.0, le=1.0, allow_inf_nan=False)
    semantic_centered_min_similarity: float | None = Field(
        default=0.268, ge=0.0, le=1.0, allow_inf_nan=False
    )
    preserve_spoken_length: bool = False


class ChatConfig(BaseModel):
    """AI Chat 설정"""

    max_history_pairs: int = Field(default=3, ge=1, le=10)
    source_bound_answers: bool = True
    source_answer_max_items: int = Field(default=8, ge=1, le=16)
    source_context_max_chunks: int = Field(default=15, ge=1, le=40)
    source_neighbor_window: int = Field(default=1, ge=0, le=2)
    source_coverage_passes: int = Field(default=1, ge=0, le=1, strict=True)
    source_focus_max_calls: int = Field(default=4, ge=1, le=4, strict=True)
    history_max_meetings: int = Field(default=24, ge=3, le=100, strict=True)
    source_focus_max_items: int = Field(default=3, ge=1, le=16, strict=True)
    system_prompt: str = (
        "당신은 회의 내용을 기반으로 질문에 답변하는 AI 어시스턴트입니다.\n"
        "제공된 회의 전사문을 참고하여 정확하게 답변하세요.\n"
        "회의 내용에 없는 정보는 추측하지 마세요."
    )


class AudioConfig(BaseModel):
    """오디오 변환 설정"""

    sample_rate: int = Field(default=16000, ge=8000, le=48000)
    channels: int = Field(default=1, ge=1, le=2)
    format: str = "wav"
    supported_input_formats: list[str] = Field(
        default=["wav", "mp3", "m4a", "flac", "ogg", "webm"]
    )


class PipelineConfig(BaseModel):
    """파이프라인 실행 설정"""

    peak_ram_limit_gb: float = Field(default=9.5, ge=1.0, le=16.0)
    checkpoint_enabled: bool = True
    bulk_stage_batching: bool = Field(
        default=False,
        description="로컬 전체 처리 대기 2건을 전사→화자분리→LLM 순서로 묶는 시험 기능",
    )
    bulk_max_items: int = Field(default=2, ge=1, le=2)
    checkpoint_json_indent: int | None = Field(
        default=2,
        ge=0,
        description="pipeline_state.json 들여쓰기. null 이면 compact JSON 으로 저장",
    )
    retry_max_count: int = Field(
        default=1,  # Phase 1: 3 → 1 (타임아웃 재시도가 MLX Metal 크래시 유발)
        ge=1,
        le=5,
        description="파이프라인 단계별 최대 재시도 횟수",
    )
    dynamic_timeout_enabled: bool = Field(
        default=True,
        description="오디오 길이에 비례한 동적 타임아웃 사용 여부",
    )
    dynamic_timeout_multiplier: float = Field(
        default=3.0,
        ge=1.0,
        description="타임아웃 = max(min, duration × multiplier)",
    )
    dynamic_timeout_min_seconds: int = Field(
        default=600,  # 10분 최소 (모델 로드 시간 포함)
        ge=60,
        description="동적 타임아웃 최소값 (초)",
    )
    dynamic_timeout_max_seconds: int = Field(
        default=10800,  # 3시간 상한
        ge=600,
        description="동적 타임아웃 최대값 (초, 폭주 방지)",
    )
    min_disk_free_gb: float = Field(default=1.0, ge=0.5, le=16.0)
    # 실측 21건 중 최대 가용 메모리 1.9GB → 2.0GB 임계치 영구 미충족 문제 해결을 위해 1.5로 완화
    # 엣지 케이스(1.5GB 이하)는 각 단계 직전 실시간 check_memory()로 추가 보호
    min_memory_free_gb: float = Field(default=1.5, ge=0.5, le=16.0)
    skip_llm_steps: bool = False  # 기본값: 6단계 모두 실행 (LLM 교정·요약 포함)

    # LLM 단계 전 가용 메모리 사전 경고 — 16GB 맥 환경 가이드.
    # MLX peak 측정: Gemma 4 4bit ≈ 5GB, EXAONE 3.5 4bit ≈ 4.3GB.
    # 추론 + activation 안전 마진 1.5GB 추가 → 권장 가용 6.5GB.
    # 미만이면 사용자에게 경고만 보내고 진행 (skip 은 min_memory_free_gb 가 별도 처리).
    llm_recommended_memory_gb: float = Field(
        default=6.5,
        ge=2.0,
        le=16.0,
        description=(
            "LLM 단계 진입 전 권장 가용 메모리 (GB). "
            "이 값 미만이면 'memory_low_warning' 경고를 발송한다."
        ),
    )

    # LLM 단계 하드 타임아웃 — 모델 무한 루프/환각 폭주 대응
    # 값은 해당 단계 전체 실행 (모델 로드 + 모든 배치 + I/O 포함) 기준.
    # 일반 1시간 회의 기준 실측: correct ~180s, summarize ~60s. 여유 포함 약 4배.
    correct_timeout_seconds: int = Field(
        default=1800,  # 30분
        ge=60,
        description="correct 단계(LLM 보정) 전체 하드 타임아웃 (초)",
    )
    summarize_timeout_seconds: int = Field(
        default=600,  # 10분
        ge=60,
        description="summarize 단계(LLM 요약) 전체 하드 타임아웃 (초)",
    )
    # _llm_lock 획득 타임아웃 — 선행 작업이 비정상 장기화 시 무한 대기 방지.
    # 실용상 단일 LLM 단계 타임아웃 + 약간의 여유 이상이면 충분.
    llm_lock_acquire_timeout_seconds: int = Field(
        default=3600,  # 1시간
        ge=60,
        description="LLM 락 획득 대기 하드 타임아웃 (초). 초과 시 PipelineError.",
    )


class ThermalConfig(BaseModel):
    """서멀 관리 설정 (팬리스 MacBook Air 대응)"""

    batch_size: int = Field(default=2, ge=1, le=10)
    cooldown_seconds: int = Field(default=180, ge=30)
    cpu_temp_throttle_celsius: int = Field(default=85, ge=60, le=100)
    cpu_temp_halt_celsius: int = Field(default=95, ge=70, le=105)


class ServerConfig(BaseModel):
    """FastAPI 서버 설정"""

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    log_level: str = "info"
    startup_timeout_seconds: float = Field(
        default=10.0,
        ge=1.0,
        le=120.0,
        description="메뉴바 시작 전 FastAPI readiness 대기 시간",
    )


class WindowConfig(BaseModel):
    """네이티브 창 설정.

    PyWebView를 통한 네이티브 macOS 창의 크기, 제목, 사용 여부를 관리한다.
    use_native=False이면 기본 브라우저로 폴백한다.
    """

    title: str = "Recap"
    width: int = Field(default=1200, ge=400)
    height: int = Field(default=800, ge=300)
    min_width: int = Field(default=800, ge=400)
    min_height: int = Field(default=600, ge=300)
    use_native: bool = True


class ZoomConfig(BaseModel):
    """Zoom 프로세스 감지 설정"""

    process_name: str = "CptHost"
    poll_interval_seconds: int = Field(default=5, ge=1, le=60)
    detection_backend: str = Field(default="coreaudio", pattern="^(coreaudio|process)$")


class WatcherConfig(BaseModel):
    """폴더 감시 설정"""

    debounce_seconds: float = Field(default=2.0, ge=0.5, le=30.0)
    check_interval_seconds: float = Field(default=0.5, ge=0.1, le=5.0)
    file_ready_timeout_seconds: float = Field(
        default=30.0,
        ge=0.5,
        le=600.0,
        description="0-byte/growing/open-writer 파일의 최대 안정화 대기 시간",
    )
    writer_probe_timeout_seconds: float = Field(
        default=2.0,
        ge=0.5,
        le=10.0,
        description="macOS system lsof 단일 writable-open 검사 timeout",
    )
    startup_probe_concurrency: int = Field(
        default=8,
        ge=1,
        le=32,
        description="재기동 기존 파일 writable-open 검사의 최대 동시성",
    )
    startup_writer_attestation_max_age_seconds: float = Field(
        default=0.25,
        ge=0.05,
        le=2.0,
        description="기존 DB 작업이 없는 startup 신규 ACCEPT final writer 확인 재사용 상한",
    )
    excluded_subdirs: list[str] = Field(
        default_factory=lambda: ["audio_quarantine"],
        description="watcher가 감시에서 제외할 서브디렉토리 이름 목록",
    )

    @model_validator(mode="after")
    def validate_file_ready_timeout(self) -> WatcherConfig:
        """readiness timeout이 최소 한 번의 안정화 관찰을 포함하는지 검증한다."""
        minimum = self.debounce_seconds + self.check_interval_seconds
        if self.file_ready_timeout_seconds < minimum:
            raise ValueError(
                "file_ready_timeout_seconds must be >= debounce_seconds + check_interval_seconds"
            )
        return self


class SecurityConfig(BaseModel):
    """보안 설정"""

    data_dir_permissions: int = 0o700
    exclude_from_spotlight: bool = True
    exclude_from_timemachine: bool = True
    timemachine_exclusion_timeout_seconds: float = Field(default=0.5, ge=0.1, le=10.0)


class SplitTrackProcessingConfig(BaseModel):
    """녹음 출처가 확인된 두 채널의 로컬 전처리 설정."""

    native_capture: bool = True
    echo_suppression: bool = True
    echo_max_delay_ms: int = Field(default=1000, ge=40, le=1000)
    adaptive_echo_delay: bool = True
    cross_check_words: bool = True
    mic_boundary_seconds: float = Field(default=0.5, ge=0, le=0.5)
    short_reply_limit: int = Field(default=12, ge=0, le=32)
    speech_floor_dbfs: float = Field(default=-67.0, ge=-80, le=-45)
    max_gain_db: float = Field(default=32.0, ge=0, le=42)
    silence_gap_seconds: float = Field(default=5.0, ge=1, le=45)
    speech_verification: bool = True
    speech_threshold: float = Field(default=0.20, ge=0.05, le=0.5)
    missing_speech_min_seconds: float = Field(default=1.0, ge=0.3, le=10)
    transcript_time_tolerance_seconds: float = Field(default=0.35, ge=0, le=2)


class RecordingConfig(BaseModel):
    """오디오 녹음 설정 (Zoom 자동 녹음 포함)"""

    enabled: bool = True
    auto_record_on_zoom: bool = True
    prefer_system_audio: bool = True  # BlackHole 설치 시 시스템 오디오 우선
    zoom_process_tap: bool = True  # 지원하는 macOS에서 Zoom 출력을 직접 캡처
    permission_wait_seconds: float = Field(default=90.0, ge=4, le=300)
    # 명시적 장치명. 빈 문자열이면 자동 선택(Aggregate > BlackHole > 물리 마이크).
    # 정확 매칭 우선, 없으면 부분 매칭. 예: "Meeting Transcriber Aggregate"
    preferred_device_name: str = ""
    sample_rate: int = Field(default=16000, ge=8000, le=48000)
    channels: int = Field(default=1, ge=1, le=2)
    max_duration_seconds: int = Field(default=14400, ge=60)  # 4시간
    min_duration_seconds: int = Field(default=30, ge=1)  # 더 짧은 녹음은 전사 없이 별도 보관
    ffmpeg_graceful_timeout_seconds: int = Field(default=10, ge=1, le=60)
    capture_stall_timeout_seconds: float = Field(default=5.0, ge=1, le=60)
    multi_track: bool = False  # True: BlackHole + 마이크 동시 녹음
    separate_mic_track: bool = True  # 검증된 Aggregate를 마이크 L / 시스템 R로 저장
    split_track_processing: SplitTrackProcessingConfig = Field(
        default_factory=SplitTrackProcessingConfig
    )
    silence_threshold_rms: float = Field(default=0.001, ge=0.0, le=1.0)  # 무음 판정 RMS 임계값
    # Aggregate Device(3채널: 마이크 + BlackHole L/R) 를 모노로 다운믹스할 때
    # 단순 평균(-ac 1) 을 쓰면 마이크 채널이 1/3 로 희석되어 본인 목소리가 약 10dB
    # 저하된다. True 이면 ffmpeg pan 필터로 가중치 다운믹스(c0=0.5 + c1=0.25 + c2=0.25)
    # 를 적용하여 마이크 채널을 보호한다.
    # 2채널/4채널 비정형 Aggregate 환경에서 ffmpeg 에러가 나면 False 로 비활성화.
    aggregate_mic_boost: bool = True


class LifecycleConfig(BaseModel):
    """보존 상태 분류 및 녹음 후 45일 음성 삭제 설정."""

    enabled: bool = Field(
        default=False,
        description="자동 라이프사이클 분류·보존 점검 실행 여부.",
    )
    audio_retention_enabled: bool = Field(
        default=False,
        strict=True,
        description="녹음 후 45일이 지난 회의 음성 파일을 자동 삭제한다.",
    )
    hot_days: int = Field(default=30, ge=1)
    warm_days: int = Field(default=90, ge=1)
    cold_action: str = Field(
        default="delete_audio",
        description="레거시 수동 유지보수 정책. 자동 lifecycle 실행에서는 사용하지 않음.",
    )
    interval_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description="자동 라이프사이클 점검 주기(시간).",
    )
    run_on_startup: bool = Field(
        default=False,
        description="서버 시작 직후 분류·보존 점검 1회 실행 여부.",
    )

    @field_validator("cold_action")
    @classmethod
    def validate_cold_action(cls, v: str) -> str:
        """cold_action이 허용된 값인지 검증한다.

        Args:
            v: cold_action 설정값

        Returns:
            검증된 cold_action 문자열

        Raises:
            ValueError: 허용되지 않는 값일 때
        """
        allowed = {"delete_audio", "archive"}
        if v not in allowed:
            raise ValueError(f"cold_action은 {allowed} 중 하나여야 합니다. 입력값: {v}")
        return v

    @model_validator(mode="after")
    def validate_day_order(self) -> LifecycleConfig:
        """warm_days가 hot_days보다 작지 않도록 검증한다."""
        if self.warm_days < self.hot_days:
            raise ValueError("warm_days는 hot_days 이상이어야 합니다.")
        return self


class AutoProcessingConfig(BaseModel):
    """자동 전사/요약 실행 설정"""

    enabled: bool = Field(
        default=True,
        description="매일 지정 시각에 최근 회의 중 누락된 전사/요약을 자동 처리할지 여부.",
    )
    run_at: str = Field(
        default="01:00",
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="자동 처리 실행 시각(HH:MM, 로컬 시간).",
    )
    stop_at: str = Field(
        default="06:00",
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="예약 작업을 일시 정지하는 시각(HH:MM, 로컬 시간).",
    )
    recent_hours: int = Field(
        default=48,
        ge=1,
        le=720,
        description="자동 처리 대상 최근 시간 범위.",
    )
    action: Literal["transcribe", "summarize", "full"] = Field(
        default="full",
        description="자동 처리 동작: 전사만, 요약만, 또는 누락분 전체.",
    )
    run_on_startup_if_missed: bool = Field(
        default=True,
        description="앱 시작 시 오늘 실행 시각이 이미 지났으면 한 번 실행할지 여부.",
    )
    safety_checks_enabled: bool = Field(
        default=True,
        description="자동 처리 실행 전 HF offline/cache/thermal 위험 조합을 차단할지 여부.",
    )
    max_items_per_run: int = Field(
        default=0,
        ge=0,
        le=100,
        description=("자동 처리 1회 실행에서 큐에 등록할 최대 회의 수. 0이면 제한 없음."),
    )
    block_hf_offline_cache_miss: bool = Field(
        default=True,
        description="HF offline 모드에서 pyannote 캐시가 불완전하면 자동 전사를 차단한다.",
    )
    max_thermal_batch_size: int = Field(
        default=2,
        ge=1,
        le=10,
        description="자동 전사 허용 thermal.batch_size 상한.",
    )
    min_thermal_cooldown_seconds: int = Field(
        default=180,
        ge=30,
        description="자동 전사 허용 thermal.cooldown_seconds 하한.",
    )

    @model_validator(mode="before")
    @classmethod
    def _legacy_window(cls, values: Any) -> Any:
        """종료 시각을 저장하지 않던 이전 06시 시작 설정은 다섯 시간 창으로 연다."""
        if (
            isinstance(values, dict)
            and values.get("run_at") == "06:00"
            and "stop_at" not in values
        ):
            return {**values, "stop_at": "11:00"}
        return values

    @model_validator(mode="after")
    def _validate_time_window(self) -> AutoProcessingConfig:
        """예약 시작과 마감이 같은 모호한 설정을 거부한다."""
        if self.run_at == self.stop_at:
            raise ValueError("자동 처리 시작과 종료 시각은 달라야 합니다.")
        return self


class WikiRankingConfig(BaseModel):
    """Decision Wiki 검색 다중신호 재랭킹 설정 (Memorable Wiki C1).

    BM25 단일 점수를 recency·confidence·인용빈도·superseded 패널티(+선택적 MMR
    다양성)와 결합해 검색 순위를 보정한다. 원문은 변경하지 않고 검색 점수만
    조정한다(불변식 #2 — 점수만 조정). enabled=False 면 순수 BM25 정렬(기존
    동작)로 폴백하는 escape hatch 를 제공한다.

    필드:
        enabled: 다중신호 재랭킹 활성화. False 면 BM25 단일 정렬을 그대로 사용.
        candidate_pool: 재랭킹 입력 후보 풀 크기. 검색 시 BM25 상위 N건을 가져와
            그 안에서만 재랭킹한다. N 을 초과해 한 쿼리에 매칭되는 페이지가 많은
            경우(흔한 토큰·광범위 동의어), BM25 하위지만 최신/고신뢰인 결정이
            재랭킹 전에 누락될 수 있다. corpus·쿼리 매칭 폭이 커지면 상향 조정(C4 측정).
        w_bm25: 정규화된 BM25 관련도 가중치.
        w_recency: 최신성(반감기 감쇠) 가중치.
        w_confidence: 페이지 confidence(0~10 정규화) 가중치.
        w_citation: 정규화된 인용 개수 가중치.
        superseded_penalty: status=superseded 페이지를 live 결정 점수대 아래로 추가로
            내리는 간격. 재랭킹은 superseded 를 구조적으로 모든 비-superseded 아래로
            강제하므로(가중치와 무관하게 '역전 0%' 보장), 이 값은 그 아래에서의 여유.
        recency_half_life_days: 최신성 점수 반감기(일). 작을수록 오래된 결정이 빠르게 감쇠.
        mmr_enabled: MMR 다양성 재정렬 활성화(C1c, 기본 OFF — C4 검증 전까지 보류).
        mmr_lambda: MMR 관련도/다양성 트레이드오프. 1.0=관련도만, 0.0=다양성만.
    """

    enabled: bool = True
    candidate_pool: int = Field(default=50, ge=1)
    w_bm25: float = Field(default=1.0, ge=0.0)
    w_recency: float = Field(default=0.5, ge=0.0)
    w_confidence: float = Field(default=0.3, ge=0.0)
    w_citation: float = Field(default=0.2, ge=0.0)
    superseded_penalty: float = Field(default=0.5, ge=0.0)
    recency_half_life_days: float = Field(default=90.0, gt=0.0)
    mmr_enabled: bool = False
    mmr_lambda: float = Field(default=0.7, ge=0.0, le=1.0)


class WikiSemanticConfig(BaseModel):
    """Decision Wiki 시맨틱(벡터) 검색 설정 (Memorable Wiki G1).

    위키 페이지를 e5-small 로 임베딩해 ChromaDB 별도 컬렉션에 저장하고, 검색 시
    벡터 결과와 BM25 결과를 RRF 로 융합한 뒤 C1 다중신호 재랭킹을 적용한다.
    임베더/ChromaDB 로드 불가 시 BM25-only 로 graceful 폴백한다(불변식 #4·#7).

    필드:
        enabled: 하이브리드(벡터+BM25) 활성화. False 면 순수 BM25(현재 동작).
        vector_weight: RRF 벡터 가중치.
        fts_weight: RRF FTS(BM25) 가중치.
        rrf_k: RRF 파라미터(순위 차 완화).
        top_k_vector: 벡터 검색에서 가져올 후보 수.
        collection_name: 위키 전용 ChromaDB 컬렉션 이름(transcript 컬렉션과 분리).
    """

    enabled: bool = True
    vector_weight: float = Field(default=0.6, ge=0.0, le=1.0)
    fts_weight: float = Field(default=0.4, ge=0.0, le=1.0)
    rrf_k: int = Field(default=60, ge=1)
    top_k_vector: int = Field(default=20, ge=1, le=100)
    collection_name: str = "wiki_pages"


class WikiDigestConfig(BaseModel):
    """Decision Wiki 현황 다이제스트 설정 (Memorable Wiki C2).

    위키에 쌓인 결정/액션을 LLM 없이 순수 집계해 `digest.md` 현황판을 만든다.
    "지금 내 미해결 액션 / 최근 결정 / 프로젝트별 현재 상태" 를 항상 최신으로
    노출한다(코어 불변식 #4: 모델 로드 0). 모든 줄은 원본 인용을 보존한다.

    필드:
        enabled: 다이제스트 생성 활성화. False 면 `digest.md` 를 만들지 않는다.
        recent_days: "최근 결정" 윈도(now 기준 일수).
        max_recent: "최근 결정" 표시 안전 상한(폭주 방지).
        max_per_owner: owner 당 미해결 액션 표시 상한.
    """

    enabled: bool = True
    recent_days: int = Field(default=14, ge=1)
    max_recent: int = Field(default=50, ge=1)
    max_per_owner: int = Field(default=50, ge=1)


class WikiGroundingConfig(BaseModel):
    """Wiki 주장과 인용 발화를 대조하는 로컬 검수의 실행 예산."""

    enabled: bool = True
    batch_size: int = Field(default=6, ge=1, le=16)
    max_claims: int = Field(default=48, ge=1, le=256)
    max_input_chars: int = Field(default=24000, ge=1000, le=64000)
    max_item_chars: int = Field(default=6000, ge=100, le=8000)
    max_output_tokens: int = Field(default=2048, ge=128, le=8192)
    max_reference_repairs: int = Field(default=1, ge=0, le=1, strict=True)
    timeout_seconds: float = Field(default=120.0, gt=0, le=600)


class WikiConfig(BaseModel):
    """LLM Wiki Phase 1 설정 (PRD §5.1, §9 Phase 1).

    LLM Wiki 는 회의 요약 결과를 영구 위키 페이지(decisions/people/projects/
    topics) 로 컴파일하는 9단계 파이프라인 확장이다. Phase 1 에서는 실제 LLM
    호출 없이 골격만 통합하므로 기본값은 `enabled=False`, `dry_run=True` 로
    안전하게 비활성화되어 있다.

    필드:
        enabled: 9단계(WIKI_COMPILE) 활성화 여부. False 이면 PipelineManager 가
            wiki 단계를 호출하지 않고 곧바로 종료한다.
        root: wiki 루트 디렉토리. `~` 확장은 호출 측이 명시적으로 수행해야 한다.
        compiler_model: Wiki 컴파일러 LLM 모델. Gemma 4 사용 (사용자 환경에
            맞춤). EXAONE 도 가능하지만 별도 설치가 필요하다. 8단계(요약)에서
            이미 Gemma 가 메모리에 로드되어 있으면 9단계(Wiki) 가 그대로
            재사용한다.
        lint_interval: D4 (cross-page lint) 를 N 회의마다 실행. Phase 2 도입.
        confidence_threshold: D3 (페이지 confidence 컷오프). 0~10 정수 중 7 이상이
            기본값. Phase 2 도입.
        dry_run: Phase 1 골격에서는 항상 True. 실제 LLM 호출/페이지 작성은 안 함.

    환경변수 오버라이드 (PRD §9 Phase 1.B + Phase 5):
        - MT_WIKI_ENABLED=true|false → enabled
        - MT_WIKI_ROOT=/path → root
        - MT_WIKI_DRY_RUN=true|false → dry_run
        - MT_WIKI_ROUTER_ENABLED=true|false → router_enabled (Phase 5)
        - MT_WIKI_ROUTER_LLM_FALLBACK=true|false → router_llm_fallback (Phase 5)
    """

    enabled: bool = False
    root: Path = Path("~/.meeting-transcriber/wiki/")
    compiler_model: str = "mlx-community/gemma-4-e4b-it-4bit"
    lint_interval: int = Field(default=5, ge=1)
    confidence_threshold: int = Field(default=7, ge=0, le=10)
    dry_run: bool = True
    grounding: WikiGroundingConfig = Field(default_factory=WikiGroundingConfig)
    """실제 발화와 주장 의미를 대조한다. 실패/불명확 결과는 검토 대상으로 보류한다."""

    # ─── Phase 5 신규 ─────────────────────────────────────────────────
    router_enabled: bool = False
    """질의 라우터(QueryRouter) 활성화 여부. False(default) 면 라우터 코드는
    로드되지만 ChatEngine 이 그대로 호출된다 — 기존 RAG 채팅 100% 무영향
    (PRD §10.3 회귀 테스트 보장). 사용자가 명시적으로 True 로 바꾼 경우만
    HybridChatService 가 라우팅을 수행한다.

    환경변수: MT_WIKI_ROUTER_ENABLED=true|false
    """

    router_llm_fallback: bool = True
    """라우터의 LLM 폴백(휴리스틱 매칭 0건일 때 LLM 분류) 활성화 여부.
    False 면 매칭 실패 시 즉시 RAG fallback (저비용 + 결정성 우선).

    환경변수: MT_WIKI_ROUTER_LLM_FALLBACK=true|false
    """

    # ─── Memorable Wiki C1 — 검색 다중신호 재랭킹 ───────────────────────
    ranking: WikiRankingConfig = Field(default_factory=WikiRankingConfig)
    """Decision Wiki 검색(BM25) 후처리 재랭킹 설정. config.yaml `wiki.ranking`
    하위에서 가중치/반감기/MMR 을 조정한다. 누락 시 코드 기본값(enabled=True)."""

    # ─── Memorable Wiki G1 — 시맨틱(벡터) 하이브리드 검색 ─────────────────
    semantic: WikiSemanticConfig = Field(default_factory=WikiSemanticConfig)
    """Decision Wiki 하이브리드(벡터+BM25 RRF) 검색 설정. config.yaml
    `wiki.semantic` 하위. 누락 시 코드 기본값(enabled=True, graceful 폴백)."""

    # ─── Memorable Wiki C2 — 현황 다이제스트(집계, LLM 0) ──────────────────
    digest: WikiDigestConfig = Field(default_factory=WikiDigestConfig)
    """Decision Wiki 현황 다이제스트 설정. config.yaml `wiki.digest` 하위에서
    최근 윈도/상한을 조정한다. 누락 시 코드 기본값(enabled=True)."""

    @property
    def resolved_root(self) -> Path:
        """root 의 ~ 확장 + 절대 경로 변환.

        Returns:
            확장된 wiki 루트의 절대 경로.
        """
        return Path(self.root).expanduser().resolve()


class AppConfig(BaseModel):
    """애플리케이션 전체 설정을 관리하는 최상위 모델.

    config.yaml 파싱 결과를 pydantic 모델로 변환하고,
    환경변수를 통한 개별 설정 오버라이드를 지원한다.
    """

    paths: PathsConfig = Field(default_factory=PathsConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    diarization: DiarizationConfig = Field(default_factory=DiarizationConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    correction_memory: CorrectionMemoryConfig = Field(default_factory=CorrectionMemoryConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    thermal: ThermalConfig = Field(default_factory=ThermalConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    zoom: ZoomConfig = Field(default_factory=ZoomConfig)
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    lifecycle: LifecycleConfig = Field(default_factory=LifecycleConfig)
    auto_processing: AutoProcessingConfig = Field(default_factory=AutoProcessingConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    window: WindowConfig = Field(default_factory=WindowConfig)
    vad: VADConfig = Field(default_factory=VADConfig)
    hallucination_filter: HallucinationFilterConfig = Field(
        default_factory=HallucinationFilterConfig
    )
    text_postprocessing: TextPostprocessingConfig = Field(default_factory=TextPostprocessingConfig)
    number_normalization: NumberNormalizationConfig = Field(
        default_factory=NumberNormalizationConfig
    )
    audio_quality: AudioQualityConfig = Field(default_factory=AudioQualityConfig)
    wiki: WikiConfig = Field(default_factory=WikiConfig)


def _parse_bool(value: str) -> bool:
    """문자열을 bool 로 변환한다 (환경변수 오버라이드 헬퍼).

    `true`, `1`, `yes`, `on` (대소문자 무시) → True. 그 외 (`false`, `0`, `no`,
    `off`, 빈 문자열 등) → False. 복잡한 인자 검증 라이브러리 의존성을 피하기
    위해 단순 매칭 사용.

    Args:
        value: 환경변수에서 읽은 문자열.

    Returns:
        파싱된 bool 값.
    """
    return value.strip().lower() in {"true", "1", "yes", "on"}


def _normalize_ollama_host(value: str) -> str:
    """OLLAMA_HOST 값을 AppConfig의 URL 형식으로 정규화한다."""
    stripped = value.strip()
    if stripped.startswith(("http://", "https://")):
        return stripped
    return f"http://{stripped}"


def _apply_env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    """환경변수로 설정값을 오버라이드한다.

    지원하는 환경변수:
        MT_BASE_DIR: 기본 데이터 디렉토리
        MT_SERVER_PORT: 서버 포트
        MT_SERVER_HOST: 서버 호스트
        MT_LLM_HOST: Ollama 호스트 URL
        MT_LLM_BACKEND: LLM 백엔드 ("ollama" 또는 "mlx")
        MT_LLM_MODEL: MLX 모델명
        MT_LOG_LEVEL: 로그 레벨
        HUGGINGFACE_TOKEN: HuggingFace 인증 토큰
        HF_TOKEN: HuggingFace 인증 토큰 (HUGGINGFACE_TOKEN 미설정 시 사용)
        OLLAMA_HOST: Ollama 호스트 (MT_LLM_HOST 미설정 시 사용)

    Args:
        data: YAML에서 파싱된 설정 딕셔너리

    Returns:
        환경변수가 반영된 설정 딕셔너리
    """
    # 경로 오버라이드
    if env_base := os.environ.get("MT_BASE_DIR"):
        data.setdefault("paths", {})["base_dir"] = env_base

    # 서버 오버라이드
    if env_port := os.environ.get("MT_SERVER_PORT"):
        data.setdefault("server", {})["port"] = int(env_port)
    if env_host := os.environ.get("MT_SERVER_HOST"):
        data.setdefault("server", {})["host"] = env_host

    # LLM 호스트 오버라이드
    if env_llm_host := os.environ.get("MT_LLM_HOST"):
        data.setdefault("llm", {})["host"] = env_llm_host
    elif env_ollama := os.environ.get("OLLAMA_HOST"):
        data.setdefault("llm", {})["host"] = _normalize_ollama_host(env_ollama)

    # 로그 레벨 오버라이드
    if env_log := os.environ.get("MT_LOG_LEVEL"):
        data.setdefault("server", {})["log_level"] = env_log

    # LLM 백엔드 오버라이드
    if env_backend := os.environ.get("MT_LLM_BACKEND"):
        data.setdefault("llm", {})["backend"] = env_backend

    # LLM 모델명 오버라이드 (MLX 백엔드)
    if env_model := os.environ.get("MT_LLM_MODEL"):
        data.setdefault("llm", {})["mlx_model_name"] = env_model

    # LLM Wiki 오버라이드 (Phase 1)
    # `MT_WIKI_ENABLED`, `MT_WIKI_ROOT`, `MT_WIKI_DRY_RUN` 환경변수 처리.
    # _parse_bool 헬퍼는 "true"/"false"/"1"/"0"/대소문자 혼용을 모두 받는다.
    if (env_wiki_enabled := os.environ.get("MT_WIKI_ENABLED")) is not None:
        data.setdefault("wiki", {})["enabled"] = _parse_bool(env_wiki_enabled)
    if env_wiki_root := os.environ.get("MT_WIKI_ROOT"):
        data.setdefault("wiki", {})["root"] = env_wiki_root
    if (env_wiki_dry := os.environ.get("MT_WIKI_DRY_RUN")) is not None:
        data.setdefault("wiki", {})["dry_run"] = _parse_bool(env_wiki_dry)

    # LLM Wiki Phase 5 오버라이드 — 라우터 활성화 + LLM 폴백 제어
    if (env_router := os.environ.get("MT_WIKI_ROUTER_ENABLED")) is not None:
        data.setdefault("wiki", {})["router_enabled"] = _parse_bool(env_router)
    if (env_router_fb := os.environ.get("MT_WIKI_ROUTER_LLM_FALLBACK")) is not None:
        data.setdefault("wiki", {})["router_llm_fallback"] = _parse_bool(env_router_fb)

    # HuggingFace 토큰 (민감 정보이므로 환경변수 권장)
    # 우선순위: 환경변수 → hf CLI 저장 토큰
    env_hf = os.environ.get("HUGGINGFACE_TOKEN") or os.environ.get("HF_TOKEN")
    if not env_hf:
        # LaunchAgent도 읽을 수 있는 HuggingFace CLI 캐시만 허용한다. symlink,
        # 그룹/기타 읽기 권한 파일은 토큰 유출 경로가 될 수 있어 사용하지 않는다.
        env_hf = read_huggingface_cli_token()
    if env_hf:
        data.setdefault("diarization", {})["huggingface_token"] = env_hf

    return data


def load_config(config_path: Path | None = None) -> AppConfig:
    """설정 파일을 로드하고 AppConfig 인스턴스를 반환한다.

    1. YAML 파일이 존재하면 파싱
    2. 환경변수 오버라이드 적용
    3. pydantic 모델로 검증 및 변환

    Args:
        config_path: 설정 파일 경로. None이면 기본 경로 사용.

    Returns:
        검증된 AppConfig 인스턴스

    Raises:
        yaml.YAMLError: YAML 파싱 실패 시
        pydantic.ValidationError: 설정값 검증 실패 시
    """
    path = resolve_config_path(config_path)

    if path.exists():
        logger.info(f"설정 파일 로드: {path}")
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    else:
        logger.warning(f"설정 파일 없음: {path}. 기본값으로 동작합니다.")
        data = {}

    # 환경변수 오버라이드 적용
    data = _apply_env_overrides(data)

    config = AppConfig(**data)

    # 칩셋 자동 감지 적용 (활성화 시)
    if config.stt.auto_detect_chipset:
        config = _apply_chipset_overrides(config)

    logger.info(f"설정 로드 완료. base_dir={config.paths.resolved_base_dir}")
    return config


def _apply_chipset_overrides(config: AppConfig) -> AppConfig:
    """칩셋 감지 결과로 STT 설정값을 오버라이드한다.

    ChipsetDetector를 사용해 현재 시스템의 칩셋과 RAM을 감지하고,
    최적의 batch_size를 자동 설정한다.

    Args:
        config: 현재 AppConfig 인스턴스

    Returns:
        칩셋 최적화가 적용된 AppConfig (실패 시 원본 반환)
    """
    try:
        from core.chipset_detector import ChipsetDetector

        detector = ChipsetDetector()
        profile = detector.get_optimal_profile()
        logger.info(f"칩셋 최적화 적용: batch_size={profile.batch_size}")
        new_stt = config.stt.model_copy(update={"batch_size": profile.batch_size})
        return config.model_copy(update={"stt": new_stt})
    except Exception as e:
        logger.warning(f"칩셋 자동 감지 실패, 기존 설정 유지: {e}")
        return config


# 모듈 수준 싱글턴 인스턴스
_config_instance: AppConfig | None = None


def get_config(config_path: Path | None = None) -> AppConfig:
    """싱글턴 패턴으로 AppConfig 인스턴스를 반환한다.

    첫 호출 시 설정을 로드하고, 이후에는 캐시된 인스턴스를 반환.

    Args:
        config_path: 설정 파일 경로 (첫 호출에서만 유효)

    Returns:
        AppConfig 싱글턴 인스턴스
    """
    global _config_instance
    if _config_instance is None:
        _config_instance = load_config(config_path)
    return _config_instance


def reset_config() -> None:
    """싱글턴 인스턴스를 초기화한다. 테스트 용도로만 사용."""
    global _config_instance
    _config_instance = None
