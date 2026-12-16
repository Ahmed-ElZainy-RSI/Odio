# Feature 041 — Deliver healthy callbacks past exhausted retries

**Priority** P0 · **Created** 2026-12-16 · **Status** Implemented locally, staging pending

[Plan](plan.md) · [Tasks](tasks.md) · [Checklist](checklist.md)

## User story

When a backend outage leaves 100 exhausted records, the next ready callback must still be sent on the first drain. An operator must be able to retry a single parked record after addressing its cause.

## Acceptance requirements

- **FR-001** Filter exhausted attempts before LIMIT in both stores. Preserve backoff and ordering for other callbacks.
- **FR-002** Park MISSING_ARTIFACTS immediately. Keep FILE_NOT_UPLOADED on the selective repair path.
- **FR-003** Expose pending and parked counts, protect undelivered records from retention and reset only a specified parked record.
