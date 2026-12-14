# Feature 040 — Persistent V2 job history

**Priority** P1 · **Created** 2026-12-14 · **Status** Implemented locally, staging pending

[Plan](plan.md) · [Tasks](tasks.md) · [Checklist](checklist.md) · [Integration guide](../../service/docs/backend-contract-v2.md#job-history)

## User stories

A backend engineer investigating a failed page can see which processing stage failed and whether the backend received the report. A support engineer can see recovered retries and their durations without accessing book content or searching worker logs.

## Requirements

- **FR-001** Expose signed GET /api/jobs/{jobId}/history in V2. Verify the exact path and query including pagination. Invalid signatures return 401, unknown jobs 404 and invalid parameters 422.
- **FR-002** Commit successful authentication and accepted or duplicate submission events with the job. Polling and rejected requests never append history.
- **FR-003** Show worker processing, source download, refresh, OCR, tokenization, synthesis, alignment, batch initialization, storage PUTs, repair and terminal delivery when those stages run.
- **FR-004** Each event has an ordered ID, UTC timestamp, duration, stage, outcome and safe reason. Include real HTTP status, code, request ID and attempt when available. Record transport failures without an HTTP status.
- **FR-005** Separate processing failure from delivery acknowledgement. Preserve retries and parked delivery outcomes. Do not retry paid work because later diagnostic writes fail.
- **FR-006** Persist SQLite history across restarts. Scope reads by job, limit result size, and delete events when the parent job is removed. Exclude content, presigned URLs, raw exceptions and credentials.

## Success criteria

A new API process can page through the original events without duplicates. An audio repair shows just the timing file retried. An invalid image shows failed processing even when the failure report receives 200. Concurrent workers cannot mix timelines.
