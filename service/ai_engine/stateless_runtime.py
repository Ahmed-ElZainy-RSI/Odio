"""The stateless role: the API, the worker loops and callback delivery in one process.

Everything shares one :class:`InMemoryJobStore`, so nothing survives the process. The
Backend stays the system of record, and every start wipes the working files.

Not to be confused with ``ai_engine.stateless``, the prototype of a synchronous API.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import stat
from pathlib import Path

import httpx
import uvicorn

from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.rate_budget import build_rate_budget
from ai_engine.adapters.persistence.usage_store import build_usage_sink
from ai_engine.adapters.persistence.verdict_store import build_verdict_store
from ai_engine.api.admission import AdmissionGate
from ai_engine.api.app import create_app
from ai_engine.application.worker_loop import WorkerLoop
from ai_engine.config.settings import Settings
from ai_engine.observability.logging import get_logger
from ai_engine.observability.metrics import JOBS_QUEUED, JOBS_RETAINED, Metrics
from ai_engine.worker import build_worker

log = get_logger(__name__)


class UnsafeWipeError(ValueError):
    """The folder to be emptied does not look like the engine's own scratch folder."""


def _is_link(path: Path) -> bool:
    """A symlink, or on Windows any reparse point (junctions included). Missing is not one."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def _is_real_dir(path: Path) -> bool:
    return not _is_link(path) and stat.S_ISDIR(os.lstat(path).st_mode)


def _owned_by_me(path: Path) -> bool:
    """Always true on Windows, where access is governed by ACLs."""
    return os.name != "posix" or os.lstat(path).st_uid == os.geteuid()


def wipe_working_dirs(scratch_dir: Path, *, temp_dir: Path | None = None) -> int:
    """Delete what a previous process left behind. Returns the number of entries deleted.

    Only a ``backend-v2`` folder at least two levels below the root is emptied, so a
    mistyped ``SCRATCH_DIR`` cannot wipe a drive. It and its parent must be real folders
    that only this user can write to: the default is under ``/var/tmp``, where another
    user could otherwise plant a link and have the engine empty its target.
    """
    if not (
        scratch_dir.is_absolute()
        and scratch_dir.name == "backend-v2"
        and len(scratch_dir.parts) >= 4
    ):
        raise UnsafeWipeError(f"refusing to empty {scratch_dir}: not a backend-v2 scratch folder")
    # Only the two levels the engine owns: system links above them (macOS /var) are fine.
    levels = (scratch_dir.parent, scratch_dir)

    def refuse_links() -> None:
        if any(_is_link(level) for level in levels):
            raise UnsafeWipeError(f"refusing to empty {scratch_dir}: it or its parent is a link")

    refuse_links()  # before creating anything through one
    for level in levels:
        level.mkdir(mode=0o700, parents=True, exist_ok=True)
    refuse_links()
    for level in levels:
        writable_by_others = os.name == "posix" and os.lstat(level).st_mode & 0o022
        if writable_by_others or not _owned_by_me(level):
            raise UnsafeWipeError(
                f"refusing to empty {scratch_dir}: {level} must belong to this user "
                "and not be group- or world-writable"
            )
    entries = list(scratch_dir.iterdir())
    if temp_dir is not None:
        # Alignment's temporary folders outlive a crash. The temp directory may be shared,
        # so links and other users' folders are left alone.
        entries += [
            path
            for path in temp_dir.glob("ai-engine-align-*")
            if _is_real_dir(path) and _owned_by_me(path)
        ]
    for entry in entries:
        if _is_real_dir(entry):
            shutil.rmtree(entry)
        else:
            entry.unlink()  # a file, or a link: removed itself, never followed
    return len(entries)


class _Server(uvicorn.Server):
    def capture_signals(self) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()  # signals belong to the runtime, not the server


async def _nothing_to_drain() -> None:
    """A worker loop's drain: delivery belongs to the delivery loop alone."""


