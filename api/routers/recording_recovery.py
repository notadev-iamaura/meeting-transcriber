"""중단된 녹음 중 디스크에 남은 구간만 사용자가 선택해 게시한다."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from api.dependencies import get_config
from api.routers.recording import RecordingGap
from core.io_utils import read_text_no_follow
from core.meeting_progress import recording_start
from core.recording_recovery import (
    load_recording_parts,
    merge_recording_parts,
    pending_recording_manifests,
    recording_part_seconds,
)

router = APIRouter(prefix="/recording/recoverable")


class PendingRecording(BaseModel):
    id: str
    name: str
    captured_seconds: float
    short_recording: bool


class SavedRecording(BaseModel):
    name: str
    short_recording: bool
    captured_seconds: float
    gaps: list[RecordingGap]


def saved_recovery(audio: Path) -> tuple[bool, list[RecordingGap]]:
    """상세 화면에는 부분 복구 여부와 시간만 반환한다. 손상된 부속 파일은 회의 열기를 막지 않는다."""
    path = audio.with_suffix(".recovery.json")
    try:
        if path.lstat().st_size > 256 * 1024:
            return False, []
        data = json.loads(read_text_no_follow(path))
        if not isinstance(data, dict) or data.get("version") != 1:
            return False, []
        gaps = data.get("gaps")
        if not isinstance(gaps, list):
            return False, []
        result: list[RecordingGap] = []
        for item in gaps:
            if not isinstance(item, dict):
                return False, []
            start, end = item.get("start_seconds"), item.get("end_seconds")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                return False, []
            if isinstance(start, bool) or isinstance(end, bool):
                return False, []
            if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
                return False, []
            result.append(RecordingGap(start_seconds=start, end_seconds=end))
        return data.get("partial") is True, result
    except (OSError, ValueError, OverflowError, RecursionError):
        return False, []


def _pending(config: Any) -> dict[str, tuple[Path, PendingRecording]]:
    # 이름이나 경로를 클라이언트에서 받지 않는다. 같은 이름으로 바뀐 저널도 다시 선택해야 한다.
    result = {}
    minimum = max(config.recording.min_duration_seconds, config.audio_quality.min_duration_seconds)
    for path in pending_recording_manifests(config.paths.resolved_recordings_temp_dir):
        try:
            st = path.lstat()
            identity = f"{path.name}/{st.st_dev}/{st.st_ino}/{st.st_mtime_ns}"
            key = hashlib.sha256(identity.encode()).hexdigest()
            seconds = math.fsum(
                recording_part_seconds(p.path) for p in load_recording_parts(path) if p.confirmed
            )
            if seconds > 0:
                result[key] = (
                    path,
                    PendingRecording(
                        id=key,
                        name=path.name.removesuffix(".parts.json"),
                        captured_seconds=seconds,
                        short_recording=seconds < minimum,
                    ),
                )
        except (OSError, ValueError):
            continue
    return result


def _recover(config: Any, key: str) -> SavedRecording:
    try:
        entry = _pending(config).get(key)
        if entry is None:
            raise HTTPException(404, "복구할 녹음이 없습니다. 목록을 다시 확인해 주세요.")
        manifest, item = entry
        started = recording_start(item.name)
        folder = (
            config.paths.short_recordings_dir
            if item.short_recording
            else config.paths.resolved_audio_input_dir
        )
        target = folder / f"{item.name}_recovered_{item.id[:10]}.wav"
        saved = merge_recording_parts(
            manifest,
            target,
            partial=True,
            short_recorded_at=(started or datetime.now()).astimezone()
            if item.short_recording
            else None,
        )
        return SavedRecording(
            name=saved.path.name,
            short_recording=item.short_recording,
            captured_seconds=saved.captured_seconds,
            gaps=[RecordingGap(start_seconds=a, end_seconds=b) for a, b in saved.gaps],
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(
            409,
            "녹음을 복구하지 못했습니다. 사용 중인 파일과 저장 공간을 확인한 뒤 다시 시도해 주세요.",
        ) from exc


@router.get("")
async def list_recoverable(request: Request, response: Response) -> list[PendingRecording]:
    response.headers["Cache-Control"] = "no-store"
    recorder = getattr(request.app.state, "recorder", None)
    if recorder is not None and recorder.state != "idle":
        return []
    try:
        pending = await asyncio.to_thread(_pending, get_config(request))
    except OSError as exc:
        raise HTTPException(503, "복구할 녹음 목록을 읽지 못했습니다.") from exc
    return sorted((item for _, item in pending.values()), key=lambda item: item.name, reverse=True)


@router.post("/{key}")
async def recover_recording(request: Request, key: str) -> SavedRecording:
    recorder = getattr(request.app.state, "recorder", None)
    if recorder is not None and recorder.state != "idle":
        raise HTTPException(409, "현재 녹음을 마친 뒤 복구해 주세요.")
    # 실제 게시 직전의 배타 잠금과 중복 검사는 merge_recording_parts에서 수행한다.
    return await asyncio.to_thread(_recover, get_config(request), key)
