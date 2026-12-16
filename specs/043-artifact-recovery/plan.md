# Plan — Resume V2 uploads from saved artifacts

Publish a complete job directory by rename. Save ticket and progress JSON by atomic file replacement. Reopen the shared SQLite ledger and prefer an existing terminal callback even after the files were removed. Keep support for old per-file repair tickets. A crash before checkpoint publication can repeat inference. A lost PUT response can repeat the identical PUT.

[Recovery operations](../../service/docs/backend-contract-v2.md#recovery-operations) · [Tests](../../service/tests/e2e/test_upload_restart.py)

## Constitution check

| Principle | Assessment |
|---|---|
| I. Correction order | No change to correction or diacritization. |
| II. Token anchors | Preserve the original artifact IDs and text. |
| III. Uncertain text | No text editing. |
| IV. Boundaries | Processing remains separate from callback delivery. |
| V. Isolation | Restart resumes a single page from shared durable storage. |
| VI. Exact path | Provider selection remains unchanged. |
| VII. Cost | Recovery uses existing results when available. |
| VIII. Offline tests | Temporary stores and mock HTTP require no paid calls. |
| IX. Layering | Store protocols separate application decisions from persistence. |
| X. Reporting | Expose failures for missing or corrupted material and avoid inventing file IDs. |
