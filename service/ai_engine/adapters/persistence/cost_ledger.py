"""The API cost ledger and the daily dollar limit.

Every paid call's usage record becomes one JSON line in ``<dir>/costs-YYYY-MM-DD.jsonl``
(the UTC day of the call): who paid (job id and type), for what (provider, model,
operation, stage, page, units) and how much (``cost_usd``, or null when the price table
cannot price it -- unknown, never free). No URLs, no file contents, no secrets.

Without a folder nothing is written and the totals live in memory, so local development
is unchanged. With one, today's and this month's totals are rebuilt from the files at
startup, so a restart does not reset the daily limit.

:class:`CostLimitedBudget` wraps the provider call budget: before each paid call it
refuses once today's spend has reached ``COST_LIMIT_USD_PER_DAY``, exactly as an exhausted
call budget refuses (a retryable :class:`RateLimitedError`, so the page is parked), but
with its own code, ``COST_LIMIT_REACHED``, and a retry at 00:00 UTC. The check happens
before the call, so a call already in flight may overshoot the limit by its own cost.
"""

from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from ai_engine.domain.budget import FREE_PROVIDERS, BudgetUsage
from ai_engine.domain.errors import CostUnpricedError, ErrorCode, RateLimitedError
from ai_engine.domain.usage import UsageRecord
from ai_engine.observability.logging import get_logger
from ai_engine.observability.metrics import COST_LIMIT, Metrics

__all__ = ["CostLedger", "CostLimitedBudget", "DayCost", "build_cost_ledger", "ledger_entry"]

log = get_logger(__name__)

_FILE = re.compile(r"costs-(\d{4}-\d{2}-\d{2})\.jsonl")
_UNITS = ("input_tokens", "output_tokens", "chars", "audio_ms", "pages", "images")


def _now() -> datetime:
    return datetime.now(UTC)


def ledger_entry(
    record: UsageRecord,
    usd: float | None,
    *,
    job_id: str | None,
    job_type: str | None,
    limit_usd: float | None = None,
) -> dict[str, Any]:
    """One ledger line. ``usd`` None means the record could not be priced.

    ``limit_usd`` is what the daily limit counts: the price when there is one, else a
    conservative estimate (the provider's highest current price), else null.
    """
    return {
        "at": record.at,
        "job_id": job_id,
        "job_type": job_type,
        "provider": record.provider,
        "model": record.model,
        "operation": record.operation,
        "stage": record.stage,
        "page": record.page,
        **{unit: getattr(record, unit) for unit in _UNITS},
        "cost_usd": usd,
        "unpriced": usd is None,
        "cached": record.cached,
        "limit_usd": usd if usd is not None else limit_usd,
    }


@dataclass
class _Line:
    usd: float = 0.0
    calls: int = 0
    unpriced_calls: int = 0
    # What the daily limit counts: priced cost plus the estimates for unpriced calls.
    limit_usd: float = 0.0
    # Calls with neither a price nor an estimate: the limit treats the day as reached.
    uncounted: int = 0

    def add(self, entry: dict[str, Any]) -> None:
        self.calls += 1
        counted = entry.get("limit_usd", entry.get("cost_usd"))
        if counted is None:
            self.uncounted += 1
        else:
            self.limit_usd += float(counted)
        if entry.get("cost_usd") is None:
            self.unpriced_calls += 1
        else:
            self.usd += float(entry["cost_usd"])

    def to_wire(self) -> dict[str, Any]:
        return {
            "usd": round(self.usd, 6),
            "calls": self.calls,
            "unpricedCalls": self.unpriced_calls,
        }


@dataclass
class DayCost:
    """One UTC day's spend, in total and by provider and job type."""

    total: _Line = field(default_factory=_Line)
    by_provider: dict[str, _Line] = field(default_factory=dict)
    by_job_type: dict[str, _Line] = field(default_factory=dict)

    @property
    def usd(self) -> float:
        return self.total.usd

    @property
    def limit_usd(self) -> float:
        """Infinite once a call today could not be counted: never treat it as free."""
        return math.inf if self.total.uncounted else self.total.limit_usd

    @property
    def unpriced_calls(self) -> int:
        return self.total.unpriced_calls

    def add(self, entry: dict[str, Any]) -> None:
        self.total.add(entry)
        self.by_provider.setdefault(str(entry.get("provider") or "unknown"), _Line()).add(entry)
        self.by_job_type.setdefault(str(entry.get("job_type") or "unknown"), _Line()).add(entry)

    def to_wire(self, day: date) -> dict[str, Any]:
        return {
            "date": day.isoformat(),
            **self.total.to_wire(),
            "byProvider": {k: v.to_wire() for k, v in sorted(self.by_provider.items())},
            "byJobType": {k: v.to_wire() for k, v in sorted(self.by_job_type.items())},
        }


