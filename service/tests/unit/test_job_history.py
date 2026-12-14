"""Timeline isolation and diagnostic failure handling."""

import asyncio
from time import monotonic

import pytest

from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.domain.history import Admission, HistoryEvent
from ai_engine.observability.history import record, tracking
from tests.e2e.test_job_a_end_to_end import make_job


@pytest.mark.parametrize("durable", [False, True])
async def test_histories_are_scoped_to_the_active_job(tmp_path, durable):
    if durable:
        store = SqliteJobStore(tmp_path / "jobs.db")
        await store.connect()
    else:
        store = InMemoryJobStore()
    jobs = [make_job(), make_job()]

    async def process(job):
        admission = Admission(
            HistoryEvent(
                "authenticate",
                "succeeded",
                "Verified.",
                0,
                request_id="https://secret.test/private",
            ),
            monotonic(),
        )
        await store.accept(job, admission=admission)
        with tracking(store, job.job_id, True):
            await asyncio.sleep(0)
            await record("worker", "started", "Test", monotonic(), request_id=str(job.job_id))
        await record("unexpected", "failed", "Outside the job", monotonic())

    await asyncio.gather(*(process(job) for job in jobs))
    for job in jobs:
        events = await store.history(job.job_id, after=0, limit=100)
        assert [e.stage for e in events] == ["authenticate", "enqueue", "worker"]
        assert events[0].request_id is None and events[1].request_id is None
        assert events[-1].request_id == str(job.job_id)
    if durable:
        await store.close()


async def test_history_write_failure_does_not_repeat_paid_work(monkeypatch):
    store = InMemoryJobStore()
    job = make_job()
    await store.accept(job)

    async def unavailable(*args):
        raise OSError("simulated failure")

    monkeypatch.setattr(store, "append_history", unavailable)
    with tracking(store, job.job_id, True):
        await record("ocr", "succeeded", "Page recognition finished.", monotonic())
    assert await store.history(job.job_id, after=0, limit=100) == []
