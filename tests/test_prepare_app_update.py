"""기존 개인 설치를 변경하지 않고 수신 Mac의 런타임으로 새 앱을 준비하는 과정."""

from __future__ import annotations

import json
import plistlib
import shutil
import sys
from pathlib import Path

import pytest

from scripts.build_launcher_app import BUNDLED_PROJECT_RELATIVE_PATH, build_launcher_app
from scripts.prepare_app_update import _select_runtime, prepare_update
from scripts.validate_launcher_app import validate_launcher_app
from tests.test_build_launcher_app import _make_bundle_project


@pytest.fixture
def installation(tmp_path: Path) -> tuple[Path, Path, Path]:
    project, python = _make_bundle_project(tmp_path)
    runtime = tmp_path / "old-venv/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.symlink_to(python)
    old = build_launcher_app(
        output_dir=tmp_path / "Applications",
        project_dir=project,
        bundle_source=True,
        python_executable=runtime,
        port=9157,
    ).app_path
    (project / "VERSION").write_text("2026.12.3\n")
    return project, old, runtime


def test_builds_separate_app_using_the_existing_local_config_and_runtime(
    installation: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    project, old, runtime = installation
    config_rel = BUNDLED_PROJECT_RELATIVE_PATH + "/config.yaml"
    old_config = b"paths:\n  base_dir: ~/custom-meetings\n"
    (old / config_rel).write_bytes(old_config)
    (project / "ui/web/index.html").write_text("<p>New release</p>")
    result = prepare_update(project=project, installed_app=old, output_dir=tmp_path / "new")
    assert validate_launcher_app(result).local_ready
    assert (result / config_rel).read_bytes() == (old / config_rel).read_bytes() == old_config
    assert (result / config_rel).stat().st_mode & 0o777 == 0o600
    assert (
        result / BUNDLED_PROJECT_RELATIVE_PATH / "ui/web/index.html"
    ).read_text() == "<p>New release</p>"
    assert (
        old / BUNDLED_PROJECT_RELATIVE_PATH / "ui/web/index.html"
    ).read_text() != "<p>New release</p>"
    launcher = json.loads((result / "Contents/Resources/launcher-metadata.json").read_bytes())[
        "launcher"
    ]
    assert (launcher["python_executable"], launcher["port"]) == (str(runtime), 9157)
    assert launcher["project_dir"] == str(result / BUNDLED_PROJECT_RELATIVE_PATH)
    assert (
        plistlib.loads((result / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]
        == "2026.12.3"
    )
    with pytest.raises(FileExistsError):
        prepare_update(project=project, installed_app=old, output_dir=result.parent)


def test_failed_update_preserves_installed_files_and_guards_publication(
    installation: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    project, old, runtime = installation
    config = old / BUNDLED_PROJECT_RELATIVE_PATH / "config.yaml"
    for unsafe in [old / "Contents/staged", runtime.parent / "staged", project / "ui/web/staged"]:
        with pytest.raises(ValueError):
            prepare_update(project=project, installed_app=old, output_dir=unsafe)
        assert not unsafe.exists()
    # 기존 설정에 저장된 인증 값은 새 앱에 남기거나 묵시적으로 지우지 않는다.
    config.write_text("diarization:\n  huggingface_token: hf_synthetic_testcredential\n")
    before = config.read_bytes()
    output = tmp_path / "new"
    with pytest.raises(ValueError, match="source_bundle"):
        prepare_update(project=project, installed_app=old, output_dir=output)
    assert config.read_bytes() == before
    assert not output.exists()


@pytest.mark.parametrize(
    ("extend", "setting", "expected"),
    [
        (False, "echo_max_delay_ms: 500", "echo_max_delay_ms: 500"),
        (True, "echo_max_delay_ms: 500", "echo_max_delay_ms: 1000"),
        (True, "echo_max_delay_ms: 1000", "echo_max_delay_ms: 1000"),
        (True, "echo_suppression: false", "echo_suppression: false"),
    ],
)
def test_update_changes_only_the_requested_echo_delay_in_the_new_app(
    installation: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extend: bool,
    setting: str,
    expected: str,
) -> None:
    project, old, _ = installation
    root = Path(__file__).resolve().parents[1]
    for relative in ("config.py", "core/huggingface_credentials.py"):
        shutil.copyfile(root / relative, project / relative)
    monkeypatch.setattr(
        "scripts.prepare_app_update._select_runtime", lambda *_: Path(sys.executable)
    )
    relative_config = Path(BUNDLED_PROJECT_RELATIVE_PATH) / "config.yaml"
    original = (
        "# 기존 설정\r\npaths: {base_dir: ~/custom-500}\r\n"
        f"recording:\r\n  split_track_processing:\r\n    {setting} # local\r\n"
    ).encode()
    (old / relative_config).write_bytes(original)
    result = prepare_update(
        project=project, installed_app=old, output_dir=tmp_path / "new", extend_echo_delay=extend
    )
    assert (old / relative_config).read_bytes() == original
    assert (result / relative_config).read_bytes() == original.replace(
        setting.encode(), expected.encode()
    )
    assert (result / relative_config).stat().st_mode & 0o777 == 0o600


def test_moved_launcher_can_use_recipient_runtime_without_executing_it_as_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    python = tmp_path / ".meeting-transcriber-venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\n[ "$1" = "-I" ] && [ "$2" = "-B" ] && [ "$3" = "-c" ]\n')
    python.chmod(0o755)
    old_app = tmp_path / "Old.app"
    assert _select_runtime("/missing/build-machine/bin/python", None, old_app) == python
    relocated = tmp_path / "projects/recap/.venv/bin/python"
    relocated.parent.mkdir(parents=True)
    relocated.symlink_to(python)
    assert (
        _select_runtime("/Users/previous-account/projects/recap/.venv/bin/python", None, old_app)
        == relocated
    )
    with pytest.raises(ValueError, match="--python"):
        _select_runtime(str(python), tmp_path / "missing-explicit-python", old_app)


@pytest.mark.parametrize("linked_part", ["venv", "python", "intermediate"])
def test_rejects_external_runtime_paths_that_depend_on_the_replaced_bundle(
    installation: tuple[Path, Path, Path], tmp_path: Path, linked_part: str
) -> None:
    project, installed, runtime = installation
    internal = installed / "Contents/Resources/old-venv/bin/python"
    internal.parent.mkdir(parents=True)
    external = tmp_path / "external-venv"
    if linked_part == "venv":
        # 가상환경 디렉토리만 앱 안에 있고 Python symlink의 종착지는 앱 밖이다.
        internal.symlink_to(runtime)
        external.symlink_to(internal.parent.parent, target_is_directory=True)
        candidate = external / "bin/python"
    else:
        # 디렉토리는 외부에 있지만 실행 파일의 종착지가 교체할 앱 안에 있다.
        if linked_part == "intermediate":
            internal.symlink_to(runtime)  # 실행 파일 링크가 번들을 거쳐 외부 Python에 도달한다.
        else:
            internal.write_bytes(runtime.read_bytes())
            internal.chmod(0o755)
        candidate = external / "bin/python"
        candidate.parent.mkdir(parents=True)
        candidate.symlink_to(internal)
    output = tmp_path / "update"
    with pytest.raises(ValueError, match="외부 가상환경"):
        prepare_update(
            project=project, installed_app=installed, output_dir=output, python=candidate
        )
    assert not output.exists()
