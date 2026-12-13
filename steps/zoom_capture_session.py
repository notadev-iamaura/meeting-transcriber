"""Zoom 캡처 한 회의의 원본 구간, 시간축과 채널별 입력 상태를 추적한다."""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
import uuid
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from core.recording_recovery import (
    RecordingPart,
    acquire_recording_lock,
    recording_part_seconds,
    save_recording_parts,
    seal_recording_files,
)


class ChannelActivity:
    """최근 30초 동안 한쪽만 지속해서 조용하고 다른 쪽에 실제 신호가 있을 때 안내한다."""

    def __init__(self) -> None:
        self._last = 0.0
        self._since: dict[str, float] = {}
        self._active: dict[str, deque[tuple[float, float]]] = {"mic": deque(), "system": deque()}
        self.quiet: str | None = None
        self.weak: str | None = None

    def observe(self, now: float, mic: float, system: float) -> None:
        elapsed = now - self._last
        self._last = now
        self.quiet = None
        self.weak = None
        for channel, level, other in (("mic", mic, system), ("system", system, mic)):
            activity = self._active[channel]
            if elapsed > 2 or elapsed < 0 or level > -70:
                self._since.pop(channel, None)
                activity.clear()
            if level > -70:
                continue
            since = self._since.setdefault(channel, now)
            if other >= -55 and 0 < elapsed <= 2:
                activity.append((now, elapsed))
            while activity and activity[0][0] <= now - 30:
                activity.popleft()
            if (
                now - since >= 30
                and activity
                and now - activity[-1][0] <= 3
                and sum(dt for _, dt in activity) >= 5
            ):
                if level <= -85:
                    self.quiet = channel
                else:
                    self.weak = channel


class ZoomCaptureSession:
    """첫 원본의 시간축을 유지하고, 같은 통화임을 확인한 구간만 병합 대상으로 남긴다."""

    def __init__(self, path: Path) -> None:
        self.manifest = path.with_suffix(".parts.json")
        self.lock = acquire_recording_lock(self.manifest)
        self.parts = [RecordingPart(path, 0.0)]
        self._opened: dict[Path, BinaryIO] = {}
        self.origin: float | None = None
        self.gaps: list[dict[str, float]] = []
        self._last_end = 0.0
        try:
            if self.manifest.exists() or self.manifest.is_symlink():
                raise FileExistsError("같은 이름의 복구 기록이 있습니다.")
            save_recording_parts(
                self.manifest, self.parts, lock=self.lock, recorded_at=datetime.now(UTC)
            )
        except BaseException:
            self.lock.close()
            raise

    def _save(self) -> None:
        save_recording_parts(self.manifest, self.parts, lock=self.lock)

    def remember_file(self, path: Path) -> None:
        """헬퍼가 첫 프레임을 확인하고 아직 배타 잠금 중인 파일만 만료 후보로 추적한다."""
        try:
            source = open(
                path,
                "rb",
                opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
            )
        except OSError:
            return
        try:
            fcntl.flock(source, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            self._opened[path] = source
            return
        except OSError:
            pass
        source.close()

    def record_failure(self, failure: dict[str, Any]) -> None:
        if self.parts[-1].failure is None:
            diagnostic = {
                key: failure.get(key)
                for key in (
                    "phase",
                    "stage",
                    "error_domain",
                    "error_code",
                    "exit_code",
                    "last_input_frame_at",
                    "occurred_at",
                )
            }
            self.parts[-1] = replace(self.parts[-1], failure=diagnostic)
            self._save()

    def prepare_next(self) -> Path:
        if self.origin is None:
            raise ValueError("첫 프레임의 녹음 시각이 없습니다.")
        previous = self.parts[-1]
        duration = recording_part_seconds(previous.path)
        if duration <= 0:
            raise ValueError("중단된 원본에 저장된 프레임이 없습니다.")
        self._last_end = previous.start_seconds + duration
        path = previous.path.with_name(f"{self.parts[0].path.stem}_part_{uuid.uuid4().hex}.wav")
        self.parts.append(
            RecordingPart(
                path, max(self._last_end, time.monotonic() - self.origin), confirmed=False
            )
        )
        self._save()
        return path

    def confirm(self, first_frame_at: float, sample_rate: int) -> None:
        if self.origin is None:
            self.origin = first_frame_at
            return
        # 실시간 안내와 저장된 WAV의 무음 범위가 같은 샘플에서 시작하고 끝나야 한다.
        previous_end = round(self._last_end * sample_rate) / sample_rate
        start = max(
            previous_end, round((first_frame_at - self.origin) * sample_rate) / sample_rate
        )
        self.parts[-1] = replace(self.parts[-1], start_seconds=start, confirmed=True)
        self._save()
        if start > previous_end:
            self.gaps.append({"start_seconds": previous_end, "end_seconds": start})

    def close(self) -> None:
        try:
            if len(self.parts) == 1 and not self.parts[0].path.exists():
                with contextlib.suppress(OSError):
                    self.manifest.unlink()
            elif self._opened:
                with contextlib.suppress(OSError):
                    seal_recording_files(self.manifest, self._opened)
        finally:
            for source in self._opened.values():
                source.close()
            self._opened.clear()
            self.lock.close()
