"""
STT 전사기 모듈 (Speech-to-Text Transcriber Module)

목적: 로컬 Cohere 또는 Whisper 모델로 오디오를 전사한다.
주요 기능:
    - 모델별 원문과 단어 시각 보존
    - ModelLoadManager를 통한 모델 라이프사이클 관리 (뮤텍스)
    - 세그먼트별 타임스탬프 포함 결과 반환
    - 유니코드 NFC 정규화로 한국어 텍스트 일관성 보장
    - 비동기(async) 인터페이스 지원
    - JSON 체크포인트 저장 지원
의존성: mlx-audio, mlx-whisper, config 모듈, core/model_manager 모듈
"""

from __future__ import annotations

import asyncio
import errno
import inspect
import json
import logging
import os
import stat
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from config import AppConfig, get_config
from core.audio_quality import (
    AudioFailureKind,
    AudioQualityStatus,
    validate_audio_quality,
)
from core.channel_attribution import restore_echo_windows
from core.io_utils import atomic_write_json
from core.model_manager import ModelLoadManager, await_native_inference, get_model_manager
from core.preflight import run_preflight
from core.retry_policy import NonRetryableError, TranscriptionTimeoutError
from core.stt_model_registry import local_stt_engine
from core.stt_words import TimedWord, aligned_words
from core.whisper_backend import (
    ThreadBoundCohereBackend,
    ThreadBoundSTTBackend,
    ThreadBoundWhisperBackend,
)

if TYPE_CHECKING:
    from core.short_replies import ReplyClip

logger = logging.getLogger(__name__)


@dataclass
class TranscriptSegment:
    """전사 결과의 단일 세그먼트를 나타내는 데이터 클래스.

    Attributes:
        text: 전사된 텍스트
        start: 세그먼트 시작 시간 (초)
        end: 세그먼트 종료 시간 (초)
        avg_logprob: 평균 로그 확률 (전사 신뢰도 지표)
        no_speech_prob: 무음 확률
    """

    text: str
    start: float
    end: float
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0
    speaker: str | None = None
    words: list[TimedWord] = field(default_factory=list)
    recovered_reply: bool = False
    replay_dominant: bool = False

    def to_dict(self) -> dict[str, Any]:
        """딕셔너리로 변환한다 (JSON 직렬화용).

        Returns:
            세그먼트 데이터 딕셔너리
        """
        return {
            "text": self.text,
            "start": self.start,
            "end": self.end,
            "avg_logprob": self.avg_logprob,
            "no_speech_prob": self.no_speech_prob,
            "speaker": self.speaker,
            **({"words": self.words} if self.words else {}),
            **({"recovered_reply": True} if self.recovered_reply else {}),
            **({"replay_dominant": True} if self.replay_dominant else {}),
        }


