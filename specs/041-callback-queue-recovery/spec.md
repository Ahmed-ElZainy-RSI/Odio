# Feature 041 — Deliver healthy callbacks past exhausted retries

**Priority** P0 · **Created** 2026-12-16 · **Status** Implemented locally, staging pending

[Plan](plan.md) · [Tasks](tasks.md) · [Checklist](checklist.md)

## User story

When a backend outage leaves 100 exhausted records, the next ready callback must still be sent on the first drain. An operator must be able to retry a single parked record after addressing its cause.

## Acceptance requirements

- **FR-001** Filter exhausted attempts before LIMIT in both stores. Preserve backoff and ordering for other callbacks.
- **FR-002** Park MISSING_ARTIFACTS immediately. Keep FILE_NOT_UPLOADED on the selective repair path.
- **FR-003** Expose pending and parked counts, protect undelivered records from retention and reset only a specified parked record.

## V2 late delivery and conflicting results

Keep a distinct durable superseded outcome for terminal PATCH 409 JOB_SUPERSEDED. Persist it before releasing pending artifacts and never requeue that record. Park conflicting or malformed responses for explicit redrive. Preserve the real attempt count and keep permanent rejections parked across retry-limit changes. Retry transient responses with unchanged callback content. A repeated job with changed material input records a warning and keeps the original job. URL rotation alone is excluded.

See [response policy and migration](../../service/docs/backend-contract-v2.md#v2-retries-and-late-results) and [tests for both stores](../../service/tests/unit/test_v2_reliability.py).
