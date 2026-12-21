"""Finish V2 work after a worker exit, before opening the source or invoking a provider."""

from __future__ import annotations

from time import monotonic

from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import CallbackKind, JobState, JobType, PageState
from ai_engine.domain.errors import UploadFailedError
from ai_engine.domain.job import Job
from ai_engine.observability.history import record, summary
from ai_engine.ports.backend import UploadRecovery
from ai_engine.ports.job_store import JobStore


async def recover_upload(
    job: Job, store: JobStore, uploads: UploadRecovery
) -> CallbackEnvelope | None:
    start = monotonic()
    terminal = await store.terminal_callback(job.job_id)
    if terminal is None:
        try:
            audio = job.job_type is JobType.PAGE_AUDIO_AND_TEXT_TIMING_GENERATION
            ids = await uploads.resume_upload(job.job_id, audio=audio)
            if ids is None:
                return None
            terminal = CallbackEnvelope(
                job.job_id,
                CallbackKind.PAGE_COMPLETED,
                page_number=1,
                image_input=not audio,
                measurements=summary(),
                artifacts=tuple(ids.items()),
            )
        except UploadFailedError as exc:
            terminal = CallbackEnvelope(
                job.job_id,
                CallbackKind.PAGE_FAILED,
                page_number=1,
                reason=exc.reason,
                measurements=summary(exc.reason.code),
            )
        terminal = (await store.enqueue_callback(terminal)).envelope

    # A terminal intent takes precedence over scratch files, even if already delivered.
    if terminal.page_number is not None:
        page = await store.ensure_page(job.job_id, terminal.page_number)
        if not page.is_terminal:
            await store.set_page_state(
                job.job_id,
                terminal.page_number,
                PageState.REPORTED_FAILED if terminal.reason else PageState.REPORTED_COMPLETED,
                reason=terminal.reason,
            )
    await store.set_job_state(
        job.job_id,
        JobState.FAILED if terminal.kind is CallbackKind.JOB_FAILED else JobState.COMPLETED,
        reason=terminal.reason,
    )
    await record(
        "recovery",
        "failed" if terminal.reason else "succeeded",
        terminal.reason.code.safe_message
        if terminal.reason
        else "Recovered completion without repeating inference.",
        start,
        code=terminal.reason.code.value if terminal.reason else None,
    )
    return terminal
