# Plan — Keep long jobs under one worker

Run a heartbeat around claimed jobs. Scope the claim to the current task. Check ownership under the memory lock or inside a SQLite write transaction. Recheck before V2 initialization and PUT. The attempt identifies an execution even when worker names repeat. An external provider request already sent cannot be recalled.

[Recovery operations](../../service/docs/backend-contract-v2.md#recovery-operations) · [Tests](../../service/tests/unit/test_v2_reliability.py)

## Constitution check

| Principle | Assessment |
|---|---|
| I. Correction order | No change to correction or diacritization. |
| II. Token anchors | Preserve the original artifact IDs and text. |
| III. Uncertain text | No text editing. |
| IV. Boundaries | Processing remains separate from callback delivery. |
| V. Isolation | Renewal protects long work while expiry permits recovery. |
| VI. Exact path | Provider selection remains unchanged. |
| VII. Cost | Recovery uses existing results when available. |
| VIII. Offline tests | Temporary stores and mock HTTP require no paid calls. |
| IX. Layering | Store protocols separate application decisions from persistence. |
| X. Reporting | Separate renewal from the application deadline and quota deferral. |
