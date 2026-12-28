"""The stateless role's start-up work: wiping leftovers and wiring the entrypoint."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from ai_engine import main, stateless_runtime
from ai_engine.config.settings import Settings
from ai_engine.stateless_runtime import UnsafeWipeError, wipe_working_dirs


@pytest.fixture(autouse=True)
def private_umask() -> Iterator[None]:
    """The wipe refuses group-writable folders, which a umask of 002 would create."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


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


posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and modes")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")


def symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:  # pragma: no cover - Windows without the symlink privilege
        pytest.skip(f"cannot create symlinks here: {exc}")


def sentinel_in(folder: Path) -> Path:
    folder.mkdir(parents=True)
    sentinel = folder / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    return sentinel


def test_wipe_refuses_a_symlinked_scratch_dir(tmp_path: Path) -> None:
    sentinel = sentinel_in(tmp_path / "victim")
    scratch = tmp_path / "ai-engine" / "backend-v2"
    scratch.parent.mkdir()
    symlink(scratch, sentinel.parent)
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(scratch)
    assert sentinel.exists()


def test_wipe_refuses_a_symlinked_parent(tmp_path: Path) -> None:
    sentinel = sentinel_in(tmp_path / "victim" / "backend-v2")
    symlink(tmp_path / "ai-engine", tmp_path / "victim")
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(tmp_path / "ai-engine" / "backend-v2")
    assert sentinel.exists()


@posix_only
@pytest.mark.parametrize(("level", "mode"), [("parent", 0o777), ("scratch", 0o720)])
def test_wipe_refuses_a_world_writable_parent(tmp_path: Path, level: str, mode: int) -> None:
    scratch = tmp_path / "ai-engine" / "backend-v2"
    sentinel = sentinel_in(scratch)
    (scratch.parent if level == "parent" else scratch).chmod(mode)
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(scratch)
    assert sentinel.exists()


def test_wipe_refuses_folders_owned_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = sentinel_in(tmp_path / "ai-engine" / "backend-v2")
    monkeypatch.setattr(stateless_runtime, "_owned_by_me", lambda path: False)
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(sentinel.parent)
    assert sentinel.exists()


def test_wipe_leaves_another_users_alignment_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = sentinel_in(tmp_path / "tmp" / "ai-engine-align-theirs")
    monkeypatch.setattr(stateless_runtime, "_owned_by_me", lambda path: path != sentinel.parent)
    assert wipe_working_dirs(tmp_path / "ai-engine" / "backend-v2", temp_dir=tmp_path / "tmp") == 0
    assert sentinel.exists()


@posix_only
def test_wipe_creates_scratch_private(tmp_path: Path) -> None:
    scratch = tmp_path / "ai-engine" / "backend-v2"
    wipe_working_dirs(scratch)
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert stat.S_IMODE(scratch.parent.stat().st_mode) == 0o700


def test_wipe_does_not_follow_a_symlinked_alignment_folder(tmp_path: Path) -> None:
    sentinel = sentinel_in(tmp_path / "victim")
    (tmp_path / "tmp").mkdir()
    symlink(tmp_path / "tmp" / "ai-engine-align-x", sentinel.parent)
    wipe_working_dirs(tmp_path / "ai-engine" / "backend-v2", temp_dir=tmp_path / "tmp")
    assert sentinel.exists()


@windows_only
def test_wipe_does_not_follow_junctions(tmp_path: Path) -> None:
    import _winapi

    sentinel = sentinel_in(tmp_path / "victim")
    scratch = tmp_path / "ai-engine" / "backend-v2"
    scratch.parent.mkdir()
    _winapi.CreateJunction(str(sentinel.parent), str(scratch))
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(scratch)
    os.rmdir(scratch)  # removes the junction, not its target
    scratch.mkdir()
    (tmp_path / "tmp").mkdir()
    _winapi.CreateJunction(str(sentinel.parent), str(scratch / "inside"))
    _winapi.CreateJunction(str(sentinel.parent), str(tmp_path / "tmp" / "ai-engine-align-x"))
    wipe_working_dirs(scratch, temp_dir=tmp_path / "tmp")
    assert list(scratch.iterdir()) == []
    assert sentinel.exists()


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
