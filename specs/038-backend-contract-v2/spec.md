# Feature specification — Backend contract V2

**Release prerequisite** — Apply [039 response diagnostics](../039-backend-response-reasons/spec.md) to every backend entry point and confirm staging visibility before rollout.

**Feature** `038-backend-contract-v2` · **Created** 2026-12-14 · **Priority** P1
**Status** Implemented on the feature branch, awaiting joint staging acceptance

[Backend contract](<../../ai-engine-contract-v2 (3).html>) · [Plan](plan.md) · [Tasks](tasks.md) · [Acceptance checklist](checklist.md)

## Problem

A book can contain hundreds of pages. The backend now owns the page images and needs to retry one page independently. Under [V1](../003-ai-engine-service/spec.md), the AI service receives the entire PDF, counts pages and uploads their images. V2 gives each page operation its own job ID. A repeated delivery must never trigger another paid run.

## User scenarios and acceptance

### US1 — Submit one page safely (P1)

Given a backend submitting one page image, when it retries after losing the acceptance response, then both requests return 202 and a worker can claim only one job. Changing the signed bytes invalidates the signature. A correctly signed resubmission with the same ID preserves the original work.

### US2 — Read a page or identify a blank (P1)

Given a readable page, when OCR succeeds, then the backend receives one Text file. Given a successful result with no text, it receives an empty artifact list and schedules no audio. Given an unreadable image or provider error, it receives a failure reason. A failure must never silently turn into a blank page.

### US3 — Deliver narration with word timing (P1)

Given a text file for a nonempty page, when narration finishes, then the backend receives both the recording and timing JSON in one completion. The reader must highlight words on the correct book page even when two pages contain identical text.

### US4 — Recover delivery without repeating inference (P1)

Given two uploaded files, when the backend reports only the timing file missing or truncated, then only that file is uploaded again. A server error repeats the same completion. Neither path repeats synthesis. After a reported failure, only a fresh job ID starts new work.

## Functional requirements

The numbered HTML lines refer to the supplied file. Struck-through behavior is excluded from V2. The backend team owns backend actions. The AI team owns the service actions.

| ID | Owner | Required behavior | HTML lines |
|---|---|---|---|
| FR-001 | Both | Use a distinct out-of-band secret per direction. Sign every interservice API call. Exclude presigned storage GET and PUT. Retire Keycloak credentials and token caching for V2. | 30, 40–50 |
| FR-002 | Both | Send X-Timestamp in UTC Unix seconds and X-Signature per the formula below. Compare in constant time. Return 401 for missing or incorrect signatures or skew greater than 300 seconds. Accept exactly ±300 seconds with a valid signature. | 42–50, 147–151 |
| FR-003 | Backend | Count PDF pages, create page images, derive storage from jobId and retry failed submissions with exponential backoff. | 31–34, 53–54 |
| FR-004 | AI | Accept POST /api/jobs with jobId (GUID), jobType, fileId and sourceDownloadUrl. Return 202 after durable acceptance. Repeating a valid ID returns 202 without replacing or requeueing the job. | 52–64 |
| FR-005 | AI | PAGE_TEXT_EXTRACTION consumes one image. Remove PDF job submission, folderId, pathPrefix, metadata callbacks and image uploads. | 31–33, 54–59 |
| FR-006 | Both | Schedule PAGE_AUDIO_AND_TEXT_TIMING_GENERATION only for a page with text. Use the text file as input. Neither example supplies pageNumber. | 37, 60–64 |
| FR-007 | AI | On expired source URL, sign GET /api/files/{fileId}/get-download-url with an empty body and fetch the returned url. | 65 |
| FR-008 | AI | For nonempty results POST /api/files/initialize-upload/batch once with jobId and files. Each entry contains clientRef, fileName, contentType and sizeInBytes. | 34, 67–72, 123 |
| FR-009 | Both | Return 200 with files carrying clientRef, fileId and upload containing url and requiredHeaders. Match by clientRef regardless of order. PUT exact bytes with required headers. Completion replaces confirm-upload. | 35–36, 74–78 |
| FR-010 | AI | PATCH /api/jobs/{jobId}/completed with artifacts containing fileId and artifactType. Text extraction returns one Text or an empty array with no upload. Audio requires Audio and JSON. | 80–91 |
| FR-011 | Backend | Reject empty or incomplete audio with 422 MISSING_ARTIFACTS. Check each S3 object exists and matches its declared size. Return 200 for success and identical repeats. | 91–93, 135–138 |
| FR-012 | Both | For missing or wrong-size files return 422 FILE_NOT_UPLOADED with fileIds. Re-upload only those files, then repeat completion. Never infer missing IDs from MISSING_ARTIFACTS. | 94–95 |
| FR-013 | AI | On any completion 5xx retry the same path and body with a current signature. Preserve content and file IDs without regenerating. | 96 |
| FR-014 | Both | PATCH /api/jobs/{jobId}/failed with a reason string. Neither result path includes pageNumber. A failed job retry requires a new jobId. | 98–100 |
| FR-015 | Joint QA | Exercise all eight simulator examples with test secrets. Replace placeholder IDs and URLs. The simulator signs locally and sends nothing. | 102–155 |

