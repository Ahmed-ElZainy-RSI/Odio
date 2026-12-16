"""Renew active worker claims. An expired or superseded attempt cannot publish."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ai_engine.domain.job import Job
from ai_engine.observability.logging import get_logger
from ai_engine.ports.job_store import JobStore, LeaseLost, active_claim

log = get_logger(__name__)


@asynccontextmanager
async def maintain_claim(store: JobStore, job: Job, seconds: float) -> AsyncIterator[None]:
    if job.claimed_by is None:
        # Direct, unclaimed execution is used by local test harnesses.
        yield
        return
    if not await store.renew_job(job):
        raise LeaseLost(str(job.job_id))
    stop = asyncio.Event()

    async def heartbeat() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0.01, seconds / 3))
            except TimeoutError:
                try:
                    if not await store.renew_job(job):
                        return
                except Exception as exc:
                    log.warning(
                        "worker.renew_failed", job_id=str(job.job_id), error=type(exc).__name__
                    )

    token = active_claim.set(job)
    task = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        active_claim.reset(token)
        stop.set()
        await task
