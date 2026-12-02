"""실제 알림을 보내지 않고 macOS 알림의 장애 단계별 문구를 검증한다."""

from unittest.mock import patch

import pytest

from ui.recording_notification import _notify


@pytest.mark.parametrize("phase", ["startup", "capture", None])
def test_native_recording_failure_describes_the_correct_phase(phase: str | None) -> None:
    with patch("ui.recording_notification.subprocess.run") as send:
        _notify(phase)
    send.assert_called_once()
    command = send.call_args.args[0]
    assert command[:2] == ["/usr/bin/osascript", "-e"]
    assert ("시작하지 못했습니다" in command[2]) == (phase == "startup")
    assert ("중단됐습니다" in command[2]) == (phase != "startup")
