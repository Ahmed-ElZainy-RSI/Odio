"""Recovery invariants for both ledger implementations."""

from datetime import timedelta

import pytest

from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.application.outbox import OutboxDrainer
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind
from ai_engine.observability.metrics import Metrics
from tests.e2e.test_job_a_end_to_end import make_job

# A cutoff a second ahead of now. Zero would compare `updated_at < now`, and two readings of
# the Windows clock (about 15 ms resolution) can be identical.
PAST_RETENTION = timedelta(seconds=-1)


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
        assert await db.purge_terminal_jobs(PAST_RETENTION) == 0
        await db.mark_callback_delivered(row.id)
        assert await db.purge_terminal_jobs(PAST_RETENTION) == 1


@pytest.mark.parametrize(
    ("status", "code", "stored"),
    [
        (401, None, "HTTP_401"),
        (403, None, "HTTP_403"),
        (404, None, "HTTP_404"),
        (409, "JOB_STATE_CONFLICT", "JOB_STATE_CONFLICT"),
        (409, "UNKNOWN", "HTTP_409"),
        (409, None, "HTTP_409"),
        (422, "JOB_SUPERSEDED", "HTTP_422"),
        (422, "FILE_NOT_UPLOADED", "INVALID_MISSING_FILE_IDS"),
    ],
)
async def test_permanent_response_requires_explicit_replay(ledger, tmp_path, status, code, stored):
    import httpx

    from ai_engine.adapters.backend.v2 import BackendV2
    from ai_engine.adapters.http.retry import RetryPolicy

    job = make_job()
    await ledger.accept(job)
    row = await ledger.enqueue_callback(
        CallbackEnvelope(job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True)
    )
    calls = []

    def backend(request):
        calls.append(request.content)
        if len(calls) > 1:
            return httpx.Response(200)
        if code is None:
            return httpx.Response(status, content=b"private-data")
        return httpx.Response(status, json={"errorCode": code, "message": "private-data"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        sender = BackendV2("https://backend.test", client, "secret", tmp_path, RetryPolicy())
        directory = sender.spool / str(job.job_id)
        directory.mkdir(parents=True)
        drainer = OutboxDrainer(
            store=ledger, sender=sender, metrics=Metrics(), history_enabled=True
        )
        result = await drainer.drain()
        assert result.parked == result.failed == 1 and directory.exists()
        item = (await ledger.outbox_records())[0]
        assert item.attempt == 1 and item.last_error == stored and item.parked
        assert not await ledger.pending_callbacks(max_attempts=100)
        assert await ledger.callback_counts(100) == (1, 1)
        events = await ledger.history(job.job_id, after=0, limit=20)
        assert events[-1].code == stored and events[-1].outcome == "parked"
        assert "private-data" not in str(events)
        assert await ledger.redrive_callback(row.id, max_attempts=100)
        assert (await drainer.drain()).delivered == 1
        assert not directory.exists() and len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("failed", [False, True])
async def test_supersession_closes_without_delivery_or_replay(ledger, tmp_path, failed):
    import httpx

    from ai_engine.adapters.backend.v2 import BackendV2
    from ai_engine.adapters.http.retry import RetryPolicy
    from ai_engine.domain.errors import ErrorCode, FailureReason

    job = make_job()
    await ledger.accept(job)
    envelope = CallbackEnvelope(
        job.job_id,
        CallbackKind.PAGE_FAILED if failed else CallbackKind.PAGE_COMPLETED,
        page_number=1,
        image_input=True,
        reason=FailureReason(ErrorCode.SOURCE_INVALID) if failed else None,
    )
    row = await ledger.enqueue_callback(envelope)
    calls = []

    def backend(request):
        calls.append(request.url.path)
        return httpx.Response(409, json={"errorCode": "JOB_SUPERSEDED"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        sender = BackendV2("https://backend.test", client, "secret", tmp_path, RetryPolicy())
        directory = sender.spool / str(job.job_id)
        directory.mkdir(parents=True)
        (directory / "audio").write_bytes(b"generated")
        drainer = OutboxDrainer(
            store=ledger, sender=sender, metrics=Metrics(), history_enabled=True
        )
        result = await drainer.drain()
        assert result.superseded == 1 and result.delivered == result.failed == result.parked == 0
        assert not directory.exists()
        await ledger.mark_callback_failed(row.id, "late timeout")
        await ledger.mark_callback_delivered(row.id)
        assert not await ledger.redrive_callback(row.id, max_attempts=1)
        assert not await ledger.pending_callbacks()
        assert await ledger.callback_counts(1) == (0, 0)
        item = (await ledger.outbox_records())[0]
        assert not item.delivered and item.superseded_at and item.last_error == "JOB_SUPERSEDED"
        await drainer.drain()
        assert len(calls) == 1
        events = await ledger.history(job.job_id, after=0, limit=20)
        assert events[-1].outcome == "superseded" and events[-1].code == "JOB_SUPERSEDED"


async def test_duplicate_url_rotation_and_changed_file(ledger):
    from dataclasses import replace
    from time import monotonic

    from ai_engine.domain.history import Admission, HistoryEvent
    from ai_engine.domain.job import canonical_payload_hash

    job = make_job()
    admission = Admission(HistoryEvent("authenticate", "succeeded", "OK", 0), monotonic())
    await ledger.accept(job, admission=admission)
    await ledger.accept(
        replace(job, source_download_url="https://example.test/new"), admission=admission
    )
    changed = replace(
        job,
        file_id="changed",
        payload_hash=canonical_payload_hash(
            job_type=job.job_type,
            file_id="changed",
            folder_id=job.folder_id,
            path_prefix=job.path_prefix,
            page_number=None,
        ),
    )
    await ledger.accept(changed, admission=admission)
    events = await ledger.history(job.job_id, after=0, limit=100)
    assert [e.code for e in events if e.stage == "enqueue"] == [
        "JOB_ACCEPTED",
        "JOB_DUPLICATE",
        "JOB_DUPLICATE",
        "DUPLICATE_PAYLOAD_MISMATCH",
    ]
    assert (await ledger.get(job.job_id)).file_id == job.file_id


async def test_v5_upgrade_retains_parked_intents_and_supersession(tmp_path):
    import sqlite3

    from ai_engine.domain.enums import JobState

    path = tmp_path / "old.db"
    job = make_job()
    async with SqliteJobStore(path) as store:
        await store.accept(job)
        row = await store.enqueue_callback(
            CallbackEnvelope(
                job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True
            )
        )
        await store.set_job_state(job.job_id, JobState.COMPLETED)
    db = sqlite3.connect(path)
    db.executescript("""
        ALTER TABLE callback_outbox DROP COLUMN superseded_at;
        ALTER TABLE callback_outbox DROP COLUMN parked;
        UPDATE callback_outbox SET last_error='MissingArtifactsError',attempt=10;
        UPDATE schema_meta SET version=5;
    """)
    db.close()
    async with SqliteJobStore(path) as store:
        assert await store.callback_counts(20) == (1, 1)
        assert await store.redrive_callback(row.id, max_attempts=20)
        assert await store.mark_callback_superseded(row.id)
    async with SqliteJobStore(path) as store:
        assert not await store.pending_callbacks()
        assert (await store.outbox_records())[0].superseded_at
        assert await store.purge_terminal_jobs(PAST_RETENTION) == 1


async def test_transient_delivery_replays_same_body(ledger, tmp_path):
    import httpx

    from ai_engine.adapters.backend.v2 import BackendV2
    from ai_engine.adapters.http.retry import RetryPolicy

    job = make_job()
    await ledger.accept(job)
    await ledger.enqueue_callback(
        CallbackEnvelope(job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True)
    )
    calls = []

    def backend(request):
        calls.append(request.content)
        if len(calls) == 1:
            raise httpx.ReadTimeout("offline")
        return httpx.Response({2: 429, 3: 503, 4: 200}[len(calls)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        sender = BackendV2(
            "https://backend.test",
            client,
            "secret",
            tmp_path,
            RetryPolicy(max_attempts=1),
            diagnostics=True,
        )
        drainer = OutboxDrainer(
            store=ledger, sender=sender, metrics=Metrics(), history_enabled=True
        )
        for _ in range(3):
            assert (await drainer.drain()).failed == 1
            assert await ledger.callback_counts(10) == (1, 0)
        assert (await drainer.drain()).delivered == 1
        assert len(calls) == 4 and len(set(calls)) == 1


async def test_superseded_after_repair_stops_replay(ledger, tmp_path):
    import httpx

    from ai_engine.adapters.backend.v2 import BackendV2
    from ai_engine.adapters.http.retry import RetryPolicy
    from ai_engine.domain.enums import ArtifactType
    from ai_engine.domain.job import ArtifactDescriptor

    job = make_job()
    await ledger.accept(job)
    methods = []

    def backend(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "clientRef": "text",
                            "fileId": "text-id",
                            "upload": {"url": "https://storage.test/file", "requiredHeaders": {}},
                        }
                    ]
                },
            )
        if request.method == "PUT":
            assert request.content == b"saved"
            return httpx.Response(200)
        if methods.count("PATCH") == 1:
            return httpx.Response(
                422, json={"errorCode": "FILE_NOT_UPLOADED", "fileIds": ["text-id"]}
            )
        return httpx.Response(409, json={"errorCode": "JOB_SUPERSEDED"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        sender = BackendV2("https://backend.test", client, "secret", tmp_path, RetryPolicy())
        ids = await sender.upload_batch(
            job.job_id,
            {ArtifactType.TEXT: ArtifactDescriptor(ArtifactType.TEXT, b"saved", "text.txt")},
        )
        await ledger.enqueue_callback(
            CallbackEnvelope(
                job.job_id,
                CallbackKind.PAGE_COMPLETED,
                page_number=1,
                image_input=True,
                artifacts=tuple(ids.items()),
            )
        )
        drainer = OutboxDrainer(
            store=ledger, sender=sender, metrics=Metrics(), history_enabled=True
        )
        assert (await drainer.drain()).superseded == 1
        assert methods == ["POST", "PUT", "PATCH", "PUT", "PATCH"]
        assert not await ledger.pending_callbacks()
        assert not (sender.spool / str(job.job_id)).exists()
