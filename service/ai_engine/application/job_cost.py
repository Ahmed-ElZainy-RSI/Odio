"""What one job cost, for its history and (optionally) its callback.

The shape is part of the V2 additions (docs/v2-stateless-addendum.md)::

    {"usd": 0.0123, "calls": 2, "cachedCalls": 0, "unpricedCalls": 0,
     "byProvider": {"gemini": {"usd": ..., "calls": ..., "unpricedCalls": ...,
                               "inputTokens": ..., "outputTokens": ..., "chars": ...,
                               "audioMs": ..., "pages": ..., "images": ...}}}

``usd`` sums the priced calls only; ``unpricedCalls`` says how many could not be priced, so
an unknown price is never shown as $0 without saying so. A cache hit costs nothing and is
counted in ``cachedCalls`` only.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from ai_engine.domain.usage import PriceTable, UsageRecord, cost_of

_UNITS = (
    ("inputTokens", "input_tokens"),
    ("outputTokens", "output_tokens"),
    ("chars", "chars"),
    ("audioMs", "audio_ms"),
    ("pages", "pages"),
    ("images", "images"),
)


def job_cost(records: Iterable[UsageRecord], prices: PriceTable) -> dict[str, Any]:
    usd = 0.0
    calls = cached = unpriced = 0
    by_provider: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.cached:
            cached += 1
            continue
        line = by_provider.setdefault(
            record.provider,
            {"usd": 0.0, "calls": 0, "unpricedCalls": 0} | {name: 0 for name, _ in _UNITS},
        )
        calls += 1
        line["calls"] += 1
        for name, attribute in _UNITS:
            line[name] += getattr(record, attribute)
        price = cost_of(record, prices)
        if price is None:
            unpriced += 1
            line["unpricedCalls"] += 1
        else:
            usd += price
            line["usd"] += price
    for line in by_provider.values():
        line["usd"] = round(line["usd"], 6)
    return {
        "usd": round(usd, 6),
        "calls": calls,
        "cachedCalls": cached,
        "unpricedCalls": unpriced,
        "byProvider": dict(sorted(by_provider.items())),
    }


def describe(cost: dict[str, Any]) -> str:
    """The history reason, e.g. ``API cost $0.0123 (2 paid calls)``."""
    calls = cost["calls"]
    text = f"API cost ${cost['usd']:.4f} ({calls} paid call{'' if calls == 1 else 's'}"
    if cost["unpricedCalls"]:
        text += f", {cost['unpricedCalls']} unpriced"
    return text + ")"


class JobCosts:
    """Prices a job's usage from the usage sink."""

    def __init__(self, sink: Any, prices: PriceTable) -> None:
        self._sink = sink
        self._prices = prices

    async def of(self, job_id: UUID | str) -> dict[str, Any]:
        return job_cost(await self._sink.records(job_id=str(job_id)), self._prices)
