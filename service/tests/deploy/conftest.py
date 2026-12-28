"""Fixtures for the Windows deployment kit (`service/deploy/windows/`).

The kit is a folder of standalone scripts, not a package, so it goes on `sys.path` here --
appended, so it can never shadow a module another test imports.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2] / "deploy" / "windows"
sys.path.append(str(KIT_DIR))


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def write_files(root: Path, files: dict[str, str]) -> None:
    for relpath, content in files.items():
        path = root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary repository shaped like this one, with a forbidden file force-added."""
    # The developer's own git config (signing, hooks, autocrlf) must not reach the fixture.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    write_files(
        repo,
        {
            ".gitignore": ".env\n",
            "service/x.py": "X = 1\n",
            "service/devtools/v2_lab/__main__.py": "",
            "service/deploy/windows/build_release.py": "",
            "service/tests/test_x.py": "",
            "service/.env.example": "A=1\n",
            "src/pipeline/y.py": "",
            "src/tests/test_y.py": "",
            "tools/t.py": "",
            "config/prices.toml": "",
            "config/jobs.db": "",
            "README.md": "outside the released roots\n",
        },
    )
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.name", "test")
    run_git(repo, "config", "user.email", "test@example.invalid")
    run_git(repo, "add", "-A")
    run_git(repo, "add", "-f", "config/jobs.db")
    run_git(repo, "commit", "-qm", "init")
    write_files(repo, {".env": "SECRET=never\n", "service/untracked.py": ""})
    return repo


@pytest.fixture
def release_inputs(tmp_path: Path) -> Callable[[], dict[str, Path]]:
    """The `wheelhouse` and `winsw_exe` arguments, with placeholder content."""

    def make() -> dict[str, Path]:
        inputs = tmp_path / "inputs"
        write_files(inputs, {"wheels/pkg-1-py3-none-any.whl": "wheel", "WinSW-x64.exe": "exe"})
        return {"wheelhouse": inputs / "wheels", "winsw_exe": inputs / "WinSW-x64.exe"}

    return make
