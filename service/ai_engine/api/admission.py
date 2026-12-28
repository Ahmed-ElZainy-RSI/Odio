"""Whether the stateless engine takes on a new job (429 when full, 503 when stopping)."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from ai_engine.domain.errors import EngineBusyError, EngineDrainingError
from ai_engine.observability.metrics import JOBS_ACCEPTED, Metrics


class QueueStore(Protocol):
    """What the gate reads. The api layer may not import the in-memory adapter itself."""

    async def get(self, job_id: UUID) -> object | None: ...

    async def queued_count(self) -> int: ...


class AdmissionGate:
    def __init__(
        self,
        store: QueueStore,
        *,
        max_queued: int,
        retry_after_seconds: int,
        metrics: Metrics,
    ) -> None:
        self._store = store
        self._max_queued = max_queued
        self._retry_after_seconds = retry_after_seconds
        self._metrics = metrics
        self.draining = False

    async def admit(self, job_id: UUID, job_type: str) -> None:
        """Raise unless the job is already known or there is room for it.

        The check and the accept are two steps, so two new jobs arriving at the same moment
        can each overshoot ``max_queued`` by one. That is acceptable for a soft limit.
        """
        if await self._store.get(job_id) is not None:
            return  # a repeated jobId queues nothing, so it keeps its 202
        if self.draining:
            self._metrics.inc(JOBS_ACCEPTED, {"job_type": job_type, "outcome": "draining"})
            raise EngineDrainingError(
                "The engine is restarting. Retry later.",
                retry_after_seconds=self._retry_after_seconds,
            )
        if await self._store.queued_count() >= self._max_queued:
            self._metrics.inc(JOBS_ACCEPTED, {"job_type": job_type, "outcome": "busy"})
            raise EngineBusyError(
                "The engine's queue is full. Retry later.",
                retry_after_seconds=self._retry_after_seconds,
            )
