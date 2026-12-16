# Verification — Keep long jobs under one worker

- [x] Reproduce the original gap and verify recovery using [offline tests](../../service/tests/unit/test_v2_reliability.py).
- [x] Run the service regression suite excluding the existing incomplete spec 036 module.
- [ ] Run two deployed workers with slow inference, kill the owner and verify one takeover and one terminal report.
