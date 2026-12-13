"""
MLX 백엔드 모듈 (MLX Backend Module)

목적: Apple Silicon에서 mlx-lm 또는 mlx-vlm 라이브러리를 사용하여 LLM 추론을 수행한다.
주요 기능:
    - MLXBackend 클래스 (LLMBackend 프로토콜 구현)
    - mlx_lm.load()로 일반 모델 로드 (EXAONE 등)
    - mlx_vlm.load()로 VLM 모델 로드 (Gemma 4 등)
    - 모델명에 "gemma-4" 또는 "gemma4" 포함 시 자동으로 mlx-vlm 사용
    - mlx_lm.generate() / mlx_vlm.generate()로 텍스트 생성
    - mlx_lm.stream_generate()로 스트리밍 생성 (VLM은 전체 생성 후 yield 폴백)
    - cleanup()으로 모델 메모리 해제 + Metal 캐시 정리
의존성: mlx-lm (선택적), mlx-vlm (Gemma 4 사용 시), core/llm_backend 모듈
"""

from __future__ import annotations

import gc
import hashlib
import logging
import math
import sys
import time
from collections.abc import Iterator
from typing import Any, cast

from core.llm_backend import (
    LLMBackendError,
    LLMGenerationError,
    LLMLoadError,
)

logger = logging.getLogger(__name__)


# === MLX 전용 에러 계층 ===


class MLXError(LLMBackendError):
    """MLX 관련 에러의 기본 클래스."""


class MLXLoadError(MLXError, LLMLoadError):
    """MLX 모델 로드 실패 시 발생한다."""


class MLXGenerationError(MLXError, LLMGenerationError):
    """MLX 텍스트 생성 실패 시 발생한다."""


# === MLX 백엔드 구현 ===


