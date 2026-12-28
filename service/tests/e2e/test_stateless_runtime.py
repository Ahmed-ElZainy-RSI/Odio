"""One process: the real API over a real socket, the workers and the delivery loop."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from ai_engine import stateless_runtime
from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.api.app import create_app
from ai_engine.config.settings import Settings
from ai_engine.domain.evidence import Evidence
from ai_engine.domain.usage import UsageRecord
from ai_engine.observability.metrics import Metrics
from ai_engine.stateless_runtime import DrainReport, StatelessEngine, wipe_working_dirs
from tests.deploy.conftest import KIT_DIR  # puts the Windows kit on sys.path
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.test_job_b_end_to_end import ARABIC_TEXT, perfect_transcriber
from tests.e2e.v2_fakes import FakeBackend, Ocr, headers


def stateless_settings(tmp_path: Path, **overrides: object) -> Settings:
    config = make_settings(tmp_path).model_dump()
    config.update(
        ai_engine_role="stateless",
        job_store="memory",
        stateless_workers=2,
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
    )
    config.update(overrides)
    return Settings(**config)


async def until(condition: Callable[[], object], seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def serving(
    tmp_path: Path, backend: Callable, ocr: Ocr | None = None, **overrides: object
) -> AsyncIterator[tuple]:
    """The engine on an ephemeral loopback socket, stopped and awaited on the way out."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        engine = StatelessEngine(
            stateless_settings(tmp_path, **overrides),
            http_client=client,
            metrics=Metrics(),
            ocr=ocr or Ocr(),
            tts=SyntheticTts(),
            transcriber=perfect_transcriber(ARABIC_TEXT),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()  # a request sent before the server is up then waits, not refused
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            task = asyncio.create_task(engine.run(sockets=[sock]))
            try:
                async with httpx.AsyncClient(base_url=url, trust_env=False) as api:
                    yield engine, api, task
            finally:
                engine.stop()
                await asyncio.wait_for(task, 5)


