# Acceptance checklist — Response reasons

[Spec](spec.md) · [Plan](plan.md)

- [x] A new submission and duplicate have different reasons under 202.
- [x] Missing or invalid credentials, clock skew and schema errors are distinguishable.
- [x] Routing and unexpected failures preserve a request ID.
- [x] Storage receives no AI diagnostic headers.
- [x] A simulated timeout, 503 and 200 have separate request IDs and status values.
- [x] Retry diagnostics exclude the simulated private response text.
- [ ] Confirm the deployed backend sees all four headers on each job-related call.
- [ ] Verify the backend distinguishes 200 on failed from 200 on completed.
- [ ] For each future entry point add success, rejection, retry and sensitive-data checks before release.
