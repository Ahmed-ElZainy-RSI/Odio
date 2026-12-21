"""Restart a V2 audio job using a new SQLite connection and a new worker."""

import json
from datetime import timedelta

import httpx
import pytest

from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.adapters.backend.v2 import BackendV2
from ai_engine.adapters.http.retry import RetryPolicy
from ai_engine.adapters.persistence import sql
from ai_engine.config.settings import Settings
from ai_engine.domain.enums import ArtifactType
from ai_engine.domain.job import ArtifactDescriptor
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.test_job_b_end_to_end import make_audio_job, perfect_transcriber


@pytest.mark.parametrize("stop", ["before_batch", "after_audio", "after_puts", "after_callback"])
async def test_recover_without_fetching_or_synthesizing_again(tmp_path, monkeypatch, stop):
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
        job_store_path=tmp_path / "jobs.db",
    )
    settings = Settings(**config)
    job = make_audio_job(page=1)
    now = sql._now()
    monkeypatch.setattr(sql, "_now", lambda: now)
    puts = []
    batches = []
    reports = []
    methods = []

    class PowerLoss(BaseException):
        pass

    def backend(req):
        methods.append(req.method)
        path = req.url.path
        if req.method == "POST":
            batches.append(json.loads(req.content))
            if stop == "before_batch" and len(batches) == 1:
                raise PowerLoss()
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "clientRef": ref,
                            "fileId": ref,
                            "upload": {"url": BACKEND + "/" + ref, "requiredHeaders": {}},
                        }
                        for ref in ("audio", "timing")
                    ]
                },
            )
        if req.method == "PUT":
            if (
                stop == "after_audio"
                and path == "/timing"
                and len(puts) == 1
                and not reports
                and now == start
            ):
                raise PowerLoss()
            puts.append((path, req.content))
            return httpx.Response(200)
        assert req.method == "PATCH" and path.endswith("/completed")
        reports.append(json.loads(req.content))
        return httpx.Response(200)

    start = now
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        async with sql.SqliteJobStore(settings.job_store_path) as db:
            await db.accept(job)
            await db.claim_job("first")
            await db.ensure_page(job.job_id, 1)
            files = BackendV2(BACKEND, client, "out", settings.scratch_dir, RetryPolicy())
            data = {
                ArtifactType.AUDIO: ArtifactDescriptor(ArtifactType.AUDIO, b"wav", "p001.wav"),
                ArtifactType.JSON: ArtifactDescriptor(ArtifactType.JSON, b"{}", "p001.json"),
            }
            if stop in ("before_batch", "after_audio"):
                with pytest.raises(PowerLoss):
                    await files.upload_batch(job.job_id, data)
            else:
                ids = await files.upload_batch(job.job_id, data)
                if stop == "after_callback":
                    from ai_engine.domain.callbacks import CallbackEnvelope
                    from ai_engine.domain.enums import CallbackKind

                    event = CallbackEnvelope(
                        job.job_id,
                        CallbackKind.PAGE_COMPLETED,
                        page_number=1,
                        artifacts=tuple(ids.items()),
                    )
                    row = await db.enqueue_callback(event)
                    await files.send(event)
                    await db.mark_callback_delivered(row.id)
        now += timedelta(seconds=301)
        async with sql.SqliteJobStore(settings.job_store_path) as db:
            worker = build_worker(
                settings=settings,
                store=db,
                metrics=Metrics(),
                http_client=client,
                tts=SyntheticTts(),
                transcriber=perfect_transcriber("unused"),
            )
            await worker.run_job(await db.claim_job("second"))
            assert "GET" not in methods
            assert len(reports) == 1 and reports[0]["artifacts"] == [
                {"artifactType": "Audio", "fileId": "audio"},
                {"artifactType": "JSON", "fileId": "timing"},
            ]
            assert puts == [("/audio", b"wav"), ("/timing", b"{}")]
            assert len(batches) == (2 if stop == "before_batch" else 1)
            assert not await db.pending_callbacks()
            assert not (settings.scratch_dir / "pending-v2" / str(job.job_id)).exists()


