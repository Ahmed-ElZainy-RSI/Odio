# Tasks — Deliver healthy callbacks past exhausted retries

- [x] T001 (FR-001) Filter exhausted attempts before LIMIT in both stores. Preserve backoff and ordering for other callbacks.
- [x] T002 (FR-002) Park MISSING_ARTIFACTS immediately. Keep FILE_NOT_UPLOADED on the selective repair path.
- [x] T003 (FR-003) Expose pending and parked counts, protect undelivered records from retention and reset only a specified parked record.
- [ ] T004 Simulate an outage in staging and alert on parked callbacks. Check that one corrected record can be replayed without resubmitting AI work.
