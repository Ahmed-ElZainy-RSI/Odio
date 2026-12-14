# Tasks — Response reasons

[Spec](spec.md) · [Tests](../../service/tests/e2e/test_backend_v2.py)

- [x] T001 (FR-001–004) Add response schemas, authentication reasons, duplicate explanations and error handling.
- [x] T002 (FR-005–007) Attach request diagnostics and record status, transport errors and retry attempts.
- [x] T003 (FR-008) Keep presigned storage free of AI headers and avoid copying upstream payloads into diagnostic logs.
- [x] T004 (FR-001–008) Exercise the original V2 scenarios, routing, persistence errors, unexpected failures and timeout recovery offline.
- [ ] T005 Backend team verifies capture of the diagnostic headers, response compatibility and preservation through the proxy.
- [ ] T006 Joint staging traces a blank page, failed OCR, repaired file and callback outage through the backend logs before 038 goes live.
