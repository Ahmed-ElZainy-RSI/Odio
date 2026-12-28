"""The stateless role's start-up work: wiping leftovers and wiring the entrypoint."""

from __future__ import annotations

import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from ai_engine import main, stateless_runtime
from ai_engine.config.settings import Settings
from ai_engine.stateless_runtime import UnsafeWipeError, wipe_working_dirs


def test_startup_wipes_leftover_working_files(tmp_path: Path) -> None:
    scratch = tmp_path / "state" / "scratch" / "backend-v2"
    ticket = scratch / "pending-v2" / str(uuid4()) / "ticket.json"
    ticket.parent.mkdir(parents=True)
    ticket.write_text("{}", encoding="utf-8")
    (scratch / "page.png").write_bytes(b"x")
    align = tmp_path / "tmp" / "ai-engine-align-x"
    align.mkdir(parents=True)
    unrelated = tmp_path / "tmp" / "someone-else"
    unrelated.mkdir()
    assert wipe_working_dirs(scratch, temp_dir=tmp_path / "tmp") == 3
    assert scratch.is_dir() and list(scratch.iterdir()) == []
    assert not align.exists() and unrelated.exists()


def test_wipe_creates_a_missing_scratch_folder(tmp_path: Path) -> None:
    scratch = tmp_path / "state" / "scratch" / "backend-v2"
    assert wipe_working_dirs(scratch) == 0
    assert scratch.is_dir()


@pytest.mark.parametrize("bad", ["relative/backend-v2", "/backend-v2", "{tmp}/a/b/scratch"])
def test_wipe_refuses_a_suspicious_path(bad: str, tmp_path: Path) -> None:
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(Path(bad.format(tmp=tmp_path)))


def test_main_dispatches_the_stateless_role_which_wipes_then_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        ai_engine_role="stateless",
        job_store="memory",
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ai_engine_log_level="WARNING",
        scratch_dir=tmp_path / "state" / "scratch",
    )
    settings.scratch_dir.mkdir(parents=True)
    leftover = settings.scratch_dir / "page.png"
    leftover.write_bytes(b"x")
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "assert_no_dotenv_on_disk", lambda: None)
    # Never let a test wipe alignment folders in the machine's real temp directory.
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ran: list[bool] = []

    async def fake_run(self: object, **kwargs: object) -> None:
        ran.append(leftover.exists())

    monkeypatch.setattr(stateless_runtime.StatelessEngine, "run", fake_run)
    main.main()
    assert ran == [False]
