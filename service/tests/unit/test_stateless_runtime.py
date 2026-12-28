"""The stateless role's start-up work: wiping leftovers and wiring the entrypoint."""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from ai_engine import main, stateless_runtime
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.config.settings import Settings
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import ArtifactType, CallbackKind, JobState, JobType
from ai_engine.domain.errors import ErrorCode, FailureReason
from ai_engine.domain.job import Job
from ai_engine.stateless_runtime import (
    UnsafeWipeError,
    exit_if_threads_linger,
    fail_unfinished,
    install_stop_handlers,
    wipe_working_dirs,
)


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


def raise_not_implemented(*args: object) -> None:
    raise NotImplementedError


async def test_stop_handlers_fall_back_to_signal_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    running = asyncio.get_running_loop()
    monkeypatch.setattr(running, "add_signal_handler", raise_not_implemented)
    installed: dict = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))
    stopped = asyncio.Event()
    handled = install_stop_handlers(stopped.set)
    assert "SIGINT" in handled
    assert ("SIGBREAK" in handled) == hasattr(signal, "SIGBREAK")
    # Called from the signal machinery, so possibly off the loop: it must not touch it.
    installed[signal.SIGINT](signal.SIGINT, None)
    await asyncio.wait_for(stopped.wait(), 1)


async def test_stop_handlers_prefer_the_loops_own(monkeypatch: pytest.MonkeyPatch) -> None:
    running = asyncio.get_running_loop()
    added: dict = {}
    monkeypatch.setattr(running, "add_signal_handler", lambda sig, cb: added.setdefault(sig, cb))
    monkeypatch.setattr(signal, "signal", raise_not_implemented)
    stop = threading.Event().set
    assert install_stop_handlers(stop) == ["SIGTERM", "SIGINT"]
    assert added == {signal.SIGTERM: stop, signal.SIGINT: stop}


def accepted_job() -> Job:
    return Job(
        job_id=uuid4(),
        job_type=JobType.PAGES_IMG_AND_TEXT_EXTRACTION,
        file_id="source",
        folder_id="",
        path_prefix="",
        source_download_url="https://storage.example.com/source",
        payload_hash="hash",
    )


async def two_open_jobs(store: InMemoryJobStore) -> tuple[UUID, UUID]:
    """A QUEUED job, and a RUNNING one whose page has already reported."""
    running, queued = accepted_job(), accepted_job()
    await store.accept(running)
    await store.claim_job("worker")
    await store.accept(queued)
    await store.enqueue_callback(
        CallbackEnvelope(
            job_id=running.job_id,
            kind=CallbackKind.PAGE_COMPLETED,
            page_number=1,
            artifacts=((ArtifactType.TEXT, "text"),),
            image_input=True,
        )
    )
    return queued.job_id, running.job_id


RESTARTING = FailureReason(ErrorCode.ENGINE_RESTARTING, "engine stopped before the job finished")


async def test_fail_unfinished_skips_jobs_that_already_reported() -> None:
    store = InMemoryJobStore()
    queued, running = await two_open_jobs(store)
    assert await fail_unfinished(store, RESTARTING) == 1
    rows = await store.outbox_records()
    assert [(row.envelope.job_id, row.envelope.kind) for row in rows] == [
        (running, CallbackKind.PAGE_COMPLETED),
        (queued, CallbackKind.JOB_FAILED),
    ]
    assert rows[1].envelope.reason == RESTARTING
    failed = await store.get(queued)
    assert failed is not None and failed.state is JobState.FAILED
    assert failed.failure_code is ErrorCode.ENGINE_RESTARTING
    assert await fail_unfinished(store, RESTARTING) == 0  # a second pass adds nothing


async def test_open_jobs_are_the_unfinished_ones() -> None:
    store = InMemoryJobStore()
    queued, running = await two_open_jobs(store)
    assert {job.job_id for job in await store.open_jobs()} == {queued, running}
    await store.set_job_state(running, JobState.COMPLETED)
    assert [job.job_id for job in await store.open_jobs()] == [queued]


async def test_expedite_callbacks_skips_parked_and_closed_rows() -> None:
    store = InMemoryJobStore()
    job_ids = [accepted_job() for _ in range(3)]
    rows = []
    for job in job_ids:
        await store.accept(job)
        rows.append(
            await store.enqueue_callback(
                CallbackEnvelope(job_id=job.job_id, kind=CallbackKind.JOB_FAILED, reason=RESTARTING)
            )
        )
    waiting, parked, delivered = rows
    await store.mark_callback_failed(waiting.id, "HTTP_503")
    await store.mark_callback_failed(parked.id, "HTTP_400", park_at=10)
    await store.mark_callback_delivered(delivered.id)
    later = datetime.now(UTC) + timedelta(seconds=1)
    assert waiting.next_attempt_at is not None and waiting.next_attempt_at > later
    assert await store.pending_callbacks() == []
    assert await store.expedite_callbacks() == 1
    assert [row.id for row in await store.pending_callbacks()] == [waiting.id]


@pytest.mark.parametrize(
    "field,bad", [("stateless_drain_seconds", 601), ("stateless_flush_seconds", -1)]
)
def test_drain_settings_are_bounded(field: str, bad: int) -> None:
    defaults = Settings()
    assert (defaults.stateless_drain_seconds, defaults.stateless_flush_seconds) == (120, 30)
    with pytest.raises(ValidationError):
        Settings(**{field: bad})


def test_lingering_threads_force_the_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    exits: list[int] = []
    done = threading.Event()

    def fake_exit(code: int) -> None:
        exits.append(code)
        done.set()

    monkeypatch.setattr(os, "_exit", fake_exit)
    exit_if_threads_linger(0.01)
    assert done.wait(5)
    assert exits == [0]


def test_a_prompt_exit_cancels_the_forced_one(monkeypatch: pytest.MonkeyPatch) -> None:
    exits: list[int] = []
    monkeypatch.setattr(os, "_exit", exits.append)
    watchdog = exit_if_threads_linger(0.2)
    watchdog.cancel()
    watchdog.join(1)
    assert exits == []