class MLXBackend:
    """Apple Silicon MLX 프레임워크 기반 LLM 백엔드.

    mlx-lm 라이브러리를 사용하여 모델을 in-process로 로드하고 추론을 수행한다.
    통합 메모리(Unified Memory)를 네이티브로 활용하여 Ollama 대비 10~30% 빠르다.

    주의사항:
        - mlx-lm 패키지가 설치되어 있어야 한다 (pip install mlx-lm)
        - Apple Silicon Mac에서만 동작한다
        - 모델이 in-process로 로드되므로 ~5GB 메모리를 사용한다
        - ModelLoadManager를 통해 관리해야 동시 로드를 방지할 수 있다
    """

    def __init__(self, config: Any) -> None:
        """MLXBackend를 초기화하고 모델을 메모리에 로드한다.

        모델명에 "gemma-4" 또는 "gemma4"가 포함되면 mlx-vlm 백엔드를 사용하고,
        그 외에는 기존 mlx-lm 백엔드를 사용한다.

        Args:
            config: LLMConfig 인스턴스 (mlx_model_name, temperature 등)

        Raises:
            MLXLoadError: mlx-lm/mlx-vlm 미설치 또는 모델 로드 실패 시
        """
        self._model: Any = None
        self._tokenizer: Any = None
        self._processor: Any = None
        self._vlm_generate: Any = None
        self._vlm_stream_generate: Any = None
        self._temperature = config.temperature
        self._max_tokens = getattr(config, "mlx_max_tokens", 2000)
        self._model_name = getattr(
            config,
            "mlx_model_name",
            "mlx-community/EXAONE-3.5-7.8B-Instruct-4bit",
        )

        # VLM은 라이브러리가 실제 토큰 prefix를 비교해 안전한 구간만 재사용한다.
        # mlx-lm의 raw cache에는 이 비교가 없어 요청마다 새 cache를 사용한다.
        self._vlm_prompt_cache_state: Any = None  # mlx_vlm.generate.PromptCacheState
        self._lm_prompt_cache: list | None = None  # mlx_lm.models.cache 구조
        self._last_system_prompt_hash: str | None = None
        self._generation_metrics: dict[str, int | float | str | None] = {}

        # Gemma 4 모델 여부 판별 → mlx-vlm 또는 mlx-lm 자동 분기
        model_name_lower = self._model_name.lower()
        self._use_vlm = "gemma-4" in model_name_lower or "gemma4" in model_name_lower

        if self._use_vlm:
            self._load_vlm_model()
        else:
            self._load_lm_model()

    def _load_vlm_model(self) -> None:
        """mlx-vlm으로 Gemma 4 등 VLM 모델을 로드한다.

        Raises:
            MLXLoadError: mlx-vlm 미설치 또는 모델 로드 실패 시
        """
        try:
            from mlx_vlm import generate as vlm_generate  # type: ignore[import-untyped]
            from mlx_vlm import load as vlm_load  # type: ignore[import-untyped]
            from mlx_vlm import (
                stream_generate as vlm_stream_generate,  # type: ignore[import-untyped]
            )

            self._vlm_generate = vlm_generate
            self._vlm_stream_generate = vlm_stream_generate

            logger.info(f"MLX-VLM 모델 로드 시작: {self._model_name}")
            model, processor = vlm_load(self._model_name)
            self._model = model
            self._processor = processor
            # VLM의 tokenizer는 processor.tokenizer에서 추출
            self._tokenizer = processor.tokenizer
            logger.info(f"MLX-VLM 모델 로드 완료: {self._model_name}")

        except ImportError as e:
            raise MLXLoadError(
                "Gemma 4 모델은 mlx-vlm 패키지가 필요합니다. "
                "'pip install mlx-vlm' 으로 설치하세요."
            ) from e
        except Exception as e:
            if "per_layer_model_projection" in str(e) and "not in model" in str(e):
                raise MLXLoadError(
                    "Gemma 양자화 모델과 mlx-vlm의 호환 오류입니다. "
                    "앱 의존성을 업데이트해 mlx-vlm 0.6.17 이상을 사용하거나 "
                    "설정에서 다른 교정·요약 모델을 선택한 뒤 교정을 재시도하세요. "
                    "저장된 전사문은 유지됩니다."
                ) from e
            raise MLXLoadError(f"MLX-VLM 모델 로드 실패: {self._model_name} — {e}") from e

    def _load_lm_model(self) -> None:
        """mlx-lm으로 일반 LLM 모델을 로드한다 (EXAONE 등).

        Raises:
            MLXLoadError: mlx-lm 미설치 또는 모델 로드 실패 시
        """
        try:
            from mlx_lm import load  # type: ignore[import-untyped]

            logger.info(f"MLX 모델 로드 시작: {self._model_name}")
            loaded = load(
                self._model_name,
                tokenizer_config={"trust_remote_code": True},
            )
            self._model = loaded[0]
            self._tokenizer = loaded[1]
            logger.info(f"MLX 모델 로드 완료: {self._model_name}")

        except ImportError as e:
            raise MLXLoadError(
                "mlx-lm 패키지가 설치되지 않았습니다. 'pip install mlx-lm' 으로 설치하세요."
            ) from e
        except Exception as e:
            raise MLXLoadError(f"MLX 모델 로드 실패: {self._model_name} — {e}") from e

    def _apply_chat_template(
        self,
        messages: list[dict[str, str]],
    ) -> str:
        """메시지 목록을 모델의 챗 템플릿으로 변환한다.

        tokenizer.apply_chat_template()을 사용하여
        system/user/assistant 역할에 맞는 프롬프트를 생성한다.

        Args:
            messages: 대화 메시지 목록 (role, content 쌍)

        Returns:
            모델 입력용 프롬프트 문자열
        """
        return cast(
            str,
            self._tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
            ),
        )

    def _maybe_reset_prompt_cache(self, messages: list[dict[str, str]]) -> None:
        """시스템 프롬프트가 바뀌었으면 prompt cache 를 리셋한다.

        같은 회의 내에서 Corrector 가 수십 번 chat() 을 호출해도 시스템 프롬프트
        (용어집 스냅샷) 는 동일하다. 그 동안은 KV cache 를 재사용해 프리필 비용을
        첫 호출에만 지불한다. 회의가 바뀌거나 프롬프트가 변경되면 해시 불일치로
        자동 리셋.
        """
        # 첫 system role 의 content 를 키로 사용. system 이 없으면 해시도 None.
        sys_content: str | None = None
        for m in messages:
            if m.get("role") == "system":
                sys_content = m.get("content", "")
                break

        new_hash = hashlib.sha256(sys_content.encode("utf-8")).hexdigest() if sys_content else None
        if new_hash == self._last_system_prompt_hash:
            return  # 동일 시스템 프롬프트 — 기존 cache 유지

        # 변경 또는 첫 호출 → cache 리셋
        self._vlm_prompt_cache_state = None
        self._lm_prompt_cache = None
        self._last_system_prompt_hash = new_hash
        logger.debug(
            "prompt cache 리셋: system prompt 변경 감지 (hash=%s)",
            new_hash[:8] if new_hash else "none",
        )

    def reset_prompt_cache(self) -> None:
        """외부에서 수동으로 prompt cache 를 리셋한다.

        시스템 프롬프트가 그대로여도 회의 경계처럼 논리적으로 새 세션을 시작할 때
        호출. 일반적 사용에서는 _maybe_reset_prompt_cache 가 자동 처리하므로
        명시적으로 호출할 필요는 없다.
        """
        self._vlm_prompt_cache_state = None
        self._lm_prompt_cache = None
        self._last_system_prompt_hash = None

    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
        timeout: int | None = None,
    ) -> str:
        """MLX로 텍스트를 생성하여 전체 응답을 반환한다.

        mlx_lm.generate()를 사용하여 한 번에 전체 응답을 생성한다.
        num_ctx와 timeout은 MLX에서는 사용하지 않지만 인터페이스 호환을 위해 받는다.

        Args:
            messages: 대화 메시지 목록
            temperature: 생성 온도 (None이면 초기화 시 설정값 사용)
            num_ctx: 미사용 (인터페이스 호환용)
            max_tokens: 응답 생성 토큰 상한 (None이면 초기화 시 설정값 사용)
            timeout: 미사용 (인터페이스 호환용)

        Returns:
            LLM 응답 텍스트

        Raises:
            MLXGenerationError: 텍스트 생성 실패 시
        """
        if self._model is None or self._tokenizer is None:
            raise MLXGenerationError("MLX 모델이 로드되지 않았습니다")

        started = time.monotonic()
        self._generation_metrics = {}
        try:
            self._maybe_reset_prompt_cache(messages)
            prompt = self._apply_chat_template(messages)
            temp = temperature if temperature is not None else self._temperature
            token_limit = max_tokens if max_tokens is not None else self._max_tokens

            if self._use_vlm:
                # mlx-vlm: stream_generate + PromptCacheState 로 시스템 프롬프트
                # KV cache 를 배치 간 재사용. chunks 를 모두 소비해 텍스트 누적.
                if self._vlm_prompt_cache_state is None:
                    try:
                        from mlx_vlm.generate import (  # type: ignore[import-untyped]
                            PromptCacheState,
                        )

                        self._vlm_prompt_cache_state = PromptCacheState()
                    except Exception as cache_exc:  # pragma: no cover — 버전 불일치 방어
                        logger.warning(
                            "mlx-vlm PromptCacheState 초기화 실패 — cache 미적용: %s",
                            cache_exc,
                        )
                        self._vlm_prompt_cache_state = None

                stream_kwargs: dict[str, Any] = {
                    "max_tokens": token_limit,
                    "verbose": False,
                    "temperature": temp,
                }
                if self._vlm_prompt_cache_state is not None:
                    stream_kwargs["prompt_cache_state"] = self._vlm_prompt_cache_state

                if self._vlm_stream_generate is not None:
                    text_parts: list[str] = []
                    for chunk in self._vlm_stream_generate(
                        self._model,
                        self._processor,
                        prompt=prompt,
                        **stream_kwargs,
                    ):
                        # chunk.text 는 mlx-vlm stream 의 공식 필드
                        text_parts.append(getattr(chunk, "text", ""))
                        self._capture_generation_metrics(chunk)
                    return "".join(text_parts)

                # stream_generate 미지원 구버전 → 기존 generate 폴백
                result = self._vlm_generate(
                    self._model,
                    self._processor,
                    prompt=prompt,
                    max_tokens=token_limit,
                    verbose=False,
                    temperature=temp,
                )
                self._capture_generation_metrics(result)
                return cast(str, result.text)
            else:
                from mlx_lm import generate  # type: ignore[import-untyped]

                # mlx-lm 0.30.x+ 에서 temp 인자가 제거되고 sampler 로 대체됨
                # 구버전 호환: make_sampler 가 없으면 temp 직접 전달
                gen_kwargs: dict[str, Any] = {
                    "max_tokens": token_limit,
                }
                try:
                    from mlx_lm.sample_utils import make_sampler  # type: ignore[import-untyped]

                    gen_kwargs["sampler"] = make_sampler(temp=temp)
                except ImportError:
                    gen_kwargs["temp"] = temp

                # 전체 prompt를 raw KV cache에 다시 넣으면 이전 요청에 이어 붙는다.
                # 회의 간 내용 혼입을 막기 위해 요청마다 빈 cache로 시작한다.
                self._lm_prompt_cache = None
                if self._lm_prompt_cache is None:
                    try:
                        from mlx_lm.models.cache import (  # type: ignore[import-untyped]
                            make_prompt_cache,
                        )

                        self._lm_prompt_cache = make_prompt_cache(self._model)
                    except Exception as cache_exc:  # pragma: no cover
                        logger.warning(
                            "mlx-lm make_prompt_cache 실패 — cache 미적용: %s",
                            cache_exc,
                        )
                        self._lm_prompt_cache = None

                if self._lm_prompt_cache is not None:
                    gen_kwargs["prompt_cache"] = self._lm_prompt_cache

                response = generate(
                    self._model,
                    self._tokenizer,
                    prompt=prompt,
                    **gen_kwargs,
                )
                return response

        except MLXGenerationError:
            self.reset_prompt_cache()
            raise
        except Exception as e:
            self.reset_prompt_cache()
            raise MLXGenerationError(f"MLX 텍스트 생성 실패: {e}") from e
        finally:
            self._generation_metrics["duration_seconds"] = time.monotonic() - started

    def _capture_generation_metrics(self, result: Any) -> None:
        """라이브러리가 제공한 숫자 통계만 저장하며 입력과 응답은 저장하지 않는다."""
        for key, source in (
            ("prompt_tokens", "prompt_tokens"),
            ("generation_tokens", "generation_tokens"),
            ("prompt_tps", "prompt_tps"),
            ("generation_tps", "generation_tps"),
            ("peak_memory_gb", "peak_memory"),
        ):
            value = getattr(result, source, None)
            if type(value) not in (int, float):
                continue
            numeric = cast(int | float, value)
            if math.isfinite(numeric) and numeric >= 0:
                self._generation_metrics[key] = numeric

    def get_generation_metrics(self) -> dict[str, int | float | str | None]:
        """마지막 생성의 측정값을 복사해 반환하고 미제공 통계는 None으로 표시한다."""
        metrics: dict[str, int | float | str | None] = dict.fromkeys(
            (
                "duration_seconds",
                "prompt_tokens",
                "generation_tokens",
                "prompt_tps",
                "generation_tps",
                "peak_memory_gb",
            )
        )
        metrics.update(getattr(self, "_generation_metrics", {}))
        return metrics

    def chat_stream(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
        timeout: int | None = None,
    ) -> Iterator[str]:
        """MLX로 텍스트를 스트리밍 생성한다.

        mlx_lm.stream_generate()를 사용하여 토큰 단위로 응답을 yield한다.

        Args:
            messages: 대화 메시지 목록
            temperature: 생성 온도
            num_ctx: 미사용 (인터페이스 호환용)
            max_tokens: 응답 생성 토큰 상한 (None이면 초기화 시 설정값 사용)
            timeout: 미사용 (인터페이스 호환용)

        Yields:
            토큰 문자열

        Raises:
            MLXGenerationError: 텍스트 생성 실패 시
        """
        if self._model is None or self._tokenizer is None:
            raise MLXGenerationError("MLX 모델이 로드되지 않았습니다")

        if self._use_vlm:
            # 기존의 전체 생성 후 한 번 전달하는 계약을 유지하며 chat과 통계를 공유한다.
            yield self.chat(
                messages=messages,
                temperature=temperature,
                num_ctx=num_ctx,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            return

        started = time.monotonic()
        self._generation_metrics = {}
        try:
            prompt = self._apply_chat_template(messages)
            temp = temperature if temperature is not None else self._temperature
            token_limit = max_tokens if max_tokens is not None else self._max_tokens

            from mlx_lm import stream_generate  # type: ignore[import-untyped]

            stream_kwargs: dict[str, Any] = {"max_tokens": token_limit}
            try:
                from mlx_lm.sample_utils import make_sampler  # type: ignore[import-untyped]

                stream_kwargs["sampler"] = make_sampler(temp=temp)
            except ImportError:
                stream_kwargs["temp"] = temp

            for response in stream_generate(
                self._model,
                self._tokenizer,
                prompt=prompt,
                **stream_kwargs,
            ):
                self._capture_generation_metrics(response)
                text = getattr(response, "text", str(response))
                if text:
                    yield text

        except MLXGenerationError:
            raise
        except Exception as e:
            raise MLXGenerationError(f"MLX 스트리밍 생성 실패: {e}") from e
        finally:
            self._generation_metrics["duration_seconds"] = time.monotonic() - started

    def cleanup(self) -> None:
        """MLX 모델을 메모리에서 해제하고 Metal GPU 캐시를 정리한다.

        ModelLoadManager의 _unload_current()에서 호출된다.
        ~5GB의 모델 메모리를 해제하여 다음 모델 로드를 위한 공간을 확보한다.
        """
        model_name = self._model_name
        logger.info(f"MLX 모델 정리 시작: {model_name}")

        self._model = None
        self._tokenizer = None
        self._processor = None
        self._vlm_generate = None
        self._vlm_stream_generate = None
        # Prompt cache 도 함께 해제 — 모델 참조를 잡고 있어 메모리 누수 방지
        self._vlm_prompt_cache_state = None
        self._lm_prompt_cache = None
        self._last_system_prompt_hash = None

        gc.collect()

        try:
            # cleanup 경로에서 새로 `import mlx.core` 를 시도하면 Apple Silicon
            # 가상화/테스트 환경에서 C++ abort 로 프로세스가 종료될 수 있다.
            # 모델 로드 과정에서 이미 들어온 mlx.core 가 있을 때만 캐시를 정리한다.
            mx = sys.modules.get("mlx.core")
            if mx is None:
                logger.debug("mlx.core 미로드 — Metal 캐시 정리 건너뜀")
                return
            clear_cache = getattr(mx, "clear_cache", None)
            if not callable(clear_cache):
                clear_cache = getattr(getattr(mx, "metal", None), "clear_cache", None)
            if not callable(clear_cache):
                logger.debug("MLX 캐시 정리 함수 없음 — Metal 캐시 정리 건너뜀")
                return
            clear_cache()
            logger.debug("Metal GPU 캐시 정리 완료")
        except Exception as e:
            logger.warning(f"Metal 캐시 정리 중 오류 (무시): {e}")

        logger.info(f"MLX 모델 정리 완료: {model_name}")
