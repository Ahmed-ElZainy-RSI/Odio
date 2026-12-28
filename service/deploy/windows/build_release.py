"""Build the offline Windows release: ``ai-engine-<version>-win-amd64.zip``.

Standard library only. Source files come from ``git ls-files`` and nowhere else, so an
untracked ``.env`` cannot reach the zip; the other folders (wheels, Python, models) are
checked against the same forbidden patterns before anything is written.

    python build_release.py --version V --wheelhouse DIR --winsw EXE --out DIR
                            [--python DIR] [--models DIR]

Layout: ``app/`` (tracked files), ``wheels/``, ``bin/``, ``deploy/`` (this folder),
optionally ``python/`` and ``models/``, and ``MANIFEST.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath, PureWindowsPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

FORBIDDEN: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.sqlite",
    "*.pem",
    "*.key",
    "*.pfx",
)

ROOTS: tuple[str, ...] = ("service", "src", "tools", "config")
TEST_DIRS: tuple[str, ...] = ("service/tests/", "src/tests/")
KIT_PREFIX = "service/deploy/windows/"
MANIFEST_NAME = "MANIFEST.json"
# The one `.pem` a release may hold: the public CA bundle that the pip inside the bundled
# Python ships with. It is a list of certificate authorities, not a secret.
PUBLIC_FILES: frozenset[str] = frozenset(
    {"python/Lib/site-packages/pip/_vendor/certifi/cacert.pem"}
)
# Where `huggingface_hub` keeps a login token inside HF_HOME.
MODEL_TOKEN_FILES: frozenset[str] = frozenset({"token", "stored_tokens"})
SYMLINK_MODE = "120000"
CHUNK = 1024 * 1024


class ReleaseError(Exception):
    """The release must not be built."""


def is_forbidden(relpath: str) -> bool:
    name = PurePosixPath(relpath).name.lower()
    return any(fnmatchcase(name, pattern) for pattern in FORBIDDEN)


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args], capture_output=True, encoding="utf-8"
    )
    if result.returncode != 0:
        raise ReleaseError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _index(repo_root: Path, roots: Sequence[str]) -> list[tuple[str, str]]:
    """``(mode, path)`` of every tracked file under `roots`, without the test suites."""
    entries = []
    for record in _git(repo_root, "ls-files", "-s", "-z", "--", *roots).split("\0"):
        if not record:
            continue
        info, path = record.split("\t", 1)
        if not path.startswith(TEST_DIRS):
            entries.append((info.split(" ", 1)[0], path))
    return entries


def tracked_files(repo_root: Path, roots: Sequence[str] = ROOTS) -> list[str]:
    """The files git tracks under `roots` that may ship. Symlinks are never listed."""
    return [
        path
        for mode, path in _index(repo_root, roots)
        if mode != SYMLINK_MODE and not is_forbidden(path)
    ]


def _staged_folder(folder: Path, prefix: str) -> dict[str, Path]:
    """Zip name -> file, for everything in a folder that git does not track."""
    if not folder.is_dir():
        raise ReleaseError(f"not a folder: {folder}")
    root = folder.resolve()
    found: dict[str, Path] = {}
    link_targets: set[Path] = set()
    for directory, subdirs, files in os.walk(folder):
        for name in subdirs:
            if (Path(directory) / name).is_symlink():
                raise ReleaseError(f"linked folder in {prefix}/: {name}")
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                target = path.resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    raise ReleaseError(f"{prefix}/{name} links outside {folder}")
                link_targets.add(target)
            found[f"{prefix}/{path.relative_to(folder).as_posix()}"] = path
    if prefix == "models":
        # The Hugging Face cache links snapshots/ to blobs/: store the weights once, at
        # the path that is loaded.
        found = {
            name: path
            for name, path in found.items()
            if path.is_symlink() or path.resolve() not in link_targets
        }
    return found


def _check_entry(name: str) -> None:
    if (
        PurePosixPath(name).is_absolute()
        or PureWindowsPath(name).drive
        or "\\" in name
        or ".." in name.split("/")
    ):
        raise ReleaseError(f"unsafe zip entry: {name}")
    if is_forbidden(name) and name not in PUBLIC_FILES:
        raise ReleaseError(f"forbidden file in the release: {name}")


def _add(release: ZipFile, name: str, source: Path) -> str:
    """Write `source` as `name` and return the SHA-256 of the bytes stored."""
    info = ZipInfo.from_file(source, name, strict_timestamps=False)
    info.compress_type = ZIP_STORED if name.endswith(".whl") else ZIP_DEFLATED
    digest = hashlib.sha256()
    with source.open("rb") as reader, release.open(info, "w", force_zip64=True) as writer:
        while chunk := reader.read(CHUNK):
            digest.update(chunk)
            writer.write(chunk)
    return digest.hexdigest()


def build_release(
    repo_root: Path,
    out_dir: Path,
    version: str,
    *,
    wheelhouse: Path,
    winsw_exe: Path,
    python_dir: Path | None = None,
    models_dir: Path | None = None,
) -> Path:
    if _git(repo_root, "status", "--porcelain", "--untracked-files=no").strip():
        raise ReleaseError("tracked files have uncommitted changes")
    index = _index(repo_root, ROOTS)
    for mode, path in index:
        if mode == SYMLINK_MODE:
            raise ReleaseError(f"tracked symlink: {path}")

    entries: dict[str, Path] = {}
    for path in tracked_files(repo_root):
        entries[f"app/{path}"] = repo_root / path
        if path.startswith(KIT_PREFIX):
            entries[f"deploy/{path.removeprefix(KIT_PREFIX)}"] = repo_root / path
    if not winsw_exe.is_file():
        raise ReleaseError(f"not a file: {winsw_exe}")
    entries["bin/WinSW-x64.exe"] = winsw_exe
    entries.update(_staged_folder(wheelhouse, "wheels"))
    if python_dir is not None:
        entries.update(_staged_folder(python_dir, "python"))
    if models_dir is not None:
        for name, path in _staged_folder(models_dir, "models").items():
            if PurePosixPath(name).name in MODEL_TOKEN_FILES:
                raise ReleaseError(f"login token in the model cache: {name}")
            entries[name] = path
    for name in entries:
        _check_entry(name)

    manifest = {
        "version": version,
        "git_sha": _git(repo_root, "rev-parse", "HEAD").strip(),
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "excluded": [path for _, path in index if is_forbidden(path)],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"ai-engine-{version}-win-amd64.zip"
    partial = target.with_name(target.name + ".partial")
    try:
        with ZipFile(partial, "w") as release:
            manifest["files"] = {
                name: _add(release, name, source) for name, source in sorted(entries.items())
            }
            release.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2), ZIP_DEFLATED)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the offline Windows release zip.")
    parser.add_argument("--version", required=True)
    parser.add_argument("--wheelhouse", required=True, type=Path)
    parser.add_argument("--winsw", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--python", type=Path, help="a CPython install to bundle")
    parser.add_argument("--models", type=Path, help="a seeded HF_HOME to bundle")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    args = parser.parse_args(argv)
    try:
        target = build_release(
            args.repo,
            args.out,
            args.version,
            wheelhouse=args.wheelhouse,
            winsw_exe=args.winsw,
            python_dir=args.python,
            models_dir=args.models,
        )
    except ReleaseError as exc:
        print(f"release refused: {exc}", file=sys.stderr)
        return 1
    print(f"{target} ({target.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
