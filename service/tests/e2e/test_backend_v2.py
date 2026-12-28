"""Exercise the real API, job store, worker and outbox against a V2 HTTP fake."""

import json
import time
from contextlib import nullcontext
from uuid import uuid4

import httpx
import pytest

from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.api.app import create_app
from ai_engine.config.settings import Settings
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.test_job_b_end_to_end import ARABIC_TEXT, perfect_transcriber
from tests.e2e.v2_fakes import FakeBackend, Ocr, headers


@pytest.mark.parametrize("case", ["text", "empty", "audio", "invalid"])
@pytest.mark.parametrize("extensions", [False, True])
@pytest.mark.parametrize("store_kind", ["sqlite", "memory"])
async def test_v2(tmp_path, case, extensions, store_kind):
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_v2_diagnostics=extensions,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
        job_store_path=tmp_path / "jobs.db",
    )
    settings = Settings(**config)
    assert settings.backend_v2_upload_renewal
    if store_kind == "memory":
        store = InMemoryJobStore(callback_backoff_base=0)
    else:
        store = SqliteJobStore(settings.job_store_path, callback_backoff_base=0)
        await store.connect()
    app = create_app(settings=settings, store=store)
    job_id = uuid4()
    audio = case == "audio"
    job_type = "PAGE_AUDIO_AND_TEXT_TIMING_GENERATION" if audio else "PAGE_TEXT_EXTRACTION"
    payload = {
        "jobId": str(job_id),
        "fileId": "source",
        "sourceDownloadUrl": BACKEND + "/source",
        "jobType": job_type,
    }
    path = "/api/jobs?q=a%20b"
    raw = json.dumps(payload, indent=2).encode()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://ai.test"
    ) as api:
        for key, age in [(b"out", 0), (b"in", 310), (b"in", -310)]:
            rejected = await api.post(
                path, content=raw, headers=headers(key, "POST", path, raw, age)
            )
            assert rejected.status_code == 401
            assert rejected.json()["stage"] == "authenticate"
            assert ("recommendedAction" in rejected.json()) == extensions
            if extensions:
                assert rejected.json()["recommendedAction"] == "CHECK_REQUEST"
                assert rejected.json()["retryable"] is False
            assert ("300 seconds" if age else "Signature does not match") in rejected.json()[
                "reason"
            ]
            assert rejected.json()["requestId"] == rejected.headers["x-request-id"]
        auth = headers(b"in", "POST", path, raw)
        assert (await api.post(path, content=b"{", headers=auth)).status_code == 401
        assert (await api.post("/api/jobs", content=raw, headers=auth)).status_code == 401
        assert (await api.post(path, content=raw)).status_code == 401
        for legacy in (
            {"pageNumber": 7},
            {"pageId": "page"},
            {"bookId": "book"},
            {"folderId": "folder"},
            {"pathPrefix": "prefix"},
            {"jobType": "PAGES_IMG_AND_TEXT_EXTRACTION"},
        ):
            old = json.dumps(payload | legacy).encode()
            invalid = await api.post(path, content=old, headers=headers(b"in", "POST", path, old))
            assert invalid.status_code == 422
            assert (
                invalid.json()["stage"] == "validate"
                and next(iter(legacy)) in invalid.json()["reason"]
            )
        assert (await api.post(path, content=raw + b" ", headers=auth)).status_code == 401
        accepted = await api.post(path, content=raw, headers=auth)
        assert accepted.status_code == 202 and accepted.json()["code"] == "JOB_ACCEPTED"
        assert accepted.json()["requestId"] == accepted.headers["x-request-id"]
        assert "queued" in accepted.json()["reason"]
        changed = json.dumps(dict(payload, fileId="other")).encode()
        duplicate = await api.post(
            path, content=changed, headers=headers(b"in", "POST", path, changed)
        )
        assert duplicate.status_code == 202 and duplicate.json()["duplicate"]
        assert duplicate.json()["code"] == "JOB_DUPLICATE"
        assert "No additional work" in duplicate.json()["reason"]
    job = await store.claim_job("v2-test")
    assert job.job_id == job_id and await store.claim_job("v2-test") is None
    assert job.file_id == "source"
    ocr = Ocr(ARABIC_TEXT if case == "text" else "")
    backend = FakeBackend(job_id=job_id, case=case, extensions=extensions)

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        worker = build_worker(
            settings=settings,
            store=store,
            metrics=Metrics(),
            http_client=client,
            ocr=ocr,
            tts=SyntheticTts(),
            transcriber=perfect_transcriber(ARABIC_TEXT),
        )
        await worker.run_job(job)
    puts, reports, batches = backend.puts, backend.reports, backend.batches
    batch_requests, signed_reports = backend.batch_requests, backend.signed_reports
    assert reports and not await store.pending_callbacks(limit=100)
    assert len(set(signed_reports)) == 1
    if audio and extensions:
        assert len(batch_requests) == 3
        assert batch_requests[0] == batch_requests[1]
        assert [f["clientRef"] for f in batches[-1]["files"]] == ["timing"]
    assert len(batches) == int(case in ("audio", "text")) * (1 + extensions)
    if extensions and puts:
        assert puts[-1] == puts[-2]
        puts.pop()
    assert ocr.calls == ([1] if case in ("text", "empty") else [])
    if case == "invalid":
        assert set(reports[0]) == {"reason"} and reports[0]["reason"] and not puts
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://ai.test"
        ) as api:
            retry_id = uuid4()
            for current in (job_id, retry_id):
                data = json.dumps(payload | {"jobId": str(current)}).encode()
                response = await api.post(
                    path, content=data, headers=headers(b"in", "POST", path, data)
                )
                assert response.status_code == 202 and response.json()["duplicate"] == (
                    current == job_id
                )
            assert (await store.claim_job("retry")).job_id == retry_id
            assert await store.claim_job("retry") is None
    elif case == "empty":
        assert reports == [{"artifacts": []}] and not puts
    elif audio:
        assert [p for p, _ in puts] == ["/audio", "/timing", "/timing"]
        assert puts[1] == puts[2]
        timing = json.loads(puts[1][1])
        assert timing["schema_version"] == "2.0"
        assert not {"page", "pageNumber", "pageId", "bookId"} & timing.keys()
        words = timing["tokens"]
        assert [word["id"] for word in words] == [
            f"w{i:03d}" for i in range(len(ARABIC_TEXT.split()))
        ]
        assert [word["txt"] for word in words] == ARABIC_TEXT.split()
        assert all(0 <= w["t"][0] <= w["t"][1] <= timing["duration_ms"] for w in words)
        assert (
            reports
            == [
                {
                    "artifacts": [
                        {"fileId": "audio", "artifactType": "Audio"},
                        {"fileId": "timing", "artifactType": "JSON"},
                    ]
                }
            ]
            * 2
        )
    else:
        assert puts == [("/text", (ARABIC_TEXT + "\n").encode())]
        assert reports == [{"artifacts": [{"fileId": "text", "artifactType": "Text"}]}] * 3
    assert not (settings.scratch_dir / "pending-v2" / str(job_id)).exists()
    assert not (settings.scratch_dir / str(job_id)).exists()
    if store_kind == "sqlite":
        await store.close()
    # On SQLite a new API process reads the same timeline without the worker's state. The
    # stateless role has one process, so its history is read from the store that wrote it.
    async with (
        nullcontext(store) if store_kind == "memory" else SqliteJobStore(settings.job_store_path)
    ) as reopened:
        events = await read_history(settings, reopened, job_id)
        inspections = [e["imageQuality"] for e in events if e["stage"] == "image_quality"]
        if case in ("text", "empty"):
            assert len(inspections) == 1
            assert inspections[0]["width"] == 20 and inspections[0]["quality"] == "WARNING"
            if extensions:
                assert (
                    inspections[0] == json.loads(signed_reports[0])["diagnostics"]["imageQuality"]
                )
        else:
            assert not inspections
        if extensions and puts:
            assert [e["stage"] for e in events if e["stage"].startswith("renew_")] == [
                "renew_timing" if audio else "renew_text"
            ]
        assert [e["outcome"] for e in events if e["stage"] == "enqueue"][:2] == [
            "accepted",
            "duplicate",
        ]
        assert [e["httpStatus"] for e in events if e["stage"] == "storage.get"] == [403, 200]
        mismatches = [e for e in events if e["code"] == "DUPLICATE_PAYLOAD_MISMATCH"]
        assert len(mismatches) == 1
        assert mismatches[0]["requestId"] == duplicate.headers["x-request-id"]
        assert mismatches[0]["outcome"] == "warning"
        assert events[0]["requestId"] == accepted.headers["x-request-id"]
        assert events[0]["httpStatus"] is None
        assert all(e["durationMs"] >= 0 and e["at"] and e["reason"] for e in events)
        assert len(events) == len(await reopened.history(job_id, after=0, limit=200))
        if audio:
            assert {"synthesis", "alignment", "upload_audio", "upload_timing", "repair_timing"} <= {
                e["stage"] for e in events
            }
            assert [e["httpStatus"] for e in events if e["stage"] == "completed"] == [422, 200]
            assert "repair_audio" not in {e["stage"] for e in events}
        elif case == "text":
            attempts = [e for e in events if e["stage"] == "completed"]
            assert [e["httpStatus"] for e in attempts] == [503, 599, 200]
            assert [e["attempt"] for e in attempts] == [1, 2, 3]
            assert len({e["requestId"] for e in attempts}) == 3
            assert sum(e["stage"] == "ocr" for e in events) == 1
        elif case == "empty":
            assert "Skip audio" in events[-1]["reason"]
        else:
            assert any(
                e["stage"] == "ocr"
                and e["outcome"] == "failed"
                and e["code"] == "SOURCE_INVALID"
                and e["causeCode"] == "INVALID_IMAGE_FORMAT"
                for e in events
            )
            assert any(
                e["stage"] == "failed"
                and e["httpStatus"] == 200
                and "failure report" in e["reason"]
                for e in events
            )
            assert not any(e["stage"] == "completed" for e in events)
            assert len(await reopened.history(retry_id, after=0, limit=200)) == 2
        await reopened.clear()
        assert not await reopened.history(job_id, after=0, limit=100)


