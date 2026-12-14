# Plan — Job history

[Requirements](spec.md) · [Endpoint](../../service/docs/backend-contract-v2.md#job-history)

Add a history port to the existing job store. SQLite creates an indexed job_history table on startup. The in-memory adapter supports local development. Admission writes use the acceptance transaction. Other events use task-local scope in the worker and each outbox delivery. A failed diagnostic write logs history.write_failed. No historical reconstruction is attempted.

## Constitution check

| Principle | Assessment |
|---|---|
| I. Correction order | OCR pipeline unchanged. |
| II. Stable tokens | Stage timing leaves token IDs intact. |
| III. Uncertainty | Preserve actual outcomes and null unknown HTTP statuses. |
| IV. Boundaries | Distinguish processing from HTTP delivery. |
| V. Isolation | Job-scoped events survive SQLite reopen. |
| VI. Exact path | Engine selection unchanged. |
| VII. Cost | No additional inference. Monitor database growth. |
| VIII. Offline tests | Mock backend and synthetic audio. |
| IX. Layering | Domain events, persistence port and signed API projection. |
| X. Honest reporting | Best-effort worker events may have gaps after crashes or storage failure. |
