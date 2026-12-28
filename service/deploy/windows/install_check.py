"""Check a folder the installer finds already on disk against the release's MANIFEST.json.

Standard library only. The installer runs elevated and then runs what these folders hold,
so it trusts a reused `python\\<version>`, `releases\\<version>` or `models` folder only if
this reports nothing; otherwise it deletes the folder and unpacks it again. Before the
check it deletes every `__pycache__` in python and release folders and the release's
`venv` (rebuilt from the verified wheels), so here any file the manifest does not list is
a problem, except data files in the shared models folder.

    python -I install_check.py --manifest MANIFEST.json --kind python|release|models --folder DIR

Prints `{"clean": bool, "problems": [...]}`. Each problem is `changed:`, `missing:`,
`unexpected:`, `link:` or `unreadable:` and a path relative to the folder, `/`-separated.
Links are reported, never followed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

RELEASE_PREFIXES: tuple[str, ...] = ("app/", "wheels/", "bin/", "deploy/")
KINDS = ("python", "release", "models")
# The installer writes this into the release folder last, from the zip's own manifest.
RELEASE_MANIFEST = "MANIFEST.json"
# Files that Windows or Python would run or load: never tolerated unless listed.
EXECUTABLE_SUFFIXES = frozenset(
    {".exe", ".dll", ".pyd", ".py", ".pyc", ".pyw", ".pth", "._pth", ".bat", ".cmd", ".ps1"}
)
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
CHUNK = 1024 * 1024


def expected_files(files: Mapping[str, str], kind: str) -> dict[str, str]:
    """Path inside the installed folder -> SHA-256, for the manifest entries of `kind`."""
    if kind == "python":
        prefixes, strip = ("python/",), True
    elif kind == "models":
        prefixes, strip = ("models/",), True
    elif kind == "release":
        prefixes, strip = RELEASE_PREFIXES, False
    else:
        raise ValueError(f"unknown kind: {kind}")
    expected: dict[str, str] = {}
    for name, digest in files.items():
        for prefix in prefixes:
            if name.startswith(prefix):
                expected[name.removeprefix(prefix) if strip else name] = digest.lower()
    return expected


def _is_link(path: Path) -> bool:
    info = os.lstat(path)
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        while chunk := reader.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _tolerated(relative: PurePosixPath, kind: str) -> bool:
    """An extra file that may be there although the manifest does not list it.

    Only in models, which other releases share: data, never code. The installer deletes
    every `__pycache__` and the release's `venv` before it checks python and release
    folders, so nothing unlisted is left to tolerate there.
    """
    return kind == "models" and relative.suffix.lower() not in EXECUTABLE_SUFFIXES


def _walk(folder: Path) -> tuple[list[PurePosixPath], list[str]]:
    """Every file under `folder`, and the links found instead of being followed."""
    files: list[PurePosixPath] = []
    links: list[str] = []
    pending = [PurePosixPath()]
    while pending:
        relative = pending.pop()
        with os.scandir(folder.joinpath(*relative.parts)) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                child = relative / entry.name
                path = Path(entry.path)
                if _is_link(path):
                    links.append(f"link: {child}")
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(child)
                else:
                    files.append(child)
    return sorted(files), sorted(links)


def find_problems(folder: Path, kind: str, manifest_path: Path) -> list[str]:
    """Everything that makes `folder` differ from what the installer would unpack."""
    manifest_bytes = manifest_path.read_bytes()
    expected = expected_files(json.loads(manifest_bytes)["files"], kind)
    if kind == "release":
        expected[RELEASE_MANIFEST] = hashlib.sha256(manifest_bytes).hexdigest()
    if _is_link(folder):
        return ["link: ."]
    # Windows file names are case-insensitive.
    by_key = {name.casefold(): (name, digest) for name, digest in expected.items()}
    files, problems = _walk(folder)
    for relative in files:
        found = by_key.pop(str(relative).casefold(), None)
        if found is None:
            if not _tolerated(relative, kind):
                problems.append(f"unexpected: {relative}")
            continue
        try:
            if _sha256(folder.joinpath(*relative.parts)) != found[1]:
                problems.append(f"changed: {relative}")
        except OSError:
            problems.append(f"unreadable: {relative}")
    # The installer deletes every __pycache__ before the check, so a listed cache may be gone.
    problems += [
        f"missing: {name}"
        for name, _ in sorted(by_key.values())
        if "__pycache__" not in PurePosixPath(name).parts[:-1]
    ]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a reused install folder.")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--kind", required=True, choices=KINDS)
    parser.add_argument("--folder", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        problems = find_problems(args.folder, args.kind, args.manifest)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        message = " ".join(str(exc).split())
        print(f"install_check: {type(exc).__name__}: {message}", file=sys.stderr)
        return 1
    print(json.dumps({"clean": not problems, "problems": problems}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
