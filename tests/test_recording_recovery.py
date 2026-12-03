"""녹음 도중 강제 종료, 재연결, 게시 도중 정지 후 동일 음성 복구를 검사한다."""

from __future__ import annotations

import fcntl
import json
import struct
import wave
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core import recording_recovery as recovery
from core.recording_channels import has_separate_mic_track
from core.recording_recovery import (
    RecordingPart,
    _wav_header,
    acquire_recording_lock,
    merge_recording_parts,
    pending_recording_manifests,
    recording_part_seconds,
    save_recording_parts,
)


def test_merge_preserves_samples_gap_and_first_failure_after_retry(tmp_path: Path) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "next.wav"
    other = tmp_path / "first_part_0123456789abcdef0123456789abcdef.wav"
    near = struct.pack("<hh", 800, -300)
    far = struct.pack("<hh", -400, 650)
    first.write_bytes(_wav_header(16000, 0) + near * 16000 + b"\x01\x02")
    second.write_bytes(_wav_header(16000, 1) + far * 8000)
    other.write_bytes(_wav_header(16000, 1) + b"\xff" * 4)
    journal = first.with_suffix(".parts.json")
    target = tmp_path / "input" / "all.wav"
    failure = {"stage": "input_layout", "error_code": 7, "exit_code": 2, "error": "private"}
    with acquire_recording_lock(journal) as lock:
        save_recording_parts(
            journal,
            [
                RecordingPart(first, 0, failure),
                RecordingPart(second, 1.25),
                RecordingPart(other, 3, confirmed=False),
            ],
            lock=lock,
        )
        assert pending_recording_manifests(tmp_path) == []
        with pytest.raises(OSError):
            merge_recording_parts(journal, target)
    assert pending_recording_manifests(tmp_path) == [journal]

    def interrupted(staged: Path, destination: Path) -> None:
        assert destination == target and not target.exists()
        assert target.with_suffix(".recovery.json").is_file() and staged.is_file()
        raise OSError("interrupted")

    with pytest.raises(OSError, match="interrupted"):
        merge_recording_parts(journal, target, before_publish=interrupted)
    assert not target.exists() and first.exists() and second.exists()
    result = merge_recording_parts(journal, target.with_name("retry.wav"), partial=True)
    assert result.path == target
    assert result.captured_seconds == 1.5 and result.duration_seconds == 1.75
    assert result.gaps == ((1.0, 1.25),)
    assert has_separate_mic_track(target)
    with wave.open(str(target)) as wav:
        assert wav.readframes(wav.getnframes()) == near * 16000 + bytes(4000 * 4) + far * 8000
    metadata = json.loads(target.with_suffix(".recovery.json").read_text())
    assert metadata["parts"][0]["failure"] == {
        "stage": "input_layout",
        "error_code": 7,
        "exit_code": 2,
    }
    assert metadata["gaps"] == [{"start_seconds": 1, "end_seconds": 1.25}]
    assert not first.exists() and not second.exists() and other.exists()
    assert pending_recording_manifests(tmp_path) == []
    assert merge_recording_parts(journal, target) == result


def test_legacy_discovery_skips_private_unmarked_and_busy_files(tmp_path: Path) -> None:
    native = _wav_header(16000, 0) + bytes(4)
    for name in ["random.wav", ".meeting_20261203_123000.wav", "meeting_20261303_123000.wav"]:
        (tmp_path / name).write_bytes(native)
    path = tmp_path / "meeting_20261203_123000.wav"
    path.write_bytes(native)
    (tmp_path / "meeting_20261203_123001.wav").symlink_to(path)
    (tmp_path / "meeting_20261203_123002.wav").write_bytes(
        native.replace(b"recap-microphone", b"other-microphone")
    )
    with path.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        assert pending_recording_manifests(tmp_path) == []
    assert pending_recording_manifests(tmp_path) == [path.with_suffix(".parts.json")]
    assert recording_part_seconds(path) == 1 / 16000


def test_collision_rate_mismatch_and_size_limit_preserve_sources(tmp_path: Path) -> None:
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(_wav_header(16000, 1) + bytes(4))
    second.write_bytes(_wav_header(48000, 1) + bytes(4))
    journal = first.with_suffix(".parts.json")
    save_recording_parts(journal, [RecordingPart(first, 0), RecordingPart(second, 1)])
    target = tmp_path / "input" / "existing.wav"
    target.parent.mkdir()
    target.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        merge_recording_parts(journal, target)
    assert target.read_bytes() == b"keep"
    target = target.with_name("new.wav")
    with pytest.raises(OSError, match="샘플레이트"):
        merge_recording_parts(journal, target)
    second.write_bytes(first.read_bytes())
    save_recording_parts(journal, [RecordingPart(first, 0), RecordingPart(second, 86400)])
    with pytest.raises(OSError, match="한도"):
        merge_recording_parts(journal, target)
    assert first.exists() and second.exists() and not target.exists()


def test_published_before_journal_commit_reuses_same_wav(tmp_path: Path, monkeypatch) -> None:
    part = tmp_path / "a.wav"
    part.write_bytes(_wav_header(16000, 0) + bytes(12))
    journal = part.with_suffix(".parts.json")
    save_recording_parts(journal, [RecordingPart(part, 0)])
    target = tmp_path / "input" / "a.wav"
    write = recovery.atomic_write_json

    def fail_after_publish(path, data, **kwargs):
        if data.get("published"):
            raise OSError("interrupted")
        write(path, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "atomic_write_json", fail_after_publish)
        with pytest.raises(OSError, match="interrupted"):
            merge_recording_parts(journal, target)
    inode = target.stat().st_ino
    assert part.exists() and pending_recording_manifests(tmp_path) == [journal]
    merge_recording_parts(journal, target)
    assert target.stat().st_ino == inode and not part.exists()


def test_short_recovery_keeps_retention_receipt(tmp_path: Path) -> None:
    path = tmp_path / "a.wav"
    path.write_bytes(_wav_header(16000, 0) + bytes(16))
    journal = path.with_suffix(".parts.json")
    save_recording_parts(journal, [RecordingPart(path, 0)])
    target = tmp_path / "short" / "a.wav"
    result = merge_recording_parts(journal, target, short_recorded_at=datetime.now(UTC))
    assert result.path == target and target.is_file() and not path.exists()
    (receipt,) = target.parent.glob(".recap-short-*.json")
    assert json.loads(receipt.read_text())["audio"]["path"] == str(target)


def test_replaced_after_listing_is_neither_published_nor_deleted(tmp_path: Path) -> None:
    path = tmp_path / "meeting_20261203_142800.wav"
    path.write_bytes(_wav_header(16000, 0) + bytes(4))
    (journal,) = pending_recording_manifests(tmp_path)
    replacement = tmp_path / "replacement.wav"
    replacement.write_bytes(_wav_header(16000, 0) + b"abcd")
    replacement.replace(path)
    target = tmp_path / "input" / "merged.wav"
    assert not pending_recording_manifests(tmp_path)
    with pytest.raises(OSError, match="교체"):
        merge_recording_parts(journal, target)
    assert path.read_bytes().endswith(b"abcd") and not target.exists()
