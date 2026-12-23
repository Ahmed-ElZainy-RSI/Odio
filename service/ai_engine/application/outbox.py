"""The outbox drainer.

Delivers stored callback intents, at-least-once. Retries with backoff, and parks a record
after the attempt cap.

Parking is the one failure this service cannot paper over. Every other error has a way to
tell the Backend something; this one *is* the failure to tell the Backend, so its only
remedy is an alert and a human. ``ai_engine_outbox_pending`` staying above zero means a
book is being stranded right now.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from ai_engine.domain.enums import CallbackKind
from ai_engine.domain.errors import CallbackRejected, CallbackSuperseded
from ai_engine.observability.history import record as record_event
from ai_engine.observability.history import tracking
from ai_engine.observability.logging import get_logger
from ai_engine.observability.metrics import OUTBOX_PARKED, OUTBOX_PENDING, Metrics
from ai_engine.ports.job_store import JobStore

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DrainResult:
    delivered: int
    failed: int
    parked: int
    superseded: int = 0


class OutboxDrainer:
    def __init__(
        self,
        *,
        store: JobStore,
        sender: object,  # BackendJobsClient, or any object with .send(envelope)
        metrics: Metrics,
        max_attempts: int = 10,
        history_enabled: bool = False,
    ) -> None:
        self._history_enabled = history_enabled
        self._store = store
        self._sender = sender
        self._metrics = metrics
        self._max_attempts = max_attempts

    async def drain(self, *, limit: int = 100) -> DrainResult:
        records = await self._store.pending_callbacks(limit=limit, max_attempts=self._max_attempts)
        delivered = failed = superseded = 0

        for record in records:
            try:
                start = monotonic()
                with tracking(self._store, record.envelope.job_id, self._history_enabled):
                    await self._sender.send(record.envelope)  # type: ignore[attr-defined]
            except CallbackSuperseded:
                # Persist the terminal decision before releasing any saved payloads.
                if await self._store.mark_callback_superseded(record.id):
                    superseded += 1
                    with tracking(self._store, record.envelope.job_id, self._history_enabled):
                        await record_event(
                            "delivery",
                            "superseded",
                            "Backend replaced this job. Delivery stopped.",
                            start,
                            attempt=record.attempt + 1,
                            code="JOB_SUPERSEDED",
                            http_status=409,
                        )
                    cleanup = getattr(self._sender, "release_local_files", None)
                    if cleanup:
                        await cleanup(record.envelope.job_id)
                    log.info(
                        "outbox.superseded", record_id=record.id, job_id=str(record.envelope.job_id)
                    )
            except Exception as exc:
                failed += 1
                with tracking(self._store, record.envelope.job_id, self._history_enabled):
                    permanent = isinstance(exc, CallbackRejected)
                    error = (
                        exc.rejection if isinstance(exc, CallbackRejected) else type(exc).__name__
                    )
                    parked_now = permanent or record.attempt + 1 >= self._max_attempts
                    await record_event(
                        "delivery",
                        "parked" if parked_now else "retry_pending",
                        exc.reason.detail
                        if permanent
                        else "Callback attempt limit reached."
                        if parked_now
                        else "Callback delivery failed. Retry pending.",
                        start,
                        attempt=record.attempt + 1,
                        code=error,
                    )
                await self._store.mark_callback_failed(
                    record.id, error, park_at=self._max_attempts if permanent else 0
                )
                if parked_now:
                    log.error(
                        "outbox.parked",
                        record_id=record.id,
                        job_id=str(record.envelope.job_id),
                        error=error,
                    )
                log.warning(
                    "outbox.delivery_failed",
                    kind=record.envelope.kind.value,
                    page_number=record.envelope.page_number,
                    attempt=record.attempt + 1,
                    detail=str(exc),
                )
            else:
                delivered += 1
                await self._store.mark_callback_delivered(record.id)
                cleanup = getattr(self._sender, "release_local_files", None)
                if cleanup:
                    await cleanup(record.envelope.job_id)
                # metadata delivery is a gate: page work may not start before it lands.
                if record.envelope.kind is CallbackKind.METADATA:
                    await self._store.set_job_state(
                        record.envelope.job_id,
                        (await self._store.get(record.envelope.job_id)).state,  # type: ignore[union-attr]
                        metadata_sent=True,
                    )

        pending, parked = await self._store.callback_counts(self._max_attempts)
        self._metrics.set(OUTBOX_PENDING, float(pending))
        self._metrics.set(OUTBOX_PARKED, float(parked))
        return DrainResult(delivered=delivered, failed=failed, parked=parked, superseded=superseded)