@dataclass
class TranscriptResult:
    """전체 전사 결과를 담는 데이터 클래스.

    Attributes:
        segments: 전사된 세그먼트 목록
        full_text: 전체 전사 텍스트
        language: 감지/지정된 언어 코드
        audio_path: 원본 오디오 파일 경로 문자열
    """

    segments: list[TranscriptSegment]
    full_text: str
    language: str
    audio_path: str
    provider: str = "local"
    model: str = ""
    separate_mic_track: bool = False
    echo_windows: list[tuple[float, float, float]] | None = None
    mic_boundary_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """딕셔너리로 변환한다 (JSON 직렬화/체크포인트 저장용).

        Returns:
            전체 전사 결과 딕셔너리
        """
        return {
            "segments": [seg.to_dict() for seg in self.segments],
            "full_text": self.full_text,
            "language": self.language,
            "audio_path": self.audio_path,
            "provider": self.provider,
            "model": self.model,
            **({"separate_mic_track": True} if self.separate_mic_track else {}),
            **({"echo_windows": self.echo_windows} if self.echo_windows is not None else {}),
            **(
                {"mic_boundary_seconds": self.mic_boundary_seconds}
                if self.mic_boundary_seconds
                else {}
            ),
        }

    def save_checkpoint(self, output_path: Path) -> None:
        """전사 결과를 JSON 파일로 저장한다 (체크포인트).

        Args:
            output_path: 저장할 JSON 파일 경로

        Raises:
            IOError: 파일 쓰기 실패 시
        """
        atomic_write_json(output_path, self.to_dict(), backup=False)
        logger.info(f"전사 체크포인트 저장: {output_path}")

    @classmethod
    def from_checkpoint(cls, checkpoint_path: Path) -> TranscriptResult:
        """체크포인트 JSON 파일에서 전사 결과를 복원한다.

        Args:
            checkpoint_path: 체크포인트 JSON 파일 경로

        Returns:
            복원된 TranscriptResult 인스턴스

        Raises:
            FileNotFoundError: 체크포인트 파일이 없을 때
            json.JSONDecodeError: JSON 파싱 실패 시
        """
        with open(checkpoint_path, encoding="utf-8") as f:
            data = json.load(f)

        segments = [TranscriptSegment(**seg) for seg in data.get("segments", [])]
        boundary = data.get("mic_boundary_seconds", 0)

        return cls(
            segments=segments,
            full_text=data.get("full_text", ""),
            language=data.get("language", "ko"),
            audio_path=data.get("audio_path", ""),
            provider=data.get("provider", "local"),
            model=data.get("model", ""),
            separate_mic_track=data.get("separate_mic_track") is True,
            echo_windows=restore_echo_windows(data.get("echo_windows")),
            mic_boundary_seconds=(
                float(boundary) if type(boundary) in (int, float) and 0 < boundary <= 0.5 else 0.0
            ),
        )


class TranscriptionError(Exception):
    """전사 처리 중 발생하는 에러의 기본 클래스."""


class AudioAdmissionError(TranscriptionError, NonRetryableError):
    """STT 진입 전 오디오 admission gate가 차단한 비재시도 입력 오류."""

    def __init__(
        self,
        message: str,
        *,
        failure_kind: AudioFailureKind,
    ) -> None:
        self.failure_kind = failure_kind
        super().__init__(message)


class ModelNotAvailableError(TranscriptionError):
    """로컬 전사 엔진을 로드할 수 없을 때 발생한다."""


class EmptyAudioError(TranscriptionError):
    """오디오 파일이 비어있거나 전사 결과가 없을 때 발생한다."""


class LowVolumeAudioError(AudioAdmissionError):
    """디코딩과 길이 검사에 성공했지만 음량이 너무 낮은 경우의 입력 오류."""


class EmptyTranscriptError(EmptyAudioError):
    """유효한 오디오를 전사했지만 발화가 검출되지 않은 경우의 결과 오류."""


AudioFileIdentity = tuple[int, int, int, int, int]