async def test_engine_serves_https_with_its_own_certificate(tmp_path: Path) -> None:
    import make_cert
    import probe_signed

    assert (KIT_DIR / "make_cert.py").is_file()
    cert = make_cert.make_certificate(tmp_path / "tls", names=["localhost"], ips=["127.0.0.1"])
    backend = FakeBackend()
    settings = stateless_settings(
        tmp_path,
        ai_engine_tls_certfile=cert.cert_path,
        ai_engine_tls_keyfile=cert.key_path,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        engine = StatelessEngine(
            settings,
            http_client=client,
            metrics=Metrics(),
            ocr=Ocr(),
            tts=SyntheticTts(),
            transcriber=perfect_transcriber(ARABIC_TEXT),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            task = asyncio.create_task(engine.run(sockets=[sock]))
            try:
                verify = ssl.create_default_context(cafile=cert.cert_path)
                async with httpx.AsyncClient(
                    base_url=f"https://localhost:{port}", verify=verify, trust_env=False
                ) as api:
                    assert (await submit(api, str(uuid4()))).status_code == 202
                    assert (await api.get("/ready")).status_code in (200, 503)
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5
                ) as plain:
                    with pytest.raises(httpx.TransportError):
                        await plain.get("/health")

                def run_probe() -> list:
                    with httpx.Client(
                        base_url=f"https://127.0.0.1:{port}", verify=verify, trust_env=False
                    ) as sync:
                        return probe_signed.probe(sync, "in")

                results = await asyncio.to_thread(run_probe)
                assert probe_signed.passed(results), results
            finally:
                engine.stop()
                await asyncio.wait_for(task, 5)


async def test_ops_paths_answer_loopback_only(tmp_path: Path) -> None:
    store = InMemoryJobStore()

    async def get(settings: Settings, client: str, path: str, **headers: str) -> int:
        app = create_app(settings=settings, store=store, metrics=Metrics())
        transport = httpx.ASGITransport(app=app, client=(client, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://engine") as api:
            return (await api.get(path, headers=headers)).status_code

    stateless = stateless_settings(tmp_path)
    for path in ("/metrics", "/health", "/docs", "/ops/budget"):
        assert await get(stateless, "10.0.0.5", path) == 404, path
    assert await get(stateless, "127.0.0.1", "/metrics") == 200
    # a Host header cannot make /metrics look like /api/ (request.url is built from it)
    assert await get(stateless, "10.0.0.5", "/metrics", Host="x/api/?") == 404
    assert await get(stateless, "::1", "/health") == 200
    # /api/ is for the network: it answers (here: unsigned, so 401), never a blanket 404
    assert await get(stateless, "10.0.0.5", f"/api/jobs/{uuid4()}/history") == 401
    # other roles are unchanged
    api_role = make_settings(tmp_path)
    assert await get(api_role, "10.0.0.5", "/metrics") == 200


async def submit(api: httpx.AsyncClient, job_id: str) -> httpx.Response:
    raw = json.dumps(
        {
            "jobId": job_id,
            "fileId": "source",
            "sourceDownloadUrl": BACKEND + "/source",
            "jobType": "PAGE_TEXT_EXTRACTION",
        }
    ).encode()
    return await api.post(
        "/api/jobs", content=raw, headers=headers(b"in", "POST", "/api/jobs", raw)
    )


async def post_page(api: httpx.AsyncClient) -> str:
    job_id = str(uuid4())
    accepted = await submit(api, job_id)
    assert accepted.status_code == 202
    return job_id


async def test_one_process_accepts_and_completes_a_v2_job(tmp_path: Path) -> None:
    backend = FakeBackend()
    async with serving(tmp_path, backend) as (engine, api, task):
        job_id = await post_page(api)
        await until(lambda: backend.patches)
        assert [patch[:2] for patch in backend.patches] == [(job_id, "completed")]
        exposition = (await api.get("/metrics")).text
        assert "ai_engine_jobs_accepted_total" in exposition
        assert "ai_engine_outbox_pending" in exposition
        assert engine.app.state.store is engine.store is engine.context.store
        assert engine.app.state.usage is engine.context.usage
        assert engine.app.state.verdicts is engine.context.verdicts
        assert engine.app.state.budget is engine.context.budget
        engine.stop()
        engine.stop()
        await asyncio.wait_for(task, 5)


async def test_a_slow_callback_is_sent_by_one_loop_only(tmp_path: Path) -> None:
    """The delivery loop ticks every second; a worker must not send the same row meanwhile."""
    fake = FakeBackend()
    attempts: list[str] = []

    async def backend(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            attempts.append(request.url.path)
            await asyncio.sleep(1.5)
        return fake(request)

    async with serving(tmp_path, backend) as (engine, api, _):
        await post_page(api)
        await until(lambda: fake.patches)
        await asyncio.sleep(1.5)  # outlast any second sender that started before the first ack
        assert len(attempts) == 1
        assert await engine.store.pending_callbacks() == []


class BlockedOcr(Ocr):
    """Holds every page until released, so a job can be caught in flight."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def extract_page(self, **kwargs):
        result = super().extract_page(**kwargs)
        assert self.release.wait(30), "the test never released the OCR"
        return result


async def test_stop_delivers_the_callback_of_a_job_still_running(tmp_path: Path) -> None:
    backend = FakeBackend()
    ocr = BlockedOcr()
    async with serving(tmp_path, backend, ocr) as (engine, api, task):
        try:
            job_id = await post_page(api)
            await until(lambda: ocr.calls)
            engine.stop()
            # Longer than a loop's one-second idle sleep: a delivery loop told to stop at
            # the same moment as the workers would be gone by now.
            await asyncio.sleep(2.5)
            assert not task.done()
        finally:
            ocr.release.set()
        await asyncio.wait_for(task, 10)
        assert [patch[:2] for patch in backend.patches] == [(job_id, "completed")]


async def test_housekeeping_forgets_finished_jobs_and_reports_the_gauges(tmp_path: Path) -> None:
    backend = FakeBackend()
    async with serving(tmp_path, backend, reconcile_interval_seconds=1) as (engine, api, _):
        assert engine.app.state.gate is engine.gate
        job_id = await post_page(api)
        await until(lambda: backend.patches)
        await engine.context.usage.write(
            [UsageRecord(provider="p", model="m", operation="ocr")], job_id=job_id, tier=None
        )
        evidence = Evidence("t1", "a", "b", False, "REVIEW", "ensemble", "rule", "rule")
        await engine.context.verdicts.replace_page(job_id=job_id, page=1, evidence=[evidence])
        assert await engine.store.retained_jobs() == 1  # the default window is a day

        engine.settings.stateless_retain_seconds = 0
        async with asyncio.timeout(10):
            while await engine.context.usage.records() or await engine.store.retained_jobs():
                await asyncio.sleep(0.05)
        assert await engine.context.verdicts.for_job(job_id) == []
        await until(lambda: "ai_engine_jobs_retained 0.0" in engine_metrics(engine))
        assert "ai_engine_jobs_queued 0.0" in engine_metrics(engine)


async def test_a_failed_housekeeping_pass_is_retried(tmp_path: Path) -> None:
    async with serving(tmp_path, FakeBackend(), reconcile_interval_seconds=1) as (engine, _, task):
        calls: list[int] = []

        async def broken(**kwargs: object) -> list:
            calls.append(1)
            raise RuntimeError("boom")

        engine.store.evict_closed = broken
        await until(lambda: len(calls) >= 2)
        assert not task.done()


@pytest.mark.parametrize("status", [200, 400], ids=["delivered", "parked"])
async def test_housekeeping_removes_an_evicted_jobs_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    fake = FakeBackend()
    logged: list[tuple] = []
    monkeypatch.setattr(
        stateless_runtime.log, "error", lambda event, **fields: logged.append((event, fields))
    )

    def backend(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and status != 200:
            fake(request)
            return httpx.Response(status)  # rejected for good: the callback is parked
        return fake(request)

    async def nothing(*_: object) -> None:
        """Delivery and reconciliation also remove files; only eviction may here."""

    async with serving(tmp_path, backend, reconcile_interval_seconds=1) as (engine, api, _):
        uploads = engine.context.uploads
        monkeypatch.setattr(uploads, "release_local_files", nothing)
        monkeypatch.setattr(uploads, "reconcile_local_files", nothing)
        job_id = await post_page(api)
        await until(lambda: fake.patches)
        async with asyncio.timeout(10):
            while await engine.store.pending_callbacks():
                await asyncio.sleep(0.05)
        # The V2 adapter's layout, left behind as if removal had failed at delivery.
        scratch = engine.settings.scratch_dir
        spool = scratch / "pending-v2" / job_id
        spool.mkdir(parents=True, exist_ok=True)
        (spool / "progress.json").write_text("{}", encoding="utf-8")
        (scratch / job_id).mkdir(exist_ok=True)
        (scratch / job_id / "source.bin").write_bytes(b"x")

        engine.settings.stateless_retain_seconds = 0
        async with asyncio.timeout(10):
            while await engine.store.retained_jobs() or spool.exists():
                await asyncio.sleep(0.05)
        await until(lambda: not (scratch / job_id).exists())

    parked = [fields for event, fields in logged if event == "stateless.parked_evicted"]
    assert parked == ([] if status == 200 else [{"job_ids": [job_id]}])


def reports(backend: FakeBackend) -> dict[str, list[tuple[str, str]]]:
    """Each job's terminal PATCHes, in order, as (suffix, reason)."""
    sent: dict[str, list[tuple[str, str]]] = {}
    for job_id, suffix, body in backend.patches:
        sent.setdefault(job_id, []).append((suffix, body.get("reason", "")))
    return sent


def restarting(reason: str) -> bool:
    return reason.startswith("ENGINE_RESTARTING: ")


async def test_drain_finishes_running_jobs_and_fails_queued_ones(tmp_path: Path) -> None:
    backend = FakeBackend()
    ocr = BlockedOcr()
    async with serving(tmp_path, backend, ocr, stateless_workers=1) as (engine, api, task):
        try:
            first, second, third = [await post_page(api) for _ in range(3)]
            await until(lambda: ocr.calls)
            engine.stop()
            await until(lambda: engine.gate.draining)
            refused = await submit(api, str(uuid4()))
            assert refused.status_code == 503
            assert refused.headers["Retry-After"] == "30"
            assert (await submit(api, first)).status_code == 202  # a repeat keeps its 202
            assert not task.done()
        finally:
            ocr.release.set()
        await asyncio.wait_for(task, 10)
    sent = reports(backend)
    assert set(sent) == {first, second, third}
    assert [suffix for suffix, _ in sent[first]] == ["completed"]
    for queued in (second, third):
        assert len(sent[queued]) == 1
        suffix, reason = sent[queued][0]
        assert suffix == "failed" and restarting(reason)
    assert engine.drain_report == DrainReport(failed_restarting=2, undelivered=0)


async def test_drain_fails_a_job_that_outlives_the_window(tmp_path: Path) -> None:
    backend = FakeBackend()
    ocr = BlockedOcr()
    settings = {"stateless_workers": 1, "stateless_drain_seconds": 0, "stateless_flush_seconds": 5}
    try:
        async with serving(tmp_path, backend, ocr, **settings) as (engine, api, task):
            job_id = await post_page(api)
            await until(lambda: ocr.calls)
            started = time.monotonic()
            engine.stop()
            await asyncio.wait_for(task, 5 + 2)
            assert time.monotonic() - started < 5 + 2
            assert [(s, restarting(r)) for s, r in reports(backend)[job_id]] == [("failed", True)]
            assert engine.drain_report == DrainReport(failed_restarting=1, undelivered=0)
            assert [row.envelope.kind.value for row in await engine.store.outbox_records()] == [
                "job_failed"
            ]
    finally:
        ocr.release.set()
    # The OCR thread now returns, but its job was cancelled: nothing more may be reported.
    await asyncio.sleep(0.5)
    assert len(backend.patches) == 1


async def test_undelivered_callbacks_are_reported_by_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[tuple] = []
    monkeypatch.setattr(
        stateless_runtime.log, "error", lambda event, **fields: logged.append((event, fields))
    )
    fake = FakeBackend()

    def backend(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            return httpx.Response(503)  # down for the whole stop
        return fake(request)

    ocr = BlockedOcr()
    overrides = {
        "stateless_workers": 1,
        "stateless_drain_seconds": 0,
        "stateless_flush_seconds": 1,
    }
    try:
        async with serving(tmp_path, backend, ocr, **overrides) as (engine, api, task):
            await post_page(api)
            await until(lambda: ocr.calls)
            queued = await post_page(api)
            engine.stop()
            await asyncio.wait_for(task, 1 + 5)
    finally:
        ocr.release.set()
    assert engine.drain_report == DrainReport(failed_restarting=2, undelivered=2)
    undelivered = [fields for event, fields in logged if event == "stateless.undelivered"]
    assert len(undelivered) == 1 and queued in undelivered[0]["job_ids"]
    assert len(undelivered[0]["job_ids"]) == 2
    assert BACKEND not in repr(logged)  # ids only, never the URLs


class Boom(BaseException):
    """Escapes WorkerLoop's own error handling, so the worker task itself fails."""


async def test_a_worker_that_raises_still_lets_the_drain_finish(tmp_path: Path) -> None:
    backend = FakeBackend()
    started, release = asyncio.Event(), asyncio.Event()

    async def run_job(job: object) -> None:
        started.set()
        await release.wait()
        raise Boom("worker broke mid-drain")

    stopped_serving = False
    # The fixture re-raises the run's error on the way out, so everything is checked after.
    with pytest.raises(Boom):
        async with serving(tmp_path, backend, stateless_workers=1) as (engine, api, task):
            engine.context.run_job = run_job  # type: ignore[method-assign]
            running = await post_page(api)
            await asyncio.wait_for(started.wait(), 10)
            queued = await post_page(api)
            engine.stop()
            await until(lambda: engine.gate.draining)
            release.set()
            await asyncio.wait([task], timeout=10)
            try:
                await api.get("/health", timeout=1)
            except httpx.TransportError:
                stopped_serving = True
    assert task.done() and isinstance(task.exception(), Boom)
    sent = reports(backend)
    assert {job: [(s, restarting(r)) for s, r in sent[job]] for job in sent} == {
        running: [("failed", True)],
        queued: [("failed", True)],
    }
    assert engine.drain_report == DrainReport(failed_restarting=2, undelivered=0)
    assert stopped_serving


async def test_cancelling_the_run_twice_does_not_cut_the_drain_short(tmp_path: Path) -> None:
    backend = FakeBackend()
    ocr = BlockedOcr()
    try:
        with pytest.raises(asyncio.CancelledError):
            async with serving(tmp_path, backend, ocr, stateless_workers=1) as (engine, api, task):
                running = await post_page(api)
                await until(lambda: ocr.calls)
                queued = await post_page(api)
                task.cancel()
                await until(lambda: engine.gate.draining)
                task.cancel()
                await asyncio.sleep(0.2)
                cut_short = task.done()  # the running job has not finished yet
                ocr.release.set()
                await asyncio.wait([task], timeout=10)
    finally:
        ocr.release.set()
    assert not cut_short
    assert task.cancelled()
    sent = reports(backend)
    assert [s for s, _ in sent[running]] == ["completed"]
    assert [(s, restarting(r)) for s, r in sent[queued]] == [("failed", True)]


async def read_history(api: httpx.AsyncClient, job_id: str) -> httpx.Response:
    path = f"/api/jobs/{job_id}/history"
    return await api.get(
        path + "?after=0&limit=5", headers=headers(b"in", "GET", path + "?after=0&limit=5", b"")
    )


async def test_restart_forgets_jobs_and_history_says_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    ocr = BlockedOcr()

    async def crash(server, serving_, workers, worker_tasks, delivery, delivering, housekeeping):
        """Die where the drain would start: nothing is finished, failed or sent."""
        delivering.cancel()  # first, so nothing the dying workers store is ever sent
        await asyncio.wait([delivering])
        for loop in workers:
            loop.request_stop()  # a job runner survives a cancel, so end its loop too
        for task in [*worker_tasks, housekeeping]:
            task.cancel()
        await asyncio.wait([*worker_tasks, housekeeping])
        server.should_exit = True
        await serving_

    try:
        with pytest.raises(asyncio.CancelledError):
            async with serving(tmp_path, backend, ocr, stateless_workers=1) as (a, api, task):
                monkeypatch.setattr(a, "_drain", crash)
                job_id = await post_page(api)
                await until(lambda: ocr.calls)
                assert (await read_history(api, job_id)).status_code == 200
                task.cancel()
                await asyncio.wait([task], timeout=10)
    finally:
        ocr.release.set()
    assert a.drain_report is None and not backend.patches
    scratch = a.settings.scratch_dir
    assert (scratch / job_id).exists()

    assert wipe_working_dirs(scratch) > 0
    assert not list(scratch.iterdir())

    async with serving(tmp_path, backend, stateless_workers=1) as (b, api, _):
        assert b.settings.scratch_dir == scratch
        assert (await read_history(api, job_id)).status_code == 404
        accepted = await submit(api, job_id)
        assert accepted.status_code == 202 and not accepted.json()["duplicate"]
        events = (await read_history(api, job_id)).json()["events"]
        # Numbered from 1 again: this request's authentication, then its acceptance.
        assert [(e["id"], e["stage"], e["code"]) for e in events[:2]] == [
            (1, "authenticate", None),
            (2, "enqueue", "JOB_ACCEPTED"),
        ]
        await until(lambda: backend.patches)
    assert [patch[:2] for patch in backend.patches] == [(job_id, "completed")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console control events")
def test_ctrl_break_drains_and_exits_zero() -> None:
    service = Path(__file__).resolve().parents[2]
    child = subprocess.Popen(
        [sys.executable, "tests/e2e/stateless_child.py"],
        cwd=service,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    lines: list[str] = []
    try:
        assert child.stdout is not None
        for line in child.stdout:
            lines.append(line)
            if line.strip() == "ready":
                break
        assert lines and lines[-1].strip() == "ready", "".join(lines)
        os.kill(child.pid, signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        rest, _ = child.communicate(timeout=20)
        lines.append(rest)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    output = "".join(lines)
    assert child.returncode == 0, output
    assert "drained" in output, output


def engine_metrics(engine: StatelessEngine) -> str:
    return engine.app.state.metrics.render()[0].decode()
