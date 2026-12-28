"""Text I/O names its encoding.

Windows defaults to cp1252, so a call that reads or writes Arabic without `encoding=`
works on Linux and fails (or silently corrupts) on the Windows Server deployment.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ROOTS = [
    REPO / "service" / "ai_engine",
    REPO / "service" / "devtools",
    REPO / "service" / "tests",
    REPO / "src",
]

_MODE = re.compile(r"[rwaxbt+]+")
# `<x>.open(...)` that does not open a text file.
_NOT_TEXT_OPENERS = {"fitz", "pymupdf", "Image", "wave", "zipfile", "tarfile", "os"}


def _argument(call: ast.Call, position: int, name: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return call.args[position] if len(call.args) > position else None


def _is_mode(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and bool(_MODE.fullmatch(node.value))
    )


def _opens_text_without_encoding(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        name, receiver = func.id, None
    elif isinstance(func, ast.Attribute):
        name = func.attr
        receiver = func.value.id if isinstance(func.value, ast.Name) else None
    else:
        return False
    if any(keyword.arg == "encoding" for keyword in call.keywords):
        return False

    if name in ("read_text", "write_text"):
        return isinstance(func, ast.Attribute)

    if name.endswith("TemporaryFile"):
        mode = _argument(call, 1 if name == "SpooledTemporaryFile" else 0, "mode")
        # The default mode is binary.
        return _is_mode(mode) and "b" not in mode.value

    if name != "open" or receiver in _NOT_TEXT_OPENERS:
        return False
    # `path.open(mode)` takes the mode first; `open(file, mode)` and `io.open` take it second.
    path_style = isinstance(func, ast.Attribute) and receiver not in ("io", "codecs")
    position = 0 if path_style and call.args and _is_mode(call.args[0]) else 1
    mode = _argument(call, position, "mode")
    if mode is None:
        return True
    return _is_mode(mode) and "b" not in mode.value


def find_text_io_without_encoding(roots: list[Path]) -> list[str]:
    offenders = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if ".venv" in path.parts:
                continue
            source = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source, filename=str(path))):
                if isinstance(node, ast.Call) and _opens_text_without_encoding(node):
                    call = ast.get_source_segment(source, node.func)
                    offenders.append(f"{path.as_posix()}:{node.lineno} {call}")
    return offenders


def test_every_text_open_names_its_encoding():
    offenders = find_text_io_without_encoding(ROOTS)
    assert offenders == [], "\n".join(offenders)  # each entry: "path:line call"


def test_the_scanner_tells_text_from_binary(tmp_path):
    (tmp_path / "sample.py").write_text(
        "open(p)\n"
        "open(p, 'w')\n"
        "p.open()\n"
        "p.open('a')\n"
        "p.read_text()\n"
        "p.write_text(body)\n"
        "tempfile.NamedTemporaryFile('w')\n"
        "open(p, 'rb')\n"
        "p.open('wb')\n"
        "open(p, encoding='utf-8')\n"
        "p.read_text(encoding='utf-8')\n"
        "tempfile.NamedTemporaryFile()\n"
        "fitz.open(p)\n",
        encoding="utf-8",
    )

    offenders = find_text_io_without_encoding([tmp_path])

    assert sorted(int(entry.rsplit(":", 1)[1].split()[0]) for entry in offenders) == list(
        range(1, 8)
    )
