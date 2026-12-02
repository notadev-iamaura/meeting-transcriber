#!/usr/bin/env python3
"""지정한 Git 커밋에서 Recap 앱 업데이트 키트를 생성한다."""

from __future__ import annotations

import argparse
import filecmp
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_launcher_app import (
    _BUNDLED_SOURCE_DIRS,
    _BUNDLED_SOURCE_FILES,
    _EXCLUDED_SOURCE_NAMES,
    _EXCLUDED_SOURCE_SUFFIXES,
    _sanitize_bundled_config,
)

_UPDATE_GUIDE = "docs/app-update.md"
_REQUIRED = frozenset(_BUNDLED_SOURCE_FILES) | {
    "scripts/prepare_app_update.py",
    "scripts/build_launcher_app.py",
    "scripts/validate_launcher_app.py",
    "scripts/assets/Recap.icns",
    "scripts/assets/Assets.car",
    _UPDATE_GUIDE,
}
# 런타임 디렉터리에 실수로 추적된 회의록·녹취·상태 파일이 섞이지 않게 한다.
_CODE_SUFFIXES = {".py", ".js", ".css", ".html", ".svg", ".ts", ".tsx"}
_RESOURCE_FILES = {
    "core/defaults/perf_baseline.json",
    "core/defaults/prompts.default.json",
    "core/defaults/vocabulary.default.json",
}
# 설정 화면의 공개 예시 /Users/yourname/ 외에 개인 계정의 절대 홈 경로는 배포하지 않는다.
_PERSONAL_HOME = re.compile(rb"/(?:Users|home)/(?!yourname(?:/|\b))[\w.-]+(?:/|\b)")
_CREDENTIAL = re.compile(
    rb"(?<![\w-])(?:hf_[A-Za-z0-9]{30,}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{24,})"
)


def _git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *arguments],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def _members(repo: Path, revision: str) -> dict[str, tuple[str, int]]:
    commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    listing = _git(
        repo,
        "ls-tree",
        "-rz",
        "--full-tree",
        commit.decode("ascii").strip(),
        "--",
        *_BUNDLED_SOURCE_DIRS,
        *sorted(_REQUIRED),
    )
    members = {}
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, name = record.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = PurePosixPath(name.decode("utf-8"))
        if kind != "blob" or mode not in {"100644", "100755"}:
            continue
        if any(part in _EXCLUDED_SOURCE_NAMES or part.startswith(".env") for part in path.parts):
            continue
        if path.suffix.lower() in _EXCLUDED_SOURCE_SUFFIXES:
            continue
        if (
            path.as_posix() not in _REQUIRED | _RESOURCE_FILES
            and path.suffix not in _CODE_SUFFIXES
        ):
            continue
        if path.is_absolute() or ".." in path.parts or "\\" in str(path):
            raise ValueError("커밋에 ZIP으로 배포할 수 없는 경로가 있습니다.")
        members[path.as_posix()] = (oid, int(mode, 8))
    missing = _REQUIRED.difference(members)
    missing_dirs = set(_BUNDLED_SOURCE_DIRS).difference(p.partition("/")[0] for p in members)
    if missing or missing_dirs:
        raise ValueError(
            "커밋에서 업데이트 필수 파일을 찾을 수 없습니다: "
            + ", ".join(sorted(missing | missing_dirs))
        )
    return members


def build_app_update_archive(repo: Path, commit: str, version: str, output_dir: Path) -> Path:
    """원자적으로 새 ZIP을 게시하고, 같은 이름의 다른 산출물은 보존한다."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("앱 버전은 2026.12.3과 같이 숫자 세 부분으로 지정하세요.")
    members = _members(repo, commit)
    root = f"Recap-Update-Kit-{version}"
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / f"{root}.zip"
    with tempfile.TemporaryDirectory(dir=output_dir) as staging:
        staged = Path(staging) / "update.zip"
        with zipfile.ZipFile(staged, "x") as archive:

            def write(name: str, data: bytes, mode: int) -> None:
                entry = zipfile.ZipInfo(f"{root}/{name}")  # 고정된 ZIP 기준 시각(1980-01-01)
                entry.create_system = 3
                entry.external_attr = mode << 16
                archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)

            write("VERSION", f"{version}\n".encode(), 0o100644)
            for name, (oid, mode) in sorted(members.items()):
                data = _git(repo, "cat-file", "blob", oid)
                if PurePosixPath(name).name == "config.yaml":
                    data = _sanitize_bundled_config(data.decode("utf-8")).encode("utf-8")
                if _PERSONAL_HOME.search(data) or _CREDENTIAL.search(data):
                    raise ValueError(f"개인 경로나 자격 증명이 포함된 배포 파일: {name}")
                write("UPDATE.md" if name == _UPDATE_GUIDE else name, data, mode)
        try:
            os.link(staged, destination)
        except FileExistsError:
            if (
                destination.is_symlink()
                or not destination.is_file()
                or not filecmp.cmp(staged, destination, shallow=False)
            ):
                raise FileExistsError(f"기존 파일을 보존했습니다: {destination.name}") from None
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--commit", required=True, help="배포할 Git 커밋 또는 태그")
    parser.add_argument("--version", required=True, help="예: 2026.12.3")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(build_app_update_archive(args.repo, args.commit, args.version, args.output_dir))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"업데이트 ZIP 생성 실패: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
