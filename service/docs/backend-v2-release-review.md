# Backend V2 integration review

**14 December 2026 · AI branch reviewed at `ba3b2bb` · Decision proposed for both teams**

Accept the page-level design. Proceed with joint staging. Hold production cutover until the blockers below are resolved. Keep V1 available for rollback.

**Evidence.** The [backend HTML](<../../ai-engine-contract-v2 (3).html>) is the contract reviewed. The remote feature branch matched the checkout. No separate backend implementation or live staging responses were available for verification. The [requirements map](backend-contract-v2.md#html-coverage-checklist) covers the eight simulator examples. A simulator response does not establish how deployed storage, scheduling or the reader behaves.

## What works for the AI team

| Proposal | Recommendation | Expected benefit and trade-off |
|---|---|---|
| Backend creates page images, counts pages and owns storage paths | Accept with an image quality agreement | A failed page can be retried independently. Image-only input removes free embedded-text extraction. A 100-page book creates 100 OCR jobs, plus one audio job per nonempty page. Test queue capacity and spend. |
| Separate HMAC secrets, five-minute window, unsigned presigned storage | Accept | Removes token fetching and caching. Test raw bytes, proxy paths, query encoding and clock drift in both directions. |
| Remove folderId, pathPrefix, metadata, image upload and per-file confirmation | Accept | Fewer dependencies between teams. Backend owns file placement and final S3 validation. |
| Batch tickets correlated by clientRef | Accept with replay rules | One initialization covers WAV and timing JSON. A lost response must be recoverable without allocating duplicate files. |
| Empty OCR success, no audio | Accept | Avoids unnecessary synthesis. Check low-contrast Arabic pages for false blanks. A provider failure must report a failure. |
| Job-only callbacks, 202 for duplicates, new ID after failure | Accept with lifecycle rules | Supports safe transport retries. Late results from an older attempt must never replace the latest page. |
| Selective 422 repair, repeat completion on 5xx | Accept with ticket renewal | Saves regeneration. Recovery depends on retained bytes and valid upload tickets. |

## Release blockers

### B1 · Backend and reader — Preserve book page identity

The four-field request omits pageNumber. The [router](../ai_engine/api/routers/jobs.py#L96) supplies 1 to audio. The [timing document](../ai_engine/artifacts/timing_builder.py#L88) embeds that number and [token IDs](../ai_engine/domain/tokens.py#L20) encode it. Two pages can therefore both start with p001w000. A reader that indexes within each page can handle this. A book-wide index can collide.

**Decision requested.** Demonstrate correct highlighting on pages 2 and 7 with identical text. If the reader needs book numbering, add a one-based pageNumber to both payloads and update the AI schema, ledger and timing output together. Today's strict schema rejects an uncoordinated field addition. Keep callbacks keyed by jobId.

### B2 · Backend and AI — Make upload and callback retries deterministic

[Batch initialization](../ai_engine/adapters/backend/v2.py#L218) can repeat after a timeout. The HTML defines idempotent completion but leaves batch replay, expired PUT renewal and repeated failure reports unspecified. [Selective repair](../ai_engine/adapters/backend/v2.py#L309) currently reuses the original ticket. An expired ticket can strand a completed page.

**Proposed contract edits.** Repeating initialization for the same jobId and clientRef with identical metadata returns the same fileId and a fresh ticket. Permit a subset for renewal. Reject conflicting metadata explicitly. A repeated identical failed callback returns 200. Define how to resolve opposite terminal reports, superseded job IDs and the deduplication retention window. Return actionable error codes and the affected fileIds. The AI team must implement renewal after agreement.

**Acceptance.** Lose the first batch response, then expire the timing ticket and truncate its object. Recover the same timing file ID, leave audio untouched, perform no additional synthesis and complete once. Repeat a failed callback and deliver an older result after a replacement job succeeds.

### A1 · AI — Prevent parked callbacks from blocking new results

**Reproduced.** In temporary SQLite, 100 due records at the ten-attempt cap followed by one fresh record yielded zero deliveries and 100 parked records on two consecutive drains. The [query](../ai_engine/adapters/persistence/sql.py#L810) limits rows before the [drainer](../ai_engine/application/outbox.py#L51) skips exhausted records. A backend outage can stop unrelated books from progressing after recovery.

**Edit.** Exclude exhausted records before LIMIT in both stores. Retain separate parked counts, alerts and a deliberate redrive procedure. Classify MISSING_ARTIFACTS separately from retryable storage failures. Test that record 101 is delivered on the first healthy drain.

### A2 · AI — Prevent concurrent execution of a long-running job

**Reproduced.** With two SQLite connections and a simulated 301-second clock advance, worker two claimed worker one's running job at attempt 2. The [lease is 300 seconds and the page timeout 900 seconds](../ai_engine/config/settings.py#L164). The [claim query](../ai_engine/adapters/persistence/sql.py#L450) permits takeover after expiry. This matters with overlapping workers or rolling deployments. Duplicate POST handling alone does not prevent double billing.

**Edit.** Renew leases during active work, check ownership before committing results and stop stale workers from publishing. Preserve deferred-budget behavior. Test an active worker beyond 300 seconds and a dead worker that is reclaimed exactly once. Gate multi-worker rollout on this test.

### A3 · AI — Close the restart gap before the outbox

The [OCR path](../ai_engine/application/run_page_task.py#L335) and [audio path](../ai_engine/application/run_audio_job.py#L265) bypass the V1 artifact ledger for batches. A crash after PUT and before callback persistence can cause a new run to regenerate or initialize output. The current database reopen test verifies history reads. It does not kill a worker between PUT and PATCH.

**Edit.** Persist the batch manifest, artifact identity and upload progress before publication. Resume outstanding files or enqueue the existing completion. Test forced restarts after the first PUT, after all PUTs and after a lost completion response. Verify no paid processing repeats once outputs are durable.

## Additional decisions before enabling traffic

| Owner | Decision and evidence |
|---|---|
| Backend + AI | Agree on JPEG/PNG, orientation, DPI, maximum bytes and pixels. Current [decoder](../ai_engine/adapters/ai/page_image.py#L12) accepts a single image up to 40 MP. Compare representative scans, digitally generated pages, Arabic marks and illustrations against V1 for accuracy, false blanks, latency and cost. |
| Backend + AI | Confirm GUID format, maximum source URL length, allowed storage hosts and text/plain UTF-8. [Current request limits](../ai_engine/api/schemas.py#L90) are implementation choices. Verify real signed URLs fit. |
| Backend + AI | Approve additive [response diagnostics](../../specs/039-backend-response-reasons/spec.md) and [signed history](../../specs/040-job-history/spec.md) separately. The HTML does not mandate them. Preserve the original signed JSON. Treat diagnostic headers as informational. Do not interpret a 200 on failed as OCR success, or a local COMPLETED ledger state as proof of backend delivery. |
| AI + operations | Set callback alerting, abandoned-ticket cleanup and history retention. Verify shared scratch and SQLite volumes, provider budgets and rollback. Separate V2 state resets budget counters. |
| QA | Stage both job types with actual backend and storage, including 401, duplicate 202, blank OCR, rejected empty audio, wrong-sized files, expired URLs, 5xx, new-ID retry and history access. Record redacted request IDs and model call counts. |

## Verification performed

The 12 focused tests in [V2 integration](../tests/e2e/test_backend_v2.py) and [history](../tests/unit/test_job_history.py) passed locally. The two additional SQLite probes above reproduced risks outside those tests. No live traffic, provider calls or production writes were used.

## Proposed sequence

1. Backend and reader teams decide B1 and B2. AI starts A1 and A2 in parallel.
2. AI implements the agreed ticket lifecycle and A3. QA runs restart and stale-result tests.
3. Compare OCR quality, latency and paid usage on the same books. Agree on acceptance thresholds and staging evidence before cutover.
4. Follow the [rollout and rollback procedure](backend-contract-v2.md#rollout-and-rollback) after sign-off.
