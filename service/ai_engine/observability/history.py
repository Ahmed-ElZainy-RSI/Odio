"""Task-local tracking for worker stages and independent outbox deliveries."""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from time import monotonic
from uuid import UUID

from ai_engine.domain.errors import AiEngineError, ErrorCode
from ai_engine.domain.history import HistoryEvent, elapsed
from ai_engine.observability.logging import get_logger
from ai_engine.ports.job_store import JobStore

log = get_logger(__name__)
_active: ContextVar[tuple[JobStore, UUID] | None] = ContextVar("history_job", default=None)


_quality: ContextVar[dict | None] = ContextVar("image_quality", default=None)
_worker: ContextVar[tuple[float, int] | None] = ContextVar("worker_start", default=None)
_failure: ContextVar[HistoryEvent | None] = ContextVar("last_failure", default=None)


def summary(
    error: ErrorCode | None = None, *, ocr_checks: dict | None = None, **counts: int
) -> dict[str, int | str | dict] | None:
    """Freeze worker measurements before the outbox starts its own retries."""
    worker = _worker.get()
    if worker is None:
        return None
    started, attempt = worker
    data: dict[str, int | str | dict] = {
        "durationMs": elapsed(started),
        "attempt": attempt,
        **counts,
    }
    if ocr_checks:
        data["ocrChecks"] = ocr_checks
    quality = _quality.get()
    if quality is not None:
        data["imageQuality"] = quality
    event = _failure.get()
    if error and event and event.code == error.value:
        data["stage"] = event.stage
    return data


@contextmanager
def tracking(store: JobStore, job_id: UUID, enabled: bool) -> Iterator[None]:
    token = _active.set((store, job_id) if enabled else None)
    quality_token = _quality.set(None)
    worker_token = _worker.set(None)
    failure_token = _failure.set(None)
    try:
        yield
    finally:
        _quality.reset(quality_token)
        _worker.reset(worker_token)
        _failure.reset(failure_token)
        _active.reset(token)


async def record(
    stage: str,
    outcome: str,
    reason: str,
    started: float,
    *,
    http_status: int | None = None,
    request_id: str | None = None,
    attempt: int | None = None,
    code: str | None = None,
    cause_code: str | None = None,
    upstream_http_status: int | None = None,
    image_quality: dict | None = None,
    cost: dict | None = None,
) -> None:
    active = _active.get()
    if active is None:
        return
    store, job_id = active
    event = HistoryEvent(
        stage,
        outcome,
        reason,
        elapsed(started),
        http_status,
        request_id,
        attempt,
        code,
        cause_code=cause_code,
        upstream_http_status=upstream_http_status,
        image_quality=image_quality,
        cost=cost,
    )
    if image_quality is not None:
        _quality.set(image_quality)
    if stage == "worker" and outcome == "started":
        _worker.set((started, attempt or 1))
    if outcome == "failed" and code:
        _failure.set(event)
    try:
        await store.append_history(job_id, event)
    except Exception as exc:
        # Losing diagnostics must never turn a successful PUT into a second paid run.
        log.warning(
            "history.write_failed", job_id=str(job_id), stage=stage, error=type(exc).__name__
        )


@asynccontextmanager
async def stage(name: str, success: str) -> AsyncIterator[None]:
    start = monotonic()
    try:
        yield
    except CancelledError:
        await record(name, "interrupted", "Stage interrupted before finishing.", start)
        raise
    except Exception as exc:
        code = exc.reason.code if isinstance(exc, AiEngineError) else ErrorCode.INTERNAL_ERROR
        context = exc.reason.context if isinstance(exc, AiEngineError) else None
        await record(
            name,
            "failed",
            code.safe_message,
            start,
            code=code.value,
            cause_code=context.cause if context else None,
            upstream_http_status=context.status if context else None,
        )
        raise
    else:
        await record(name, "succeeded", success, start)
