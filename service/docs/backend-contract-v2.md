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
- **Expired upload tickets.** Specify a renewal endpoint, whether file IDs remain stable and a retention window. An expired ticket can exhaust callback retries. Monitor parked callbacks and protect the pending-v2 directory, which contains generated content and presigned tickets until acknowledgement. A crash before the callback is stored can still repeat processing.
- **Extensions.** The deployment chooses the quality tier. V2 does not expose the optional V1 job status route. Confirm whether either extension is needed.

## Rollout and rollback

1. Run the offline contract tests from service with `.venv/bin/python -m pytest tests/e2e/test_backend_v2.py -q`. The test uses SQLite, mock HTTP storage and backend responses, injected OCR and synthetic audio. The existing Compose fake targets V1.
2. In staging set BACKEND_CONTRACT_V2=true on API, worker and reconciler. Inject distinct BACKEND_TO_AI_SECRET and AI_TO_BACKEND_SECRET through the secret manager. Configure BACKEND_BASE_URL, SOURCE_URL_ALLOWED_HOSTS, OCR_ENGINE=auto or gemini, provider keys, TTS and budgets. Keep clocks synchronized. Share the database and scratch volume between roles. HMAC is mandatory in V2 regardless of AUTH_ENFORCE.
3. Exercise both job types against staging, including a duplicate, blank image, invalid image, expired download, reversed batch order, missing timing file, worker restart and callback outage. Verify the reader highlights the right words on a page other than page 1. Compare OCR accuracy and cost before switching traffic.
4. Pause new V1 submissions and drain existing jobs and callbacks. Switch all roles and the backend together. Check pending callbacks, disk usage, failure rate and provider spend.
5. To roll back, pause V2 submissions, drain or reconcile V2 work with the backend, restore V1 backend behavior and set BACKEND_CONTRACT_V2=false on every role. Preserve both state directories for reconciliation.
