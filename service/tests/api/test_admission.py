"""The stateless role's admission gate on ``POST /api/jobs``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.api.admission import AdmissionGate
from ai_engine.api.app import create_app
from ai_engine.config.settings import Settings
from ai_engine.observability.metrics import JOBS_ACCEPTED, Metrics
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.v2_fakes import headers

TEXT = "PAGES_IMG_AND_TEXT_EXTRACTION"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
    )
    return Settings(**config)


@pytest.fixture
def gate(store: InMemoryJobStore, metrics: Metrics) -> AdmissionGate:
    return AdmissionGate(store, max_queued=2, retry_after_seconds=30, metrics=metrics)


@pytest.fixture
def api(
    settings: Settings, store: InMemoryJobStore, metrics: Metrics, gate: AdmissionGate
) -> Iterator[TestClient]:
    app = create_app(settings=settings, store=store, metrics=metrics)
    app.state.gate = gate
    with TestClient(app) as client:
        yield client


def post(api: TestClient, job_id: UUID):
    raw = json.dumps(
        {
            "jobId": str(job_id),
            "fileId": "source",
            "sourceDownloadUrl": BACKEND + "/source",
            "jobType": "PAGE_TEXT_EXTRACTION",
        }
    ).encode()
    return api.post("/api/jobs", content=raw, headers=headers(b"in", "POST", "/api/jobs", raw))


def test_full_queue_returns_429_with_retry_after(api: TestClient, metrics: Metrics) -> None:
    assert [post(api, uuid4()).status_code for _ in range(2)] == [202, 202]
    refused = post(api, uuid4())
    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "30"
    assert refused.json()["code"] == "RATE_LIMITED"
    assert metrics.counter_value(JOBS_ACCEPTED, {"job_type": TEXT, "outcome": "busy"}) == 1


async def test_duplicate_is_accepted_even_when_the_queue_is_full(
    api: TestClient, store: InMemoryJobStore
) -> None:
    first = uuid4()
    assert [post(api, job_id).status_code for job_id in (first, uuid4())] == [202, 202]
    again = post(api, first)
    assert again.status_code == 202 and again.json()["duplicate"] is True
    assert await store.queued_count() == 2


def test_draining_gate_returns_503_for_new_jobs_only(
    api: TestClient, gate: AdmissionGate, metrics: Metrics
) -> None:
    known = uuid4()
    assert post(api, known).status_code == 202
    gate.draining = True
    refused = post(api, uuid4())
    assert refused.status_code == 503
    assert refused.headers["Retry-After"] == "30"
    assert refused.json()["code"] == "ENGINE_RESTARTING"
    assert post(api, known).status_code == 202
    assert metrics.counter_value(JOBS_ACCEPTED, {"job_type": TEXT, "outcome": "draining"}) == 1


def test_without_a_gate_new_jobs_are_never_refused(
    settings: Settings, store: InMemoryJobStore
) -> None:
    app = create_app(settings=settings, store=store, metrics=Metrics())
    with TestClient(app) as client:
        assert [post(client, uuid4()).status_code for _ in range(5)] == [202] * 5


def test_429_is_a_documented_response(api: TestClient) -> None:
    responses = api.get("/openapi.json").json()["paths"]["/api/jobs"]["post"]["responses"]
    assert "429" in responses


@pytest.mark.parametrize(
    ("name", "too_small"),
    [
        ("stateless_max_queued", 0),
        ("stateless_retry_after_seconds", 0),
        ("stateless_retain_seconds", 59),
        ("stateless_max_retained_jobs", 99),
    ],
)
def test_limit_settings_have_a_floor(name: str, too_small: int) -> None:
    with pytest.raises(ValueError, match=name):
        Settings(**{name: too_small})
