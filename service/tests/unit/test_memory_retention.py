"""The in-memory store forgets finished jobs, so a long-running process stays bounded."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from ai_engine.adapters.backend.v2 import failure_action
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.usage_store import InMemoryUsageSink
from ai_engine.adapters.persistence.verdict_store import InMemoryVerdictStore
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import ArtifactType, CallbackKind, JobState, JobType
from ai_engine.domain.errors import ErrorCode, FailureReason
from ai_engine.domain.evidence import Evidence
from ai_engine.domain.history import HistoryEvent
from ai_engine.domain.job import Artifact, Job
from ai_engine.domain.usage import UsageRecord


async def accept(store: InMemoryJobStore) -> UUID:
    job = Job(
        job_id=uuid4(),
        job_type=JobType.PAGES_IMG_AND_TEXT_EXTRACTION,
        file_id="source",
        folder_id="",
        path_prefix="",
        source_download_url="https://storage.example.com/source",
        payload_hash="hash",
    )
    await store.accept(job)
    return job.job_id


async def finish(store: InMemoryJobStore, job_id: UUID, state: JobState) -> int:
    """Claim the job, leave one record of every kind behind and return its callback's id."""
    await store.claim_job("worker")
    await store.ensure_page(job_id, 1)
    await store.record_artifact(Artifact(job_id, 1, ArtifactType.TEXT, "text", 1))
    await store.append_history(job_id, HistoryEvent("worker", "started", "Started.", 0))
    await store.set_job_state(job_id, state)
    reason = FailureReason(ErrorCode.INTERNAL_ERROR)
    record = await store.enqueue_callback(
        CallbackEnvelope(job_id, CallbackKind.JOB_FAILED, reason=reason)
    )
    return record.id


async def run_one_job_to_delivered(store: InMemoryJobStore) -> UUID:
    job_id = await accept(store)
    await store.mark_callback_delivered(await finish(store, job_id, JobState.COMPLETED))
    return job_id


async def test_evicts_closed_jobs_after_the_retention_window() -> None:
    store = InMemoryJobStore()
    job_id = await run_one_job_to_delivered(store)
    assert await store.evict_closed(retain_seconds=60, max_jobs=100) == []
    later = datetime.now(UTC) + timedelta(seconds=61)
    assert await store.evict_closed(retain_seconds=60, max_jobs=100, now=later) == [job_id]
    assert await store.get(job_id) is None
    assert await store.history(job_id, after=0, limit=10) == []
    assert await store.pages(job_id) == []
    assert await store.artifacts_for(job_id, 1) == {}
    assert await store.terminal_callback(job_id) is None
    assert await store.outbox_records() == []
    assert store._outbox_keys == {}


async def test_a_superseded_callback_also_closes_a_job() -> None:
    store = InMemoryJobStore()
    job_id = await accept(store)
    await store.mark_callback_superseded(await finish(store, job_id, JobState.FAILED))
    assert await store.evict_closed(retain_seconds=0, max_jobs=100) == [job_id]


async def test_never_evicts_open_jobs_or_parked_ones_inside_the_window() -> None:
    store = InMemoryJobStore()
    parked = await accept(store)
    record_id = await finish(store, parked, JobState.FAILED)
    await store.mark_callback_failed(record_id, "rejected", park_at=1)
    pending = await accept(store)
    await finish(store, pending, JobState.COMPLETED)
    silent = await accept(store)  # terminal, but no callback row yet
    await store.set_job_state(silent, JobState.COMPLETED)
    running = await accept(store)
    await store.claim_job("worker")
    # Terminal but unsent: a pending callback keeps a job even beside a parked one.
    both = await accept(store)
    await store.mark_callback_failed(await finish(store, both, JobState.FAILED), "x", park_at=1)
    await store.enqueue_callback(CallbackEnvelope(both, CallbackKind.METADATA, pages_count=1))

    queued = await accept(store)

    later = datetime.now(UTC) + timedelta(seconds=59)
    assert await store.evict_closed(retain_seconds=60, max_jobs=1, now=later) == []
    assert await store.retained_jobs() == 6
    assert await store.queued_count() == 1
    assert (await store.get(running)).state is JobState.RUNNING
    assert (await store.get(queued)).state is JobState.QUEUED


