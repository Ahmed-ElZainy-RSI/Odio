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


@contextmanager
def tracking(store: JobStore, job_id: UUID, enabled: bool) -> Iterator[None]:
    token = _active.set((store, job_id) if enabled else None)
    try:
        yield
    finally:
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
) -> None:
    active = _active.get()
    if active is None:
        return
    store, job_id = active
    event = HistoryEvent(
        stage, outcome, reason, elapsed(started), http_status, request_id, attempt, code
    )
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
        await record(name, "failed", code.safe_message, start, code=code.value)
        raise
    else:
        await record(name, "succeeded", success, start)