### Signature

```text
stringToSign = METHOD + "\n" + PATH_AND_QUERY + "\n" + TIMESTAMP + "\n" + hex(SHA256(rawBody))
X-Signature = hex(HMAC_SHA256(directionSecret, stringToSign))
```

Use the exact encoded request target and transmitted bytes, including whitespace. Hash zero bytes for an absent body. Use lowercase hexadecimal as in the simulator.

### Key entities

- **Job** identifies one operation. OCR and narration have distinct IDs. The backend maintains their association with the book page.
- **File** has a backend ID. The input ID identifies the source. Completion references the returned output IDs.
- **Upload ticket** binds a batch-local clientRef to a file ID, presigned URL and headers.
- **Terminal result** is either completion or failure. Re-sending the same result is delivery recovery.

## Success criteria

1. All eight simulator operations match the methods, paths, authentication and payloads in the contract.
2. Replaying a submission produces one claim. A failed ID produces zero further claims until a new ID is submitted.
3. Blank OCR produces zero uploads and zero downstream audio jobs. Successful narration delivers exactly two files.
4. One damaged file produces one replacement PUT. Completion retries produce zero additional model calls.
5. Joint staging verifies page identity, S3 checks and backend scheduling using the [checklist](checklist.md).

## Assumptions and scope

The four-field examples govern the current implementation. Page identity inside timing files, image limits and upload ticket renewal need joint decisions in [the plan](plan.md). V1 stays available during rollout. Changes to the standalone PDF pipeline, the reader, production credentials and deployment are outside this branch.

## V2 image handling · Dec 22

The AI engine retains the four-field job contract. Preserve PNG and JPEG bytes when the page needs no correction. Send corrected pages losslessly with a matching MIME type. Enforce configurable byte and pixel limits only on the V2 image path. Record advisory resolution, contrast and sharpness measurements in history and optional diagnostics. Warnings must never determine OCR success, page emptiness or audio scheduling. Rendering parameters and false-blank acceptance criteria await representative samples.

See [worker settings and measurement definitions](../../service/docs/backend-contract-v2.md#v2-image-handling-and-quality-warnings).

## V2 blank-page and Arabic text safeguards

Only a successfully confirmed empty result may send empty artifacts. Require a uniform light source or a second explicit no-text decision. Default additional model spending to off. Allow at most one independently prompted verification per job with shared scratch. Treat unresolved emptiness and complete text loss as failures. Preserve printed letters and marks during cleanup, keep token order and flag suspicious text. Persist decisions in history and provide optional signed summaries. Score false blanks, false text, failures and missing results separately against human references.

See the [runbook](../../service/docs/backend-contract-v2.md#v2-blank-page-verification) and [integration tests](../../service/tests/e2e/test_v2_blank_verification.py).
