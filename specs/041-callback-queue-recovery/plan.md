# Plan — Deliver healthy callbacks past exhausted retries

Use the existing callback attempt counter as the retry budget. Both stores filter at selection time. The permanent rejection consumes the remaining budget. History records the real attempt. Changing CALLBACK_MAX_ATTEMPTS can reclassify parked records. Keep all roles aligned.

[Recovery operations](../../service/docs/backend-contract-v2.md#recovery-operations) · [Tests](../../service/tests/unit/test_v2_reliability.py)

## Constitution check

| Principle | Assessment |
|---|---|
| I. Correction order | No change to correction or diacritization. |
| II. Token anchors | Preserve the original artifact IDs and text. |
| III. Uncertain text | No text editing. |
| IV. Boundaries | Processing remains separate from callback delivery. |
| V. Isolation | Unrelated pages remain deliverable even during an outage. |
| VI. Exact path | Provider selection remains unchanged. |
| VII. Cost | Recovery uses existing results when available. |
| VIII. Offline tests | Temporary stores and mock HTTP require no paid calls. |
| IX. Layering | Store protocols separate application decisions from persistence. |
| X. Reporting | Exhaustion, retention and explicit redrive are separately testable. |
