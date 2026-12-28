"""`POST /api/jobs` -- the only functional endpoint in V1."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.routing import APIRoute

from ai_engine.api.deps import (
    authenticate,
    get_accept_job,
    get_settings_dep,
    get_store,
    validate_source_url,
)
from ai_engine.api.schemas import (
    ErrorResponse,
    HistoryItem,
    JobAccepted,
    JobHistory,
    JobRequest,
    JobStatus,
    PageJobAccepted,
    PageJobError,
    PageJobRequest,
    PageSummary,
)
from ai_engine.application.accept_job import AcceptJob, AcceptJobCommand
from ai_engine.config.settings import Settings
from ai_engine.domain.enums import JobType, PageState
from ai_engine.domain.errors import NotFoundError
from ai_engine.domain.history import Admission, HistoryEvent, elapsed
from ai_engine.observability.context import bind
from ai_engine.ports.job_store import JobStore

router = APIRouter(prefix="/api", tags=["jobs"])


class SignedRoute(APIRoute):
    """Verify the original bytes before FastAPI attempts JSON parsing."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def signed(request: Request) -> Response:
            start = monotonic()
            await authenticate(request)
            request.state.admission = Admission(
                HistoryEvent(
                    "authenticate",
                    "succeeded",
                    "Request signature verified.",
                    elapsed(start),
                    request_id=request.state.request_id,
                ),
                monotonic(),
            )
            return await handle(request)

        return signed


v2_router = APIRouter(prefix="/api", tags=["jobs"], route_class=SignedRoute)


