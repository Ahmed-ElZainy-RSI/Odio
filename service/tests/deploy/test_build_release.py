"""The Windows release zip: what goes in, what must never go in, and the manifest."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

import pytest
from build_release import (
    ReleaseError,
    _check_entry,
    build_release,
    is_forbidden,
    main,
    tracked_files,
)

from tests.deploy.conftest import run_git, write_files

Inputs = Callable[[], dict[str, Path]]

PIP_CA_BUNDLE = "Lib/site-packages/pip/_vendor/certifi/cacert.pem"


@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        ("service/.env.example", True),
        ("config/jobs.db-wal", True),
        ("config/jobs.db-shm", True),
        ("config/jobs.sqlite", True),
        ("certs/a.pfx", True),
        ("certs/a.pem", True),
        ("certs/A.KEY", True),
        ("service/ai_engine/main.py", False),
        ("config/prices.toml", False),
    ],
)
def test_is_forbidden(path: str, expected: bool) -> None:
    assert is_forbidden(path) is expected


@pytest.mark.parametrize("name", ["../a", "app/../a", "/etc/a", "C:/a", "app\\a"])
def test_unsafe_zip_entries_are_refused(name: str) -> None:
    with pytest.raises(ReleaseError, match="unsafe"):
        _check_entry(name)


def test_tracked_files_drops_tests_and_forbidden_files(git_repo: Path) -> None:
    assert sorted(tracked_files(git_repo)) == [
        "config/prices.toml",
        "service/deploy/windows/build_release.py",
        "service/devtools/v2_lab/__main__.py",
        "service/x.py",
        "src/pipeline/y.py",
        "tools/t.py",
    ]


def test_release_holds_tracked_files_only(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    out = build_release(git_repo, tmp_path / "out", "1", **release_inputs())

    assert out == tmp_path / "out" / "ai-engine-1-win-amd64.zip"
    with ZipFile(out) as release:
        names = release.namelist()
    assert "app/service/x.py" in names
    assert "app/service/devtools/v2_lab/__main__.py" in names  # the offline self-test
    assert "wheels/pkg-1-py3-none-any.whl" in names
    assert "bin/WinSW-x64.exe" in names
    assert "deploy/build_release.py" in names
    assert [n for n in names if is_forbidden(n)] == []
    assert [n for n in names if n.startswith(("app/service/tests/", "app/src/tests/"))] == []
    assert [n for n in names if "untracked" in n or n.endswith("README.md")] == []


def test_manifest_hashes_match_the_zip(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    out = build_release(git_repo, tmp_path / "out", "1.2", **release_inputs())

    with ZipFile(out) as release:
        manifest = json.loads(release.read("MANIFEST.json"))
        members = set(release.namelist()) - {"MANIFEST.json"}
        assert set(manifest["files"]) == members
        for name, digest in manifest["files"].items():
            assert hashlib.sha256(release.read(name)).hexdigest() == digest, name
    assert manifest["version"] == "1.2"
    assert len(manifest["git_sha"]) == 40
    assert datetime.fromisoformat(manifest["built_at"]).utcoffset() == timedelta(0)
    assert manifest["excluded"] == ["config/jobs.db", "service/.env.example"]


@pytest.mark.parametrize("change", ["edit", "stage-new-file"])
def test_release_refuses_uncommitted_changes(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs, change: str
) -> None:
    if change == "edit":
        write_files(git_repo, {"service/x.py": "X = 2\n"})
    else:
        run_git(git_repo, "add", "service/untracked.py")

    with pytest.raises(ReleaseError, match="uncommitted"):
        build_release(git_repo, tmp_path / "out", "1", **release_inputs())


def test_release_refuses_a_tracked_symlink(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    # A link to the untracked `.env` would otherwise package its content.
    try:
        os.symlink("../.env", git_repo / "service" / "link.py")
    except OSError:
        pytest.skip("this account cannot create symlinks")
    run_git(git_repo, "config", "core.symlinks", "true")
    run_git(git_repo, "add", "service/link.py")
    run_git(git_repo, "commit", "-qm", "link")

    assert "service/link.py" not in tracked_files(git_repo)
    with pytest.raises(ReleaseError, match="symlink"):
        build_release(git_repo, tmp_path / "out", "1", **release_inputs())


@pytest.mark.parametrize(
    "extra,argument",
    [
        ("wheels/leak.pem", None),
        ("models/hub/.env", "models_dir"),
        ("models/token", "models_dir"),
        ("python/server.key", "python_dir"),
        ("python/Lib/other/cacert.pem", "python_dir"),
    ],
)
def test_release_refuses_forbidden_staged_files(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs, extra: str, argument: str | None
) -> None:
    inputs = release_inputs()
    write_files(tmp_path / "inputs", {extra: "secret"})
    if argument:
        inputs[argument] = tmp_path / "inputs" / extra.split("/")[0]

    with pytest.raises(ReleaseError):
        build_release(git_repo, tmp_path / "out", "1", **inputs)
    assert list((tmp_path / "out").glob("*")) == []


def test_release_carries_python_with_pips_ca_bundle_and_models(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    inputs = release_inputs()
    extra = tmp_path / "inputs"
    write_files(
        extra,
        {
            "python/python.exe": "py",
            f"python/{PIP_CA_BUNDLE}": "public certificates",
            "models/hub/models--x/snapshots/abc/model.bin": "weights",
        },
    )

    out = build_release(
        git_repo,
        tmp_path / "out",
        "1",
        python_dir=extra / "python",
        models_dir=extra / "models",
        **inputs,
    )

    with ZipFile(out) as release:
        names = release.namelist()
    assert "python/python.exe" in names
    assert f"python/{PIP_CA_BUNDLE}" in names
    assert "models/hub/models--x/snapshots/abc/model.bin" in names


def test_model_cache_symlinks_are_stored_once(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    # The Hugging Face cache links snapshots/<sha>/<file> to blobs/<hash>.
    models = tmp_path / "models"
    write_files(models, {"hub/m/blobs/123": "weights"})
    (models / "hub/m/snapshots/abc").mkdir(parents=True)
    try:
        # os.path.join: Windows does not follow a link whose target has forward slashes.
        os.symlink(
            os.path.join("..", "..", "blobs", "123"), models / "hub/m/snapshots/abc/model.bin"
        )
    except OSError:
        pytest.skip("this account cannot create symlinks")

    out = build_release(git_repo, tmp_path / "out", "1", models_dir=models, **release_inputs())

    with ZipFile(out) as release:
        assert [n for n in release.namelist() if n.startswith("models/")] == [
            "models/hub/m/snapshots/abc/model.bin"
        ]
        assert release.read("models/hub/m/snapshots/abc/model.bin") == b"weights"


def test_release_refuses_a_link_out_of_a_staged_folder(
    git_repo: Path, tmp_path: Path, release_inputs: Inputs
) -> None:
    inputs = release_inputs()
    try:
        os.symlink(git_repo / ".env", inputs["wheelhouse"] / "x.whl")
    except OSError:
        pytest.skip("this account cannot create symlinks")

    with pytest.raises(ReleaseError, match="outside"):
        build_release(git_repo, tmp_path / "out", "1", **inputs)


def test_command_line(git_repo: Path, tmp_path: Path, release_inputs: Inputs) -> None:
    inputs = release_inputs()

    main(
        [
            "--repo", str(git_repo),
            "--version", "7",
            "--wheelhouse", str(inputs["wheelhouse"]),
            "--winsw", str(inputs["winsw_exe"]),
            "--out", str(tmp_path / "out"),
        ]
    )  # fmt: skip

    assert (tmp_path / "out" / "ai-engine-7-win-amd64.zip").is_file()
