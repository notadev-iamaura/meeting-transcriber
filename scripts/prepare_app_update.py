"""기존 Recap 소스 번들의 설정과 로컬 Python을 사용해 교체할 앱을 별도 폴더에 만든다."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_launcher_app import (
    _BUNDLED_SOURCE_DIRS,
    BUNDLED_PROJECT_RELATIVE_PATH,
    build_launcher_app,
)

_PROJECT = Path(__file__).resolve().parents[1]
_CHECK_RUNTIME = """
import importlib.util, sys
required = ("fastapi", "uvicorn", "pydantic", "numpy", "soundfile", "webview", "yaml")
sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) and
         all(importlib.util.find_spec(name) is not None for name in required) else 1)
"""


def _default_app() -> Path:
    installed = [
        path
        for path in (Path.home() / "Applications/Recap.app", Path("/Applications/Recap.app"))
        if path.is_dir()
    ]
    if len(installed) != 1:
        raise ValueError("업데이트할 기존 앱을 --installed-app으로 지정해 주세요.")
    return installed[0]


def _bundle_file(app: Path, relative: str) -> Path:
    path = app / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"기존 앱 안에서 파일을 확인할 수 없습니다: {relative}")
    return path


def _depends_on_app(runtime: Path, app: Path) -> bool:
    """Python 링크가 외부 프레임워크에 도달하기까지 이전 번들을 거치는지 확인한다."""
    location = runtime
    visited: set[Path] = set()
    while True:
        if location.is_relative_to(app):
            return True
        location = location.parent.resolve() / location.name
        if location.is_relative_to(app) or location in visited:
            return True
        if not location.is_symlink():
            return False
        visited.add(location)
        location = location.parent / location.readlink()


def _select_runtime(configured: str, explicit: Path | None, app: Path) -> Path:
    stored = Path(configured).expanduser()
    if (
        len(stored.parts) > 3
        and stored.parts[:2] == ("/", "Users")
        and stored.parts[2] != "Shared"
    ):
        # 옮긴 소스 번들의 런처처럼 수신 계정의 동일한 가상환경 경로를 찾는다.
        stored = Path.home().joinpath(*stored.parts[3:])
    candidates = (
        [explicit]
        if explicit is not None
        else [stored, Path.home() / ".meeting-transcriber-venv/bin/python"]
    )
    for candidate in candidates:
        python = candidate.expanduser()
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            continue
        if _depends_on_app(python, app):
            raise ValueError(
                "이전 앱을 교체한 뒤에도 사용할 수 있는 외부 가상환경을 --python으로 지정해 주세요."
            )
        try:
            result = subprocess.run(
                [str(python), "-I", "-B", "-c", _CHECK_RUNTIME],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            # 가상환경의 Python symlink를 해석하면 해당 환경의 패키지를 잃는다.
            return python
    raise ValueError("기존 Recap 환경의 Python 3.11 또는 3.12를 --python으로 지정해 주세요.")


def prepare_update(
    *,
    project: Path,
    installed_app: Path,
    output_dir: Path | None = None,
    python: Path | None = None,
) -> Path:
    project = project.resolve(strict=True)
    version = (project / "VERSION").read_text(encoding="ascii").strip()
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise ValueError("업데이트 ZIP의 VERSION을 확인할 수 없습니다.")
    app = installed_app.expanduser().resolve(strict=True)
    if app.suffix != ".app":
        raise ValueError("기존 Recap.app의 경로를 지정해 주세요.")
    metadata = json.loads(
        _bundle_file(app, "Contents/Resources/launcher-metadata.json").read_bytes()
    )
    info = plistlib.loads(_bundle_file(app, "Contents/Info.plist").read_bytes())
    if (
        metadata.get("source_bundle", {}).get("relative_path") != BUNDLED_PROJECT_RELATIVE_PATH
        or metadata["source_bundle"].get("enabled") is not True
        or info.get("CFBundlePackageType") != "APPL"
        or not isinstance(info.get("CFBundleIdentifier"), str)
        or metadata.get("bundle_id") != info["CFBundleIdentifier"]
    ):
        raise ValueError("앱 안에 소스를 포함한 기존 Recap 설치본이 필요합니다.")
    config = _bundle_file(app, BUNDLED_PROJECT_RELATIVE_PATH + "/config.yaml")
    launcher = metadata["launcher"]
    runtime = _select_runtime(launcher["python_executable"], python, app)
    # 새 릴리스 스키마로 기존 설정을 읽되 모델 및 서버는 시작하지 않는다.
    check_config = subprocess.run(
        [
            str(runtime),
            "-I",
            "-B",
            "-c",
            "import sys, yaml; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from config import AppConfig; AppConfig(**(yaml.safe_load(Path(sys.argv[2]).read_bytes()) or {}))",
            str(project),
            str(config),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    if check_config.returncode:
        raise ValueError(
            "새 Recap 버전에서 기존 설정을 읽을 수 없어 업데이트 준비를 중단했습니다."
        )
    destination = (output_dir or Path.cwd() / f"Recap-Update-{version}").expanduser().resolve()
    if any(parent.suffix == ".app" for parent in (destination, *destination.parents)):
        raise ValueError("출력은 기존 앱 밖의 새 폴더를 지정해 주세요.")
    if runtime.parent.name == "bin" and destination.is_relative_to(runtime.parent.parent):
        raise ValueError("출력은 Python 설치 밖의 새 폴더를 지정해 주세요.")
    for directory in _BUNDLED_SOURCE_DIRS:
        if destination.is_relative_to(project / directory):
            raise ValueError("출력은 번들에 복사할 소스 디렉토리 밖에 지정해 주세요.")
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        built = build_launcher_app(
            output_dir=destination,
            project_dir=project,
            python_executable=runtime,
            bundle_id=info["CFBundleIdentifier"],
            host=launcher["host"],
            port=launcher["port"],
            version=version,
            bundle_source=True,
            preserve_config=config,
        )
    except BaseException:
        # 이번 실행이 만든 빈 디렉토리만 회수한다.
        if not any(destination.iterdir()):
            destination.rmdir()
        raise
    return built.app_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed-app", type=Path, help="기존 Recap.app 경로")
    parser.add_argument("--output-dir", type=Path, help="업데이트 앱을 담을 새 폴더")
    parser.add_argument("--python", type=Path, help="기존 Recap 환경의 Python 절대 경로")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("업데이트는 Recap을 실행하는 Mac에서 준비해 주세요.")
    try:
        app = prepare_update(
            project=_PROJECT,
            installed_app=args.installed_app or _default_app(),
            output_dir=args.output_dir,
            python=args.python,
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        plistlib.InvalidFileException,
        subprocess.SubprocessError,
    ) as exc:
        print(f"업데이트 준비 실패: {exc}", file=sys.stderr)
        return 1
    print(f"교체용 앱을 준비했습니다: {app}")
    print("녹음과 전사가 끝난 뒤 기존 앱과 Recap 서버를 종료하고, 새 앱으로 교체해 실행하세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
