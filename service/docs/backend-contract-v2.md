# Backend contract V2 migration plan

The [contract supplied by the backend team](<../../ai-engine-contract-v2 (3).html>) defines the wire format. The backend owns PDF rendering, page numbering, storage placement and scheduling audio only for pages with text. The AI service owns one result per job ID. This change leaves the standalone PDF pipeline intact.

## Branch implementation

| Area | V2 behavior |
|---|---|
| POST /api/jobs | Accept the four fields in the contract. A valid repeated job ID returns 202 and keeps the original job, even if the file changes. A retry after failure needs a new ID. |
| Authentication | Separate inbound and outbound HMAC-SHA256 secrets, exact body and encoded target, five-minute clock tolerance. Storage requests use presigned URLs. |
| PAGE_TEXT_EXTRACTION | Decode a single JPEG or PNG, run visual OCR, return Text or an empty artifact list. Invalid images and provider errors report failure. No PDF metadata, image upload or confirmation calls. |
| PAGE_AUDIO_AND_TEXT_TIMING_GENERATION | Generate WAV and timing JSON together. Both artifacts are required. |
| Delivery | Initialize one batch, match responses by clientRef, PUT with required headers, then PATCH the job ID with completed or failed. The outbox retries transient errors. FILE_NOT_UPLOADED replays only the named files using saved bytes and original tickets. |

The SQLite ledger reuses the existing internal OCR and audio categories. Storage coordinates are empty. V2 uses a separate database under a backend-v2 subdirectory beside the configured database, and a backend-v2 subdirectory of SCRATCH_DIR. No V1 rows are migrated. Provider budget counters also start fresh, so account for prior usage at cutover.

## Decisions to confirm with the backend team before production

- **Page identity.** The four-field request omits pageNumber. Timing JSON and token IDs use page 1 within each job. Confirm the reader scopes IDs by page or provide a book page number on both requests.
- **Image quality.** This implementation accepts one JPEG or PNG up to 40 megapixels. Confirm format, orientation, transparency, DPI and maximum dimensions. Compare Arabic letters and diacritics on representative scans and PDFs with embedded text. V2 loses the embedded text layer. Auto selects Gemini for images. LightOn and text-layer modes currently require PDFs.
- **Blank pages.** A successful OCR result containing only whitespace counts as empty. Agree on sampling for false blanks. The backend should skip audio for empty pages.
- **Expired upload tickets.** Confirm single-file batch renewal, stable IDs and retention. An expired ticket can exhaust callback retries. Monitor parked callbacks and protect the pending-v2 directory, which contains generated content and presigned tickets until acknowledgement. A crash before the callback is stored can still repeat processing.
- **Extensions.** The deployment chooses the quality tier. V2 does not expose the optional V1 job status route. Confirm whether either extension is needed.

## Rollout and rollback

1. Run the offline contract tests from service with `.venv/bin/python -m pytest tests/e2e/test_backend_v2.py -q`. The test uses SQLite, mock HTTP storage and backend responses, injected OCR and synthetic audio. The existing Compose fake targets V1.
2. In staging set BACKEND_CONTRACT_V2=true on API, worker and reconciler. Inject distinct BACKEND_TO_AI_SECRET and AI_TO_BACKEND_SECRET through the secret manager. Configure BACKEND_BASE_URL, SOURCE_URL_ALLOWED_HOSTS, OCR_ENGINE=auto or gemini, provider keys, TTS and budgets. Keep clocks synchronized. Share the database and scratch volume between roles. HMAC is mandatory in V2 regardless of AUTH_ENFORCE.
3. Exercise both job types against staging, including a duplicate, blank image, invalid image, expired download, reversed batch order, missing timing file, worker restart and callback outage. Verify the reader highlights the right words on a page other than page 1. Compare OCR accuracy and cost before switching traffic.
4. Pause new V1 submissions and drain existing jobs and callbacks. Switch all roles and the backend together. Check pending callbacks, disk usage, failure rate and provider spend.
5. To roll back, pause V2 submissions, drain or reconcile V2 work with the backend, restore V1 backend behavior and set BACKEND_CONTRACT_V2=false on every role. Preserve both state directories for reconciliation.

## HTML coverage checklist

Line references use the original HTML committed with the branch. The [offline tests](../tests/e2e/test_backend_v2.py) exercise all eight request examples in lines 120–127. The test backend simulates storage and responses. Live backend acceptance remains a rollout step.