async def read_history(settings, store, job_id):
    app = create_app(settings=settings, store=store)
    root = f"/api/jobs/{job_id}/history"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://ai.test"
    ) as api:

        async def get(target):
            return await api.get(target, headers=headers(b"in", "GET", target, b""))

        assert (await api.get(root)).status_code == 401
        assert (
            await api.get(root + "?limit=2", headers=headers(b"in", "GET", root, b""))
        ).status_code == 401
        unknown = await get(f"/api/jobs/{uuid4()}/history")
        assert unknown.status_code == 404 and unknown.json()["stage"] == "history"
        for invalid in ("limit=0", "limit=201", "after=-1"):
            assert (await get(root + "?" + invalid)).status_code == 422
        events = []
        cursor = 0
        for _ in range(30):
            response = await get(f"{root}?after={cursor}&limit=3")
            assert response.status_code == 200
            data = response.json()
            assert data["jobId"] == str(job_id) and data["code"] == "HISTORY_READ"
            assert data["requestId"] == response.headers["x-request-id"]
            assert len(data["events"]) <= 3
            assert ARABIC_TEXT not in response.text and BACKEND not in response.text
            for event in data["events"]:
                assert event["id"] > cursor
                cursor = event["id"]
                events.append(event)
            if data["nextAfter"] is None:
                break
            assert data["nextAfter"] == cursor
        else:
            pytest.fail("History pagination did not terminate")
        assert (await get(root + f"?after={cursor}")).json()["events"] == []
        return events