def _open_audio_path_no_symlinks(
    audio_path: Path,
) -> tuple[int, AudioFileIdentity]:
    """openat dirfd chain으로 경로를 고정해 오디오 fd와 identity를 반환한다."""
    lexical_path = audio_path.expanduser().absolute()
    parts = lexical_path.parts[1:] if lexical_path.is_absolute() else lexical_path.parts
    if not lexical_path.is_absolute() or not parts or ".." in parts:
        raise AudioAdmissionError(
            f"유효하지 않은 오디오 경로입니다: {audio_path}",
            failure_kind=AudioFailureKind.SECURITY_BLOCKED,
        )

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        directory_flags |= os.O_CLOEXEC
        file_flags |= os.O_CLOEXEC
    if hasattr(os, "O_NONBLOCK"):
        file_flags |= os.O_NONBLOCK

    def _raise_open_error(
        parent_fd: int,
        component: str,
        current: Path,
        *,
        is_final: bool,
        error: OSError,
    ) -> NoReturn:
        """openat 실패를 target을 따르지 않는 typed admission 오류로 변환한다."""
        try:
            entry_stat = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"오디오 파일을 찾을 수 없습니다: {audio_path}") from exc
        except OSError as exc:
            raise AudioAdmissionError(
                f"오디오 경로 상태를 확인할 수 없습니다: {current} ({exc})",
                failure_kind=AudioFailureKind.INFRA_UNAVAILABLE,
            ) from exc

        if stat.S_ISLNK(entry_stat.st_mode):
            raise AudioAdmissionError(
                f"심볼릭 링크 오디오는 허용되지 않습니다: {current}",
                failure_kind=AudioFailureKind.SECURITY_BLOCKED,
            ) from error

        if not is_final and not stat.S_ISDIR(entry_stat.st_mode):
            raise AudioAdmissionError(
                f"오디오 경로의 상위 요소가 디렉터리가 아닙니다: {current}",
                failure_kind=AudioFailureKind.SECURITY_BLOCKED,
            ) from error
        if is_final and not stat.S_ISREG(entry_stat.st_mode):
            raise FileNotFoundError(f"오디오 경로가 일반 파일이 아닙니다: {audio_path}") from error

        # ELOOP/ENOTDIR 이외의 접근·자원 오류는 입력 자체가 아니라 인프라 문제다.
        if error.errno not in {errno.ELOOP, errno.ENOTDIR}:
            raise AudioAdmissionError(
                f"오디오 경로 상태를 확인할 수 없습니다: {current} ({error})",
                failure_kind=AudioFailureKind.INFRA_UNAVAILABLE,
            ) from error
        raise AudioAdmissionError(
            f"오디오 경로를 안전하게 열 수 없습니다: {current} ({error})",
            failure_kind=AudioFailureKind.SECURITY_BLOCKED,
        ) from error

    current_fd: int | None = None
    final_fd: int | None = None
    current_path = Path(lexical_path.anchor)
    try:
        try:
            current_fd = os.open(lexical_path.anchor, directory_flags)
        except OSError as exc:
            raise AudioAdmissionError(
                f"오디오 경로 root를 열 수 없습니다: {lexical_path.anchor} ({exc})",
                failure_kind=AudioFailureKind.INFRA_UNAVAILABLE,
            ) from exc

        for component in parts[:-1]:
            current_path /= component
            try:
                next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            except OSError as exc:
                _raise_open_error(
                    current_fd,
                    component,
                    current_path,
                    is_final=False,
                    error=exc,
                )
            os.close(current_fd)
            current_fd = next_fd

        final_component = parts[-1]
        current_path /= final_component
        try:
            final_fd = os.open(final_component, file_flags, dir_fd=current_fd)
        except OSError as exc:
            _raise_open_error(
                current_fd,
                final_component,
                current_path,
                is_final=True,
                error=exc,
            )
        final_stat = os.fstat(final_fd)
        if not stat.S_ISREG(final_stat.st_mode):
            raise FileNotFoundError(f"오디오 경로가 일반 파일이 아닙니다: {audio_path}")
        if final_stat.st_size == 0:
            raise EmptyAudioError(f"오디오 파일이 비어있습니다: {audio_path}")
        identity: AudioFileIdentity = (
            final_stat.st_dev,
            final_stat.st_ino,
            final_stat.st_size,
            final_stat.st_mtime_ns,
            final_stat.st_ctime_ns,
        )
        owned_fd = final_fd
        final_fd = None
        return owned_fd, identity
    finally:
        if final_fd is not None:
            os.close(final_fd)
        if current_fd is not None:
            os.close(current_fd)


def inspect_audio_path_no_symlinks(audio_path: Path) -> AudioFileIdentity:
    """openat dirfd chain으로 경로를 고정해 오디오 파일 identity를 반환한다."""
    audio_fd, identity = _open_audio_path_no_symlinks(audio_path)
    os.close(audio_fd)
    return identity


@contextmanager
def open_audio_path_no_symlinks(
    audio_path: Path,
) -> Iterator[tuple[int, AudioFileIdentity]]:
    """안전하게 고정한 read-only 오디오 fd와 identity를 context로 제공한다."""
    audio_fd, identity = _open_audio_path_no_symlinks(audio_path)
    try:
        yield audio_fd, identity
    finally:
        os.close(audio_fd)


