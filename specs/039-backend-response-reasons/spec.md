# Feature specification — Explain every AI and backend exchange

**Feature** `039-backend-response-reasons` · **Priority** P1 · **Created** 2026-12-14
**Status** Implemented locally. Joint acceptance pending before [038](../038-backend-contract-v2/spec.md) rollout.

[Plan](plan.md) · [Tasks](tasks.md) · [Checklist](checklist.md)

## Problem

A backend operator sees HTTP 200 and needs to know whether the AI finished the job or the backend acknowledged a failure. A 202 can mean a new job or a duplicate. A timeout may produce no HTTP response at all. Operators need the outcome, stage, cause and a way to trace the attempt.

## User stories

1. **Backend developer.** Given a rejected request, I can distinguish missing headers, clock skew, signature mismatch, invalid fields and persistence failure without inspecting logs or seeing secrets.
2. **Support engineer.** Given a job ID, I can tell whether text was extracted, a page was blank, narration finished, or processing failed. A 200 on the failure endpoint still means the job failed.
3. **On-call engineer.** Given a timeout followed by 503 and 200, I can follow three attempts and identify which one succeeded. A missing response has no invented status.

## Requirements

| ID | Acceptance rule |
|---|---|
| FR-001 | Before adding a V2 integration endpoint, define its stage, success and failure reasons and correlation tests. Apply this to the eight scenarios in 038. |
| FR-002 | Every V2 job API response carries code, stage, reason and requestId. Match X-Request-ID. Preserve existing success fields and nested error details. |
| FR-003 | A 202 distinguishes JOB_ACCEPTED from JOB_DUPLICATE. Neither promises successful processing. |
| FR-004 | Explain authentication (401), routing (404/405), validation (422), persistence (503) and unexpected errors (500). Identify the first invalid field. Return a safe generic reason when the cause is unknown. |
| FR-005 | Before each AI request to the backend, attach X-AI-Stage, X-AI-Reason, X-Request-ID and the known job ID in X-AI-Job-ID. Preserve signed JSON, including the existing detailed reason on failed callbacks. Never attach these headers to storage requests. |
| FR-006 | For each backend attempt record the job when known, request ID, stage, action, attempt number, actual HTTP status and observed reason. Use null status and the exception class on transport failure. Log storage operation, attempt and outcome separately. |
| FR-007 | Distinguish text, blank, audio, repaired upload and failure reports. Distinguish FILE_NOT_UPLOADED from MISSING_ARTIFACTS and avoid inferring an upstream root cause from a generic status. |
| FR-008 | Keep body content, signed URLs, secrets and stack traces out of diagnostic fields. Use predefined header messages and bounded redacted failure reasons. Diagnostic headers are advisory and outside the V2 signature. Never authorize or transition state based on them. |

## Backend integration examples

A new submission returns HTTP 202. An illustrative response follows.

```json
{
  "jobId": "6f2627b9-b395-4ad7-baf6-71cb49c65ad4",
  "status": "QUEUED",
  "duplicate": false,
  "acceptedAt": "2026-12-14T09:00:00Z",
  "code": "JOB_ACCEPTED",
  "stage": "enqueue",
  "reason": "Job saved and queued for processing.",
  "requestId": "req-17"
}
```

For HTTP 401 an example response is

```json
{
  "code": "AUTHENTICATION_ERROR",
  "stage": "authenticate",
  "reason": "X-Timestamp differs from server time by more than 300 seconds",
  "requestId": "req-18",
  "error": {
    "code": "AUTHENTICATION_ERROR",
    "message": "X-Timestamp differs from server time by more than 300 seconds",
    "details": {},
    "requestId": "req-18"
  }
}
```

| AI action | What the backend sees before replying | What a backend 200 means |
|---|---|---|
| Refresh URL | refresh_download, storage rejected the URL | Backend answered the refresh request. AI still validates the URL. |
| Initialize batch | initialize_upload, text or audio and timing ready | Backend answered the ticket request. AI still validates tickets. |
| Complete text | completed, text uploaded | Backend acknowledged text completion. |
| Complete blank | completed, no text, skip audio | Backend acknowledged the empty page. |
| Complete audio | completed, narration and timing uploaded | Backend acknowledged both files. |
| Repair | completed, identified files re-uploaded | Backend accepted the repeated completion. |
| Fail | failed, safe error category in headers and specific reason in signed body | Backend received the failure report. The job failed. |

The backend controls its own HTTP responses. To show both sides in a backend dashboard, capture the incoming diagnostic headers alongside the actual outgoing status and backend error code. Proxies must preserve these headers. This extension leaves V1, operational probes and the V2 HMAC formula unchanged.

## Dec 22 · Optional V2 diagnostic extension

The original callback bodies remain the default. After backend agreement, enable BACKEND_V2_DIAGNOSTICS for signed terminal summaries and API error advice. Preserve existing error categories. Capture typed causes and status values without provider payloads. Separate HTTP attempt counts from worker claims and keep terminal advice stable across durable replay. A verifier review flag is advisory and never converts successful OCR to failure.

See the [field and action reference](../../service/docs/backend-contract-v2.md#step-3--diagnostic-fields-and-backend-actions) and [offline acceptance examples](../../service/docs/reading-first-v2-acceptance.html). Regression coverage includes expired versus denied uploads, exhausted attempts, provider rate limits and timeouts, image failures, review warnings and durable delivery.
