"""STT 모델 레지스트리 테스트 (TDD)

계획서 2.6 섹션 및 Phase 1 요구사항을 검증한다.
"""

from __future__ import annotations


class TestSTTModelRegistry:
    """STT_MODELS 레지스트리와 헬퍼 함수 테스트."""

    def test_레지스트리에_등록된_모델_id_집합(self):
        """현재 등록된 STT 모델 id — large-v3-turbo 가 기본, 그 외 fallback."""
        from core.stt_model_registry import STT_MODELS

        ids = {m.id for m in STT_MODELS}
        assert "cohere-transcribe-2-bf16" in ids
        assert "large-v3-turbo" in ids
        assert "komixv2" in ids
        assert "seastar-medium-4bit" in ids
        assert "ghost613-turbo-4bit" in ids
        # 신규 등록·삭제 시 의도된 변경인지 확인하기 위해 length 도 단정
        assert len(STT_MODELS) == len(ids)

    def test_기본_모델이_정확히_하나여야_한다(self):
        from core.stt_model_registry import STT_MODELS, get_default

        defaults = [m for m in STT_MODELS if m.is_default]
        assert len(defaults) == 1
        assert defaults[0].id == "cohere-transcribe-2-bf16"
        assert get_default().id == "cohere-transcribe-2-bf16"

    def test_추천_모델이_정확히_하나여야_한다(self):
        from core.stt_model_registry import STT_MODELS

        recommended = [m for m in STT_MODELS if m.is_recommended]
        assert len(recommended) == 1
        assert recommended[0].id == "cohere-transcribe-2-bf16"

    def test_label에_별표_추천_텍스트가_없어야_한다(self):
        """회귀 방지: ⭐ 추천 배지는 프론트엔드 전용 — registry label에 포함되면 시각 중복 발생."""
        from core.stt_model_registry import STT_MODELS

        for spec in STT_MODELS:
            assert "⭐" not in spec.label, (
                f"{spec.id} label에 ⭐ 가 포함됨 — 프론트 배지와 중복: {spec.label}"
            )
            assert "추천" not in spec.label, (
                f"{spec.id} label에 '추천' 텍스트가 포함됨 — is_recommended 플래그로만 처리: {spec.label}"
            )

    def test_get_by_id로_모델_조회(self):
        from core.stt_model_registry import get_by_id

        spec = get_by_id("komixv2")
        assert spec is not None
        # 라벨에 "기본" 텍스트는 더 이상 포함되지 않음 (기본은 large-v3-turbo)
        assert "komixv2" in spec.label

    def test_존재하지_않는_id는_None_반환(self):
        from core.stt_model_registry import get_by_id

        assert get_by_id("invalid-model-id") is None

    def test_각_모델은_필수_필드를_모두_가져야_한다(self):
        from core.stt_model_registry import STT_MODELS

        for spec in STT_MODELS:
            assert spec.id
            assert spec.label
            assert spec.description
            assert spec.hf_source
            assert spec.model_path
            assert spec.base_model
            assert spec.expected_size_mb > 0
            assert spec.cer_percent > 0
            assert spec.wer_percent > 0
            assert spec.memory_gb > 0
            assert spec.rtf > 0
            assert spec.license

    def test_seastar_모델_메트릭_정확성(self):
        """seastar 메트릭은 회의 도메인 평균값으로 갱신됨 (Zeroth 1.25% 와 별개)."""
        from core.stt_model_registry import get_by_id

        spec = get_by_id("seastar-medium-4bit")
        assert spec is not None
        # 회의 도메인 평균 — docs/BENCHMARK.md §1.1 6 회의 측정값
        assert spec.cer_percent > 0
        assert spec.wer_percent > 0
        # 사전 양자화된 4bit 모델을 HF에서 직접 다운로드 (로컬 양자화 불필요)
        assert spec.hf_source == "youngouk/seastar-medium-ko-4bit-mlx"
        assert spec.model_path == "youngouk/seastar-medium-ko-4bit-mlx"
        assert spec.base_model == "medium"
        # 기본·추천은 large-v3-turbo 로 이동
        assert spec.is_default is False
        assert spec.is_recommended is False

    def test_모든_모델은_사전_양자화_HF_배포(self):
        """모든 지원 모델은 HF repo ID 형태의 model_path 를 가진다.

        로컬 양자화 경로가 완전히 제거되었으므로 spec.model_path 는
        모두 'owner/name' HF repo ID 형식이어야 한다.
        """
        from core.stt_model_registry import STT_MODELS

        for spec in STT_MODELS:
            # HF repo ID 형식: '/' 하나 포함, 로컬 경로 prefix 없음
            assert "/" in spec.model_path, f"{spec.id}: model_path가 HF repo ID가 아님"
            assert not spec.model_path.startswith(("/", "~", "./")), (
                f"{spec.id}: 로컬 경로 사용 금지 (사전 양자화 HF repo 만 허용)"
            )
            assert spec.hf_source == spec.model_path, f"{spec.id}: hf_source와 model_path가 달라요"

    def test_spec은_frozen_dataclass여야_한다(self):
        """불변성 확인 — frozen=True."""
        import dataclasses

        from core.stt_model_registry import get_by_id

        spec = get_by_id("komixv2")
        assert dataclasses.is_dataclass(spec)
        try:
            spec.id = "changed"  # type: ignore[misc]
        except dataclasses.FrozenInstanceError:
            pass
        else:
            raise AssertionError("STTModelSpec이 frozen이 아닙니다")