class Transcriber:
    """Cohere 및 Whisper 기반 로컬 STT 전사기.

    ModelLoadManager를 통해 로컬 전사 모델의 메모리 라이프사이클을 관리하고,
    config.yaml의 STT 설정에 따라 전사를 수행한다.

    Args:
        config: 애플리케이션 설정 인스턴스 (None이면 싱글턴 사용)
        model_manager: 모델 로드 매니저 (None이면 싱글턴 사용)

    사용 예시:
        transcriber = Transcriber(config, model_manager)
        result = await transcriber.transcribe(Path("audio.wav"))
        print(result.full_text)
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        model_manager: ModelLoadManager | None = None,
    ) -> None:
        """Transcriber를 초기화한다.

        Args:
            config: 애플리케이션 설정 (None이면 get_config() 사용)
            model_manager: 모델 매니저 (None이면 get_model_manager() 사용)
        """
        self._config = config or get_config()
        self._manager = model_manager or get_model_manager()

        # STT 설정 캐시
        self._model_name = self._config.stt.resolve_model_path(
            base_dir=self._config.paths.resolved_base_dir
        )
        self._engine = local_stt_engine(self._config.stt.model_name)
        self._language = self._config.stt.language
        self._beam_size = self._config.stt.beam_size
        self._batch_size = self._config.stt.batch_size  # 향후 mlx-whisper batch 지원 대비 캐싱
        self._word_timestamps = bool(getattr(self._config.stt, "word_timestamps", True))
        # 컨텍스트 바이어싱용 initial_prompt (None이면 미적용)
        self._initial_prompt: str | None = getattr(self._config.stt, "initial_prompt", None)
        # 이전 윈도우 텍스트 전파 제어 (False: 각 윈도우 독립 전사)
        self._condition_on_previous_text: bool = getattr(
            self._config.stt, "condition_on_previous_text", True
        )

        logger.info(
            f"Transcriber 초기화: model={self._model_name}, "
            f"language={self._language}, beam_size={self._beam_size}, "
            f"batch_size={self._batch_size}, word_timestamps={self._word_timestamps}"
        )

    def _load_backend(self) -> ThreadBoundSTTBackend:
        """선택한 모델만 기존 취소 안전 lease의 전용 스레드에서 로드한다."""
        if self._engine == "cohere":

            def load_cohere() -> Any:
                """Metal을 확인한 뒤에만 모델 가중치를 연다."""
                if not run_preflight().can_use_mlx:
                    raise ModelNotAvailableError(
                        "Cohere 전사에 필요한 Apple Silicon Metal을 사용할 수 없습니다."
                    )
                try:
                    from core.cohere_backend import CohereBackend

                    return CohereBackend(self._model_name)
                except ImportError as exc:
                    raise ModelNotAvailableError(
                        "Cohere 전사에는 mlx-audio 0.6.10이 필요합니다."
                    ) from exc

            return ThreadBoundCohereBackend(load_cohere)
        return ThreadBoundWhisperBackend(self._load_whisper_module)

    async def recognize_short_replies(
        self, clips: list[ReplyClip], should_cancel: Callable[[], bool] | None
    ) -> list[TranscriptSegment]:
        """선택된 로컬 Cohere의 전용 스레드에서만 짧은 응답을 추가 확인한다."""
        from core.short_replies import recognize_reply

        if not clips or self._engine != "cohere" or self._config.stt.provider != "local":
            return []
        results = []
        async with self._manager.acquire(self._engine, self._load_backend) as backend:
            for clip in clips:
                if should_cancel is not None and should_cancel():
                    raise asyncio.CancelledError("사용자가 전사를 취소했습니다.")
                segment = await await_native_inference(recognize_reply, backend, clip)
                if segment is not None:
                    results.append(segment)
        return results

    def _load_whisper_module(self) -> Any:
        """mlx_whisper 모듈을 임포트하여 반환한다.

        ModelLoadManager의 loader 함수로 사용된다.
        모듈 임포트 시점에 MLX 런타임이 초기화된다.

        사전 검증(preflight)에서 Metal 불가로 판정된 경우
        import를 시도하지 않아 SIGABRT를 방지한다.

        Returns:
            mlx_whisper 모듈 객체

        Raises:
            ModelNotAvailableError: mlx-whisper가 설치되지 않았거나
                Metal GPU를 사용할 수 없을 때
            ImportError: 모듈 임포트 실패 시
        """
        # SIGABRT 방지: Metal 가용성 사전 검증
        preflight = run_preflight()
        if not preflight.can_use_mlx:
            reasons = "; ".join(preflight.warnings) if preflight.warnings else "알 수 없는 원인"
            raise ModelNotAvailableError(
                f"MLX를 사용할 수 없습니다: {reasons}. "
                "Apple Silicon Mac + Python 3.11/3.12 환경이 필요합니다."
            )

        try:
            import mlx_whisper  # type: ignore[import-untyped]

            logger.info("mlx_whisper 모듈 로드 완료")
            return mlx_whisper
        except ImportError as e:
            raise ModelNotAvailableError(
                "mlx-whisper가 설치되어 있지 않습니다. 'pip install mlx-whisper'로 설치하세요."
            ) from e
        except RuntimeError as e:
            raise ModelNotAvailableError(
                f"mlx-whisper 초기화 중 MLX/Metal 런타임 오류가 발생했습니다. {e}"
            ) from e

    def _validate_audio(self, audio_path: Path) -> AudioFileIdentity:
        """오디오 파일의 유효성을 검증한다.

        Args:
            audio_path: 검증할 오디오 파일 경로

        Raises:
            FileNotFoundError: 파일이 존재하지 않거나 파일이 아닐 때
            EmptyAudioError: 파일 크기가 0일 때
        """
        return inspect_audio_path_no_symlinks(audio_path)

    def _assert_audio_identity(
        self,
        audio_path: Path,
        expected_identity: AudioFileIdentity,
    ) -> None:
        """품질 검사 전후 오디오가 동일한 일반 파일인지 확인한다."""
        try:
            current_identity = self._validate_audio(audio_path)
        except AudioAdmissionError:
            raise
        except (EmptyAudioError, FileNotFoundError) as exc:
            raise AudioAdmissionError(
                f"오디오 파일이 품질 검증 중 사라지거나 변경되었습니다: {audio_path}",
                failure_kind=AudioFailureKind.SOURCE_BUSY,
            ) from exc

        if current_identity != expected_identity:
            raise AudioAdmissionError(
                f"오디오 파일이 품질 검증 중 변경되었습니다: {audio_path}",
                failure_kind=AudioFailureKind.SOURCE_BUSY,
            )

    async def _require_audio_quality_accept(
        self,
        audio_path: Path,
        expected_identity: AudioFileIdentity,
    ) -> None:
        """공통 품질 gate가 활성화된 경우 ACCEPT만 모델 단계로 보낸다."""
        quality_config = getattr(self._config, "audio_quality", None)
        if quality_config is None or getattr(quality_config, "enabled", False) is not True:
            # gate 비활성화는 품질 정책만 우회한다. 최초 lstat 이후 경로가
            # 바뀌지 않았다는 보안/identity 계약은 항상 유지한다.
            self._assert_audio_identity(audio_path, expected_identity)
            return

        try:
            result = await asyncio.to_thread(
                validate_audio_quality,
                audio_path,
                min_mean_db=quality_config.min_mean_volume_db,
                min_duration_s=quality_config.min_duration_seconds,
                expected_identity=expected_identity,
                decode_timeout_base_seconds=quality_config.decode_timeout_base_seconds,
                decode_timeout_factor=quality_config.decode_timeout_factor,
                decode_timeout_cap_seconds=quality_config.decode_timeout_cap_seconds,
            )
        except Exception as exc:
            try:
                self._assert_audio_identity(audio_path, expected_identity)
            except AudioAdmissionError as identity_exc:
                raise identity_exc from exc
            raise AudioAdmissionError(
                f"오디오 품질을 검증할 수 없습니다: {audio_path} ({exc})",
                failure_kind=AudioFailureKind.INFRA_UNAVAILABLE,
            ) from exc

        self._assert_audio_identity(audio_path, expected_identity)

        if result.status is AudioQualityStatus.ACCEPT:
            return

        failure_kind = result.failure_kind or AudioFailureKind.INFRA_UNAVAILABLE
        reason = result.reason or "오디오 품질 검증 비수락"
        error_type = (
            LowVolumeAudioError
            if result.status is AudioQualityStatus.REJECT and result.mean_volume_db is not None
            else AudioAdmissionError
        )
        raise error_type(
            f"오디오 품질 검증 거부 ({failure_kind.name}): {reason}",
            failure_kind=failure_kind,
        )

    @staticmethod
    def _normalize_korean_text(text: str) -> str:
        """한국어 텍스트를 유니코드 NFC로 정규화한다.

        NFC 정규화는 한글 자모를 조합형으로 통일하여
        동일한 글자가 다른 바이트로 표현되는 문제를 방지한다.
        예: ㅎ+ㅏ+ㄴ → 한 (NFD → NFC)

        Args:
            text: 정규화할 텍스트

        Returns:
            NFC 정규화된 텍스트 (앞뒤 공백 제거)

        Raises:
            TypeError: 텍스트가 문자열이 아닐 때
        """
        return unicodedata.normalize("NFC", text.strip())

    def _parse_segments(self, raw_result: dict[str, Any]) -> list[TranscriptSegment]:
        """로컬 STT의 원시 결과를 TranscriptSegment 리스트로 변환한다.

        word_timestamps=True일 때 세그먼트 내 words 배열에서
        세밀한 시작/종료 시간을 추출하여 30초 고정 윈도우 문제를 해결한다.
        빈 텍스트 세그먼트는 필터링하고, 한국어 텍스트는 NFC 정규화한다.

        Args:
            raw_result: mlx_whisper.transcribe()의 반환 딕셔너리

        Returns:
            파싱된 TranscriptSegment 리스트 (빈 세그먼트 제외)

        Raises:
            TypeError: raw_result 형식이 잘못되었을 때
        """
        segments: list[TranscriptSegment] = []

        for seg in raw_result.get("segments", []):
            text = seg.get("text", "").strip()
            if not text:
                continue

            # 한국어 텍스트 NFC 정규화
            text = self._normalize_korean_text(text)

            # word_timestamps가 있으면 세밀한 타임스탬프 사용
            words = aligned_words(text, seg.get("words"))
            start = words[0]["start"] if words else float(seg.get("start", 0.0))
            end = words[-1]["end"] if words else float(seg.get("end", 0.0))

            segments.append(
                TranscriptSegment(
                    text=text,
                    start=start,
                    end=end,
                    avg_logprob=float(seg.get("avg_logprob", 0.0)),
                    no_speech_prob=float(seg.get("no_speech_prob", 0.0)),
                    words=words,
                )
            )

        return segments

    def _build_transcribe_kwargs(
        self,
        whisper_module: Any | None = None,
        vad_clip_timestamps: list[float] | None = None,
    ) -> dict[str, Any]:
        """Whisper 전사 파라미터를 공통 딕셔너리로 구성한다.

        beam search와 greedy decoding 양쪽에서 동일한 파라미터를 사용하여
        경로 간 불일치를 방지한다.

        Args:
            vad_clip_timestamps: VAD가 감지한 음성 구간 경계 타임스탬프 리스트.
                [start1, end1, start2, end2, ...] 형식. None이면 전체 오디오 처리.

        Returns:
            mlx_whisper.transcribe()에 전달할 키워드 인자 딕셔너리
        """
        kwargs: dict[str, Any] = {
            "path_or_hf_repo": self._model_name,
            "language": self._language,
            "word_timestamps": self._word_timestamps,
            "condition_on_previous_text": self._condition_on_previous_text,
        }

        if whisper_module is not None and self._supports_batch_size(whisper_module):
            kwargs["batch_size"] = self._batch_size
            logger.debug(f"mlx-whisper batch_size 적용: {self._batch_size}")

        # 컨텍스트 바이어싱: initial_prompt 전달 (None이면 생략)
        if self._initial_prompt is not None:
            kwargs["initial_prompt"] = self._initial_prompt
            logger.debug(f"initial_prompt 적용 (길이: {len(self._initial_prompt)}자)")

        # VAD clip_timestamps 전달 (None이면 전체 오디오 처리)
        if vad_clip_timestamps is not None:
            kwargs["clip_timestamps"] = vad_clip_timestamps
            logger.debug(f"VAD clip_timestamps 적용: {len(vad_clip_timestamps) // 2}개 구간")

        return kwargs

    @staticmethod
    def _supports_batch_size(whisper_module: Any) -> bool:
        """현재 mlx_whisper.transcribe 구현이 batch_size를 명시 지원하는지 확인한다.

        mlx-whisper 버전별 API 차이가 있어 지원 여부를 확인하지 않고 전달하면
        TypeError가 발생할 수 있다. `**kwargs`만 있는 mock/래퍼는 실제 하위 구현이
        거부할 수 있으므로, 명시적 `batch_size` 파라미터가 있을 때만 활성화한다.
        """
        if isinstance(whisper_module, ThreadBoundWhisperBackend):
            return whisper_module.supports_batch_size
        transcribe_fn = getattr(whisper_module, "transcribe", None)
        if transcribe_fn is None:
            return False
        try:
            signature = inspect.signature(transcribe_fn)
        except (TypeError, ValueError):
            return False
        return "batch_size" in signature.parameters

    async def _transcribe_with_fallback(
        self,
        whisper_module: Any,
        audio_path: Path,
        timeout: float,
        vad_clip_timestamps: list[float] | None = None,
    ) -> dict[str, Any]:
        """beam search로 전사를 시도하고, 미지원 시 greedy decoding으로 폴백한다.

        Args:
            whisper_module: mlx_whisper 모듈
            audio_path: 전사할 오디오 파일 경로
            timeout: 전사 타임아웃 (초)
            vad_clip_timestamps: VAD가 감지한 음성 구간 경계 타임스탬프 리스트.
                [start1, end1, start2, end2, ...] 형식. None이면 전체 오디오 처리.

        Returns:
            mlx_whisper.transcribe() 결과 딕셔너리
        """
        # 공통 파라미터 구성 (beam search / greedy 양쪽 동일)
        kwargs = self._build_transcribe_kwargs(
            whisper_module,
            vad_clip_timestamps,
        )

        try:
            return await asyncio.wait_for(
                await_native_inference(
                    whisper_module.transcribe,
                    str(audio_path),
                    beam_size=self._beam_size,
                    **kwargs,
                ),
                timeout=timeout,
            )
        except NotImplementedError:
            logger.warning(
                f"beam search(beam_size={self._beam_size}) 미지원 → greedy decoding으로 폴백"
            )
            return await asyncio.wait_for(
                await_native_inference(
                    whisper_module.transcribe,
                    str(audio_path),
                    **kwargs,
                ),
                timeout=timeout,
            )

    async def transcribe(
        self,
        audio_path: Path,
        vad_clip_timestamps: list[float] | None = None,
        *,
        timeout_override: int | None = None,
        prepared_recording_track: bool = False,
        remote_recording_track: bool = False,
    ) -> TranscriptResult:
        """오디오 파일을 한국어로 전사한다.

        ModelLoadManager를 통해 로컬 전사 모델을 로드하고,
        전사 완료 후 모델을 언로드한다. 전사 작업은 별도 스레드에서
        실행하여 이벤트 루프를 블로킹하지 않는다.

        Args:
            audio_path: 전사할 오디오 파일 경로 (16kHz mono WAV 권장)
            vad_clip_timestamps: VAD가 감지한 음성 구간 경계 타임스탬프 리스트.
                [start1, end1, start2, end2, ...] 형식. None이면 전체 오디오 처리.
            timeout_override: 타임아웃 오버라이드 (초). None이면 config에서 읽는다.
            prepared_recording_track: 앱이 만든 분리 녹음 전사용 사본인지 여부.
                파이프라인에서 동적 타임아웃(오디오 길이 기반)을 주입할 때 사용.

        Returns:
            전사 결과 (TranscriptResult)

        Raises:
            FileNotFoundError: 오디오 파일이 없을 때
            EmptyAudioError: 오디오가 비어있거나 전사 결과가 없을 때
            ModelNotAvailableError: mlx-whisper를 사용할 수 없을 때
            TranscriptionError: 전사 처리 중 오류 발생 시
            TranscriptionTimeoutError: 타임아웃 시 (재시도 금지, NonRetryableError)
        """
        audio_identity = self._validate_audio(audio_path)
        await self._require_audio_quality_accept(audio_path, audio_identity)

        logger.info(f"전사 시작: {audio_path.name} (beam_size={self._beam_size})")

        # 전사 타임아웃: 파라미터 우선, 없으면 config 기본값 사용
        # 파이프라인에서 오디오 길이 기반 동적 타임아웃을 주입할 수 있다.
        # (STAB: 전사 작업 무한 대기 방지)
        transcribe_timeout = (
            timeout_override
            if timeout_override is not None
            else self._config.stt.transcribe_timeout_seconds
        )

        try:
            # 모델 로드 대기 중 교체되는 입력을 최대한 일찍 차단한다.
            self._assert_audio_identity(audio_path, audio_identity)
            async with self._manager.acquire(self._engine, self._load_backend) as whisper_module:
                # acquire()가 모델을 로드하는 동안에도 파일이 바뀔 수 있으므로
                # mlx-whisper가 경로를 열기 직전에 다시 확인한다.
                self._assert_audio_identity(audio_path, audio_identity)
                # 전사를 별도 스레드에서 실행 (CPU/GPU 집약 작업)
                if prepared_recording_track or self._engine == "cohere":
                    # 앱의 분리 녹음은 Whisper가 지원하는 greedy로 바로 실행한다.
                    # 재전사에서 한 구간만 지정해도 해당 PCM만 읽는다.
                    if self._engine == "cohere":
                        kwargs = {
                            "language": self._language,
                            "word_timestamps": self._word_timestamps,
                        }
                        if vad_clip_timestamps:
                            kwargs["clip_timestamps"] = vad_clip_timestamps
                    else:
                        kwargs = self._build_transcribe_kwargs(whisper_module, vad_clip_timestamps)
                    raw_result = await asyncio.wait_for(
                        await_native_inference(
                            whisper_module.transcribe,
                            str(audio_path),
                            disjoint_recording_clips=bool(vad_clip_timestamps),
                            remote_recording_track=remote_recording_track,
                            **kwargs,
                        ),
                        timeout=transcribe_timeout,
                    )
                else:
                    raw_result = await self._transcribe_with_fallback(
                        whisper_module,
                        audio_path,
                        transcribe_timeout,
                        vad_clip_timestamps,
                    )
        except TimeoutError as e:
            # Phase 1: 타임아웃은 NonRetryableError 로 변환 — 재시도가 MLX Metal
            # 상태 오염된 채 모델을 재로드하여 SIGSEGV 크래시를 유발하기 때문.
            logger.error(
                f"전사 타임아웃 ({transcribe_timeout}초 초과): {audio_path} — 재시도 금지"
            )
            raise TranscriptionTimeoutError(
                f"전사 타임아웃 ({transcribe_timeout}초 초과): {audio_path}. "
                f"재시도 시 MLX Metal 크래시 위험으로 즉시 실패 처리."
            ) from e
        except ModelNotAvailableError:
            raise
        except AudioAdmissionError:
            raise
        except Exception as e:
            raise TranscriptionError(f"전사 처리 중 오류 발생: {audio_path} — {e}") from e

        # 결과 파싱
        segments = self._parse_segments(raw_result)

        if not segments:
            raise EmptyTranscriptError(
                f"전사 결과가 비어있습니다. 오디오에 음성이 없거나 인식 불가: {audio_path}"
            )

        # 전체 텍스트 NFC 정규화
        full_text = self._normalize_korean_text(raw_result.get("text", ""))

        transcript = TranscriptResult(
            segments=segments,
            full_text=full_text,
            language=raw_result.get("language", self._language),
            audio_path=str(audio_path),
            provider="local",
            # 체크포인트 provenance에는 시점에 따라 달라질 수 있는 HF cache
            # 절대경로 대신 사용자가 선택한 canonical model ID를 기록한다.
            model=self._config.stt.model_name,
        )

        logger.info(
            f"전사 완료: {audio_path.name} | "
            f"세그먼트 수: {len(segments)} | "
            f"전체 길이: {segments[-1].end:.1f}초"
        )

        return transcript
