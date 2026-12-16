# Tasks — Backend contract V2

**Release prerequisite** — Apply [039 response diagnostics](../039-backend-response-reasons/spec.md) to every backend entry point and confirm staging visibility before rollout.

[Specification](spec.md) · [Plan](plan.md) · [Acceptance checklist](checklist.md)

Checked tasks have branch evidence in commits `5abc097` and `df9b112`. Open tasks require further tests, team decisions or staging access.

## Implemented and tested locally

- [x] T001 (FR-001, FR-002) Select V2 explicitly, require distinct secrets, verify signatures before parsing and sign outbound requests. Check Web Crypto vectors, clock limits and unsigned storage.
- [x] T002 (FR-004, FR-005, FR-006) Accept both job types, reject removed fields, keep the first payload and prove a duplicate creates no second claim.
- [x] T003 (FR-005, FR-007, FR-010) Refresh source URLs and exercise readable, blank and invalid image paths without PDF callbacks.
- [x] T004 (FR-006, FR-008, FR-009) Batch audio and timing. Test reversed ticket order, headers, MIME types and exact byte counts.
- [x] T005 (FR-010, FR-011) Test the three completion payloads, invalid empty audio, simulated MISSING_ARTIFACTS and repeated 200 delivery.
- [x] T006 (FR-012, FR-013) Re-upload only named files and replay the same completion after 503 and 599 without another OCR call.
- [x] T007 (FR-014) Send a job-scoped failure reason. Verify a repeated failed ID stays ignored and a new ID is claimable.
- [x] T008 (FR-015) Map all eight HTML examples to [offline tests](../../service/tests/e2e/test_backend_v2.py) and document [line-level coverage](../../service/docs/backend-contract-v2.md#html-coverage-checklist).

## Remaining engineering and acceptance

- [ ] T009 (FR-003, FR-006, FR-011) Backend team demonstrates page creation, backoff, blank-page scheduling, S3 size checks and idempotent acknowledgement.
- [ ] T010 (FR-012, FR-013) Offline tests passed in [043](../043-artifact-recovery/spec.md). In staging the AI team restarts the worker after enqueueing completion, reopens SQLite and verifies a separate reconciler repairs from shared scratch without model calls. Include a missing local ticket and document recovery.
- [ ] T011 (FR-005, FR-006, FR-010) AI, reader and backend teams close D1 and D2 with a multi-page Arabic sample, repeated text and blank pages.
- [ ] T012 (FR-009, FR-012, FR-014) Confirm D4 with the backend and document escalation when delivery parks.
- [ ] T013 (FR-001, FR-002, FR-015) Run the eight examples through staging proxies using staging credentials. Record redacted traces and resolve mismatches.
- [ ] T014 (FR-003, FR-004, FR-013) Rehearse drain, cutover and rollback with isolated state. Verify spend counters, open callbacks and duplicate prevention before release.
- [ ] T015 (FR-008, FR-009, FR-012) D3: confirm replay semantics and implement renewal through the selected batch endpoint. Expire only the timing URL, request a fresh ticket with identical metadata, check file ID stability and replay completion without another synthesis or audio PUT.
- [ ] T016 (FR-004, FR-014) D5: verify duplicate failed callbacks return 200. Agree on stale and conflicting response codes, retry disposition and retention. Fail A, complete replacement B and verify that late results from A cannot replace B.