| HTML lines | Requirement | AI implementation and verification |
|---|---|---|
| 25–37, 41 | Remove V1 behavior in V2 | Worker selects the V2 adapter without Keycloak. Tests reject legacy input fields and job type. Unexpected metadata, confirm, image uploads, per-file initialization or page-scoped callback requests fail the HTTP fake. |
| 42–47, 131, 147–151 | Separate secrets, UTC seconds, lowercase hex HMAC-SHA256 over method, encoded target, timestamp and SHA-256 of exact bytes joined by LF | Settings reject missing or identical secrets. SignedRoute verifies before parsing. BackendV2 signs the built request on each attempt. Frozen Web Crypto vectors cover an empty GET and UTF-8 PATCH with query. |
| 48–50 | Reject invalid signatures and clock skew over five minutes with 401. Use constant time. Exclude presigned storage | domain/signature.py uses compare_digest. Tests exercise offsets ±300 and ±301, missing headers, changed query, altered body, malformed JSON and wrong secret. Storage GET and PUT carry neither HMAC header. |
| 52–59, 120 | One image job, 202 and deduplication by job ID | Test claims exactly one SQLite row after repeated submissions, including a changed file ID. The backend owns exponential backoff on failed submissions. |
| 60–65, 121–122 | One text-file job for audio. Refresh expired download via signed GET returning url | Test both four-field request bodies, a storage 403, signed refresh and unsigned replacement GET. Empty text fails before synthesis. |
| 67–78, 123 | One batch with jobId, clientRef, fileName, contentType and sizeInBytes. Match returned fileId and upload by clientRef | Tests reverse batch order, verify exact field sets, file extensions, MIME types, byte lengths and required headers on each PUT. File names are job-local. The HTML names are examples. |
| 80–90, 124–126 | Job-level PATCH completed with Text only, no artifacts for blank OCR, or Audio plus JSON | Tests check exact ordered bodies, no batch or PUT for blanks and no image artifact. |
| 91–93, 135–138 | Audio cannot complete empty. MISSING_ARTIFACTS is distinct from FILE_NOT_UPLOADED. Repeated completion returns 200 | Local guards prevent empty audio completion. Tests simulate rejection without re-upload and replay identical bytes twice after acceptance. Backend owns actual storage checks and idempotent acceptance. |
| 94–96 | Repair only missing or wrong-size files. Replay completion on 5xx without regeneration | Tests request only timing repair by file ID, compare bytes, and check one OCR call and one upload across 503 and 599. Outbox retries persist beyond the bounded HTTP retry loop. |
| 97–100, 127 | PATCH failed with reason. Only a new ID retries failed work | Invalid image test checks the job-only failure path and reason, then reuses the failed ID and verifies only the new ID can be claimed. |
| 102–155 | Local simulator and signing examples | Use test secrets only. Replace placeholders with real IDs and URLs in staging. The simulator sends no HTTP requests and cannot verify delivery. |

### Backend acceptance still required

- Verify the backend creates and counts page images, derives storage from jobId, retries enqueue with exponential backoff and skips audio for blank OCR.
- Confirm independent signing in both directions using staging secrets and actual proxy paths. Check clock synchronization.
- Check actual S3 existence and byte-size validation, including deliberately missing and truncated test files. Confirm 422 error bodies, repeated 200 completion, rejection of empty audio and a fresh ID after failure.

## Job history

[Feature 040](../../specs/040-job-history/spec.md) extends V2 with a read-only timeline. Sign the GET with BACKEND_TO_AI_SECRET, the exact encoded path and query, and the SHA-256 hash of zero bytes. Use the same timestamp rules as submission. Do not send a JSON body.

```http
GET /api/jobs/6f2627b9-b395-4ad7-baf6-71cb49c65ad4/history?after=0&limit=50
X-Timestamp: <current Unix seconds>
X-Signature: <hex HMAC>
```

Example of a single event inside the response's events array

```json
{
  "id": 18,
  "at": "2026-12-14T09:00:05Z",
  "stage": "completed",
  "outcome": "failed",
  "reason": "Narration and timing files were uploaded. FILE_NOT_UPLOADED: storage is missing a file or its size differs",
  "durationMs": 53,
  "httpStatus": 422,
  "requestId": "e8e55a1ee70247c89b56a4b586b473cb",
  "attempt": 1,
  "code": null
}
```

