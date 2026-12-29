"""Safe job timeline entries. Only fixed messages and typed identifiers belong here."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    stage: str
    outcome: str
    reason: str
    duration_ms: int
    http_status: int | None = None
    request_id: str | None = None
    attempt: int | None = None
    code: str | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: int = 0
    cause_code: str | None = None
    upstream_http_status: int | None = None
    image_quality: dict | None = None
    # Only on the `cost` event: what the job's paid calls cost (application/job_cost.py).
    cost: dict | None = None

    def __post_init__(self) -> None:
        if self.request_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.request_id):
            object.__setattr__(self, "request_id", None)


def elapsed(start: float) -> int:
    return max(0, round((monotonic() - start) * 1000))


@dataclass(frozen=True, slots=True)
class Admission:
    authentication: HistoryEvent
    started: float

    def events(self, created: bool, *, mismatch: bool = False) -> tuple[HistoryEvent, ...]:
        enqueue = HistoryEvent(
            "enqueue",
            "accepted" if created else "duplicate",
            "Job saved and queued for processing."
            if created
            else "This job ID already exists. No additional work was queued.",
            elapsed(self.started),
            202,
            self.authentication.request_id,
            code="JOB_ACCEPTED" if created else "JOB_DUPLICATE",
        )
        if not created and mismatch:
            return (
                self.authentication,
                enqueue,
                HistoryEvent(
                    "enqueue",
                    "warning",
                    "Job type or file changed. Original input retained.",
                    elapsed(self.started),
                    202,
                    self.authentication.request_id,
                    code="DUPLICATE_PAYLOAD_MISMATCH",
                ),
            )
        return self.authentication, enqueue
