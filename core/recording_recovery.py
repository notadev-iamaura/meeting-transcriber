"""중단된 네이티브 녹음을 원래 시간축과 채널 순서로 복구한다."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
import re
import stat
import struct
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from core.io_utils import (
    _open_directory_no_follow,
    atomic_write_json,
    ensure_directory_no_follow,
    read_text_no_follow,
    rename_no_replace,
)
from core.recording_channels import RECORDING_TRACK_COMMENT

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecordingPart:
    path: Path
    start_seconds: float
    failure: dict[str, Any] | None = None
    confirmed: bool = True


@dataclass(frozen=True)
class RecoveredRecording:
    path: Path
    duration_seconds: float
    captured_seconds: float
    gaps: tuple[tuple[float, float], ...]


def _wav_header(rate: int, frames: int) -> bytes:
    """Swift wavHeader와 같은 고정 레이아웃. 끝에 별도 청크가 없는 파일만 복구한다."""
    comment = RECORDING_TRACK_COMMENT.encode() + b"\0"
    info = b"INFOICMT" + struct.pack("<I", len(comment)) + comment + b"\0" * (len(comment) % 2)
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, rate, rate * 4, 4, 16)
    body = b"WAVE" + fmt + b"LIST" + struct.pack("<I", len(info)) + info + b"data"
    size = frames * 4
    if len(body) + 4 + size > 0xFFFFFFFF:
        raise OSError("복구할 음성이 WAV 파일의 최대 크기를 초과합니다.")
    return b"RIFF" + struct.pack("<I", len(body) + 4 + size) + body + struct.pack("<I", size)


_HEADER_SIZE = len(_wav_header(16000, 0))


@contextmanager
def _open_file(path: Path) -> Iterator[BinaryIO]:
    parent = _open_directory_no_follow(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                raise OSError("복구할 녹음이 단일 일반 파일이 아닙니다.")
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield source
    finally:
        os.close(parent)


def _pcm_size(source: BinaryIO) -> tuple[int, int]:
    # 헤더 작성 도중 강제 종료되면 RIFF와 data 길이 중 한쪽만 바뀔 수 있다.
    # 나머지 바이트와 마이크 표식이 일치해야 실제 파일 크기를 신뢰한다.
    header = source.read(_HEADER_SIZE)
    if not header:
        return 0, 0
    if len(header) == _HEADER_SIZE:
        rate = struct.unpack_from("<I", header, 24)[0]
        if 8000 <= rate <= 48000:
            expected = _wav_header(rate, 0)
            if header[:4] == expected[:4] and header[8:-4] == expected[8:-4]:
                return rate, (os.fstat(source.fileno()).st_size - _HEADER_SIZE) // 4
    raise OSError("Recap의 두 채널 녹음 형식을 확인할 수 없습니다.")


def recording_part_seconds(path: Path) -> float:
    """헤더에 기록된 길이가 오래된 경우도 완전히 저장된 프레임만 센다."""
    try:
        with _open_file(path) as source:
            rate, frames = _pcm_size(source)
            return frames / rate if frames else 0.0
    except FileNotFoundError:
        return 0.0


def acquire_recording_lock(manifest: Path) -> BinaryIO:
    """장치 재연결 중에도 같은 회의를 동시에 복구하지 않도록 잠근다. 호출자가 닫는다."""
    parent = _open_directory_no_follow(manifest.parent)
    try:
        name = f".{manifest.name}.lock"
        fd = os.open(
            name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent
        )
        stream = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return stream
        except BaseException:
            stream.close()
            raise
    finally:
        os.close(parent)


def _safe_failure(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if not value:
        return None
    result: dict[str, Any] = {}
    for key in ("phase", "stage", "error_domain"):
        field = value.get(key)
        if isinstance(field, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", field):
            result[key] = field
    for key in ("error_code", "exit_code"):
        if type(value.get(key)) is int:
            result[key] = value[key]
    for key in ("last_input_frame_at", "occurred_at"):
        field = value.get(key)
        if isinstance(field, str):
            try:
                result[key] = datetime.fromisoformat(field).isoformat()
            except ValueError:
                continue
    return result


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(read_text_no_follow(path))
        if isinstance(value, dict) and value.get("version") == 1:
            return value
    except ValueError as exc:
        raise OSError("녹음 복구 기록을 읽을 수 없습니다.") from exc
    raise OSError("지원하지 않는 녹음 복구 기록입니다.")


def _parts(manifest: Path, data: dict[str, Any]) -> tuple[RecordingPart, ...]:
    try:
        parts: list[RecordingPart] = []
        names: set[str] = set()
        for row in data["parts"]:
            name = row["file"]
            start = row["start_seconds"]
            confirmed = row.get("confirmed", True)
            failure = row.get("failure")
            if (
                Path(name).name != name
                or not name.endswith(".wav")
                or "\0" in name
                or name in names
                or type(start) not in (float, int)
                or not math.isfinite(start)
                or start < 0
                or type(confirmed) is not bool
                or (failure is not None and not isinstance(failure, dict))
            ):
                raise ValueError
            names.add(name)
            parts.append(
                RecordingPart(
                    manifest.parent / name, float(start), _safe_failure(failure), confirmed
                )
            )
        if not parts or parts[0].path.with_suffix(".parts.json") != manifest:
            raise ValueError
        return tuple(parts)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise OSError("녹음 구간의 파일명 또는 시각이 올바르지 않습니다.") from exc


def load_recording_parts(manifest: Path) -> tuple[RecordingPart, ...]:
    return _parts(manifest, _read_json(manifest))


def _check_identity(data: dict[str, Any], path: Path, status: os.stat_result) -> list[int]:
    identity = [
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    ]
    recorded = data.get("sources", {})
    if not isinstance(recorded, dict) or recorded.get(path.name) not in (
        None,
        identity[:2],
        identity,
    ):
        raise OSError("보관한 녹음 구간이 교체되거나 변경되었습니다.")
    return identity


def save_recording_parts(
    manifest: Path,
    parts: Sequence[RecordingPart],
    *,
    lock: BinaryIO | None = None,
    recorded_at: datetime | None = None,
) -> None:
    """각 녹음 시작 전과 첫 프레임·중단 확인 후 같은 저널을 갱신한다."""
    with nullcontext(lock) if lock is not None else acquire_recording_lock(manifest):
        if any(p.path.parent != manifest.parent for p in parts):
            raise OSError("서로 다른 폴더의 녹음 구간은 묶을 수 없습니다.")
        data: dict[str, Any] = {
            "version": 1,
            "published": False,
            "parts": [
                {
                    "file": p.path.name,
                    "start_seconds": p.start_seconds,
                    "confirmed": p.confirmed,
                    "failure": _safe_failure(p.failure),
                }
                for p in parts
            ],
        }
        _parts(manifest, data)
        if manifest.exists() or manifest.is_symlink():
            old = _read_json(manifest)
            previous = _parts(manifest, old)
            if (
                old.get("published")
                or old.get("publication")
                or [p.path for p in previous] != [p.path for p in parts[: len(previous)]]
            ):
                raise OSError("기존 녹음 복구 기록을 교체할 수 없습니다.")
            data["sources"] = old.get("sources", {})
            if "retention" in old:
                data["retention"] = old["retention"]
        elif recorded_at is not None and recorded_at.tzinfo is not None:
            # 새 캡처가 만든 저널에만 기준 시각을 부여한다. 구버전 WAV 발견은 제외한다.
            parent = manifest.parent.stat()
            data["retention"] = {
                "recorded_at": recorded_at.astimezone(UTC).isoformat(),
                "parent": [parent.st_dev, parent.st_ino],
                "files": {},
            }
        # 진행 중에는 크기와 시각이 계속 바뀌므로 파일 자체만 식별한다.
        for part in parts:
            if part.confirmed and part.path.exists():
                identity = _check_identity(data, part.path, part.path.lstat())
                data.setdefault("sources", {}).setdefault(part.path.name, identity[:2])
        atomic_write_json(manifest, data, backup=False)


def seal_recording_files(manifest: Path, opened: dict[Path, BinaryIO]) -> None:
    """세션 잠금을 반납하기 전, 첫 프레임 때 열어 둔 원본의 최종 지문만 확정한다."""
    data = _read_json(manifest)
    receipt = data.get("retention")
    if not isinstance(receipt, dict):
        return
    fingerprints = {}
    for part in _parts(manifest, data):
        original = opened.get(part.path)
        if original is None:
            continue
        try:
            with _open_file(part.path) as source:
                status = os.fstat(source.fileno())
                if os.path.samestat(status, os.fstat(original.fileno())) and _pcm_size(source)[1]:
                    fingerprints[part.path.name] = _check_identity(data, part.path, status)
        except OSError:
            continue
    if fingerprints:
        receipt["files"] = fingerprints
        atomic_write_json(manifest, data, backup=False)


@contextmanager
def expired_recording_parts(
    manifest: Path, cutoff: datetime
) -> Iterator[dict[Path, os.stat_result]]:
    """삭제가 끝날 때까지 회의 잠금과 모든 대상 WAV 잠금을 함께 유지한다."""
    with acquire_recording_lock(manifest), ExitStack() as stack:
        data = _read_json(manifest)
        receipt = data.get("retention")
        parent = manifest.parent.stat()
        if not isinstance(receipt, dict) or receipt.get("parent") != [
            parent.st_dev,
            parent.st_ino,
        ]:
            yield {}
            return
        recorded_at = datetime.fromisoformat(str(receipt.get("recorded_at")))
        files = receipt.get("files")
        if recorded_at.tzinfo is None or recorded_at > cutoff or not isinstance(files, dict):
            yield {}
            return
        verified = {}
        parts = _parts(manifest, data)
        resumed_name = re.escape(parts[0].path.stem) + r"_part_[0-9a-f]{32}\.wav"
        for part in parts:
            path = part.path
            if path.name not in files or path.name.startswith("."):
                continue
            if path != parts[0].path and not re.fullmatch(resumed_name, path.name):
                continue
            try:
                source = stack.enter_context(_open_file(path))
                status = os.fstat(source.fileno())
                if (
                    files[path.name] == _check_identity(data, path, status)
                    and _pcm_size(source)[1]
                ):
                    verified[path] = status
            except BlockingIOError:
                raise
            except OSError:
                continue
        yield verified


def pending_recording_manifests(temp_dir: Path) -> list[Path]:
    """잠금이 풀린 회의만 반환한다. 저널을 쓰기 전 버전의 부분 WAV도 한 번 등록한다."""
    claimed: set[Path] = set()
    pending: list[Path] = []
    # 게시 후 정리된 회의의 저널을 매번 열지 않는다. 재개 파일은 단독 회의로 등록하지 않는다.
    files = sorted(path for path in temp_dir.glob("*.wav") if not path.name.startswith("."))
    for path in files:
        manifest = path.with_suffix(".parts.json")
        if not manifest.exists():
            continue
        try:
            data = _read_json(manifest)
            parts = _parts(manifest, data)
            claimed.update(p.path for p in parts)
            if data.get("published"):
                continue
            with acquire_recording_lock(manifest):
                data = _read_json(manifest)
                if data.get("published"):
                    continue
                # 사용자가 목록에서 선택한 뒤 파일이 바뀌면 게시와 중복본 정리를 중단한다.
                identities = {}
                has_audio = False
                for part in _parts(manifest, data):
                    if part.confirmed:
                        with _open_file(part.path) as source:
                            identities[part.path.name] = _check_identity(
                                data, part.path, os.fstat(source.fileno())
                            )
                            has_audio |= _pcm_size(source)[1] > 0
                if has_audio:
                    if data.get("sources") != identities:
                        data["sources"] = identities
                        atomic_write_json(manifest, data, backup=False)
                    pending.append(manifest)
        except OSError:
            continue
    for path in files:
        manifest = path.with_suffix(".parts.json")
        if (
            path in claimed
            or manifest.exists()
            or not re.fullmatch(r"meeting_\d{8}_\d{6}(?:_[0-9a-f]{32})?\.wav", path.name)
        ):
            continue
        try:
            datetime.strptime(path.name[8:23], "%Y%m%d_%H%M%S")
            if recording_part_seconds(path) > 0:
                with acquire_recording_lock(manifest) as lock:
                    if not manifest.exists():
                        save_recording_parts(manifest, [RecordingPart(path, 0)], lock=lock)
                        data = _read_json(manifest)
                        data["sources"] = {path.name: _check_identity(data, path, path.lstat())}
                        atomic_write_json(manifest, data, backup=False)
                        pending.append(manifest)
        except (OSError, ValueError):
            continue
    return pending


@dataclass
class _AudioPart:
    part: RecordingPart
    stream: BinaryIO
    identity: os.stat_result
    frames: int
    gap: int


def _plan(
    parts: Sequence[RecordingPart], data: dict[str, Any], stack: ExitStack
) -> tuple[list[_AudioPart], dict[str, Any], int]:
    sources: list[_AudioPart] = []
    intervals: list[dict[str, Any]] = []
    gaps: list[dict[str, float]] = []
    rate = 0
    cursor = 0
    captured = 0
    for part in parts:
        if not part.confirmed:
            continue
        stream = stack.enter_context(_open_file(part.path))
        status = os.fstat(stream.fileno())
        _check_identity(data, part.path, status)
        part_rate, frames = _pcm_size(stream)
        if not frames:
            continue
        if rate and rate != part_rate:
            raise OSError("녹음 구간의 샘플레이트가 다릅니다.")
        rate = part_rate
        if part.start_seconds > 0xFFFFFFFF / (4 * rate):
            raise OSError("녹음 구간의 시작 시각이 WAV 한도를 초과합니다.")
        # 첫 미터 전송 지연으로 추정 시각이 겹쳐도 이미 녹음한 음성을 잘라내지 않는다.
        start = max(cursor, round(part.start_seconds * rate))
        if start > cursor:
            gaps.append({"start_seconds": cursor / rate, "end_seconds": start / rate})
        sources.append(_AudioPart(part, stream, status, frames, start - cursor))
        cursor = start + frames
        captured += frames
        intervals.append(
            {
                "file": part.path.name,
                "start_seconds": start / rate,
                "end_seconds": cursor / rate,
                "failure": part.failure,
            }
        )
    if not sources:
        raise OSError("복구할 오디오 프레임이 없습니다.")
    return (
        sources,
        {
            "version": 1,
            "duration_seconds": cursor / rate,
            "captured_seconds": captured / rate,
            "gaps": gaps,
            "parts": intervals,
        },
        rate,
    )


def _write_audio(staged: Path, sources: list[_AudioPart], rate: int, stack: ExitStack) -> str:
    """파일 전체를 메모리에 올리지 않고 정확한 PCM 바이트와 누락 구간만 기록한다."""
    frames = sum(s.gap + s.frames for s in sources)
    header = _wav_header(rate, frames)
    digest = hashlib.sha256(header)
    zeros = bytes(256 * 1024)
    with staged.open("xb") as output:
        stack.callback(staged.unlink, missing_ok=True)
        os.fchmod(output.fileno(), 0o600)
        output.write(header)
        for source in sources:
            remaining = source.gap * 4
            while remaining:
                chunk = zeros[:remaining]
                output.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            remaining = source.frames * 4
            while remaining:
                chunk = source.stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise OSError("병합 중 녹음 구간이 짧아졌습니다.")
                output.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            current = source.part.path.lstat()
            if (
                not os.path.samestat(current, source.identity)
                or current.st_ctime_ns != source.identity.st_ctime_ns
            ):
                raise OSError("병합 중 녹음 구간이 변경되었습니다.")
        output.flush()
        os.fsync(output.fileno())
    return digest.hexdigest()


def _verify(target: Path, digest: str) -> None:
    with _open_file(target) as stream:
        actual = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            actual.update(block)
        if actual.hexdigest() != digest:
            raise OSError("저장된 WAV와 복구한 음성이 일치하지 않습니다.")


def _result(target: Path, metadata: dict[str, Any]) -> RecoveredRecording:
    try:
        return RecoveredRecording(
            target,
            metadata["duration_seconds"],
            metadata["captured_seconds"],
            tuple((g["start_seconds"], g["end_seconds"]) for g in metadata["gaps"]),
        )
    except (KeyError, TypeError) as exc:
        raise OSError("복구 결과를 읽을 수 없습니다.") from exc


def _remove_saved_parts(sources: list[_AudioPart]) -> None:
    # 보관 기한 처리와 같은 이중 확인으로 게시 직후 다른 파일로 바뀐 원본을 보호한다.
    from security.audio_retention import remove_verified_recording

    for source in sources:
        try:
            remove_verified_recording(source.part.path, source.identity)
        except OSError:
            logger.warning("복구한 녹음의 중복 원본을 확인할 수 없어 보존했습니다.")


def _publish(
    staged: Path,
    target: Path,
    metadata: dict[str, Any],
    before_publish: Callable[[Path, Path], None] | None,
    short_recorded_at: datetime | None,
) -> None:
    # 감시기가 WAV를 발견하는 순간 구간 설명과 회의명이 모두 준비되어 있어야 한다.
    sidecar = target.with_suffix(".recovery.json")
    parent = _open_directory_no_follow(target.parent)
    try:
        if sidecar.exists() or sidecar.is_symlink():
            if _read_json(sidecar) != metadata:
                raise FileExistsError("같은 이름의 다른 녹음 복구 기록이 있습니다.")
        else:
            fd, name = tempfile.mkstemp(dir=target.parent, prefix=".recovery-", suffix=".tmp")
            temporary = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    json.dump(metadata, output, ensure_ascii=False, indent=2)
                    output.flush()
                    os.fsync(output.fileno())
                rename_no_replace(parent, temporary.name, sidecar.name)
                os.fsync(parent)
            finally:
                temporary.unlink(missing_ok=True)
        if not target.exists() and not target.is_symlink():
            if short_recorded_at is not None:
                from core.quarantine import QuarantineError
                from security.audio_retention import preserve_short_recording

                try:
                    saved = preserve_short_recording(staged, target.parent, short_recorded_at)
                except QuarantineError as exc:
                    raise OSError("짧은 녹음을 보관하지 못했습니다.") from exc
                if saved != target:
                    raise FileExistsError("짧은 녹음 보관 중 대상 이름이 변경되었습니다.")
            else:
                if before_publish is not None:
                    before_publish(staged, target)
                rename_no_replace(parent, staged.name, target.name)
            os.fsync(parent)
    finally:
        os.close(parent)


def merge_recording_parts(
    manifest: Path,
    target: Path,
    *,
    lock: BinaryIO | None = None,
    short_recorded_at: datetime | None = None,
    before_publish: Callable[[Path, Path], None] | None = None,
    partial: bool = False,
) -> RecoveredRecording:
    """원본이 모두 읽히고 게시된 사본이 일치한 뒤에만 중복된 구간 파일을 정리한다."""
    if target.suffix != ".wav" or target.parent == manifest.parent:
        raise OSError("복구 결과는 원본과 별도 폴더의 WAV로 저장해야 합니다.")
    ensure_directory_no_follow(target.parent)
    with ExitStack() as stack:
        if lock is None:
            stack.enter_context(acquire_recording_lock(manifest))
        data = _read_json(manifest)
        parts = _parts(manifest, data)
        destination = hashlib.sha256(os.fsencode(target.absolute())).hexdigest()
        previous = data.get("publication")
        if previous:
            if not isinstance(previous, dict) or not isinstance(previous.get("file"), str):
                raise OSError("녹음 게시 기록이 올바르지 않습니다.")
            name = previous["file"]
            if Path(name).name != name or not name.endswith(".wav") or "\0" in name:
                raise OSError("녹음 게시 이름이 올바르지 않습니다.")
            target = target.with_name(name)
            destination = hashlib.sha256(os.fsencode(target.absolute())).hexdigest()
            if previous.get("destination") != destination:
                raise FileExistsError("이미 다른 경로로 게시를 시작한 녹음입니다.")
        sidecar = target.with_suffix(".recovery.json")
        if previous:
            if data.get("published"):
                metadata = _read_json(sidecar)
                if not previous.get("sha256") or metadata.get("sha256") != previous["sha256"]:
                    raise OSError("이미 게시한 녹음의 검증 정보가 일치하지 않습니다.")
                _verify(target, previous["sha256"])
                return _result(target, metadata)
        elif any(path.exists() or path.is_symlink() for path in (target, sidecar)):
            raise FileExistsError("같은 이름으로 저장한 녹음이 이미 있습니다.")
        sources, metadata, rate = _plan(parts, data, stack)
        # 자동 게시 중단 뒤 수동으로 재시도하더라도 이미 게시한 설명은 그대로 검증한다.
        if previous and sidecar.exists():
            original = _read_json(sidecar)
            if "partial" in original:
                metadata["partial"] = original["partial"]
        elif partial:
            metadata["partial"] = True
        if short_recorded_at is None:
            staged = target.with_name(f".{uuid.uuid4().hex}.tmp")
        else:
            folder = stack.enter_context(tempfile.TemporaryDirectory(dir=target.parent))
            staged = Path(folder) / target.name
        digest = _write_audio(staged, sources, rate, stack)
        metadata["sha256"] = digest
        receipt = {"destination": destination, "file": target.name, "sha256": digest}
        if previous and previous != receipt:
            raise OSError("게시 재시도 중 녹음 구간이 변경되었습니다.")
        data["publication"] = receipt
        atomic_write_json(manifest, data, backup=False)
        _publish(staged, target, metadata, before_publish, short_recorded_at)
        _verify(target, digest)
        data["published"] = True
        atomic_write_json(manifest, data, backup=False)
        _remove_saved_parts(sources)
        return _result(target, metadata)
