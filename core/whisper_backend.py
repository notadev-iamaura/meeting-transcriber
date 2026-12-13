"""로컬 STT 엔진의 MLX 연산과 모델 정리를 전용 스레드에서 관리한다."""

from __future__ import annotations

import gc
import importlib
import inspect
import logging
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

logger = logging.getLogger(__name__)
_WHISPER_RATE = 16000


def resample_pcm_16khz(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """파일 입력과 동일하게 FFmpeg로 16kHz를 맞춘다."""
    import numpy as np

    if rate == _WHISPER_RATE:
        return samples
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-f",
            "f32le",
            "-ar",
            str(_WHISPER_RATE),
            "pipe:1",
        ],
        input=samples.astype("<f4", copy=False).tobytes(),
        capture_output=True,
        check=True,
    )
    return np.frombuffer(result.stdout, dtype="<f4")


def _transcribe_recording_clips(
    transcribe: Callable[..., dict[str, Any]],
    audio: str,
    clip_timestamps: list[float],
    **kwargs: Any,
) -> dict[str, Any]:
    """지정한 WAV 구간만 추론하고 결과 시각을 원래 녹음으로 옮긴다."""
    import soundfile as sf

    texts: list[str] = []
    segments: list[dict[str, Any]] = []
    language = kwargs.get("language", "ko")
    with sf.SoundFile(audio) as source:
        # mlx-whisper 0.4.x는 두 번째 clip부터 시작 시각까지의 무음을 읽을 수
        # 있다. 필요한 PCM만 읽어 동일한 모델에서 독립적으로 추론한다.
        for left, right in zip(clip_timestamps[::2], clip_timestamps[1::2], strict=True):
            start = round(left * source.samplerate)
            stop = min(source.frames, round(right * source.samplerate))
            if stop <= start:
                continue
            source.seek(start)
            data = source.read(stop - start, dtype="float32")
            if source.channels > 1:
                data = data.mean(axis=1)
            result = transcribe(resample_pcm_16khz(data, source.samplerate), **kwargs)
            offset = start / source.samplerate
            for segment in result.get("segments", []):
                for timed in (segment, *(segment.get("words") or ())):
                    for key in ("start", "end"):
                        if key in timed:
                            timed[key] = round(float(timed[key]) + offset, 4)
                segments.append(segment)
            texts.append(result.get("text", ""))
            language = result.get("language", language)
    return {
        "text": " ".join(text.strip() for text in texts if text.strip()),
        "segments": segments,
        "language": language,
    }


class ThreadBoundSTTBackend:
    """모듈 로딩부터 캐시 해제까지 같은 스레드에서 실행한다."""

    def __init__(self, loader: Callable[[], Any]) -> None:
        """모듈을 전용 worker에서 로드한다."""
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-stt")
        self._closed = False
        try:
            self._module = self._executor.submit(loader).result()
        except BaseException:
            self._executor.shutdown(wait=True)
            raise

    @property
    def supports_batch_size(self) -> bool:
        """래핑 전 라이브러리의 명시적 batch_size 지원 여부를 반환한다."""
        try:
            return "batch_size" in inspect.signature(self._module.transcribe).parameters
        except (AttributeError, TypeError, ValueError):
            return False

    def transcribe(
        self,
        audio: str,
        *,
        disjoint_recording_clips: bool = False,
        remote_recording_track: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """호출자 스레드와 무관하게 동일 worker에서 추론한다."""
        if self._closed:
            raise RuntimeError("로컬 전사 엔진이 이미 정리되었습니다")

        def run() -> dict[str, Any]:
            logger.debug(f"로컬 STT 추론 thread={threading.get_ident()}")
            try:
                if remote_recording_track:
                    from core.remote_recording_decode import transcribe_remote_recording

                    return transcribe_remote_recording(
                        self._module.transcribe, audio, kwargs.pop("clip_timestamps"), **kwargs
                    )
                if disjoint_recording_clips:
                    return _transcribe_recording_clips(
                        self._module.transcribe, audio, kwargs.pop("clip_timestamps"), **kwargs
                    )
                return cast(dict[str, Any], self._module.transcribe(audio, **kwargs))
            except NotImplementedError:
                raise
            except Exception:
                logger.exception(f"로컬 STT 추론 실패 thread={threading.get_ident()}")
                raise

        return self._executor.submit(run).result()

    def _release_module(self) -> None:
        """엔진별 캐시는 모델 소유 스레드에서 해제한다."""
        raise NotImplementedError

    def cleanup(self) -> None:
        """실제 추론 종료 후 모델과 스레드 소유 캐시를 해제한다."""
        if self._closed:
            return

        try:
            self._executor.submit(self._release_module).result()
        finally:
            self._closed = True
            self._executor.shutdown(wait=True)


class ThreadBoundWhisperBackend(ThreadBoundSTTBackend):
    """mlx-whisper 모듈의 전역 모델 캐시를 함께 관리한다."""

    def _release_module(self) -> None:
        """Whisper가 모듈에 보관하는 모델과 특징 추출 캐시를 해제한다."""
        transcribe = importlib.import_module("mlx_whisper.transcribe")
        audio = importlib.import_module("mlx_whisper.audio")
        transcribe.ModelHolder.model = None
        transcribe.ModelHolder.model_path = None
        audio.mel_filters.cache_clear()
        audio.hanning.cache_clear()
        self._module = None
        gc.collect()


class ThreadBoundCohereBackend(ThreadBoundSTTBackend):
    """Cohere 모델의 추론과 해제를 같은 MLX 스레드에 고정한다."""

    def _release_module(self) -> None:
        """모델 소유 스레드에서 연산 완료를 기다린 뒤 GPU 캐시를 비운다."""
        import mlx.core as mx

        mx.synchronize()
        self._module = None
        gc.collect()
        mx.clear_cache()
