"""Git 커밋에서만 만드는 업데이트 ZIP의 파일 경계와 재생성 계약."""

from __future__ import annotations

import hashlib
import subprocess
import zipfile
from pathlib import Path

import pytest

from scripts.build_app_update_archive import _REQUIRED, build_app_update_archive
from scripts.build_launcher_app import _BUNDLED_SOURCE_DIRS


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def snapshot(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    files = {path: b"runtime\n" for path in _REQUIRED}
    files.update({f"{name}/module.py": b"committed\n" for name in _BUNDLED_SOURCE_DIRS})
    files.update(
        {
            "config.yaml": b"huggingface_token: fixture-token\nrecording: {}\n",
            "docs/app-update.md": "업데이트 방법\n".encode(),
            "core/defaults/prompts.default.json": b"{}",
            "core/.env.local": b"example sign-in",
            "core/.venv/tool.py": b"local only",
            "core/output/entry.py": b"scratch",
            "core/meeting.wav": b"speech",
            "core/meetings/record.json": b"private transcript",
            "core/meeting.md": b"notes",
            "tests/private.py": b"local only",
        }
    )
    for name, data in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (repo / "core/linked.py").symlink_to("../tests/private.py")
    (repo / "scripts/prepare_app_update.py").chmod(0o755)
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-qm", "source")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_archive_contains_only_pinned_runtime_and_rebuilds_identically(
    snapshot: tuple[Path, str], tmp_path: Path
) -> None:
    repo, commit = snapshot
    (repo / "core/module.py").write_text("different branch\n")
    _git(repo, "add", "core/module.py")
    _git(repo, "commit", "-qm", "new head")
    (repo / "config.yaml").write_text("base_dir: /Users/current/private")
    (repo / "ui/untracked.py").touch()
    (repo / "api/module.py").unlink()
    (repo / "api/module.py").symlink_to("unrelated")
    dist = tmp_path / "dist"
    dest = build_app_update_archive(repo, commit, "2026.12.3", dist)
    root = "Recap-Update-Kit-2026.12.3"
    assert dest.name == f"{root}.zip"
    with zipfile.ZipFile(dest) as archive:
        assert all(path.startswith(root + "/") for path in archive.namelist())
        files = {path.removeprefix(root + "/") for path in archive.namelist()}
        assert files == (_REQUIRED - {"docs/app-update.md"}) | {
            "VERSION",
            "UPDATE.md",
            "core/defaults/prompts.default.json",
            *(f"{name}/module.py" for name in _BUNDLED_SOURCE_DIRS),
        }
        assert archive.read(f"{root}/core/module.py") == b"committed\n"
        assert archive.read(f"{root}/api/module.py") == b"committed\n"
        assert archive.read(f"{root}/VERSION") == b"2026.12.3\n"
        assert archive.read(f"{root}/UPDATE.md").decode() == "업데이트 방법\n"
        assert archive.read(f"{root}/config.yaml") == b"huggingface_token: null\nrecording: {}\n"
        assert (
            archive.getinfo(f"{root}/scripts/prepare_app_update.py").external_attr >> 16
            == 0o100755
        )
    inode = dest.stat().st_ino
    assert build_app_update_archive(repo, commit, "2026.12.3", dist) == dest
    assert dest.stat().st_ino == inode
    other = build_app_update_archive(repo, commit, "2026.12.3", tmp_path / "repeat")
    assert (
        hashlib.sha256(other.read_bytes()).digest() == hashlib.sha256(dest.read_bytes()).digest()
    )


def test_invalid_input_or_conflicting_release_leaves_existing_archive_intact(
    snapshot: tuple[Path, str], tmp_path: Path
) -> None:
    repo, commit = snapshot
    dest = build_app_update_archive(repo, commit, "2026.12.3", tmp_path)
    original = dest.read_bytes()
    for version in ("../2026.12.3", "v2026.12.3", "2026/12/3"):
        with pytest.raises(ValueError, match="버전"):
            build_app_update_archive(repo, commit, version, tmp_path)
    (repo / "config.yaml").write_text("base_dir: /Users/privateaccount/data\n")
    _git(repo, "add", "config.yaml")
    _git(repo, "commit", "-qm", "private")
    with pytest.raises(ValueError, match="개인 경로"):
        build_app_update_archive(repo, "HEAD", "2026.12.3", tmp_path)
    assert dest.read_bytes() == original
    (repo / "config.yaml").write_text("recording: {}\n")
    _git(repo, "add", "config.yaml")
    _git(repo, "commit", "-qm", "changed")
    with pytest.raises(FileExistsError):
        build_app_update_archive(repo, "HEAD", "2026.12.3", tmp_path)
    assert dest.read_bytes() == original
    (repo / "scripts/assets/Assets.car").unlink()
    (repo / "scripts/assets/Assets.car").symlink_to("Recap.icns")
    _git(repo, "add", "scripts/assets/Assets.car")
    _git(repo, "commit", "-qm", "unsafe asset")
    with pytest.raises(ValueError, match="Assets.car"):
        build_app_update_archive(repo, "HEAD", "2026.12.3", tmp_path)
    assert dest.read_bytes() == original
