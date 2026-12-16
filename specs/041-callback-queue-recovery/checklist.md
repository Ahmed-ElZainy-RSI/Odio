# Verification — Deliver healthy callbacks past exhausted retries

- [x] Reproduce the original gap and verify recovery using [offline tests](../../service/tests/unit/test_v2_reliability.py).
- [x] Run the service regression suite excluding the existing incomplete spec 036 module.
- [ ] Simulate an outage in staging and alert on parked callbacks. Check that one corrected record can be replayed without resubmitting AI work.
