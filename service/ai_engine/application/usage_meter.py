"""Persist one stage's paid-call usage and count its cost (spec 025).

Used by both job runners after a stage that may call a paid provider. Saving usage must
never fail a page -- the page's work is done and billed either way -- so a sink error is
logged and swallowed here, deliberately, and only here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from ai_engine.application.job_cost import limit_estimate
from ai_engine.domain.errors import PROGRAMMING_ERRORS
from ai_engine.domain.job import Job
from ai_engine.domain.usage import PriceTable, UsageRecord, cost_of
from ai_engine.observability.logging import get_logger
from ai_engine.observability.metrics import COST_TODAY, COST_USD, Metrics
from ai_engine.ports.usage import UsageSink

log = get_logger(__name__)


class UsageMeter:
    def __init__(
        self,
        *,
        sink: UsageSink,
        prices: PriceTable,
        metrics: Metrics,
        ledger: Any = None,
    ) -> None:
        self._sink = sink
        self._prices = prices
        self._metrics = metrics
        self._ledger = ledger  # a CostLedger: one line per record, and today's total

    async def save(self, job: Job, records: Sequence[UsageRecord]) -> None:
        if not records:
            return
        tier = job.quality_tier.value
        priced = []
        for record in records:
            usd = cost_of(record, self._prices)
            priced.append((record, usd, limit_estimate(record, self._prices)))
            if usd:
                self._metrics.inc(
                    COST_USD,
                    {"provider": record.provider, "model": record.model, "tier": tier},
                    amount=usd,
                )
        try:
            await self._sink.write(records, job_id=str(job.job_id), tier=tier)
        except PROGRAMMING_ERRORS:
            raise
        except Exception as exc:
            log.warning("usage.save_failed", records=len(records), error=type(exc).__name__)
        if self._ledger is None:
            return
        try:
            await asyncio.to_thread(
                self._ledger.add_usage,
                priced,
                job_id=str(job.job_id),
                job_type=job.job_type.value,
            )
        except PROGRAMMING_ERRORS:
            raise
        except Exception as exc:
            log.warning("cost_ledger.append_failed", records=len(priced), error=type(exc).__name__)
        self._metrics.set(COST_TODAY, self._ledger.spent_today())