@pytest.mark.parametrize("case", ["blank", "text", "corrupt", "repair", "missing_ticket"])
async def test_ocr_checkpoint_and_reconciler(tmp_path, case):
    from ai_engine.application.outbox import OutboxDrainer
    from ai_engine.application.recover_upload import recover_upload
    from ai_engine.domain.enums import CallbackKind
    from tests.e2e.test_job_a_end_to_end import make_job

    job = make_job()
    methods = []

    def backend(req):
        methods.append(req.method)
        if req.method == "POST":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "clientRef": "text",
                            "fileId": "t1",
                            "upload": {"url": BACKEND + "/text", "requiredHeaders": {}},
                        }
                    ]
                },
            )
        if req.method == "PUT":
            assert req.content == b"text"
            return httpx.Response(200)
        assert req.method == "PATCH"
        if case in ("repair", "missing_ticket") and methods.count("PATCH") == 1:
            return httpx.Response(422, json={"errorCode": "FILE_NOT_UPLOADED", "fileIds": ["t1"]})
        return httpx.Response(200)

    db_path = tmp_path / "jobs.db"
    directory = tmp_path / "pending-v2" / str(job.job_id)
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        files = BackendV2(BACKEND, client, "out", tmp_path, RetryPolicy())
        async with sql.SqliteJobStore(db_path) as db:
            await db.accept(job)
            await db.ensure_page(job.job_id, 1)
            descriptors = (
                {}
                if case == "blank"
                else {ArtifactType.TEXT: ArtifactDescriptor(ArtifactType.TEXT, b"text", "p001.txt")}
            )
            await files.upload_batch(job.job_id, descriptors)
        async with sql.SqliteJobStore(db_path) as db:
            if case == "corrupt":
                (directory / "text").write_bytes(b"bad")
            terminal = await recover_upload(
                job, db, BackendV2(BACKEND, client, "out", tmp_path, RetryPolicy())
            )
            if case == "corrupt":
                assert (
                    terminal.kind == CallbackKind.PAGE_FAILED
                    and "checksum" in terminal.reason.detail
                )
            else:
                assert terminal.artifacts == (
                    () if case == "blank" else ((ArtifactType.TEXT, "t1"),)
                )
        async with sql.SqliteJobStore(db_path) as db:
            if case == "missing_ticket":
                (directory / "progress.json").rename(directory / "unavailable")
            drainer = OutboxDrainer(
                store=db,
                sender=BackendV2(BACKEND, client, "out", tmp_path, RetryPolicy()),
                metrics=Metrics(),
                max_attempts=1,
            )
            outcome = await drainer.drain()
            assert bool(outcome.parked) == (case == "missing_ticket")
            assert directory.exists() == (case == "missing_ticket")
            assert methods.count("PUT") == {"blank": 0, "repair": 2}.get(case, 1)
            assert methods.count("PATCH") == (2 if case == "repair" else 1)


@pytest.mark.parametrize("mode", ["changed_id", "rejected_again", "disabled", "restart"])
async def test_renewal_safety(tmp_path, mode):
    from ai_engine.domain.errors import UploadFailedError

    job_id = make_audio_job(page=1).job_id
    batches = []
    puts = []

    class PowerLoss(BaseException):
        pass

    def backend(req):
        if req.method == "POST":
            batches.append(json.loads(req.content))
            assert batches[0] == batches[-1]
            assert len(batches) <= 2
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "clientRef": "text",
                            "fileId": "changed"
                            if mode == "changed_id" and len(batches) == 2
                            else "same",
                            "upload": {"url": BACKEND + f"/{len(batches)}", "requiredHeaders": {}},
                        }
                    ]
                },
            )
        assert req.method == "PUT" and req.content == b"hello"
        puts.append(req.url.path)
        if mode == "restart" and len(puts) == 2:
            raise PowerLoss()
        return httpx.Response(200 if len(puts) == 3 else 403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:

        def adapter():
            return BackendV2(
                BACKEND, client, "out", tmp_path, RetryPolicy(), upload_renewal=mode != "disabled"
            )

        data = {ArtifactType.TEXT: ArtifactDescriptor(ArtifactType.TEXT, b"hello", "p001.txt")}
        if mode == "restart":
            with pytest.raises(PowerLoss):
                await adapter().upload_batch(job_id, data)
            assert await adapter().resume_upload(job_id, audio=False) == {ArtifactType.TEXT: "same"}
            assert puts == ["/1", "/2", "/2"]
        else:
            with pytest.raises(
                UploadFailedError, match="changed fileId" if mode == "changed_id" else "403"
            ):
                await adapter().upload_batch(job_id, data)
            assert puts == (["/1", "/2"] if mode == "rejected_again" else ["/1"])
        assert len(batches) == (1 if mode == "disabled" else 2)
