"""Recovery invariants for both ledger implementations."""

import pytest

from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.application.outbox import OutboxDrainer
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind
from ai_engine.observability.metrics import Metrics
from tests.e2e.test_job_a_end_to_end import make_job


@pytest.fixture(params=["memory", "sqlite"])
async def ledger(request, tmp_path):
    if request.param == "memory":
        yield InMemoryJobStore(callback_backoff_base=0)
    else:
        async with SqliteJobStore(tmp_path / "jobs.db", callback_backoff_base=0) as db:
            yield db


async def test_parked_callbacks_cannot_starve_new_work(ledger):
    ids = []
    for n in range(101):
        job = make_job()
        await ledger.accept(job)
        item = await ledger.enqueue_callback(
            CallbackEnvelope(
                job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True
            )
        )
        ids.append(item.id)
        if n < 100:
            await ledger.mark_callback_failed(item.id, "offline")
    sent = []

    class Sender:
        async def send(self, envelope):
            sent.append(envelope.job_id)

    drainer = OutboxDrainer(store=ledger, sender=Sender(), metrics=Metrics(), max_attempts=1)
    result = await drainer.drain()
    assert sent == [job.job_id] and result.parked == 100
    assert not await ledger.redrive_callback(ids[-1], max_attempts=1)
    assert await ledger.redrive_callback(ids[0], max_attempts=1)
    assert not await ledger.redrive_callback(ids[0], max_attempts=1)
    assert (await drainer.drain()).delivered == 1


async def test_lease_survives_301_seconds_then_fences_old_attempt(ledger, monkeypatch):
    from datetime import timedelta

    from ai_engine.adapters.persistence import memory, sql
    from ai_engine.domain.enums import JobState
    from ai_engine.ports.job_store import LeaseLost, active_claim

    now = sql._now()
    monkeypatch.setattr(sql, "_now", lambda: now)
    monkeypatch.setattr(memory, "_now", lambda: now)
    job = make_job()
    await ledger.accept(job)
    old = await ledger.claim_job("same-name")
    now += timedelta(seconds=200)
    assert await ledger.renew_job(old)
    now += timedelta(seconds=101)
    assert await ledger.claim_job("other") is None
    now += timedelta(seconds=201)
    current = await ledger.claim_job("same-name")
    assert current.attempt == 2 and old.attempt == 1 and not await ledger.renew_job(old)
    token = active_claim.set(old)
    try:
        with pytest.raises(LeaseLost):
            await ledger.enqueue_callback(
                CallbackEnvelope(
                    job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True
                )
            )
        with pytest.raises(LeaseLost):
            await ledger.set_job_state(job.job_id, JobState.COMPLETED)
    finally:
        active_claim.reset(token)
    assert not await ledger.pending_callbacks()
    await ledger.set_job_state(job.job_id, JobState.RUNNING, defer_seconds=3600)
    assert not await ledger.renew_job(current)
    now += timedelta(seconds=400)
    assert await ledger.claim_job("third") is None


async def test_heartbeat_renews_and_stops(ledger, monkeypatch):
    import asyncio

    from ai_engine.application.lease import maintain_claim

    job = make_job()
    await ledger.accept(job)
    claim = await ledger.claim_job("worker")
    original = ledger.renew_job
    calls = []
    renewed = asyncio.Event()

    async def observe(job):
        calls.append(job.attempt)
        if len(calls) > 1:
            renewed.set()
        return await original(job)

    monkeypatch.setattr(ledger, "renew_job", observe)
    async with maintain_claim(ledger, claim, 0.03):
        await asyncio.wait_for(renewed.wait(), 1)
    count = len(calls)
    await asyncio.sleep(0.04)
    assert count >= 2 and len(calls) == count


async def test_missing_artifacts_parks_without_further_retries(ledger):
    from ai_engine.domain.errors import MissingArtifactsError

    job = make_job()
    await ledger.accept(job)
    await ledger.enqueue_callback(
        CallbackEnvelope(job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True)
    )

    class Sender:
        async def send(self, envelope):
            raise MissingArtifactsError("missing")

    drainer = OutboxDrainer(store=ledger, sender=Sender(), metrics=Metrics())
    assert (await drainer.drain()).parked == 1
    assert (await drainer.drain()).failed == 0


async def test_retention_keeps_undelivered_records(tmp_path):
    from datetime import timedelta

    from ai_engine.domain.enums import JobState

    async with SqliteJobStore(tmp_path / "retention.db") as db:
        job = make_job()
        await db.accept(job)
        row = await db.enqueue_callback(
            CallbackEnvelope(
                job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True
            )
        )
        await db.set_job_state(job.job_id, JobState.COMPLETED)
        assert await db.purge_terminal_jobs(timedelta(0)) == 0
        await db.mark_callback_delivered(row.id)
        assert await db.purge_terminal_jobs(timedelta(0)) == 1
