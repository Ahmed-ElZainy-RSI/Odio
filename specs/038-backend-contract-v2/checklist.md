# Acceptance checklist — Backend contract V2

**Release prerequisite** — Apply [039 response diagnostics](../039-backend-response-reasons/spec.md) to every backend entry point and confirm staging visibility before rollout.

[Specification](spec.md) · [Tasks](tasks.md) · [Source HTML](<../../ai-engine-contract-v2 (3).html>)

## Local evidence

Run from the repository root with the service environment available.

```sh
cd service
.venv/bin/python -m pytest tests/e2e/test_backend_v2.py -q
```

- [x] Both directional secrets, raw-byte signatures, encoded query, empty body and ±300-second clock boundary have offline tests.
- [x] A duplicate ID creates one claim. A fresh ID can retry a failed job.
- [x] No V1 metadata, confirmation or image upload calls occur in the V2 examples.
- [x] Batch responses can arrive out of order. PUT headers and declared lengths match the bytes.
- [x] Repair resends only the requested timing file. Server errors replay completion without regenerating text.
- [x] All ten constitution principles are assessed in [the plan](plan.md#constitution-check).

## Joint staging acceptance

Use staging data and secrets. The HTML simulator only prepares a signed request. Run the actual calls against staging and record redacted evidence for each row. Keep secrets, signatures, signed URLs and book contents out of the evidence.

| Done | HTML example | Expected observation | Evidence |
|---|---|---|---|
| [ ] | 1. Enqueue text extraction | Signed POST returns 202 twice for one ID. Worker processes one image. | Pending |
| [ ] | 2. Enqueue audio and timing | Signed POST returns 202 for the text file. Reader highlights the correct book page. | Pending |
| [ ] | 3. Refresh download URL | Signed GET returns a working url. Storage GET carries no service signature. | Pending |
| [ ] | 4. Batch initialize | One POST returns 200 and matched tickets. Storage accepts the required PUT headers. | Pending |
| [ ] | 5. Complete text | One Text reference returns 200. Repeating it returns 200 again. | Pending |
| [ ] | 6. Complete blank OCR | Empty artifacts return 200. No upload or audio job follows. | Pending |
| [ ] | 7. Complete audio | Audio and JSON return 200. Omitting either yields 422 MISSING_ARTIFACTS. | Pending |
| [ ] | 8. Report failure | PATCH failed carries only a reason. The old ID stays ignored and a fresh ID runs. | Pending |

## Recovery and release

- [ ] Backend creates and counts pages, derives storage and backs off exponentially after a failed submission.
- [ ] Incorrect signatures and timestamps beyond ±300 seconds return 401 in both directions through the actual proxy.
- [ ] Independently remove and truncate a staging object. Each case returns 422 FILE_NOT_UPLOADED with the affected IDs. Confirm only those bytes are resent.
- [ ] Simulate a completion outage and restart. Confirm the reconciler completes from persisted state with no additional inference charges.
- [ ] Record decisions D1–D4, Arabic OCR results and owner approval. Validate rollback with both queues reconciled.

**Release record** — Build and environment pending. Backend, AI and reader sign-off pending.
