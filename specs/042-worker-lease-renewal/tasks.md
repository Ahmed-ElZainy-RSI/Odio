# Tasks — Keep long jobs under one worker

- [x] T001 (FR-001) Renew the active claim every third of WORKER_LEASE_SECONDS while processing. Stop on exit.
- [x] T002 (FR-002) Check the worker name, job ID, attempt, state and expiry before renewal. Prevent stale job and page writes and callback publication.
- [x] T003 (FR-003) Leave quota deferrals intact and permit takeover after an unrenewed lease expires.
- [ ] T004 Run two deployed workers with slow inference, kill the owner and verify one takeover and one terminal report.
