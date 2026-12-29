"""API cost handling: the ledger on disk, the daily dollar limit and the cost of one job."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ai_engine.adapters.persistence.cost_ledger import (
    CostLedger,
    CostLimitedBudget,
    ledger_entry,
)
from ai_engine.adapters.persistence.rate_budget import UnlimitedBudget
from ai_engine.adapters.persistence.usage_store import InMemoryUsageSink
from ai_engine.application.job_cost import (
    job_cost,
    limit_estimate,
    priced_providers,
    unpriced_models,
)
from ai_engine.application.usage_meter import UsageMeter
from ai_engine.config.settings import Settings
from ai_engine.domain.enums import QualityTier
from ai_engine.domain.errors import CostUnpricedError, ErrorCode, RateLimitedError
from ai_engine.domain.usage import PriceTable, UsageRecord
from ai_engine.observability.metrics import COST_LIMIT, COST_TODAY, Metrics
from tests.e2e.test_job_a_end_to_end import REPO_ROOT
from tests.unit.test_verified_tier_routing import job

PRICES = PriceTable.from_toml((REPO_ROOT / "config/prices.toml").read_text(encoding="utf-8"))
NOON = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def rec(**kw) -> UsageRecord:
    base = {
        "provider": "gemini",
        "model": "gemini-3.8-flash",
        "operation": "ocr",
        "at": NOON.isoformat(),
        "stage": "extraction",
        "page": 1,
    }
    return UsageRecord(**(base | kw))


def entry(usd: float | None, **kw) -> dict:
    record = rec(**kw)
    return ledger_entry(record, usd, job_id="job-1", job_type="PAGES_IMG_AND_TEXT_EXTRACTION")


# ── the ledger ──────────────────────────────────────────────────────────────────────────


def test_each_record_is_one_json_line_in_the_utc_days_file(tmp_path: Path) -> None:
    ledger = CostLedger(tmp_path, clock=Clock())
    ledger.load()
    ledger.append([entry(0.5, input_tokens=10, output_tokens=2), entry(None, model="mystery")])
    lines = (tmp_path / "costs-2026-12-28.jsonl").read_text(encoding="utf-8").splitlines()
    first, second = (json.loads(line) for line in lines)
    assert first == {
        "at": NOON.isoformat(),
        "job_id": "job-1",
        "job_type": "PAGES_IMG_AND_TEXT_EXTRACTION",
        "provider": "gemini",
        "model": "gemini-3.8-flash",
        "operation": "ocr",
        "stage": "extraction",
        "page": 1,
        "input_tokens": 10,
        "output_tokens": 2,
        "chars": 0,
        "audio_ms": 0,
        "pages": 0,
        "images": 0,
        "cost_usd": 0.5,
        "unpriced": False,
        "cached": False,
        "limit_usd": 0.5,
    }
    assert second["cost_usd"] is None and second["unpriced"] is True
    assert ledger.spent_today() == pytest.approx(0.5)


def test_totals_survive_a_restart(tmp_path: Path) -> None:
    clock = Clock()
    first = CostLedger(tmp_path, clock=clock)
    first.load()
    first.append([entry(1.25), entry(0.25)])
    first.append([entry(2.0, at=(NOON - timedelta(days=3)).isoformat())])  # this month

    again = CostLedger(tmp_path, clock=clock)
    again.load()
    assert again.spent_today() == pytest.approx(1.5)
    assert again.month_to_date() == pytest.approx(3.5)


def test_without_a_folder_totals_are_kept_in_memory(tmp_path: Path) -> None:
    ledger = CostLedger(None, clock=Clock())
    ledger.load()
    ledger.append([entry(0.75)])
    assert ledger.spent_today() == pytest.approx(0.75)
    assert list(tmp_path.iterdir()) == []
    [(day, totals)] = ledger.days(NOON.date(), NOON.date())
    assert day == NOON.date() and totals.usd == pytest.approx(0.75)


def test_a_new_utc_day_starts_from_zero(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 12, 28, 23, 59, tzinfo=UTC))
    ledger = CostLedger(tmp_path, clock=clock)
    ledger.load()
    ledger.append([entry(3.0)])
    clock.now = datetime(2026, 12, 29, 0, 0, 1, tzinfo=UTC)
    assert ledger.spent_today() == 0.0


def test_files_past_retention_are_deleted_at_startup_and_daily(tmp_path: Path) -> None:
    clock = Clock()
    old = tmp_path / "costs-2026-11-27.jsonl"  # 31 days before NOON
    kept = tmp_path / "costs-2026-11-28.jsonl"  # 30 days before NOON
    other = tmp_path / "notes.txt"
    for path in (old, kept, other):
        path.write_text("{}\n", encoding="utf-8")
    ledger = CostLedger(tmp_path, retention_days=30, clock=clock)
    ledger.load()
    assert not old.exists() and kept.exists() and other.exists()

    clock.now = NOON + timedelta(days=1)
    ledger.maintain()  # once a day
    assert not kept.exists()


def test_days_reads_the_files_by_provider_and_job_type(tmp_path: Path) -> None:
    clock = Clock()
    ledger = CostLedger(tmp_path, clock=clock)
    ledger.load()
    ledger.append([entry(1.0), entry(None, provider="lighton", model="x")])
    tts = rec(operation="tts", at=NOON.isoformat())
    ledger.append(
        [ledger_entry(tts, 0.5, job_id="j2", job_type="PAGE_AUDIO_AND_TEXT_TIMING_GENERATION")]
    )
    (tmp_path / "costs-2026-12-28.jsonl").open("a", encoding="utf-8").write("not json\n")
    days = dict(ledger.days(date(2026, 12, 27), date(2026, 12, 28)))
    assert days[date(2026, 12, 27)].usd == 0
    today = days[date(2026, 12, 28)].to_wire(date(2026, 12, 28))
    assert today["usd"] == pytest.approx(1.5)
    assert today["unpricedCalls"] == 1 and today["calls"] == 3
    assert today["byProvider"]["gemini"]["usd"] == pytest.approx(1.5)
    assert today["byProvider"]["lighton"] == {"usd": 0.0, "calls": 1, "unpricedCalls": 1}
    assert today["byJobType"]["PAGE_AUDIO_AND_TEXT_TIMING_GENERATION"]["usd"] == pytest.approx(0.5)


# ── the meter writes the ledger ─────────────────────────────────────────────────────────


async def test_the_meter_appends_every_record_and_reports_today(tmp_path: Path) -> None:
    metrics = Metrics()
    ledger = CostLedger(tmp_path)
    ledger.load()
    meter = UsageMeter(sink=InMemoryUsageSink(), prices=PRICES, metrics=metrics, ledger=ledger)
    now = datetime.now(UTC).isoformat()
    await meter.save(
        job(QualityTier.FAST),
        [rec(at=now, input_tokens=1_000_000), rec(at=now, model="not-in-the-table", pages=1)],
    )
    [path] = tmp_path.glob("costs-*.jsonl")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["unpriced"] for line in lines] == [False, True]
    assert lines[1]["cost_usd"] is None, "unpriced is unknown, never $0"
    assert ledger.spent_today() == pytest.approx(lines[0]["cost_usd"])
    assert metrics._fallback._gauges[(COST_TODAY, ())] == pytest.approx(ledger.spent_today())


async def test_a_ledger_failure_never_fails_the_page(tmp_path: Path) -> None:
    class Broken(CostLedger):
        def append(self, entries):
            raise OSError("disk full")

    meter = UsageMeter(
        sink=InMemoryUsageSink(), prices=PRICES, metrics=Metrics(), ledger=Broken(tmp_path)
    )
    await meter.save(job(QualityTier.FAST), [rec()])  # logged, not raised


# ── the daily dollar limit ──────────────────────────────────────────────────────────────


async def test_the_limit_allows_below_and_refuses_at_the_threshold(tmp_path: Path) -> None:
    clock = Clock(datetime(2026, 12, 28, 18, 0, tzinfo=UTC))
    ledger = CostLedger(tmp_path, clock=clock)
    ledger.load()
    metrics = Metrics()
    budget = CostLimitedBudget(UnlimitedBudget(), ledger, 2.0, metrics=metrics, clock=clock)
    assert metrics._fallback._gauges[(COST_LIMIT, ())] == 2.0
    ledger.append([entry(1.99)])
    await budget.acquire("gemini")  # below: allowed

    ledger.append([entry(0.01)])
    with pytest.raises(RateLimitedError) as caught:
        await budget.acquire("gemini")
    assert caught.value.reason.code is ErrorCode.COST_LIMIT_REACHED
    assert caught.value.retryable
    assert caught.value.retry_after_seconds == pytest.approx(6 * 3600)
    assert "Daily API spend limit of $2.00 reached; resets at 00:00 UTC" in str(caught.value)
    await budget.acquire("local")  # free work is never refused


async def test_the_limit_delegates_to_the_call_budget(tmp_path: Path) -> None:
    calls: list[str] = []

    class Inner(UnlimitedBudget):
        async def acquire(self, provider, *, cost=1):
            calls.append(provider)

    budget = CostLimitedBudget(Inner(), CostLedger(None), 5.0)
    await budget.acquire("gemini")
    assert calls == ["gemini"] and await budget.usage() == []


def test_cost_limit_reached_is_retryable_and_rate_limited_over_http() -> None:
    code = ErrorCode.COST_LIMIT_REACHED
    assert code.retryable and code.http_status == 429 and "spend limit" in code.safe_message


# ── settings ────────────────────────────────────────────────────────────────────────────


def test_cost_settings_defaults_and_bounds() -> None:
    settings = Settings()
    assert settings.cost_ledger_dir is None
    assert settings.cost_ledger_retention_days == 365
    assert settings.cost_limit_usd_per_day is None
    assert settings.callback_include_cost is False
    for bad in ({"cost_limit_usd_per_day": 0}, {"cost_ledger_retention_days": 0}):
        with pytest.raises(ValueError):
            Settings(**bad)
    with pytest.raises(ValueError):
        Settings(cost_ledger_retention_days=3651)


# ── the cost of one job ─────────────────────────────────────────────────────────────────


def test_job_cost_sums_by_provider_and_counts_unpriced_apart() -> None:
    cost = job_cost(
        [
            rec(input_tokens=1_000_000),
            rec(output_tokens=1_000),
            rec(provider="lighton", model="unknown-model", pages=2),
            rec(cached=True, input_tokens=5),
        ],
        PRICES,
    )
    assert cost["calls"] == 3 and cost["cachedCalls"] == 1
    assert cost["unpricedCalls"] == 1
    assert cost["usd"] == pytest.approx(0.75 + 0.00375)
    assert cost["byProvider"]["gemini"]["inputTokens"] == 1_000_000, "a cache hit is not billed"
    assert cost["byProvider"]["gemini"]["outputTokens"] == 1_000
    assert cost["byProvider"]["lighton"] == {
        "usd": 0.0,
        "calls": 1,
        "unpricedCalls": 1,
        "inputTokens": 0,
        "outputTokens": 0,
        "chars": 0,
        "audioMs": 0,
        "pages": 2,
        "images": 0,
    }


def test_a_job_without_paid_calls_costs_nothing() -> None:
    assert job_cost([], PRICES) == {
        "usd": 0.0,
        "calls": 0,
        "cachedCalls": 0,
        "unpricedCalls": 0,
        "byProvider": {},
    }


# ── the limit cannot be fooled ──────────────────────────────────────────────────────────


def test_a_failed_write_is_still_counted_against_the_limit(tmp_path: Path) -> None:
    ledger = CostLedger(tmp_path, clock=Clock())
    ledger.load()
    (tmp_path / "costs-2026-12-28.jsonl").mkdir()  # the append cannot open it
    ledger.append([entry(4.0)])  # logged, not raised
    assert ledger.spent_today() == pytest.approx(4.0)
    assert ledger.counted_today() == pytest.approx(4.0)


def test_an_unpriced_call_counts_at_the_providers_highest_price(tmp_path: Path) -> None:
    mystery = rec(model="gemini-not-in-the-table", input_tokens=1_000_000)
    highest = max(
        p.cost(mystery)
        for p in PRICES.prices
        if p.provider == "gemini" and p.applies_on(NOON.date())
    )
    assert limit_estimate(mystery, PRICES) == pytest.approx(highest) and highest >= 0.75
    assert limit_estimate(rec(provider="nobody", model="m", pages=1), PRICES) is None

    ledger = CostLedger(tmp_path, clock=Clock())
    ledger.load()
    ledger.add_usage([(mystery, None, limit_estimate(mystery, PRICES))], job_id="j", job_type="t")
    assert ledger.spent_today() == 0.0, "reported as unpriced, not as a price"
    assert ledger.counted_today() == pytest.approx(highest)
    again = CostLedger(tmp_path, clock=Clock())
    again.load()
    assert again.counted_today() == pytest.approx(highest), "the estimate survives a restart"


async def test_a_provider_without_any_price_is_refused_when_a_limit_is_set() -> None:
    budget = CostLimitedBudget(
        UnlimitedBudget(),
        CostLedger(None),
        5.0,
        priced_providers=priced_providers(PRICES, NOON.date()),
    )
    await budget.acquire("gemini")
    with pytest.raises(CostUnpricedError) as caught:
        await budget.acquire("nobody-ai")
    assert caught.value.reason.code is ErrorCode.COST_UNPRICED
    assert not caught.value.retryable
    assert "add it to prices.toml" in str(caught.value)


def test_configured_models_without_a_price_are_listed() -> None:
    settings = Settings(
        ocr_engine="gemini", tts_engine="gemini", tts_gemini_model="gemini-mystery-tts"
    )
    assert unpriced_models(settings, PRICES, NOON.date()) == ["gemini/gemini-mystery-tts"]
    assert unpriced_models(Settings(ocr_engine="gemini"), PRICES, NOON.date()) == []


# ── every paid provider a job may call is under the limit ───────────────────────────────


class ProvidersVerifier:
    name = "fake-visual"
    providers = ("gemini", "lighton")

    def __init__(self) -> None:
        self.calls = 0

    def verify(self, *, page_image, tokens, page_number):  # pragma: no cover - must not run
        self.calls += 1
        raise AssertionError("the verifier ran past the spend limit")


async def test_the_limit_gates_the_verified_tiers_own_providers(tmp_path: Path) -> None:
    from ai_engine.adapters.persistence.memory import InMemoryJobStore
    from ai_engine.application.run_page_task import PageTaskExecutor, PageTaskSpec
    from tests.unit.test_verified_tier_routing import FakeOcr, FakeRenderer

    ledger = CostLedger(None)
    ledger.load()
    ledger.append([entry(3.0, at=datetime.now(UTC).isoformat())])
    budget = CostLimitedBudget(UnlimitedBudget(), ledger, 1.0)
    verifier = ProvidersVerifier()
    store = InMemoryJobStore()
    verified = job(QualityTier.VERIFIED)
    await store.accept(verified)
    await store.fan_out_pages(verified.job_id, 1)
    executor = PageTaskExecutor(
        store=store,
        renderer=FakeRenderer(),
        ocr=FakeOcr(),  # a free engine: only the verifier would pay
        uploader=None,  # type: ignore[arg-type]
        metrics=Metrics(),
        budget=budget,
        verifier=verifier,
    )
    spec = PageTaskSpec(job=verified, page_number=1, source_path="b.pdf", scratch_dir=tmp_path)
    outcome = await executor.run(spec)
    assert outcome.parked and outcome.error_code is ErrorCode.COST_LIMIT_REACHED
    assert verifier.calls == 0

    fast = PageTaskSpec(
        job=job(QualityTier.FAST), page_number=1, source_path="b.pdf", scratch_dir=tmp_path
    )
    await executor._gate_verifier(fast, FakeOcr())  # a fast page never calls the verifier


def test_the_visual_verifier_names_its_paid_providers() -> None:
    from pydantic import SecretStr

    from ai_engine.adapters.ai.verifier import build_visual_verifier

    settings = Settings(
        gemini_api_key=SecretStr("g"), lighton_api_key=SecretStr("l"), verifier="visual"
    )
    assert build_visual_verifier(settings).providers == ("gemini", "lighton")


def test_a_limit_with_an_unpriced_wired_provider_refuses_to_start(tmp_path: Path) -> None:
    from ai_engine.application.job_cost import require_enforceable_limit, wired_providers

    visual = Settings(enable_verified_tier=True, verifier="visual", ocr_engine="gemini")
    assert wired_providers(visual) >= {"gemini", "lighton"}
    with pytest.raises(ValueError, match="lighton has no current price"):
        require_enforceable_limit(visual, PRICES, NOON.date())
    require_enforceable_limit(Settings(ocr_engine="gemini"), PRICES, NOON.date())

    from tests.e2e.test_job_a_end_to_end import make_settings

    config = make_settings(tmp_path).model_dump() | {
        "ocr_engine": "lighton",
        "cost_limit_usd_per_day": 5.0,
    }
    import httpx

    from ai_engine.adapters.persistence.memory import InMemoryJobStore
    from ai_engine.worker import build_worker

    with pytest.raises(ValueError, match="COST_LIMIT_USD_PER_DAY"):
        build_worker(
            settings=Settings(**config),
            store=InMemoryJobStore(),
            metrics=Metrics(),
            http_client=httpx.AsyncClient(),
            ocr=object(),
        )


def test_a_call_with_no_price_and_no_estimate_counts_as_limit_reached(tmp_path: Path) -> None:
    ledger = CostLedger(tmp_path, clock=Clock())
    ledger.load()
    nobody = rec(provider="nobody-ai", model="m", pages=1)
    assert limit_estimate(nobody, PRICES) is None
    ledger.add_usage([(nobody, None, None)], job_id="j", job_type="t")
    assert ledger.counted_today() == float("inf"), "never zero"
    again = CostLedger(tmp_path, clock=Clock())
    again.load()
    assert again.counted_today() == float("inf"), "and still after a restart"


async def test_an_uncounted_call_refuses_the_next_paid_call(tmp_path: Path) -> None:
    clock = Clock()
    ledger = CostLedger(None, clock=clock)
    ledger.load()
    ledger.add_usage([(rec(provider="nobody-ai"), None, None)], job_id="j", job_type="t")
    budget = CostLimitedBudget(UnlimitedBudget(), ledger, 1000.0, clock=clock)
    with pytest.raises(RateLimitedError, match="no price to count"):
        await budget.acquire("gemini")