async def park(store: InMemoryJobStore, *, exhausted: bool = False) -> UUID:
    """A failed job whose callback will never be sent: rejected, or out of attempts."""
    job_id = await accept(store)
    record_id = await finish(store, job_id, JobState.FAILED)
    for _ in range(3 if exhausted else 1):
        await store.mark_callback_failed(record_id, "x", park_at=0 if exhausted else 3)
    return job_id


@pytest.mark.parametrize("exhausted", [False, True], ids=["rejected", "out-of-attempts"])
async def test_parked_jobs_are_evicted_after_the_retention_window(exhausted: bool) -> None:
    store = InMemoryJobStore()
    job_id = await park(store, exhausted=exhausted)
    updated = (await store.get(job_id)).updated_at

    async def evict(age: int):
        now = updated + timedelta(seconds=age)
        return await store.evict_closed(retain_seconds=60, max_jobs=100, max_attempts=3, now=now)

    assert await evict(59) == []
    evicted = await evict(61)
    assert evicted == [job_id] and evicted.parked == [job_id]
    assert await store.get(job_id) is None
    assert await store.outbox_records() == [] and store._outbox_keys == {}


async def test_parked_jobs_survive_the_cap() -> None:
    store = InMemoryJobStore()
    parked = [await park(store) for _ in range(3)]
    delivered = await run_one_job_to_delivered(store)
    evicted = await store.evict_closed(retain_seconds=10**9, max_jobs=1)
    assert evicted == [delivered] and evicted.parked == []
    assert [await store.get(job_id) is not None for job_id in parked] == [True] * 3


async def test_cap_evicts_the_oldest_closed_jobs_first() -> None:
    store = InMemoryJobStore()
    jobs = [await run_one_job_to_delivered(store) for _ in range(5)]
    start = datetime.now(UTC)
    # Newest first in the store's own order, so the eviction has to sort by age.
    for age, job_id in enumerate(jobs):
        (await store.get(job_id)).updated_at = start - timedelta(seconds=age)
    evicted = await store.evict_closed(retain_seconds=10**9, max_jobs=3)
    assert evicted == [jobs[4], jobs[3]]
    assert await store.retained_jobs() == 3


async def test_memory_stays_bounded_over_many_jobs() -> None:
    store = InMemoryJobStore()
    for n in range(5_000):
        await run_one_job_to_delivered(store)
        if n % 100 == 0:
            await store.evict_closed(retain_seconds=0, max_jobs=200)
    await store.evict_closed(retain_seconds=0, max_jobs=200)
    assert await store.retained_jobs() <= 200
    assert len(await store.outbox_records()) <= 200
    for index in (store._history, store._pages, store._artifacts, store._outbox_keys):
        assert len(index) <= 200


async def test_forget_drops_usage_and_verdicts_of_evicted_jobs() -> None:
    usage = InMemoryUsageSink()
    verdicts = InMemoryVerdictStore()
    record = UsageRecord(provider="gemini", model="m", operation="ocr")
    evidence = Evidence("t1", "a", "b", False, "REVIEW", "ensemble", "rule", "rule")
    for job_id in ("gone", "kept"):
        await usage.write([record, record], job_id=job_id, tier="fast")
        await verdicts.replace_page(job_id=job_id, page=1, evidence=[evidence])
    await usage.write([record], job_id=None, tier=None)

    assert await usage.forget(["gone", "unknown"]) == 2
    assert await verdicts.forget(["gone", "unknown"]) == 1
    assert await usage.records(job_id="gone") == []
    assert len(await usage.records()) == 3
    assert await verdicts.for_job("gone") == []
    assert len(await verdicts.for_job("kept")) == 1


def test_engine_restarting_is_retryable_and_advises_a_new_job() -> None:
    assert ErrorCode.ENGINE_RESTARTING.retryable
    assert ErrorCode.ENGINE_RESTARTING.http_status == 503
    assert failure_action(ErrorCode.ENGINE_RESTARTING, None, None) == "RETRY_NEW_JOB"
