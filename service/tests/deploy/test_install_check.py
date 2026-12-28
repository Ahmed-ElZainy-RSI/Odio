"""Checks of folders the installer finds already on disk (Windows deployment kit).

The installer runs elevated, so a folder it reuses must hold exactly what the release
zip's MANIFEST.json lists: anything else may have been planted to run as Administrator.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import install_check as ic
import pytest

MANIFEST_FILES = {
    "python/python.exe": b"python-exe",
    "python/Lib/os.py": b"os",
    "python/python311._pth": b"pth",
    "app/service/x.py": b"x",
    "app/config/prices.toml": b"prices",
    "wheels/pkg-1-py3-none-any.whl": b"wheel",
    "bin/WinSW-x64.exe": b"winsw",
    "deploy/render_service.py": b"render",
    "deploy/install_check.py": b"check",
    "models/hub/models--Systran--faster-whisper-small/snapshots/abc/model.bin": b"weights",
    "models/hub/models--Systran--faster-whisper-small/refs/main": b"abc",
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def manifest_path(tmp_path: Path) -> Path:
    path = tmp_path / "MANIFEST.json"
    files = {name: sha(data) for name, data in MANIFEST_FILES.items()}
    path.write_text(json.dumps({"version": "0.2.0", "files": files}), encoding="utf-8")
    return path


def install(folder: Path, kind: str, manifest_path: Path | None = None) -> Path:
    """Lay out `kind` the way the installer does."""
    prefixes = {"python": ("python/",), "models": ("models/",), "release": ic.RELEASE_PREFIXES}
    for name, data in MANIFEST_FILES.items():
        for prefix in prefixes[kind]:
            if name.startswith(prefix):
                relative = name.removeprefix(prefix) if kind != "release" else name
                target = folder / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    if kind == "release" and manifest_path is not None:
        (folder / "MANIFEST.json").write_bytes(manifest_path.read_bytes())
    return folder


def problems(folder: Path, kind: str, manifest_path: Path) -> list[str]:
    return ic.find_problems(folder, kind, manifest_path)


# --- which manifest entries belong to which folder ---------------------------


def test_expected_files_map_zip_paths_to_install_paths(manifest_path):
    files = json.loads(manifest_path.read_text(encoding="utf-8"))["files"]
    assert set(ic.expected_files(files, "python")) == {"python.exe", "Lib/os.py", "python311._pth"}
    assert set(ic.expected_files(files, "models")) == {
        "hub/models--Systran--faster-whisper-small/snapshots/abc/model.bin",
        "hub/models--Systran--faster-whisper-small/refs/main",
    }
    release = ic.expected_files(files, "release")
    assert "app/service/x.py" in release and "bin/WinSW-x64.exe" in release
    assert not any(name.startswith(("python/", "models/")) for name in release)


def test_an_unknown_kind_is_refused(manifest_path):
    with pytest.raises(ValueError):
        ic.expected_files({}, "venv")


# --- a clean reused folder ---------------------------------------------------


@pytest.mark.parametrize("kind", ["python", "release", "models"])
def test_a_folder_exactly_as_installed_is_clean(tmp_path, manifest_path, kind):
    folder = install(tmp_path / kind, kind, manifest_path)
    assert problems(folder, kind, manifest_path) == []


@pytest.mark.parametrize("kind", ["python", "release"])
def test_bytecode_caches_are_not_tolerated(tmp_path, manifest_path, kind):
    """The installer deletes every __pycache__ before checking: a cache can hide code."""
    folder = install(tmp_path / kind, kind, manifest_path)
    cache = folder / ("Lib" if kind == "python" else "app/service") / "__pycache__"
    cache.mkdir()
    (cache / "x.cpython-311.pyc").write_bytes(b"cache")
    relative = cache.relative_to(folder).as_posix()
    assert problems(folder, kind, manifest_path) == [f"unexpected: {relative}/x.cpython-311.pyc"]


def test_a_release_venv_is_not_tolerated(tmp_path, manifest_path):
    """The installer deletes the venv and rebuilds it from the verified wheels."""
    folder = install(tmp_path / "rel", "release", manifest_path)
    (folder / "venv" / "Scripts").mkdir(parents=True)
    (folder / "venv" / "Scripts" / "python.exe").write_bytes(b"venv python")
    assert problems(folder, "release", manifest_path) == ["unexpected: venv/Scripts/python.exe"]


def test_models_may_hold_other_releases_data_files(tmp_path, manifest_path):
    folder = install(tmp_path / "models", "models")
    (folder / "hub" / "other-model.bin").write_bytes(b"older release")
    assert problems(folder, "models", manifest_path) == []


# --- tampered folders --------------------------------------------------------


@pytest.mark.parametrize("kind", ["python", "release", "models"])
def test_a_changed_file_is_reported(tmp_path, manifest_path, kind):
    folder = install(tmp_path / kind, kind, manifest_path)
    changed = next(path for path in sorted(folder.rglob("*")) if path.is_file())
    changed.write_bytes(b"planted")
    found = problems(folder, kind, manifest_path)
    assert found and found[0].startswith("changed: ")


@pytest.mark.parametrize("kind", ["python", "release", "models"])
def test_a_missing_file_is_reported(tmp_path, manifest_path, kind):
    folder = install(tmp_path / kind, kind, manifest_path)
    next(path for path in sorted(folder.rglob("*")) if path.is_file()).unlink()
    assert any(problem.startswith("missing: ") for problem in problems(folder, kind, manifest_path))


@pytest.mark.parametrize(
    "extra",
    ["Lib/sitecustomize.py", "Lib/site-packages/evil.pth", "evil.dll", "notes.txt", "Lib/x.pyc"],
)
def test_python_refuses_any_file_the_manifest_does_not_list(tmp_path, manifest_path, extra):
    folder = install(tmp_path / "py", "python")
    (folder / extra).parent.mkdir(parents=True, exist_ok=True)
    (folder / extra).write_bytes(b"planted")
    assert problems(folder, "python", manifest_path) == [f"unexpected: {extra}"]


@pytest.mark.parametrize(
    "extra", ["app/service/evil.py", "bin/evil.exe", "deploy/notes.txt", "evil.dll", "app/a.pth"]
)
def test_release_refuses_any_file_the_manifest_does_not_list(tmp_path, manifest_path, extra):
    folder = install(tmp_path / "rel", "release", manifest_path)
    (folder / extra).parent.mkdir(parents=True, exist_ok=True)
    (folder / extra).write_bytes(b"planted")
    assert problems(folder, "release", manifest_path) == [f"unexpected: {extra}"]


def test_a_release_without_its_manifest_copy_is_incomplete(tmp_path, manifest_path):
    folder = install(tmp_path / "rel", "release")
    assert problems(folder, "release", manifest_path) == ["missing: MANIFEST.json"]


def test_a_release_with_another_builds_manifest_is_reported(tmp_path, manifest_path):
    folder = install(tmp_path / "rel", "release", manifest_path)
    (folder / "MANIFEST.json").write_text("{}", encoding="utf-8")
    assert problems(folder, "release", manifest_path) == ["changed: MANIFEST.json"]


@pytest.mark.parametrize("extra", ["hub/evil.dll", "hub/evil.py", "hub/run.exe", "a.pth"])
def test_models_refuse_unexpected_executables(tmp_path, manifest_path, extra):
    folder = install(tmp_path / "models", "models")
    (folder / extra).parent.mkdir(parents=True, exist_ok=True)
    (folder / extra).write_bytes(b"planted")
    assert problems(folder, "models", manifest_path) == [f"unexpected: {extra}"]


def test_unexpected_executables_are_found_case_insensitively(tmp_path, manifest_path):
    folder = install(tmp_path / "models", "models")
    (folder / "EVIL.DLL").write_bytes(b"planted")
    assert problems(folder, "models", manifest_path) == ["unexpected: EVIL.DLL"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_links_are_reported_and_never_followed(tmp_path, manifest_path):
    folder = install(tmp_path / "rel", "release", manifest_path)
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "evil.exe").write_bytes(b"planted")
    try:
        (folder / "app" / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symlink needs a privilege here")
    assert problems(folder, "release", manifest_path) == ["link: app/linked"]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_junctions_are_reported_and_never_followed(tmp_path, manifest_path):
    folder = install(tmp_path / "py", "python")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.dll").write_bytes(b"planted")
    junction = folder / "Lib" / "linked"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True)
    assert problems(folder, "python", manifest_path) == ["link: Lib/linked"]


def test_a_folder_that_is_itself_a_link_is_refused(tmp_path, manifest_path):
    real = install(tmp_path / "real", "models")
    link = tmp_path / "models"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symlink needs a privilege here")
    assert problems(link, "models", manifest_path) == ["link: ."]


# --- command line ------------------------------------------------------------


def test_command_line_prints_the_problems_as_json(tmp_path, manifest_path, capsys):
    folder = install(tmp_path / "py", "python")
    (folder / "evil.dll").write_bytes(b"planted")
    args = ["--manifest", str(manifest_path), "--kind", "python", "--folder", str(folder)]
    assert ic.main(args) == 0
    expected = {"clean": False, "problems": ["unexpected: evil.dll"]}
    assert json.loads(capsys.readouterr().out) == expected


def test_command_line_reports_a_clean_folder(tmp_path, manifest_path, capsys):
    folder = install(tmp_path / "py", "python")
    args = ["--manifest", str(manifest_path), "--kind", "python", "--folder", str(folder)]
    assert ic.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"clean": True, "problems": []}


def test_command_line_fails_in_one_line_on_a_bad_manifest(tmp_path, capsys):
    bad = tmp_path / "MANIFEST.json"
    bad.write_text("not json", encoding="utf-8")
    args = ["--manifest", str(bad), "--kind", "python", "--folder", str(tmp_path)]
    assert ic.main(args) == 1
    assert capsys.readouterr().err.count("\n") == 1


def test_the_kit_runs_it_from_the_release(tmp_path):
    """The installer extracts deploy/install_check.py, so the builder must ship it."""
    from .conftest import KIT_DIR

    assert (KIT_DIR / "install_check.py").is_file()


def test_listed_bytecode_caches_may_be_missing(tmp_path):
    """The installer deletes every __pycache__ first; a kit that ships caches still passes."""
    cache = "python/Lib/__pycache__/os.cpython-311.pyc"
    manifest = tmp_path / "MANIFEST.json"
    files = {"python/Lib/os.py": sha(b"os"), cache: sha(b"cache")}
    manifest.write_text(json.dumps({"version": "1", "files": files}), encoding="utf-8")
    folder = tmp_path / "py"
    (folder / "Lib").mkdir(parents=True)
    (folder / "Lib" / "os.py").write_bytes(b"os")
    assert problems(folder, "python", manifest) == []
    (folder / "Lib" / "__pycache__").mkdir()
    (folder / "Lib" / "__pycache__" / "os.cpython-311.pyc").write_bytes(b"tampered")
    assert problems(folder, "python", manifest) == ["changed: Lib/__pycache__/os.cpython-311.pyc"]
