# Feature 042 — Keep long jobs under one worker

**Priority** P0 · **Created** 2026-12-16 · **Status** Implemented locally, staging pending

[Plan](plan.md) · [Tasks](tasks.md) · [Checklist](checklist.md)

## User story

A worker processing a slow page must retain ownership past the initial 300 seconds. After worker death, another worker must be able to reclaim the job and reject results from the old attempt.

## Acceptance requirements

- **FR-001** Renew the active claim every third of WORKER_LEASE_SECONDS while processing. Stop on exit.
- **FR-002** Check the worker name, job ID, attempt, state and expiry before renewal. Prevent stale job and page writes and callback publication.
- **FR-003** Leave quota deferrals intact and permit takeover after an unrenewed lease expires.