def test_v2_is_explicit_and_isolated(tmp_path):
    config = make_settings(tmp_path).model_dump(
        exclude={"backend_to_ai_secret", "ai_to_backend_secret"}
    )
    config.update(backend_contract_v2=True, ocr_engine="auto", job_store_path=tmp_path / "jobs.db")
    for key in ("", "out"):
        with pytest.raises(ValueError, match="distinct"):
            Settings(**config, backend_to_ai_secret=key, ai_to_backend_secret="out")
    settings = Settings(**config, backend_to_ai_secret="in", ai_to_backend_secret="out")
    assert settings.job_store_path == tmp_path / "backend-v2" / "jobs.db"
    assert settings.scratch_dir == tmp_path / "scratch" / "backend-v2"
    settings.require_secrets()


def test_simulator_signatures_and_clock_boundary(monkeypatch):
    from ai_engine.domain.signature import signature, valid

    # Frozen Web Crypto results from HTML lines 131 and 147–150, test secret only.
    ts = "1797170000"
    assert (
        signature("test-only", "GET", b"/api/files/abc/get-download-url", ts, b"")
        == "26fd58e53acb8f331608bbe8049364f9da9519ebead3dca6cf8865017bb3a9d2"
    )
    args = ("test-only", "PATCH", b"/api/jobs/abc/failed?q=a%20b", ts, '{"reason":"خطأ"}'.encode())
    sig = "8b0f403b0b07de89977fb79ffc474589efbb4d153382bdb5a11cd328f6d5bff9"
    assert signature(*args) == sig
    for offset in (-301, -300, 0, 300, 301):
        monkeypatch.setattr(time, "time", lambda offset=offset: int(ts) + offset)
        assert valid(*args, sig) == (abs(offset) <= 300)


