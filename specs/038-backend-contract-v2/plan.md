# Implementation plan — Backend contract V2

**Feature** `038-backend-contract-v2` · **Date** 2026-12-14 · [Requirements](spec.md) · [Tasks](tasks.md)

## Architecture

The backend supplies the four-field request. The FastAPI service authenticates the original bytes before JSON parsing, validates the source and persists the job in SQLite. The worker processes one page. A persistent outbox delivers the terminal result. The reconciler can resume delivery from shared storage. V1 remains the default.

Paths below are relative to [service/ai_engine](../../service/ai_engine/).

| Stage | Implementation | Requirements |
|---|---|---|
| Select contract | `config/settings.py`, `api/app.py`, `worker.py` select a single protocol for all roles. V2 isolates database and scratch paths under backend-v2. | FR-001, 004 |
| Authenticate | `domain/signature.py`, `api/deps.py`, `api/routers/jobs.py` and `adapters/backend/v2.py` share signing rules. Rebuild headers on each attempt. | FR-001–002 |
| Enqueue | `api/schemas.py` and `application/accept_job.py` map the wire types onto existing ledger categories. Empty storage coordinates remain internal. The primary key enforces uniqueness. | FR-003–006, 014 |
| Fetch and recognize | `adapters/storage/source_fetcher.py` refreshes a 403 once and validates the new URL. `adapters/ai/page_image.py` decodes the image. `application/run_extraction_job.py` skips PDF rendering and metadata. `application/run_page_task.py` builds Text only after successful OCR. | FR-005–007, 010 |
| Narrate | `application/run_audio_job.py` rejects empty input, tokenizes text, synthesizes WAV and aligns timing JSON. | FR-006, 010–011 |
| Upload and report | `adapters/backend/v2.py` pairs tickets by reference and retains payloads and tickets in pending-v2 until acknowledgement. `domain/callbacks.py` and `adapters/persistence/sql.py` preserve empty OCR in the outbox. | FR-008–012, 014 |
| Recover | `adapters/http/retry.py` handles every 5xx for V2 PATCH. `application/outbox.py` retries failed deliveries with bounded attempts. Alert on parked records. | FR-012–014 |
| Verify | [Offline tests](../../service/tests/e2e/test_backend_v2.py) and [joint acceptance](checklist.md) cover simulator and live responsibilities separately. | FR-001–015 |

## Constitution check

| Principle | Assessment |
|---|---|
| I. Correct before diacritizing | Existing page verification precedes diacritization. |
| II. Stable token anchoring | Text and audio share the tokenizer. Book-wide disambiguation remains open under D1. |
| III. Preserve uncertain text | Existing verification policy remains in force. Sample false blanks under D2. |
| IV. Stage boundaries | OCR emits Text. Narration emits Audio and JSON. Tests check exact completion shapes. |
| V. Isolation and resumability | One page per job. Durable callbacks survive restarts. A crash before callback persistence can repeat processing. Test recovery under T010. |
| VI. Prefer the free exact path | Image-only inputs lack a PDF text layer. Compare quality and cost under D2. The standalone pipeline retains its text-layer path. |
| VII. Cost | Keep provider limits and usage metering. Separate databases reset budget counters at cutover. Reconcile existing spend first. |
| VIII. Test without paying | Mock HTTP, injected OCR, synthetic narration and fixed signature vectors run offline. |
| IX. Layering | Signing is pure domain code. Backend I/O stays in adapters. Worker wiring selects V1 or V2. |
| X. Honest reporting | Distinguish local evidence from staging and keep unconfirmed assumptions explicit. |

## Decisions before production

| ID | Current branch choice | Decision and owner |
|---|---|---|
| D1 | Each job uses local page 1 for timing and token IDs. | Backend and reader teams must verify highlighting on page 2 or later, or agree on an explicit page field. |
| D2 | Single JPEG or PNG up to 40 MP. Auto selects Gemini. Successful whitespace-only OCR counts as blank. | Backend and AI teams agree on rendering, DPI, size, orientation, false-blank checks and Arabic quality and cost thresholds. |
| D3 | Reuse original tickets for repair. Protect shared scratch and remove saved results on acknowledgement. | Backend and AI teams define expired-ticket renewal, ID stability, retention and parked-delivery recovery. |
| D4 | Deployment selects quality tier. V2 supports submission and [signed job history](../040-job-history/spec.md). | Confirm whether optional V1 status and per-job quality extensions are needed. |

## Deployment

Follow the [migration and rollback runbook](../../service/docs/backend-contract-v2.md#rollout-and-rollback). Configure BACKEND_CONTRACT_V2, BACKEND_TO_AI_SECRET and AI_TO_BACKEND_SECRET consistently on all roles. Share SQLite and scratch volumes. Drain the active version before switching. Keep both state directories until reconciliation finishes.
