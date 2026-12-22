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
| V. Isolation and resumability | One page per job. Durable callbacks survive restarts. Saved V2 checkpoints allow recovery before callback persistence. A crash before checkpoint publication can repeat processing. See [043](../043-artifact-recovery/spec.md). |
| VI. Prefer the free exact path | Image-only inputs lack a PDF text layer. Compare quality and cost under D2. The standalone pipeline retains its text-layer path. |
| VII. Cost | Keep provider limits and usage metering. Separate databases reset budget counters at cutover. Reconcile existing spend first. |
| VIII. Test without paying | Mock HTTP, injected OCR, synthetic narration and fixed signature vectors run offline. |
| IX. Layering | Signing is pure domain code. Backend I/O stays in adapters. Worker wiring selects V1 or V2. |
| X. Honest reporting | Distinguish local evidence from staging and keep unconfirmed assumptions explicit. |

## Backend response received 16 December 2026

Source: `reading-first-v2-backend-reply.txt`, using the [five decision prompts](../../service/docs/reading-first-v2-backend-decisions.html). The reply contains selections only. The numbers below follow the form, while D1–D4 below follow the original plan.

| Form item | Backend response | Effect on the plan |
|---|---|---|
| 01 · Page identity (D1) | AI decision, Dec 22 | Keep four fields. Backend owns page mapping. Verify reader compatibility on pages 2 and 7. |
| 02 · Upload replay and renewal (D3) | Reuse batch endpoint | Use POST /api/files/initialize-upload/batch for renewal. Verify subset support, stable fileId, fresh URLs and headers, conflicting metadata behavior and expiry windows before relying on them. |
| 03 · Retries and late results (D5) | Agree | Expect 200 on identical failed callbacks and protect replacement jobs from stale results. Verify the implemented 409 response proposals in staging. |
| 04 · Image and file format (D2) | Needs discussion | Rendering settings, limits and file exchange details remain open. |
| 05 · Diagnostics and history (D4) | Needs discussion | Response fields, header forwarding and signed history are AI extensions pending backend review. |

## Decisions before production

| ID | Current branch choice | Decision and owner |
|---|---|---|
| D1 | Timing schema 2.0 omits page and assigns local IDs starting at w000. | Reader scopes IDs to each artifact and handles existing 1.0 files during rollout. |
| D2 | Single JPEG or PNG up to 40 MP. Auto selects Gemini. Empty OCR requires a uniform light page or explicit secondary confirmation. | Backend and AI teams agree on rendering, DPI, size, orientation, false-blank checks and Arabic quality and cost thresholds. |
| D3 | Try the saved ticket first. V2 defaults to renewing only the rejected file through the existing batch endpoint. Protect shared scratch and remove saved results on acknowledgement. | Batch renewal selected. Confirm the replay guarantees and lifetimes in item 02, stage a timing-only repair. |
| D4 | Deployment selects quality tier. V2 supports submission and [signed job history](../040-job-history/spec.md). | Confirm diagnostic fields, proxy forwarding and history use, plus any V1 status or quality needs. |
| D5 | Retry transient responses, park permanent rejections and close only explicit 409 JOB_SUPERSEDED as superseded. | Confirm the stale/conflict HTTP status, error code, stop-retry rule and duplicate retention window. Test replay after a replacement job succeeds. |

## Deployment

Follow the [migration and rollback runbook](../../service/docs/backend-contract-v2.md#rollout-and-rollback). Configure BACKEND_CONTRACT_V2, BACKEND_TO_AI_SECRET and AI_TO_BACKEND_SECRET consistently on all roles. Share SQLite and scratch volumes. Drain the active version before switching. Keep both state directories until reconciliation finishes.
