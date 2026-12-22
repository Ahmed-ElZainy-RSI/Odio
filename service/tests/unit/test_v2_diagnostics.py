"""V2 failure details survive durable delivery without exposing upstream messages."""

import json
from time import monotonic

import httpx
import pytest
from PIL import Image

from ai_engine.adapters.ai.page_image import read_page_image
from ai_engine.adapters.ai.tts import GeminiTts
from ai_engine.adapters.backend.v2 import BackendV2, failure_action
from ai_engine.adapters.http.retry import RetryPolicy
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind
from ai_engine.domain.errors import (
    AiInferenceError,
    ErrorCode,
    SourceInvalidError,
    UploadFailedError,
)
from ai_engine.observability import history
from tests.e2e.test_job_a_end_to_end import BACKEND, make_job


class QuotaError(Exception):
    code = 429


@pytest.mark.parametrize(
    ("exc", "cause", "status"),
    [
        (QuotaError("private-data"), "PROVIDER_RATE_LIMITED", 429),
        (httpx.ReadTimeout("private-data"), "PROVIDER_TIMEOUT", None),
        (RuntimeError("429 private-data"), None, None),
    ],
)
async def test_provider_context_survives_restart(tmp_path, monkeypatch, exc, cause, status):
    tts = GeminiTts(client=object())

    def fail(*args):
        raise exc

    monkeypatch.setattr(tts, "_request", fail)
    job = make_job()
    db = tmp_path / "jobs.db"
    async with SqliteJobStore(db) as store:
        await store.accept(job)
        with history.tracking(store, job.job_id, True):
            await history.record("worker", "started", "Start", monotonic(), attempt=2)
            with pytest.raises(AiInferenceError) as caught:
                async with history.stage("synthesis", "Done"):
                    tts.synthesize("Hello")
            reason = caught.value.reason
            await store.enqueue_callback(
                CallbackEnvelope(
                    job.job_id,
                    CallbackKind.JOB_FAILED,
                    reason=reason,
                    measurements=history.summary(reason.code),
                )
            )
    requests = []

    def backend(request):
        requests.append(request.content)
        return httpx.Response(200)

    async with (
        SqliteJobStore(db) as reopened,
        httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client,
    ):
        event = (await reopened.history(job.job_id, after=0, limit=10))[-1]
        assert event.cause_code == cause and event.upstream_http_status == status
        assert event.http_status is None
        envelope = (await reopened.pending_callbacks())[0].envelope
        await BackendV2(BACKEND, client, "test", tmp_path, RetryPolicy(), diagnostics=True).send(
            envelope
        )
    assert b"private-data" not in requests[0]
    details = json.loads(requests[0])["diagnostics"]
    assert details.get("causeCode") == cause and details.get("upstreamHttpStatus") == status
    assert details["stage"] == "synthesis" and details["attempt"] == 2
    assert details["recommendedAction"] == "RETRY_NEW_JOB" and details["retryable"]
    assert "maxAttempts" not in details


@pytest.mark.parametrize(
    ("status", "body", "cause", "action"),
    [
        (403, b"", "UPLOAD_ACCESS_DENIED", "INVESTIGATE"),
        (403, b"<Code>ExpiredToken</Code>", "UPLOAD_URL_EXPIRED", "RETRY_NEW_JOB"),
        (503, b"", "RETRY_EXHAUSTED", "RETRY_NEW_JOB"),
    ],
)
async def test_storage_failure_context(tmp_path, status, body, cause, action):
    def storage(request):
        return httpx.Response(status, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(storage)) as client:
        adapter = BackendV2(
            BACKEND, client, "test", tmp_path, RetryPolicy(max_attempts=2, base_delay=0)
        )
        with pytest.raises(UploadFailedError) as caught:
            await adapter._put({"url": BACKEND + "/put", "requiredHeaders": {}}, b"file")
    context = caught.value.reason.context
    fields = context.fields()
    assert fields["causeCode"] == cause and fields["upstreamHttpStatus"] == status
    assert failure_action(ErrorCode.UPLOAD_FAILED, context.cause, status) == action
    if status == 503:
        assert fields["httpAttempts"] == fields["maxAttempts"] == 2
    else:
        assert "maxAttempts" not in fields


def test_distinguish_corruption_from_size(tmp_path, monkeypatch):
    image = tmp_path / "image"
    image.write_bytes(b"\x89PNG\r\n\x1a\ncorrupt")
    with pytest.raises(SourceInvalidError) as corrupt:
        read_page_image(str(image))
    assert corrupt.value.reason.context.cause == "IMAGE_CORRUPTED"
    Image.new("RGB", (10, 10)).save(image, "PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    with pytest.raises(SourceInvalidError) as large:
        read_page_image(str(image))
    assert large.value.reason.context.cause == "IMAGE_TOO_LARGE"


async def test_verified_review_warning_preserves_success(tmp_path):
    from ai_engine.domain.enums import ArtifactType

    reports = []

    def backend(request):
        assert request.url.path.endswith("/completed")
        reports.append(json.loads(request.content))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        adapter = BackendV2(BACKEND, client, "test", tmp_path, RetryPolicy(), diagnostics=True)
        await adapter.send(
            CallbackEnvelope(
                make_job().job_id,
                CallbackKind.PAGE_COMPLETED,
                page_number=1,
                image_input=True,
                artifacts=((ArtifactType.TEXT, "file"),),
                measurements={"wordCount": 40, "reviewCount": 2},
            )
        )
    info = reports[0]["diagnostics"]
    assert info["code"] == "OCR_COMPLETED" and info["warningCode"] == "OCR_UNCERTAIN"
    assert info["recommendedAction"] == "REVIEW_PAGE" and info["reviewCount"] == 2
