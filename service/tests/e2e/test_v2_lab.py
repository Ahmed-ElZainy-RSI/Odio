import ast
import subprocess
import sys
from pathlib import Path

import pytest

from devtools.v2_lab.backend import CASES
from devtools.v2_lab.runner import run

SERVICE = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("store", ["sqlite", "memory"])
@pytest.mark.parametrize("case", CASES)
async def test_lab(case, store):
    report = {}
    await run(case, report, store=store)
    if store == "memory" and case == "F12":
        assert report["passed"] is None
        assert report["notApplicable"] == "not applicable: stateless"
    else:
        assert report["passed"]


def test_a_case_that_does_not_apply_does_not_fail_the_command():
    """The Windows updater reads the exit code of this command."""
    done = subprocess.run(
        [sys.executable, "-m", "devtools.v2_lab", "--check", "F12", "--store", "memory"],
        cwd=SERVICE,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "F12 not applicable: stateless" in done.stdout


def test_the_lab_imports_nothing_the_windows_release_leaves_out():
    """The release ships the lab without ``tests``, and installs runtime dependencies only."""
    shipped = {"ai_engine", "fastapi", "starlette", "httpx", "uvicorn", "PIL"}
    imported = set()
    for source in (SERVICE / "devtools" / "v2_lab").rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imported.add(node.module.split(".")[0])
    assert imported - sys.stdlib_module_names - shipped == set()
