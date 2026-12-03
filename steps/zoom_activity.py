"""
Zoom 오디오 활동 감지 모듈.

CoreAudio process list를 우선 사용해 Zoom 계열 프로세스가 실제 오디오 I/O를
실행 중인지 확인한다. CoreAudio helper를 사용할 수 없으면 기존 pgrep 기반
프로세스 감지로 폴백한다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import platform
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import RecordingConfig

logger = logging.getLogger(__name__)


def supports_zoom_tap() -> bool:
    """프로세스 탭을 제공하는 macOS 버전인지 확인한다."""
    version = platform.mac_ver()[0] if sys.platform == "darwin" else ""
    return bool(version) and tuple(int(v) for v in version.split(".")[:2]) >= (14, 2)


def use_zoom_tap(recording: RecordingConfig) -> bool:
    """명시적인 입력 선택과 구버전 macOS의 녹음 방식을 보존한다."""
    return (
        recording.zoom_process_tap
        and recording.prefer_system_audio
        and recording.preferred_device_name.strip().casefold()
        in {"", "meeting transcriber aggregate", "blackhole 2ch"}
        and recording.separate_mic_track
        and recording.split_track_processing.native_capture
        and not recording.multi_track
        and supports_zoom_tap()
    )


class ZoomActivityError(Exception):
    """Zoom 활동 감지 중 에러가 발생했을 때."""


async def _read_helper_output(
    proc: asyncio.subprocess.Process, timeout: float
) -> tuple[bytes, bytes]:
    """녹음 중단이나 시간 초과 때 조회 프로세스도 회수한다."""
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        await proc.communicate()
        raise


@dataclass(frozen=True)
class ZoomActivityResult:
    """Zoom 활동 감지 결과."""

    active: bool
    source: str
    process_count: int = 0
    active_pids: tuple[int, ...] = ()


def _active_audio_pids(processes: object) -> tuple[int, ...]:
    """재개 판단에는 실제 오디오 I/O가 있는 Zoom 프로세스만 사용한다."""
    if not isinstance(processes, list):
        return ()
    active: set[int] = set()
    for row in processes:
        if not isinstance(row, dict):
            return ()
        channels = (row.get("input", False), row.get("output", False))
        if not all(isinstance(value, bool) for value in channels):
            return ()
        if any(channels):
            pid = row.get("pid")
            if type(pid) is not int or pid <= 0:
                return ()
            active.add(pid)
    return tuple(sorted(active))


class ZoomAudioActivityChecker:
    """Zoom 회의 오디오 활동 여부를 확인한다."""

    def __init__(
        self,
        process_name: str,
        *,
        prefer_coreaudio: bool = True,
        strict_process_errors: bool = False,
        helper_source: Path | None = None,
        helper_binary: Path | None = None,
    ) -> None:
        self._process_name = process_name
        self._prefer_coreaudio = prefer_coreaudio
        self._strict_process_errors = strict_process_errors
        repo_root = Path(__file__).resolve().parent.parent
        self._helper_source = helper_source or repo_root / "scripts" / "zoom_audio_activity.swift"
        self._usage = self._helper_source.parent / "assets" / "ZoomAudioHelper.plist"
        bundled = repo_root.parent.parent / "Helpers" / "RecapZoomAudio"
        self._bundled = (
            helper_binary is None and repo_root.parent.name == "Resources" and bundled.is_file()
        )
        self._helper_binary = helper_binary or bundled
        if helper_binary is None and not self._bundled:
            # 서로 다른 checkout과 앱 버전이 실행 중인 바이너리를 교체하지 않는다.
            digest = hashlib.sha256()
            for source in (self._helper_source, self._usage):
                if source.is_file():
                    digest.update(source.read_bytes())
            self._helper_binary = (
                Path.home()
                / "Library/Caches/com.recap.zoom-audio"
                / digest.hexdigest()
                / "RecapZoomAudio"
            )
        self._compile_lock = asyncio.Lock()
        self._coreaudio_warning_logged = False

    async def is_active(self) -> bool:
        """Zoom이 실제 오디오 활동 중이면 True를 반환한다."""
        result = await self.check()
        return result.active

    async def read_meeting_topic(self) -> tuple[str, bool, bool]:
        """기존 접근 권한으로 현재 Zoom 회의의 명시적 주제·모호성·조회 가능 여부를 읽는다."""
        if sys.platform != "darwin":
            return "", False, False
        try:
            result = await self._run_helper("--meeting-topic")
        except ZoomActivityError:
            return "", False, False
        title = result.get("topic")
        return (
            title if isinstance(title, str) else "",
            result.get("ambiguous") is True,
            result.get("authorized") is True,
        )

    async def check(self, *, require_coreaudio: bool = False) -> ZoomActivityResult:
        """Zoom 오디오 활동을 확인하고 감지 소스를 함께 반환한다."""
        if not self._prefer_coreaudio and not require_coreaudio:
            return await self._check_process_fallback()

        try:
            return await self._check_coreaudio()
        except ZoomActivityError as e:
            if require_coreaudio:
                return ZoomActivityResult(active=False, source="unavailable")
            if not self._coreaudio_warning_logged:
                logger.warning(f"CoreAudio Zoom 활동 확인 실패. pgrep 폴백 사용: {e}")
                self._coreaudio_warning_logged = True
            return await self._check_process_fallback()

    async def _check_coreaudio(self) -> ZoomActivityResult:
        """CoreAudio helper를 실행해 Zoom 오디오 I/O 상태를 확인한다."""
        payload = await self._run_helper()
        processes = payload.get("processes", [])
        process_count = len(processes) if isinstance(processes, list) else 0
        active = payload.get("active")
        if not isinstance(active, bool):
            raise ZoomActivityError("Zoom 오디오 활동 상태를 확인할 수 없습니다.")
        return ZoomActivityResult(
            active=active,
            source="coreaudio",
            process_count=process_count,
            active_pids=_active_audio_pids(processes) if active else (),
        )

    async def aggregate_mic_channel(self, device_name: str) -> int | None:
        """검증된 Aggregate의 마이크 위치를 읽고, 모호한 구성은 구분하지 않는다."""
        if sys.platform != "darwin":
            return None
        try:
            payload = await self._run_helper("--aggregate-layout", device_name)
        except ZoomActivityError as exc:
            logger.warning(f"Aggregate 입력 채널을 확인할 수 없습니다: {exc}")
            return None
        channel = payload.get("mic_channel")
        return channel if type(channel) is int and channel in (0, 2) else None

    def split_recording_command(
        self, device_name: str, output: Path, sample_rate: int
    ) -> list[str]:
        """구성을 확인한 CoreAudio helper에서만 분리 녹음을 시작한다."""
        return [
            str(self._helper_binary),
            "--record-split",
            device_name,
            str(output),
            str(sample_rate),
        ]

    async def _run_helper(self, *args: str) -> dict[str, Any]:
        """CoreAudio helper를 실행해 성공 JSON만 반환한다."""
        await self._ensure_helper_compiled()

        try:
            proc = await asyncio.create_subprocess_exec(
                str(self._helper_binary),
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await _read_helper_output(proc, timeout=3.0)
        except TimeoutError as e:
            raise ZoomActivityError("CoreAudio helper 실행 타임아웃") from e
        except OSError as e:
            raise ZoomActivityError(f"CoreAudio helper 실행 실패: {e}") from e

        if proc.returncode != 0:
            message = stderr.decode("utf-8", errors="replace").strip()
            raise ZoomActivityError(message or f"CoreAudio helper 종료 코드 {proc.returncode}")

        try:
            payload = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as e:
            raise ZoomActivityError("CoreAudio helper JSON 파싱 실패") from e

        if not isinstance(payload, dict):
            raise ZoomActivityError("CoreAudio helper JSON 형식이 유효하지 않습니다")
        if not payload.get("ok", False):
            raise ZoomActivityError(str(payload.get("error", "CoreAudio helper 실패")))
        return payload

    async def tap_command(self, output: Path, sample_rate: int) -> list[str]:
        """Zoom 프로세스 탭과 마이크를 함께 여는 명령을 준비한다."""
        await self._ensure_helper_compiled()
        return [str(self._helper_binary), "--record-zoom", str(output), str(sample_rate)]

    async def _ensure_helper_compiled(self) -> None:
        """Swift helper 바이너리가 없거나 오래되었으면 컴파일한다."""
        if self._bundled:
            return
        if not self._helper_source.exists():
            raise ZoomActivityError(f"CoreAudio helper 소스가 없습니다: {self._helper_source}")

        async with self._compile_lock:
            if self._helper_binary.exists():
                source_mtime = self._helper_source.stat().st_mtime
                binary_mtime = self._helper_binary.stat().st_mtime
                if binary_mtime >= source_mtime:
                    return

            self._helper_binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            env = dict(os.environ)
            env.setdefault(
                "CLANG_MODULE_CACHE_PATH",
                "/private/tmp/meeting-transcriber-clang-module-cache",
            )

            with tempfile.TemporaryDirectory(dir=self._helper_binary.parent) as staging:
                await self._compile(Path(staging) / self._helper_binary.name, env)

    async def _compile(self, target: Path, env: dict[str, str]) -> None:
        """완성된 실행 파일만 게시해 동시 실행 중인 다른 helper를 보존한다."""
        linker = (
            [
                "-Xlinker",
                "-sectcreate",
                "-Xlinker",
                "__TEXT",
                "-Xlinker",
                "__info_plist",
                "-Xlinker",
                str(self._usage),
            ]
            if self._usage.is_file()
            else []
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "swiftc",
                str(self._helper_source),
                *linker,
                "-o",
                str(target),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await _read_helper_output(proc, timeout=30.0)
        except TimeoutError as e:
            raise ZoomActivityError("CoreAudio helper 컴파일 타임아웃") from e
        except FileNotFoundError as e:
            raise ZoomActivityError("swiftc 명령을 찾을 수 없습니다") from e
        except OSError as e:
            raise ZoomActivityError(f"CoreAudio helper 컴파일 실패: {e}") from e
        if proc.returncode != 0:
            message = stderr.decode("utf-8", errors="replace").strip()
            raise ZoomActivityError(message or f"swiftc 종료 코드 {proc.returncode}")
        target.replace(self._helper_binary)

    async def _check_process_fallback(self) -> ZoomActivityResult:
        """기존 pgrep 기반 감지로 폴백한다."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "pgrep",
                "-f",
                self._process_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            returncode = await asyncio.wait_for(proc.wait(), timeout=10.0)
            return ZoomActivityResult(active=returncode == 0, source="pgrep")
        except TimeoutError:
            logger.warning("pgrep Zoom 폴백 확인 타임아웃. 안전하게 active 로 간주합니다.")
            return ZoomActivityResult(active=True, source="pgrep-timeout")
        except FileNotFoundError as e:
            if self._strict_process_errors:
                raise ZoomActivityError("pgrep 명령을 찾을 수 없습니다") from e
            logger.warning("pgrep 명령을 찾을 수 없어 Zoom 폴백 감지를 비활성으로 처리합니다.")
            return ZoomActivityResult(active=False, source="pgrep-missing")
        except OSError as e:
            if self._strict_process_errors:
                raise ZoomActivityError(f"프로세스 확인 중 OS 에러 발생: {e}") from e
            logger.warning(f"pgrep Zoom 폴백 확인 실패. 안전하게 active 로 간주합니다: {e}")
            return ZoomActivityResult(active=True, source="pgrep-error")