- A 200 response includes jobId, requestId, code, stage, reason, events and nextAfter. Pass nextAfter as after until null. To poll for subsequent events, retain the last event ID. IDs can have gaps. The default limit is 100 and the maximum is 200.
- The processing event describes the worker result. A failed stage with outcome succeeded and HTTP 200 means the backend acknowledged a failure report. Check the preceding processing error. Internal stages and transport failures have null httpStatus.
- Durations use a monotonic clock. Parent stages include child activity, so adding all durations overcounts. Attempt numbers restart for each HTTP retry loop. Each backend attempt gets a fresh request ID.
- Read access requires the backend signing secret. Invalid signatures return 401, unknown jobs 404 and invalid pagination 422. Reads and rejected submissions do not create events.
- SQLite events follow parent job retention. Memory mode loses history at restart. Existing jobs have no backfill. Worker events are best effort after admission. Monitor history.write_failed and database growth. A crash or failed event write can leave a gap.

## Recovery operations

**Callback queue (041).** Keep CALLBACK_MAX_ATTEMPTS consistent across roles. The pending gauge includes all undelivered records. The parked gauge counts the exhausted subset. Monitor the worker or reconciler process. Exhausted rows no longer occupy delivery slots. MISSING_ARTIFACTS consumes the retry budget immediately because replaying an incomplete artifact set cannot repair it. FILE_NOT_UPLOADED still triggers selective repair.

To retry one parked delivery, locate its record_id in the outbox.parked log and confirm the job ID, backend state and cause first. After fixing the cause, an operator using the connected job store can call `await store.redrive_callback(record_id, max_attempts=settings.callback_max_attempts)`. True means the original callback is eligible for delivery again. False means it was missing, already delivered or still active. This internal operation never submits a new job. An incorrect artifact set requires a corrected result before replay. Retention leaves undelivered jobs intact.

**Worker ownership (042).** Active claims renew every third of WORKER_LEASE_SECONDS, normally 100 seconds. Renewal stops on exit. A quota deferral clears active ownership. An expired claim cannot publish new callbacks or overwrite the replacement job state. Monitor worker.renew_failed events. A provider call already in flight can still consume quota if a worker dies.

**V2 upload recovery (043).** All worker and reconciler instances need the same private SCRATCH_DIR and SQLite storage. The pending-v2 directory contains generated content and temporary credentials. Keep it out of logs and public storage. A reclaimed job checks the existing terminal intent first, then the saved manifest, checksums, batch tickets and successful PUT markers. Empty OCR also has a checkpoint. Acknowledgement removes the job's upload directory.

A crash before publishing the manifest may leave a .preparing- directory and require inference again. Review abandoned directories only with writers stopped. A crash between storage acceptance and saving a marker may repeat one PUT. Lost batch responses require the backend to handle identical initialization safely. The backend selected the batch endpoint for renewal. Ticket lifetimes, subset renewal and stable IDs still require confirmation. Enable renewal only after confirming the behavior below.

Run the offline checks from service with `.venv/bin/python -m pytest tests/unit/test_v2_reliability.py tests/e2e/test_upload_restart.py tests/e2e/test_backend_v2.py -q`.

## Optional callback diagnostics and renewal

Both switches default to false and apply only to V2. Drain pending callbacks before changing diagnostics settings so a replay uses the same body. The [backend acceptance sheet](reading-first-v2-acceptance.html) includes a sample and staging checks.

- BACKEND_V2_DIAGNOSTICS adds a signed diagnostics object alongside artifacts or reason. The existing signed history endpoint works independently. The worker saves measurements with the outbox entry. Duration covers the current worker attempt up to enqueue, excluding callback delivery. Attempt counts worker claims. A failure uses the matching observed stage when available, otherwise failed. Success uses completed. Counts may be absent after recovery. Older and reconciler records may lack measurements. Retryable describes the underlying error. A new job ID is still required for a terminal retry.
- BACKEND_V2_UPLOAD_RENEWAL requests one replacement per rejected upload operation after HTTP 401, 403 or HTTP 400 with an ExpiredToken XML code. Access denial may also mean permissions are wrong. Check history for the original storage status, initialize_upload and renew_text, renew_audio or renew_timing. Reject changed IDs. Save the new ticket before resending bytes. Applies to initial upload, restart and 422 repair with a manifest. Legacy per-file records lack the original metadata and retain their original PUT behavior.
