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
import signal
import socket
import stat
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import httpx
import uvicorn

from ai_engine.adapters.persistence.cost_ledger import build_cost_ledger
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.rate_budget import build_rate_budget
from ai_engine.adapters.persistence.usage_store import build_usage_sink
from ai_engine.adapters.persistence.verdict_store import build_verdict_store
from ai_engine.api.admission import AdmissionGate
from ai_engine.api.app import create_app
from ai_engine.application.worker_loop import WorkerLoop
from ai_engine.config.settings import Settings
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind, JobState
from ai_engine.domain.errors import ErrorCode, FailureReason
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


RESTARTING = FailureReason(ErrorCode.ENGINE_RESTARTING, "engine stopped before the job finished")


@dataclass(frozen=True)
class DrainReport:
    """What a stop left behind: jobs failed as ENGINE_RESTARTING, and jobs not told."""

    failed_restarting: int
    undelivered: int


def install_stop_handlers(stop: Callable[[], None]) -> list[str]:
    """Make SIGTERM and SIGINT, or on Windows SIGINT and SIGBREAK, call ``stop``.

    Call it from inside the running event loop. Returns the names of the signals handled.
    WinSW stops a service with Ctrl+C, which arrives as SIGINT.
    """
    loop = asyncio.get_running_loop()
    handled: list[str] = []
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop)
            handled.append(sig.name)
        return handled
    except (NotImplementedError, RuntimeError):
        pass  # Windows: the event loop cannot own signals

    def on_signal(signum: int, frame: object) -> None:
        if loop.is_closed():
            signal.default_int_handler(signum, frame)  # nothing left to drain: as before
            return
        # Runs between bytecodes of the main thread, so hand over rather than act here.
        loop.call_soon_threadsafe(stop)

    for name in ("SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, on_signal)
            if name not in handled:
                handled.append(name)
    return handled


async def fail_unfinished(store: InMemoryJobStore, reason: FailureReason) -> int:
    """Fail every unfinished job that has not reported yet. Returns how many it failed.

    A job that already has a terminal callback keeps it: the flush sends that one, and a
    second, contradictory report must never follow. Call it only once nothing else can
    report for these jobs (no worker holds a claim on them).
    """
    failed = 0
    for job in await store.open_jobs():
        if await store.terminal_callback(job.job_id) is not None:
            continue
        await store.enqueue_callback(
            CallbackEnvelope(job_id=job.job_id, kind=CallbackKind.JOB_FAILED, reason=reason)
        )
        await store.set_job_state(job.job_id, JobState.FAILED, reason=reason)
        log.warning("stateless.job_failed", job_id=str(job.job_id), error_code=reason.code.value)
        failed += 1
    return failed


async def _release_claims(store: InMemoryJobStore) -> None:
    """Take every running job away from the worker holding it.

    Its runner can then publish nothing: the store refuses a callback or a state change
    from a claim it no longer honours (``LeaseLost``). Cancelling a worker alone is not
    enough, because the job runners turn a ``CancelledError`` into a report of their own.
    """
    for job in await store.open_jobs():
        if job.state is JobState.RUNNING and job.claimed_by is not None:
            # Deferring by zero is how the store releases a claim.
            await store.set_job_state(job.job_id, JobState.RUNNING, defer_seconds=0)


async def _cancel_and_wait(tasks: Iterable[asyncio.Task], *, grace: float = 5.0) -> None:
    """Cancel the tasks and wait for them, repeating the cancel for up to ``grace`` seconds.

    A task that swallows every cancel is left behind and logged, not waited on forever.
    """
    pending = set(tasks)
    deadline = monotonic() + grace
    while pending:
        for task in pending:
            task.cancel()
        _, pending = await asyncio.wait(pending, timeout=min(1.0, deadline - monotonic()))
        if monotonic() >= deadline:
            break
    if pending:
        log.error("stateless.task_left_running", tasks=len(pending))


def exit_if_threads_linger(seconds: float = 5.0, *, code: int = 0) -> threading.Timer:
    """End the process with ``code`` unless it has ended within ``seconds``.

    The event loop waits for its threads on the way out, and a provider call that ignores
    cancellation could hold it for good. The drain has reported every job by then, so
    nothing is lost. Cancel the returned timer once the loop has closed.
    """

    def force_exit() -> None:
        log.error("stateless.forced_exit", after_seconds=seconds, exit_code=code)
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        os._exit(code)

    timer = threading.Timer(seconds, force_exit)
    timer.daemon = True
    timer.start()
    return timer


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
        # One cost ledger for the API (GET /api/costs) and the workers (append, limit).
        self.cost_ledger = build_cost_ledger(settings)
        self.cost_ledger.load()
        self.app = create_app(
            settings=settings,
            store=self.store,
            metrics=metrics,
            budget=budget,
            usage=usage,
            verdicts=verdicts,
            cost_ledger=self.cost_ledger,
        )
        self.context = build_worker(
            settings=settings,
            store=self.store,
            metrics=metrics,
            http_client=http_client,
            budget=budget,
            usage_sink=usage,
            verdict_store=verdicts,
            cost_ledger=self.cost_ledger,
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
        self.drain_report: DrainReport | None = None

    def stop(self) -> None:
        """Ask :meth:`run` to return. Idempotent."""
        self._stopping.set()

    async def run(self, *, sockets: list[socket.socket] | None = None) -> None:
        """Serve, work, deliver and keep house until :meth:`stop`.

        Listens on ``sockets``, or else on the configured host and port.
        """
        tls: dict[str, str] = {}
        if self.settings.ai_engine_tls_certfile and self.settings.ai_engine_tls_keyfile:
            tls = {
                "ssl_certfile": str(self.settings.ai_engine_tls_certfile),
                "ssl_keyfile": str(self.settings.ai_engine_tls_keyfile),
            }
        server = _Server(
            uvicorn.Config(
                self.app,
                host=self.settings.ai_engine_host,
                port=self.settings.ai_engine_port,
                log_config=None,
                access_log=False,
                ws="none",
                **tls,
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
        serving = asyncio.create_task(server.serve(sockets=sockets))
        worker_tasks = [asyncio.create_task(loop.run()) for loop in workers]
        delivering = asyncio.create_task(delivery.run())
        housekeeping = asyncio.create_task(self._housekeeping())
        stopped = asyncio.create_task(self._stopping.wait())
        try:
            # A server or task that ends on its own also ends the run, so nothing limps on.
            await asyncio.wait(
                [stopped, serving, housekeeping, delivering, *worker_tasks],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stopped.cancel()
            drain = asyncio.create_task(
                self._drain(
                    server, serving, workers, worker_tasks, delivery, delivering, housekeeping
                )
            )
            # A second cancel (or a third) must not cut the drain short: the store would
            # then be closed under it, and jobs would go unreported.
            cancelled = False
            while True:
                try:
                    await asyncio.shield(drain)
                    break
                except asyncio.CancelledError:
                    if drain.done():
                        raise
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

    async def _drain(
        self,
        server: uvicorn.Server,
        serving: asyncio.Task[None],
        workers: list[WorkerLoop],
        worker_tasks: list[asyncio.Task],
        delivery: WorkerLoop,
        delivering: asyncio.Task,
        housekeeping: asyncio.Task[None],
    ) -> None:
        """Stop without losing a job: each accepted job gets exactly one terminal callback.

        1. Refuse new jobs (503). 2. Let the running jobs finish for up to
        ``stateless_drain_seconds`` while the delivery loop sends, then take the rest away
        from their workers and cancel them. 3. Fail every unfinished job that has not
        reported as ENGINE_RESTARTING. 4. Stop the delivery loop, so that 5. the flush is
        the only sender, for up to ``stateless_flush_seconds``. 6. Report. 7. Stop the
        server. A step that fails does not skip the later ones; the first error, a task's
        before a step's, is raised at the end.
        """
        settings = self.settings
        errors: list[BaseException] = []
        failed = 0
        self.gate.draining = True
        log.info(
            "stateless.draining",
            drain_seconds=settings.stateless_drain_seconds,
            flush_seconds=settings.stateless_flush_seconds,
        )
        running: set[asyncio.Task] = set(worker_tasks)
        try:
            try:
                try:
                    for loop in workers:
                        loop.request_stop()
                    if worker_tasks:
                        _, running = await asyncio.wait(
                            worker_tasks, timeout=settings.stateless_drain_seconds
                        )
                    if running:
                        log.warning("stateless.drain_window_passed", workers_busy=len(running))
                        await _release_claims(self.store)
                finally:
                    # Even after an error above: no worker may run on into the flush.
                    if running:
                        await _cancel_and_wait(running)
                    housekeeping.cancel()  # nothing may be forgotten or removed mid-drain
                    await asyncio.wait([housekeeping])
                # Only now, with no worker left to report: a job finishing at this moment
                # cannot get both its own callback and this one.
                failed += await fail_unfinished(self.store, RESTARTING)
            except Exception as exc:
                errors.append(exc)
            deadline = monotonic() + settings.stateless_flush_seconds
            try:
                delivery.request_stop()
                _, busy = await asyncio.wait([delivering], timeout=max(0.0, deadline - monotonic()))
                if busy:
                    await _cancel_and_wait(busy)
                failed += await self._flush(deadline)
            except Exception as exc:
                errors.append(exc)
            try:
                undelivered = sorted(
                    {
                        str(r.envelope.job_id)
                        for r in await self.store.outbox_records()
                        if not r.closed
                    }
                )
                self.drain_report = DrainReport(failed, len(undelivered))
                log.info(
                    "stateless.drained", failed_restarting=failed, undelivered=len(undelivered)
                )
                if undelivered:
                    # Ids only: the Backend must be told about these by hand.
                    log.error("stateless.undelivered", job_ids=undelivered)
            except Exception as exc:
                errors.append(exc)
        finally:
            server.should_exit = True
            await asyncio.wait([serving])
        ended = [*worker_tasks, delivering, serving]
        if not housekeeping.cancelled():
            ended.append(housekeeping)  # it ended by itself: raise what ended it
        # A task left running after its cancels (logged above) has no outcome yet.
        finished = [task for task in ended if task.done() and not task.cancelled()]
        errors[:0] = [exc for task in finished if (exc := task.exception()) is not None]
        for extra in errors[1:]:
            log.error("stateless.drain_error", exc_info=extra)
        if errors:
            raise errors[0]

    async def _flush(self, deadline: float) -> int:
        """Send what is left until nothing is, or until ``deadline``. Returns jobs failed.

        Each round fails again any job stored since the last one (a POST admitted just
        before the drain began), skips the callbacks' backoff and drains.
        """
        failed = 0
        max_attempts = self.settings.callback_max_attempts
        while True:
            failed += await fail_unfinished(self.store, RESTARTING)
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            await self.store.expedite_callbacks()
            try:
                async with asyncio.timeout(remaining):
                    await self.context.drainer.drain()
            except TimeoutError:
                failed += await fail_unfinished(self.store, RESTARTING)
                break
            active, parked = await self.store.callback_counts(max_attempts)
            if active == parked:
                break
            await asyncio.sleep(max(0.0, min(2.0, deadline - monotonic())))
        return failed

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
        await asyncio.to_thread(self.cost_ledger.maintain)  # expired files, once a day
        self._metrics.set(JOBS_QUEUED, await self.store.queued_count())
        self._metrics.set(JOBS_RETAINED, await self.store.retained_jobs())
