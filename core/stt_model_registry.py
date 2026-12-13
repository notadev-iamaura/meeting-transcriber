"""STT 모델 레지스트리 모듈

목적: 사용자가 선택 가능한 로컬 STT 모델의 정적 메타데이터를
정의하고, ID 기반 조회 및 기본 모델 헬퍼를 제공한다.

주요 기능:
    - STTModelSpec: 모델 하나의 불변(frozen) 스펙 데이터클래스
    - STT_MODELS: 지원 모델 리스트 (Cohere 및 Whisper 계열)
    - get_by_id(model_id): 모델 ID로 Spec 조회
    - get_default(): 기본 모델 Spec 반환

의존성: 표준 라이브러리만 사용 (dataclasses, typing).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

COHERE_MODEL = "mlx-community/cohere-transcribe-2.0-bf16"
COHERE_REVISION = "238024eb52ebbcdda2d2aa90dc5c6bc8f178106b"


def local_stt_engine(model_name: str) -> str:
    """등록 모델과 수동 설치 경로에서 실제 로컬 전사 엔진을 식별한다."""
    if model_name == COHERE_MODEL:
        return "cohere"
    if isinstance(model_name, str) and model_name:
        try:
            config = Path(model_name).expanduser() / "config.json"
            if not config.is_file():
                return "whisper"
            metadata = json.loads(config.read_text())
            if isinstance(metadata, dict) and metadata.get("model_type") == "cohere_asr_v2":
                return "cohere"
        except (OSError, RuntimeError, ValueError):
            pass
    return "whisper"


@dataclass(frozen=True)
class STTModelSpec:
    """STT 모델 하나의 정적 메타데이터.

    모든 지원 모델은 MLX용 가중치를 배포한다. required_files와 revision을
    자동 다운로드, 수동 가져오기 및 로컬 캐시 판정에 공통으로 사용한다.

    런타임 상태(다운로드 여부 등)는 포함하지 않는다 — core/stt_model_status 참조.
    frozen=True로 불변성을 보장해 전역 레지스트리의 안전한 공유가 가능하다.
    """

    id: str  # 내부 식별자 (URL safe)
    label: str  # UI 표시명
    description: str  # 한 줄 설명
    hf_source: str  # MLX용 Hugging Face 저장소
    model_path: str  # 로컬 전사 엔진에 전달할 모델 식별자
    base_model: str
    expected_size_mb: int  # 예상 디스크 크기 (MB)
    cer_percent: float  # 모델별 평가 표본에서 측정한 CER (%)
    wer_percent: float  # 같은 표본에서 측정한 WER (%)
    memory_gb: float  # 추론 피크 RSS (GB)
    rtf: float  # Real-time factor
    license: str  # 라이선스 식별 문자열
    is_default: bool  # 기본값 플래그 (정확히 한 모델만 True)
    is_recommended: bool  # 추천 플래그 (정확히 한 모델만 True)
    required_files: tuple[str, ...] = ("config.json", "weights.safetensors")
    revision: str | None = None


# 지원 STT 모델 레지스트리.
# 계획서 docs/plans/2026-04-07-stt-model-selector-plan.md 섹션 2.6 기준.
# 2026-04-26 갱신: 6 회의 다중 파일 벤치마크 결과 large-v3-turbo 가
# komixv2/seastar 대비 CER 평균 12%p 우수 → 기본값 변경.
STT_MODELS: list[STTModelSpec] = [
    STTModelSpec(
        id="cohere-transcribe-2-bf16",
        label="Cohere Transcribe 2 BF16",
        description="로컬 원문 전사와 단어별 시각. 한국어 FLEURS 382개 녹음에서 CER 3.98%.",
        hf_source=COHERE_MODEL,
        model_path=COHERE_MODEL,
        base_model="Cohere Transcribe 2",
        expected_size_mb=4340,
        cer_percent=3.98,
        wer_percent=8.84,
        memory_gb=5.24,
        rtf=0.060,
        license="Apache-2.0",
        is_default=True,
        is_recommended=True,
        required_files=(
            "config.json",
            "model.safetensors",
            "tokenizer.json",
            "processor_config.json",
        ),
        revision=COHERE_REVISION,
    ),
    STTModelSpec(
        id="large-v3-turbo",
        label="Whisper large-v3-turbo",
        description=(
            "OpenAI large-v3-turbo MLX 변환, fp16. multilingual 학습량 최대. "
            "실측 회의 평균 CER 49.8% (komixv2 대비 -16%p)."
        ),
        # mlx-community 가 MLX 호환 fp16 가중치로 변환한 공식 turbo 모델.
        hf_source="mlx-community/whisper-large-v3-turbo",
        model_path="mlx-community/whisper-large-v3-turbo",
        base_model="large-v3-turbo",
        expected_size_mb=1540,
        cer_percent=49.80,  # 회의 도메인 평균 (Zeroth 기준 별도)
        wer_percent=61.92,
        memory_gb=2.24,  # MLX peak 측정값
        rtf=0.087,  # 회의 평균
        license="MIT (OpenAI)",
        is_default=False,
        is_recommended=False,
    ),
    STTModelSpec(
        id="komixv2",
        label="komixv2 (medium 한국어 fine-tune)",
        description="Whisper Medium 한국어 fine-tune, fp16 (변환 불필요). 회의 환경 CER 약 66%.",
        hf_source="youngouk/whisper-medium-komixv2-mlx",
        # mlx-whisper 가 HF repo ID 를 직접 해석한다.
        model_path="youngouk/whisper-medium-komixv2-mlx",
        base_model="medium",
        expected_size_mb=1500,
        cer_percent=66.17,  # 회의 도메인 평균
        wer_percent=80.10,
        memory_gb=2.27,
        rtf=0.087,
        license="Apache-2.0",
        is_default=False,
        is_recommended=False,
    ),
    STTModelSpec(
        id="seastar-medium-4bit",
        label="seastar medium-ko-zeroth (4bit, 경량)",
        description=(
            "Whisper Medium + Zeroth Korean fine-tune, 4bit 양자화. "
            "Zeroth(읽기 음성) CER 1.25% — 회의 환경에선 환각 누적으로 평균 62%."
        ),
        # 사전 양자화된 4bit 모델을 HF에서 직접 다운로드.
        # 원본 seastar105/whisper-medium-ko-zeroth 를 mlx-examples convert.py 로 양자화 후 재배포.
        hf_source="youngouk/seastar-medium-ko-4bit-mlx",
        model_path="youngouk/seastar-medium-ko-4bit-mlx",
        base_model="medium",
        expected_size_mb=420,
        cer_percent=62.04,  # 회의 도메인 평균 (Zeroth 기준 1.25% 와 별개)
        wer_percent=79.26,
        memory_gb=1.23,  # MLX peak 측정값
        rtf=0.055,
        license="Apache-2.0",
        is_default=False,
        is_recommended=False,
    ),
    STTModelSpec(
        id="ghost613-turbo-4bit",
        label="ghost613 turbo-korean (4bit)",
        description="Whisper Large-v3-turbo + Zeroth Korean fine-tune, 4bit 양자화 — 빠른 속도",
        # 사전 양자화된 4bit 모델을 HF에서 직접 다운로드.
        # 원본 ghost613/whisper-large-v3-turbo-korean 을 mlx-examples convert.py 로 양자화 후 재배포.
        hf_source="youngouk/ghost613-turbo-korean-4bit-mlx",
        model_path="youngouk/ghost613-turbo-korean-4bit-mlx",
        base_model="large-v3-turbo",
        expected_size_mb=442,
        cer_percent=1.60,
        wer_percent=4.36,
        memory_gb=1.31,
        rtf=0.056,
        license="Apache-2.0",
        is_default=False,
        is_recommended=False,
    ),
]


def get_by_id(model_id: str) -> STTModelSpec | None:
    """모델 ID로 Spec을 조회한다.

    Args:
        model_id: STTModelSpec.id 와 매칭되는 식별자.

    Returns:
        매칭되는 STTModelSpec, 존재하지 않으면 None.
    """
    for spec in STT_MODELS:
        if spec.id == model_id:
            return spec
    logger.debug("STT 모델 조회 실패: %s", model_id)
    return None


def get_default() -> STTModelSpec:
    """기본 모델(is_default=True)을 반환한다.

    Raises:
        StopIteration: 기본 모델이 정의되어 있지 않을 때 (설정 오류).
    """
    return next(m for m in STT_MODELS if m.is_default)


def get_hf_download_urls(spec: STTModelSpec) -> list[dict[str, str]]:
    """모델의 필수 파일을 받을 수 있는 HF 직접 다운로드 URL 목록을 반환한다.

    네트워크·인증·방화벽 이슈로 `huggingface_hub.snapshot_download` 가 실패할 때
    사용자가 브라우저로 수동 다운로드할 수 있도록 원시 파일 URL을 노출한다.

    HF 는 `https://huggingface.co/{repo}/resolve/main/{filename}` 형식으로
    파일을 직접 제공한다 (redirect → 실제 CDN URL).

    Args:
        spec: STTModelSpec 메타데이터.

    Returns:
        파일명과 URL 목록. Whisper는 두 파일, Cohere는 네 파일이다.
    """
    repo_id = spec.hf_source
    base_url = f"https://huggingface.co/{repo_id}/resolve/{spec.revision or 'main'}"
    return [{"name": name, "url": f"{base_url}/{name}"} for name in spec.required_files]


def get_manual_import_dir(spec: STTModelSpec, base_dir: str | None = None) -> str:
    """수동 임포트된 모델이 저장되는 로컬 디렉토리 경로를 반환한다.

    사용자가 브라우저로 다운로드한 파일을 이 경로에 복사하면,
    `get_model_status`가 READY로 판정하고 활성화 시 HF 캐시 대신 이 경로를 사용한다.

    Args:
        spec: STTModelSpec 메타데이터.
        base_dir: base 경로 override (None이면 ~/.meeting-transcriber).

    Returns:
        절대 경로 문자열. 디렉토리 자동 생성은 하지 않는다.
    """
    root = Path(base_dir).expanduser() if base_dir else Path("~/.meeting-transcriber").expanduser()
    return str(root / "stt_models" / f"{spec.id}-manual")