class StatelessEngine:
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient,
        metrics: Metrics,
        **build_overrides: object,
    ) -> None:
        self.settings = settings
        self.store = InMemoryJobStore(lease_seconds=settings.worker_lease_seconds)
        budget = build_rate_budget(settings=settings, metrics=metrics)
        usage = build_usage_sink(settings=settings)
        verdicts = build_verdict_store(settings=settings)
        self.app = create_app(
            settings=settings,
            store=self.store,
            metrics=metrics,
            budget=budget,
            usage=usage,
            verdicts=verdicts,
        )
        self.context = build_worker(
            settings=settings,
            store=self.store,
            metrics=metrics,
            http_client=http_client,
            budget=budget,
            usage_sink=usage,
            verdict_store=verdicts,
            **build_overrides,  # type: ignore[arg-type]
        )
        self.context.drain_after_job = False
        self.gate = AdmissionGate(
            self.store,
            max_queued=settings.stateless_max_queued,
            retry_after_seconds=settings.stateless_retry_after_seconds,
            metrics=metrics,
        )
        self.app.state.gate = self.gate
        self._usage = usage
        self._verdicts = verdicts
        self._metrics = metrics
        self._stopping = asyncio.Event()

    def stop(self) -> None:
        """Ask :meth:`run` to return. Idempotent."""
        self._stopping.set()

    async def run(self, *, sockets: list[socket.socket] | None = None) -> None:
        """Serve, work, deliver and keep house until :meth:`stop`.

        Listens on ``sockets``, or else on the configured host and port.
        """
        server = _Server(
            uvicorn.Config(
                self.app,
                host=self.settings.ai_engine_host,
                port=self.settings.ai_engine_port,
                log_config=None,
                access_log=False,
                ws="none",
            )
        )
        identity = f"{socket.gethostname()}-{os.getpid()}"
        workers = [
            WorkerLoop(
                store=self.store,
                run_job=self.context.run_job,
                drain=_nothing_to_drain,
                reconcile=None,
                metrics=self._metrics,
                worker_name=f"{identity}-{index}",
            )
            for index in range(self.settings.stateless_workers)
        ]
        # Exactly one loop delivers and reconciles, as with one reconciler per store.
        delivery = self.context.reconcile_loop(
            worker_name=f"{identity}-delivery",
            reconcile_every_ticks=max(1, self.settings.reconcile_interval_seconds),
        )
        loops = [*workers, delivery]
        serving = asyncio.create_task(server.serve(sockets=sockets))
        running = [asyncio.create_task(loop.run()) for loop in loops]
        housekeeping = asyncio.create_task(self._housekeeping())
        stopped = asyncio.create_task(self._stopping.wait())
        try:
            # A server or task that ends on its own also ends the run, so nothing limps on.
            await asyncio.wait(
                [stopped, serving, housekeeping, *running], return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stopped.cancel()
            await self._stop_all(server, serving, loops, running, housekeeping)

    async def _stop_all(
        self,
        server: uvicorn.Server,
        serving: asyncio.Task[None],
        loops: list[WorkerLoop],
        running: list[asyncio.Task],
        housekeeping: asyncio.Task[None],
    ) -> None:
        """Let the workers finish their jobs, then the delivery loop, then stop the server.

        Housekeeping stops just before the server.

        In that order: the delivery loop's last drain has to see the callbacks of the jobs
        the workers were still running. ``loops`` and ``running`` end with the delivery loop.
        """
        *workers, delivery = loops
        for loop in workers:
            loop.request_stop()
        try:
            await asyncio.wait(running[:-1])
            delivery.request_stop()
            await asyncio.gather(*running)
        finally:
            housekeeping.cancel()
            await asyncio.wait([housekeeping])
            server.should_exit = True
            await serving
            if not housekeeping.cancelled():
                housekeeping.result()  # it ended by itself: raise what ended it

    async def _housekeeping(self) -> None:
        """Forget finished jobs and report the gauges, every reconcile interval."""
        while True:
            await asyncio.sleep(max(1, self.settings.reconcile_interval_seconds))
            try:
                await self._keep_house()
            except Exception as exc:
                # As in the worker loops: one bad pass is logged and the next one retries.
                log.error("stateless.housekeeping_failed", exc_info=exc)

    async def _keep_house(self) -> None:
        evicted = await self.store.evict_closed(
            retain_seconds=self.settings.stateless_retain_seconds,
            max_jobs=self.settings.stateless_max_retained_jobs,
            max_attempts=self.settings.callback_max_attempts,
        )
        if evicted.parked:
            # The Backend never acknowledged these, and nothing here remembers them now.
            log.error("stateless.parked_evicted", job_ids=[str(key) for key in evicted.parked])
        # A forgotten job is invisible to reconciliation, so this is its last cleanup.
        assert self.context.uploads is not None  # the stateless role requires V2
        for job_id in evicted:
            await self.context.uploads.discard_local_files(job_id)
        job_ids = [str(job_id) for job_id in evicted]
        await self._usage.forget(job_ids)
        await self._verdicts.forget(job_ids)
        self._metrics.set(JOBS_QUEUED, await self.store.queued_count())
        self._metrics.set(JOBS_RETAINED, await self.store.retained_jobs())
