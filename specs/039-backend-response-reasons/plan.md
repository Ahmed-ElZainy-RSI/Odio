# Implementation plan — Response reasons

[Requirements](spec.md) · [Acceptance](checklist.md)

Use the existing HTTP boundaries. The original [V2 contract](<../../ai-engine-contract-v2 (3).html>) specifies the signed request bodies. This feature extends response JSON and adds advisory request headers. The backend and AI team must confirm header forwarding before rollout.

| Boundary | Implementation under service/ai_engine |
|---|---|
| Incoming request | api/app.py assigns a request ID. domain/signature.py and api/deps.py classify authentication failures before parsing. |
| API response | api/routers/jobs.py and api/schemas.py expose the 202 outcome. api/errors.py preserves nested errors and adds safe diagnostic fields. |
| Outbound request | adapters/backend/v2.py attaches action and stage before sending. Each attempt gets a fresh request ID. Correlate separate operations by job ID. |
| Backend response | backend.exchange logs status and safe cause. The signed failure body reports the processing cause separately. Missing responses use null status. |
| Storage | adapters/http/retry.py logs storage.exchange without exposing the target URL. Presigned requests keep their original headers. |

## Constitution check

| Principle | Impact |
|---|---|
| I. Correction order | No OCR stage changes. |
| II. Stable tokens | No timing or token changes. |
| III. Preserve uncertain text | No content editing. |
| IV. Stage boundaries | Separate submission, processing and delivery outcomes. |
| V. Isolation | Job ID correlates attempts. Existing retry and deduplication semantics remain. |
| VI. Exact path | Engine selection unchanged. |
| VII. Cost | No new inference calls. Check production log volume. |
| VIII. Offline tests | Injected HTTP responses and timeouts. |
| IX. Layering | Domain classifies signature errors. HTTP adapters own diagnostics. |
| X. Honest reporting | Acknowledgement and job success are distinct. Unknown causes remain unknown. |
