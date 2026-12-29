"""API cost in V2: the history `cost` event, the optional callback field, GET /api/costs and
the daily dollar limit, through the real API, worker and outbox against the V2 fake."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from ai_engine.adapters.persistence.cost_ledger import CostLedger, ledger_entry
from ai_engine.adapters.persistence.memory import InMemoryJobStore
from ai_engine.api.app import create_app
from ai_engine.config.settings import Settings, load_price_table
from ai_engine.domain.usage import UsageRecord, cost_of
from ai_engine.observability import usage
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker
from tests.e2e.test_job_a_end_to_end import BACKEND, make_settings
from tests.e2e.v2_fakes import FakeBackend, Ocr, headers


class PaidOcr(Ocr):
    """Bills two Gemini calls per page, one of them on a model the price table lacks."""

    provider = "gemini"
    model_id = "gemini-3.8-flash"

    def extract_page(self, *, page_image, pdf_path, page_number):
        usage.record("gemini", "gemini-3.8-flash", "ocr", input_tokens=2000, output_tokens=400)
        usage.record("gemini", "gemini-unpriced-test", "ocr", input_tokens=10)
        return super().extract_page(
            page_image=page_image, pdf_path=pdf_path, page_number=page_number
        )


def v2_settings(tmp_path, **extra) -> Settings:
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
        job_store="memory",
        job_store_path=tmp_path / "jobs.db",
        cost_ledger_dir=tmp_path / "costs",
        **extra,
    )
    return Settings(**config)


async def submit(app, job_id) -> None:
    raw = json.dumps(
        {
            "jobId": str(job_id),
            "fileId": "source",
            "sourceDownloadUrl": BACKEND + "/source",
            "jobType": "PAGE_TEXT_EXTRACTION",
        }
    ).encode()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://ai.test"
    ) as api:
        response = await api.post(
            "/api/jobs", content=raw, headers=headers(b"in", "POST", "/api/jobs", raw)
        )
    assert response.status_code == 202


async def signed_get(app, target: str, *, sign: bool = True) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://ai.test"
    ) as api:
        return await api.get(target, headers=headers(b"in", "GET", target, b"") if sign else {})


async def run_one(tmp_path, **extra):
    settings = v2_settings(tmp_path, **extra)
    store = InMemoryJobStore(callback_backoff_base=0)
    ledger = CostLedger(settings.cost_ledger_dir)
    ledger.load()
    app = create_app(settings=settings, store=store, cost_ledger=ledger)
    job_id = uuid4()
    await submit(app, job_id)
    backend = FakeBackend()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        worker = build_worker(
            settings=settings,
            store=store,
            metrics=Metrics(),
            http_client=client,
            ocr=PaidOcr(),
            cost_ledger=ledger,
        )
        job = await store.claim_job("costs-test")
        await worker.run_job(job)
    return app, store, backend, job_id, ledger


@pytest.mark.parametrize("include", [False, True])
async def test_a_finished_job_reports_its_cost(tmp_path, include):
    app, _store, backend, job_id, _ = await run_one(tmp_path, callback_include_cost=include)

    history = await signed_get(app, f"/api/jobs/{job_id}/history")
    events = history.json()["events"]
    [cost_event] = [e for e in events if e["stage"] == "cost"]
    assert cost_event["outcome"] == "recorded"
    cost = cost_event["cost"]
    assert cost["calls"] == 2 and cost["unpricedCalls"] == 1
    priced = UsageRecord("gemini", "gemini-3.8-flash", "ocr", input_tokens=2000, output_tokens=400)
    assert cost["usd"] == pytest.approx(cost_of(priced, load_price_table(v2_settings(tmp_path))))
    assert cost["byProvider"]["gemini"]["inputTokens"] == 2010
    assert cost_event["reason"] == f"API cost ${cost['usd']:.4f} (2 paid calls, 1 unpriced)"
    assert all(e["cost"] is None for e in events if e["stage"] != "cost")

    [(_, suffix, body)] = backend.patches
    assert suffix == "completed"
    if include:
        assert body["cost"] == cost
    else:
        assert "cost" not in body


async def test_costs_endpoint_is_signed_and_reads_the_ledger(tmp_path):
    app, *_, ledger = await run_one(tmp_path, cost_limit_usd_per_day=5)
    today = datetime.now(UTC).date()

    assert (await signed_get(app, "/api/costs", sign=False)).status_code == 401
    response = await signed_get(app, "/api/costs")
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == "COSTS_READ"
    assert body["from"] == body["to"] == today.isoformat()
    assert body["totalUsd"] == pytest.approx(ledger.spent_today())
    assert body["spentTodayUsd"] == pytest.approx(ledger.spent_today())
    assert body["unpricedCalls"] == 1 and body["limitUsdPerDay"] == 5
    assert body["pricesAsOf"]
    [day] = body["days"]
    assert day["date"] == today.isoformat()
    assert set(day["byProvider"]) == {"gemini"}
    assert set(day["byJobType"]) == {"PAGES_IMG_AND_TEXT_EXTRACTION"}

    start = (today - timedelta(days=91)).isoformat()
    week = await signed_get(app, f"/api/costs?from={start}&to={today.isoformat()}")
    assert week.status_code == 200 and len(week.json()["days"]) == 92
    for bad in (
        f"from={(today - timedelta(days=92)).isoformat()}&to={today.isoformat()}",
        f"from={today.isoformat()}&to={(today - timedelta(days=1)).isoformat()}",
        "from=2026-13-01",
        "to=yesterday",
    ):
        refused = await signed_get(app, f"/api/costs?{bad}")
        assert refused.status_code == 422, bad


async def test_the_daily_limit_parks_a_paid_job_until_midnight(tmp_path):
    settings = v2_settings(tmp_path, cost_limit_usd_per_day=1.0)
    ledger = CostLedger(settings.cost_ledger_dir)
    ledger.load()
    spent = UsageRecord(provider="gemini", model="gemini-3.8-flash", operation="ocr")
    ledger.append([ledger_entry(spent, 1.0, job_id="earlier", job_type="x")])
    store = InMemoryJobStore(callback_backoff_base=0)
    app = create_app(settings=settings, store=store, cost_ledger=ledger)
    job_id = uuid4()
    await submit(app, job_id)
    ocr = PaidOcr()
    backend = FakeBackend()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        worker = build_worker(
            settings=settings,
            store=store,
            metrics=Metrics(),
            http_client=client,
            ocr=ocr,
            cost_ledger=ledger,
        )
        job = await store.claim_job("costs-test")
        await worker.run_job(job)
    assert ocr.calls == [] and backend.patches == []
    events = (await signed_get(app, f"/api/jobs/{job_id}/history")).json()["events"]
    [deferred] = [e for e in events if e["stage"] == "processing"]
    assert deferred["outcome"] == "deferred" and deferred["code"] == "COST_LIMIT_REACHED"
    assert not [e for e in events if e["stage"] == "cost"], "not finished: no cost yet"
    assert (await store.get(job_id)).state.value == "RUNNING"