@v2_router.post(
    "/jobs",
    status_code=202,
    response_model=PageJobAccepted,
    responses={status_code: {"model": PageJobError} for status_code in (401, 422, 429, 500, 503)},
)
async def create_page_job(
    body: PageJobRequest,
    request: Request,
    accept_job: Annotated[AcceptJob, Depends(get_accept_job)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> PageJobAccepted:
    validate_source_url(body.source_download_url, settings)
    audio = body.job_type == JobType.PAGE_AUDIO_AND_TEXT_TIMING_GENERATION.value
    # Reuse the existing ledger's two job categories. V2 has no storage coordinates.
    job_type = (
        JobType.PAGE_AUDIO_AND_TEXT_TIMING_GENERATION
        if audio
        else JobType.PAGES_IMG_AND_TEXT_EXTRACTION
    )
    gate = getattr(request.app.state, "gate", None)  # set by the stateless role only
    if gate is not None:
        await gate.admit(body.job_id, job_type.value)
    result = await accept_job(
        AcceptJobCommand(
            job_id=body.job_id,
            job_type=job_type,
            file_id=body.file_id,
            folder_id="",
            path_prefix="",
            source_download_url=body.source_download_url,
            page_number=1 if audio else None,
            quality_tier=settings.default_quality_tier,
            deduplicate_by_id=True,
            admission=request.state.admission,
        )
    )
    request.state.result_code = "JOB_DUPLICATE" if result.duplicate else "JOB_ACCEPTED"
    return PageJobAccepted(
        request_id=request.state.request_id,
        code=request.state.result_code,
        reason="This job ID already exists. No additional work was queued."
        if result.duplicate
        else "Job saved and queued for processing.",
        job_id=result.job_id,
        status=result.state.value,
        duplicate=result.duplicate,
        accepted_at=datetime.now(UTC),
    )


@v2_router.get(
    "/jobs/{job_id}/history",
    response_model=JobHistory,
    responses={status_code: {"model": PageJobError} for status_code in (401, 404, 422, 500)},
)
async def job_history(
    job_id: UUID,
    request: Request,
    store: Annotated[JobStore, Depends(get_store)],
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> JobHistory:
    """Read events in insertion order. Pass nextAfter as after to fetch another page."""
    if await store.get(job_id) is None:
        raise NotFoundError("No job exists for this ID.")
    rows = await store.history(job_id, after=after, limit=limit + 1)
    request.state.result_code = "HISTORY_READ"
    return JobHistory(
        job_id=job_id,
        request_id=request.state.request_id,
        reason="Job history retrieved." if rows else "No events available after this cursor.",
        events=[HistoryItem.model_validate(row) for row in rows[:limit]],
        next_after=rows[limit - 1].id if len(rows) > limit else None,
    )


_ERROR_RESPONSES: dict[int | str, dict] = {
    400: {"model": ErrorResponse, "description": "Body is not valid JSON"},
    401: {"model": ErrorResponse, "description": "Missing or unverifiable token"},
    403: {"model": ErrorResponse, "description": "Token from a client that is not allowed"},
    409: {"model": ErrorResponse, "description": "Same jobId, different payload"},
    422: {"model": ErrorResponse, "description": "Body failed field validation"},
    503: {"model": ErrorResponse, "description": "Job could not be persisted"},
}


@router.post(
    "/jobs",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAccepted,
    response_model_by_alias=True,
    responses=_ERROR_RESPONSES,
    summary="Enqueue an extraction or audio-generation job",
)
async def create_job(
    body: JobRequest,
    request: Request,
    accept_job: Annotated[AcceptJob, Depends(get_accept_job)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    _caller: Annotated[str | None, Depends(authenticate)] = None,
) -> JobAccepted:
    """Accept a job and return `202` without doing any AI work.

    A duplicate `jobId` also returns `202` and does NOT start a second execution
    (REQ-IDEM-01). A duplicate `jobId` carrying a materially different payload returns
    `409` instead of silently dropping the new instruction.
    """
    with bind(job_id=str(body.job_id)):
        validate_source_url(body.source_download_url, settings)

        result = await accept_job(
            AcceptJobCommand(
                job_id=body.job_id,
                job_type=body.job_type,
                file_id=body.file_id,
                folder_id=body.folder_id,
                path_prefix=body.path_prefix,
                source_download_url=body.source_download_url,
                page_number=body.page_number,
                quality_tier=body.quality_tier or settings.default_quality_tier,
            )
        )
        return JobAccepted(
            job_id=result.job_id,
            status=result.state.value,
            duplicate=result.duplicate,
            accepted_at=datetime.now(UTC),
        )


@router.get(
    "/jobs/{job_id}",
    response_model=JobStatus,
    response_model_by_alias=True,
    responses={404: {"model": ErrorResponse}},
    summary="Inspect a job (operations only; not part of the V1 contract)",
)
async def get_job(
    job_id: UUID,
    store: Annotated[JobStore, Depends(get_store)],
    _caller: Annotated[str | None, Depends(authenticate)] = None,
) -> JobStatus:
    """Report which pages have and have not reported.

    PROPOSAL, optional for V1. It exists because an INVARIANT-1 failure is invisible from
    outside: when the Backend says "book X is stuck waiting for page 27", this answers it
    in one request instead of requiring database access.

    Returns no artifact bytes and no source URL.
    """
    job = await store.get(job_id)
    if job is None:
        raise NotFoundError(f"no job with id {job_id}")

    pages = await store.pages(job_id)
    non_terminal = sorted(p.page_number for p in pages if not p.is_terminal)
    return JobStatus(
        job_id=job.job_id,
        job_type=job.job_type,
        state=job.state.value,
        quality_tier=job.quality_tier,
        pages_count=job.pages_count,
        page_number=job.page_number,
        metadata_sent_at=job.metadata_sent_at,
        pages=PageSummary(
            reported_completed=sum(1 for p in pages if p.state is PageState.REPORTED_COMPLETED),
            reported_failed=sum(1 for p in pages if p.state is PageState.REPORTED_FAILED),
            running=sum(1 for p in pages if p.state is PageState.RUNNING),
            pending=sum(1 for p in pages if p.state is PageState.PENDING),
            non_terminal=non_terminal,
        ),
        created_at=job.created_at,
        updated_at=job.updated_at,
    )
