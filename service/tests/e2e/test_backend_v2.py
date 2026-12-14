"""Exercise the real API, SQLite ledger, worker and outbox against a V2 HTTP fake."""

import hashlib
import hmac
import io
import json
import time
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.api.app import create_app
from ai_engine.artifacts.tokenizer import tokenize
from ai_engine.config.settings import Settings
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.test_job_b_end_to_end import ARABIC_TEXT, perfect_transcriber


def headers(secret, method, path, body, age=0):
    timestamp = str(int(time.time()) - age)
    message = f"{method}\n{path}\n{timestamp}\n{hashlib.sha256(body).hexdigest()}"
    return {
        "X-Timestamp": timestamp,
        "X-Signature": hmac.digest(secret, message.encode(), "sha256").hex(),
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize("case", ["text", "empty", "audio", "invalid"])
async def test_v2(tmp_path, case):
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
        job_store_path=tmp_path / "jobs.db",
    )
    settings = Settings(**config)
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
            assert (
                await api.post(path, content=raw, headers=headers(key, "POST", path, raw, age))
            ).status_code == 401
        auth = headers(b"in", "POST", path, raw)
        assert (await api.post(path, content=b"{", headers=auth)).status_code == 401
        assert (await api.post("/api/jobs", content=raw, headers=auth)).status_code == 401
        assert (await api.post(path, content=raw)).status_code == 401
        for legacy in (
            {"folderId": "folder"},
            {"pathPrefix": "prefix"},
            {"jobType": "PAGES_IMG_AND_TEXT_EXTRACTION"},
        ):
            old = json.dumps(payload | legacy).encode()
            assert (
                await api.post(path, content=old, headers=headers(b"in", "POST", path, old))
            ).status_code == 422
        assert (await api.post(path, content=raw + b" ", headers=auth)).status_code == 401
        assert (await api.post(path, content=raw, headers=auth)).status_code == 202
        changed = json.dumps(dict(payload, fileId="other")).encode()
        duplicate = await api.post(
            path, content=changed, headers=headers(b"in", "POST", path, changed)
        )
        assert duplicate.status_code == 202 and duplicate.json()["duplicate"]
    job = await store.claim_job("v2-test")
    assert job.job_id == job_id and await store.claim_job("v2-test") is None
    assert job.file_id == "source"
    puts = []
    reports = []
    batches = []
    calls = []

    class Ocr:
        def extract_page(self, *, page_image, pdf_path, page_number):
            assert pdf_path is None and page_image.startswith(b"\xff\xd8")
            calls.append(page_number)
            return tokenize(ARABIC_TEXT if case == "text" else "", 1), None

    def backend(req):
        target = req.url.path
        assert "authorization" not in req.headers
        if target in ("/source", "/fresh") or req.method == "PUT":
            assert "x-signature" not in req.headers and "x-timestamp" not in req.headers
            if req.method == "PUT":
                assert req.headers["x-ticket"] == target[1:]
                entry = next(f for f in batches[0]["files"] if f["clientRef"] == target[1:])
                assert (
                    int(req.headers["Content-Length"]) == entry["sizeInBytes"] == len(req.content)
                )
                assert req.headers["Content-Type"] == entry["contentType"]
                puts.append((target, req.content))
                return httpx.Response(200)
            if target == "/source":
                return httpx.Response(403)
            buf = io.BytesIO()
            Image.new("RGB", (20, 20), "white").save(buf, "PNG")
            return httpx.Response(
                200,
                content=ARABIC_TEXT.encode()
                if audio
                else b"bad"
                if case == "invalid"
                else buf.getvalue(),
            )
        ts = req.headers["x-timestamp"]
        msg = f"{req.method}\n{target}\n{ts}\n{hashlib.sha256(req.content).hexdigest()}"
        assert req.headers["x-signature"] == hmac.digest(b"out", msg.encode(), "sha256").hex()
        if target == "/api/files/source/get-download-url":
            assert req.method == "GET" and req.content == b""
            return httpx.Response(200, json={"url": BACKEND + "/fresh"})
        body = json.loads(req.content)
        if target == "/api/files/initialize-upload/batch":
            assert req.method == "POST" and set(body) == {"jobId", "files"}
            entries = {f["clientRef"]: f for f in body["files"]}
            assert set(entries) == ({"audio", "timing"} if audio else {"text"})
            for ref, entry in entries.items():
                assert set(entry) == {"clientRef", "fileName", "contentType", "sizeInBytes"}
                assert entry["fileName"].endswith(
                    {"audio": ".wav", "timing": ".json", "text": ".txt"}[ref]
                )
                assert (
                    entry["contentType"].split(";")[0]
                    == {"audio": "audio/wav", "timing": "application/json", "text": "text/plain"}[
                        ref
                    ]
                )
            batches.append(body)
            assert body["jobId"] == str(job_id)
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "clientRef": ref,
                            "fileId": ref,
                            "upload": {
                                "url": BACKEND + "/" + ref,
                                "requiredHeaders": {
                                    "x-ticket": ref,
                                    "Content-Length": str(entries[ref]["sizeInBytes"]),
                                    "Content-Type": entries[ref]["contentType"],
                                },
                            },
                        }
                        for ref in reversed([f["clientRef"] for f in body["files"]])
                    ]
                },
            )
        assert req.method == "PATCH"
        assert target == f"/api/jobs/{job_id}/" + ("failed" if case == "invalid" else "completed")
        reports.append(body)
        if audio and len(reports) == 1:
            return httpx.Response(
                422, json={"errorCode": "FILE_NOT_UPLOADED", "fileIds": ["timing"]}
            )
        if case == "text" and len(reports) <= 2:
            return httpx.Response(503 if len(reports) == 1 else 599)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        worker = build_worker(
            settings=settings,
            store=store,
            metrics=Metrics(),
            http_client=client,
            ocr=Ocr(),
            tts=SyntheticTts(),
            transcriber=perfect_transcriber(ARABIC_TEXT),
        )
        await worker.run_job(job)
    assert reports and not await store.pending_callbacks(limit=100)
    assert len(batches) == int(case in ("audio", "text"))
    assert calls == ([1] if case in ("text", "empty") else [])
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
    await store.close()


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
