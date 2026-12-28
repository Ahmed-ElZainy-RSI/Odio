"""One process: the real API over a real socket, the workers and the delivery loop."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from ai_engine import stateless_runtime
from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.config.settings import Settings
from ai_engine.domain.evidence import Evidence
from ai_engine.domain.usage import UsageRecord
from ai_engine.observability.metrics import Metrics
from ai_engine.stateless_runtime import StatelessEngine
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


async def post_page(api: httpx.AsyncClient) -> str:
    job_id = str(uuid4())
    raw = json.dumps(
        {
            "jobId": job_id,
            "fileId": "source",
            "sourceDownloadUrl": BACKEND + "/source",
            "jobType": "PAGE_TEXT_EXTRACTION",
        }
    ).encode()
    accepted = await api.post(
        "/api/jobs", content=raw, headers=headers(b"in", "POST", "/api/jobs", raw)
    )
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


def engine_metrics(engine: StatelessEngine) -> str:
    return engine.app.state.metrics.render()[0].decode()