def _day_of(entry: dict[str, Any], fallback: date) -> date:
    try:
        return datetime.fromisoformat(str(entry["at"])).astimezone(UTC).date()
    except (KeyError, ValueError):
        return fallback


class CostLedger:
    """Append-only daily files plus in-memory totals. Thread-safe: one lock."""

    def __init__(
        self,
        directory: Path | None,
        *,
        retention_days: int = 365,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.directory = Path(directory) if directory is not None else None
        self.retention_days = retention_days
        self._clock = clock
        self._lock = threading.Lock()
        self._days: dict[date, DayCost] = {}
        self._maintained: date | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────────────

    def load(self) -> None:
        """Delete expired files, then rebuild this month's totals (today included)."""
        today = self._today()
        with self._lock:
            if self.directory is not None:
                try:
                    self.directory.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    log.error("cost_ledger.unusable", error=type(exc).__name__)
                    self.directory = None
            self._prune(today)
            if self.directory is not None:
                first = today.replace(day=1)
                self._days = {day: self._read_day(day) for day in _dates(first, today)}
        log.info(
            "cost_ledger.loaded",
            on_disk=self.directory is not None,
            today_usd=round(self.spent_today(), 6),
            month_usd=round(self.month_to_date(), 6),
        )

    def maintain(self) -> None:
        """Delete expired files, at most once per UTC day."""
        today = self._today()
        with self._lock:
            if self._maintained != today:
                self._prune(today)

    # ── writes ────────────────────────────────────────────────────────────────────

    def add_usage(
        self,
        priced: Sequence[tuple[UsageRecord, float | None, float | None]],
        *,
        job_id: str | None,
        job_type: str | None,
    ) -> None:
        """Record a batch of a job's usage: (record, price or None, limit estimate)."""
        self.append(
            [
                ledger_entry(r, usd, job_id=job_id, job_type=job_type, limit_usd=estimate)
                for r, usd, estimate in priced
            ]
        )

    def append(self, entries: Sequence[dict[str, Any]]) -> None:
        """Append one line per entry to its day's file, and count it."""
        if not entries:
            return
        today = self._today()
        with self._lock:
            if self._maintained != today:
                self._prune(today)
            by_day: dict[date, list[dict[str, Any]]] = {}
            for entry in entries:
                by_day.setdefault(_day_of(entry, today), []).append(entry)
            for day, batch in by_day.items():
                # Count first: a failed write must never let the daily limit under-count.
                totals = self._days.setdefault(day, DayCost())
                for entry in batch:
                    totals.add(entry)
                if self.directory is None:
                    continue
                text = "".join(
                    json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in batch
                )
                try:
                    with open(self._path(day), "a", encoding="utf-8") as handle:
                        handle.write(text)
                except OSError as exc:
                    log.error(
                        "cost_ledger.write_failed",
                        day=day.isoformat(),
                        records=len(batch),
                        error=type(exc).__name__,
                    )

    # ── reads ─────────────────────────────────────────────────────────────────────

    def spent_today(self) -> float:
        today = self._today()
        with self._lock:
            totals = self._days.get(today)
            return totals.usd if totals is not None else 0.0

    def counted_today(self) -> float:
        """Today's total as the daily limit counts it (unpriced calls estimated)."""
        today = self._today()
        with self._lock:
            totals = self._days.get(today)
            return totals.limit_usd if totals is not None else 0.0

    def month_to_date(self) -> float:
        today = self._today()
        with self._lock:
            return sum(
                totals.usd
                for day, totals in self._days.items()
                if (day.year, day.month) == (today.year, today.month) and day <= today
            )

    def days(self, start: date, end: date) -> list[tuple[date, DayCost]]:
        """Every day from ``start`` to ``end`` (inclusive), read from the files if any.

        Reading the files, not the totals, means an API process sees what the workers
        wrote. Without a folder only this process's own totals are known.
        """
        with self._lock:
            if self.directory is None:
                return [(day, self._days.get(day, DayCost())) for day in _dates(start, end)]
            return [(day, self._read_day(day)) for day in _dates(start, end)]

    def today(self) -> date:
        return self._today()

    # ── internals (call with the lock held) ───────────────────────────────────────

    def _today(self) -> date:
        return self._clock().astimezone(UTC).date()

    def _path(self, day: date) -> Path:
        assert self.directory is not None
        return self.directory / f"costs-{day.isoformat()}.jsonl"

    def _read_day(self, day: date) -> DayCost:
        totals = DayCost()
        try:
            with open(self._path(day), encoding="utf-8") as handle:
                lines = handle.readlines()
        except FileNotFoundError:
            return totals
        bad = 0
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                bad += 1
                continue
            if isinstance(entry, dict):
                totals.add(entry)
        if bad:
            log.warning("cost_ledger.unreadable_lines", day=day.isoformat(), lines=bad)
        return totals

    def _prune(self, today: date) -> None:
        self._maintained = today
        cutoff = today - timedelta(days=self.retention_days)
        self._days = {day: totals for day, totals in self._days.items() if day >= cutoff}
        if self.directory is None:
            return
        deleted = 0
        for path in self.directory.glob("costs-*.jsonl"):
            match = _FILE.fullmatch(path.name)
            if match is None or path.is_symlink():
                continue
            try:
                day = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if day < cutoff:
                try:
                    path.unlink()
                    deleted += 1
                except OSError as exc:
                    log.warning("cost_ledger.prune_failed", error=type(exc).__name__)
        if deleted:
            log.info("cost_ledger.pruned", files=deleted, retention_days=self.retention_days)


def _dates(start: date, end: date) -> Iterable[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def build_cost_ledger(settings: Any) -> CostLedger:
    return CostLedger(
        getattr(settings, "cost_ledger_dir", None),
        retention_days=getattr(settings, "cost_ledger_retention_days", 365),
    )


class CostLimitedBudget:
    """The provider call budget, plus a daily dollar limit checked first."""

    def __init__(
        self,
        inner: Any,
        ledger: CostLedger,
        limit_usd: float,
        *,
        metrics: Metrics | None = None,
        clock: Callable[[], datetime] = _now,
        priced_providers: Iterable[str] | None = None,
    ) -> None:
        self._inner = inner
        # Providers with a current price. A paid call to any other provider is refused:
        # the limit could not count it. None = do not check.
        self._priced = (
            None if priced_providers is None else frozenset(p.lower() for p in priced_providers)
        )
        self._ledger = ledger
        self._limit = float(limit_usd)
        self._clock = clock
        if metrics is not None:
            metrics.set(COST_LIMIT, self._limit)

    @property
    def fleet_wide(self) -> bool:
        return bool(getattr(self._inner, "fleet_wide", False))

    def __getattr__(self, name: str) -> Any:
        # close / connect and anything else the owner looks up on the wrapped budget
        return getattr(self._inner, name)

    async def acquire(self, provider: str, *, cost: int = 1) -> None:
        await self.check(provider)
        await self._inner.acquire(provider, cost=cost)

    async def check(self, provider: str) -> None:
        """Refuse a paid call to ``provider`` if the daily limit forbids it; charge nothing."""
        if provider.lower() not in FREE_PROVIDERS:
            if self._priced is not None and provider.lower() not in self._priced:
                log.error("cost_limit.unpriced_provider", provider=provider)
                raise CostUnpricedError(
                    f"no price for provider {provider} in the price table, so the daily "
                    "spend limit cannot count its calls; add it to prices.toml"
                )
            spent = self._ledger.counted_today()
            if spent >= self._limit:
                now = self._clock().astimezone(UTC)
                midnight = datetime.combine(now.date() + timedelta(days=1), time(), UTC)
                retry_after = (midnight - now).total_seconds()
                log.warning(
                    "cost_limit.reached",
                    provider=provider,
                    spent_usd=round(spent, 6),
                    limit_usd=self._limit,
                    retry_after_seconds=round(retry_after, 1),
                )
                why = (
                    "treated as reached: a call today had no price to count"
                    if math.isinf(spent)
                    else "reached"
                )
                raise RateLimitedError(
                    f"Daily API spend limit of ${self._limit:.2f} {why}; resets at 00:00 UTC",
                    code=ErrorCode.COST_LIMIT_REACHED,
                    retry_after_seconds=retry_after,
                )

    async def usage(self) -> list[BudgetUsage]:
        return await self._inner.usage()
