# Verification — Resume V2 uploads from saved artifacts

- [x] Reproduce the original gap and verify recovery using [offline tests](../../service/tests/e2e/test_upload_restart.py).
- [x] Run the service regression suite excluding the existing incomplete spec 036 module.
- [ ] Run a forced process stop with shared staging volumes, including an expired ticket. Confirm stable backend IDs before enabling renewal.
