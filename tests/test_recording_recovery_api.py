"""중단된 녹음의 명시 복구와 저장 이후 회의 상세 표시."""

import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from core.recording_recovery import (
    RecordingPart,
    _wav_header,
    acquire_recording_lock,
    save_recording_parts,
)
from tests.test_routes import MockJob, _make_test_app

URL = "/api/recording/recoverable"


def _parts(folder: Path, seconds: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    first = folder / "meeting_20261202_182900.wav"
    second = folder / "meeting_20261202_182900_part_2.wav"
    # 중단 시 길이가 0으로 남은 헤더도 완전히 쓴 PCM만큼 복구한다.
    for index, path in enumerate((first, second), 1):
        path.write_bytes(_wav_header(16000, 0) + bytes([index]) * 64000 * seconds)
    manifest = first.with_suffix(".parts.json")
    save_recording_parts(manifest, [RecordingPart(first, 0), RecordingPart(second, seconds + 4)])
    return manifest


@pytest.mark.parametrize(("seconds", "short"), [(14, True), (15, False)])
def test_recover_once_and_show_only_time_ranges(tmp_path: Path, seconds: int, short: bool) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        config = app.state.config
        app.state.recorder = SimpleNamespace(state="idle", cleanup=AsyncMock())
        manifest = _parts(config.paths.resolved_recordings_temp_dir, seconds)
        with acquire_recording_lock(manifest):
            assert client.get(URL).json() == []
        listing = client.get(URL)
        assert listing.headers["cache-control"] == "no-store"
        assert str(tmp_path) not in listing.text
        (item,) = listing.json()
        assert item["short_recording"] is short
        assert item["captured_seconds"] == seconds * 2
        target = f"{URL}/{item['id']}"
        app.state.recorder.state = "recovering"
        assert client.post(target).status_code == 409
        app.state.recorder.state = "idle"
        assert client.post(f"{URL}/unknown").status_code == 404
        response = client.post(target)
        assert response.status_code == 200, response.text
        assert client.post(target).status_code == 404
        assert client.get(URL).json() == []
        folder = (
            config.paths.short_recordings_dir if short else config.paths.resolved_audio_input_dir
        )
        audio = folder / response.json()["name"]
        with wave.open(str(audio)) as wav:
            assert wav.readframes(wav.getnframes()) == (
                b"\x01" * 64000 * seconds + bytes(64000 * 4) + b"\x02" * 64000 * seconds
            )
        expected = [{"start_seconds": seconds, "end_seconds": seconds + 4}]
        assert response.json()["gaps"] == expected
        job = MockJob(1, audio.stem, str(audio), "recorded")
        app.state.job_queue._queue.get_job_by_meeting_id = MagicMock(return_value=job)
        detail = f"/api/meetings/{audio.stem}"
        assert client.get(detail).json()["partial_recording"] is True
        assert client.get(detail).json()["recording_gaps"] == expected
        sidecar = audio.with_suffix(".recovery.json")
        sidecar.write_text(
            json.dumps({"version": 1, "gaps": [{"start_seconds": 0, "end_seconds": float("inf")}]})
        )
        assert client.get(detail).json()["recording_gaps"] == []
        sidecar.unlink()
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"version": 1, "gaps": expected}))
        sidecar.symlink_to(other)
        assert client.get(detail).json()["recording_gaps"] == []


def test_legacy_partial_can_be_saved_from_first_listing(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        folder = app.state.config.paths.resolved_recordings_temp_dir
        folder.mkdir(parents=True, exist_ok=True)
        empty = folder / "meeting_20261202_182900.wav"
        empty.write_bytes(_wav_header(16000, 0))
        assert client.get(URL).json() == []
        original = folder / "meeting_20261125_160137.wav"
        original.write_bytes(_wav_header(16000, 0) + b"\x01" * 64000)
        (item,) = client.get(URL).json()
        assert item["name"] == original.stem
        assert client.get(URL).json() == [item]
        result = client.post(f"{URL}/{item['id']}")
        assert result.status_code == 200
        assert result.json()["gaps"] == []
        saved = app.state.config.paths.short_recordings_dir / result.json()["name"]
        with wave.open(str(saved)) as wav:
            assert wav.readframes(wav.getnframes()) == b"\x01" * 64000
        assert empty.exists()
        assert client.get(URL).json() == []