async def test_audio_completion_replay_and_missing_artifacts(tmp_path):
    from ai_engine.adapters.backend.v2 import BackendV2
    from ai_engine.adapters.http.retry import RetryPolicy
    from ai_engine.domain.callbacks import CallbackEnvelope
    from ai_engine.domain.enums import ArtifactType, CallbackKind
    from ai_engine.domain.errors import CallbackFailedError

    job_id = uuid4()
    with pytest.raises(ValueError):
        CallbackEnvelope(job_id, CallbackKind.PAGE_COMPLETED, page_number=1, artifacts=())
    envelope = CallbackEnvelope(
        job_id,
        CallbackKind.PAGE_COMPLETED,
        page_number=1,
        artifacts=((ArtifactType.AUDIO, "a"), (ArtifactType.JSON, "j")),
    )
    sent = []

    def backend(req):
        assert req.method == "PATCH" and req.url.path == f"/api/jobs/{job_id}/completed"
        sent.append(req.content)
        if len(sent) == 1:
            return httpx.Response(422, json={"errorCode": "MISSING_ARTIFACTS"})
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        adapter = BackendV2(BACKEND, client, "out", tmp_path, RetryPolicy())
        with pytest.raises(CallbackFailedError, match="MISSING_ARTIFACTS"):
            await adapter.send(envelope)
        assert len(sent) == 1
        await adapter.send(envelope)
        await adapter.send(envelope)
        assert sent == [sent[0]] * 3


async def test_v2_route_and_persistence_diagnostics(tmp_path):
    from ai_engine.api.deps import get_accept_job

    class Unavailable(InMemoryJobStore):
        async def accept(self, job, **kwargs):
            raise RuntimeError("private database details")

    settings = Settings(
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        source_url_allowed_hosts=["fake-backend.test"],
        scratch_dir=tmp_path,
    )
    app = create_app(settings=settings, store=Unavailable())
    path = "/api/jobs"
    raw = json.dumps(
        dict(
            jobId=str(uuid4()),
            fileId="source",
            jobType="PAGE_TEXT_EXTRACTION",
            sourceDownloadUrl=BACKEND + "/source",
        )
    ).encode()
    auth = headers(b"in", "POST", path, raw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://ai.test",
    ) as api:
        for route, status in [("/api/unknown", 404), (path, 405)]:
            response = await api.get(route)
            assert response.status_code == status and response.json()["stage"] == "route"
            assert (
                response.json()["reason"]
                and response.json()["requestId"] == response.headers["x-request-id"]
            )
        response = await api.post(path, content=raw, headers=auth)
        assert response.status_code == 503
        assert response.json()["stage"] == "enqueue" and "persisted" in response.json()["reason"]
        assert "private database" not in response.text

        def crash():
            raise RuntimeError("private database details")

        app.dependency_overrides[get_accept_job] = crash
        response = await api.post(path, content=raw, headers=auth)
        assert response.status_code == 500 and response.json()["code"] == "INTERNAL_ERROR"
        assert response.json()["requestId"] == response.headers["x-request-id"]
        assert "private database" not in response.text


async def test_v2_attempts_log_status_and_cause_without_payload(tmp_path):
    from structlog.testing import capture_logs

    from ai_engine.adapters.backend import v2
    from ai_engine.adapters.http.retry import RetryPolicy

    ids = []

    def backend(request):
        ids.append(request.headers["x-request-id"])
        if len(ids) == 1:
            raise httpx.ReadTimeout("sensitive text")
        if len(ids) == 2:
            return httpx.Response(503, text="sensitive text")
        return httpx.Response(200, json={"url": "https://example.test/sensitive"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        adapter = v2.BackendV2(
            BACKEND, client, "out", tmp_path, RetryPolicy(base_delay=0.001, max_delay=0.01)
        )
        with capture_logs() as events:
            await adapter.get_download_url("source")
        records = [e for e in events if e["event"] == "backend.exchange"]
        assert [r["status"] for r in records] == [None, 503, 200]
        assert [r["attempt"] for r in records] == [1, 2, 3]
        assert [r["request_id"] for r in records] == ids and len(set(ids)) == 3
        assert records[0]["reason"] == "ReadTimeout" and "sensitive" not in str(records)
