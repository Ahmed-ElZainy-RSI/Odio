"""`GET /api/costs`: API spend per UTC day, from the cost ledger. V2 only, signed."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from ai_engine.api.routers.jobs import SignedRoute
from ai_engine.api.schemas import PageJobError
from ai_engine.domain.errors import ValidationError

#: The longest range one request may read.
MAX_DAYS = 92

router = APIRouter(prefix="/api", tags=["costs"], route_class=SignedRoute)


@router.get(
    "/costs",
    responses={status_code: {"model": PageJobError} for status_code in (401, 422, 500)},
)
async def costs(
    request: Request,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    """Spend per UTC day from `from` to `to` (inclusive; both default to today, 92 days max)."""
    ledger = request.app.state.cost_ledger
    settings = request.app.state.settings
    today = ledger.today()
    end = end or today
    start = start or end
    if start > end:
        raise ValidationError("from must not be after to")
    if (end - start) > timedelta(days=MAX_DAYS - 1):
        raise ValidationError(f"the range may cover at most {MAX_DAYS} days")
    days = await asyncio.to_thread(ledger.days, start, end)
    [(_, spent_today)] = [(d, t) for d, t in days if d == today] or await asyncio.to_thread(
        ledger.days, today, today
    )
    request.state.result_code = "COSTS_READ"
    return {
        "code": "COSTS_READ",
        "from": start.isoformat(),
        "to": end.isoformat(),
        "totalUsd": round(sum(totals.usd for _, totals in days), 6),
        "unpricedCalls": sum(totals.unpriced_calls for _, totals in days),
        "limitUsdPerDay": settings.cost_limit_usd_per_day,
        "spentTodayUsd": round(spent_today.usd, 6),
        "days": [totals.to_wire(day) for day, totals in days],
        "pricesAsOf": request.app.state.prices_as_of,
    }
