"""Backend decisions govern expiration recovery and V2 file release."""

import os
from uuid import uuid4

import httpx
import pytest

from ai_engine.adapters.backend.v2 import BackendV2
from ai_engine.adapters.http.retry import RetryPolicy
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.adapters.storage.source_fetcher import PresignedSourceFetcher, SourcePolicy
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind, JobState
from ai_engine.domain.errors import SourceUnavailableError
from tests.e2e.test_job_a_end_to_end import make_job


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("outcome", ["refresh", "twice", "other"])
async def test_expiration_signals(tmp_path, image, outcome):
    seen = []

    class Files:
        async def get_download_url(self, file_id):
            assert file_id == "input"
            seen.append("refresh")
            return "https://storage.test/fresh"

    def storage(request):
        seen.append(request.url.path)
        if request.url.path == "/fresh" and outcome == "refresh":
            return httpx.Response(200, content=b"source")
        return httpx.Response(
            400, content=b"invalid" if outcome == "other" else b"<Code>ExpiredToken</Code>"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(storage)) as client:
        fetcher = PresignedSourceFetcher(
            client=client,
            files=Files(),
            policy=SourcePolicy(
                resolve_and_check=False,
                check_storage_expiry=True,
                image_max_bytes=100 if image else None,
            ),
        )
        fetch = fetcher.fetch(
            source_download_url="https://storage.test/initial",
            file_id="input",
            destination_dir=str(tmp_path),
        )
        if outcome == "refresh":
            await fetch
            assert (tmp_path / "source.bin").read_bytes() == b"source"
        else:
            with pytest.raises(SourceUnavailableError) as error:
                await fetch
            assert error.value.reason.context.status == 400
    assert seen == (["/initial"] if outcome == "other" else ["/initial", "refresh", "/fresh"])


@pytest.mark.parametrize("durable", [True, False])
async def test_reconcile_interrupted_cleanup_preserves_unresolved_jobs(tmp_path, durable):
    path = tmp_path / "jobs.db"
    store = SqliteJobStore(path) if durable else InMemoryJobStore()
    if durable:
        await store.connect()
    jobs = {}
    for scenario in (
        "done",
        "superseded",
        "active",
        "pending",
        "parked",
        "unknown",
        "no_callback",
        "mixed",
    ):
        job = make_job()
        jobs[scenario] = job
        local = tmp_path / str(job.job_id)
        (local / "p001").mkdir(parents=True)
        (local / "p001" / "blank-verification.started").touch()
        (local / "source.bin").write_bytes(b"private")
        (local / f"source.{uuid4().hex}.part").touch()
        spool = tmp_path / "pending-v2" / str(job.job_id)
        spool.mkdir(parents=True)
        (spool / "text").write_bytes(b"saved")
        os.utime(local, (1, 1))
        if scenario == "unknown":
            continue
        await store.accept(job)
        if scenario != "active":
            await store.set_job_state(job.job_id, JobState.COMPLETED)
        if scenario == "no_callback":
            continue
        row = await store.enqueue_callback(
            CallbackEnvelope(
                job.job_id, CallbackKind.PAGE_COMPLETED, page_number=1, image_input=True
            )
        )
        if scenario == "parked":
            await store.mark_callback_failed(row.id, "conflict", park_at=10)
        elif scenario == "superseded":
            await store.mark_callback_superseded(row.id)
        elif scenario != "pending":
            await store.mark_callback_delivered(row.id)
        if scenario == "mixed":
            await store.enqueue_callback(
                CallbackEnvelope(
                    job.job_id, CallbackKind.PAGE_COMPLETED, page_number=2, image_input=True
                )
            )
    if durable:
        await store.close()
        store = SqliteJobStore(path)
        await store.connect()
    async with httpx.AsyncClient() as client:
        adapter = BackendV2(
            "https://backend.test", client, "secret", tmp_path, RetryPolicy(), store=store
        )
        await adapter.reconcile_local_files()
        await adapter.reconcile_local_files()
    for scenario, job in jobs.items():
        keep = scenario not in ("done", "superseded")
        assert (tmp_path / str(job.job_id)).exists() == keep
        assert (tmp_path / "pending-v2" / str(job.job_id)).exists() == keep
    assert not (await store.accept(jobs["done"])).created
    if durable:
        await store.close()
