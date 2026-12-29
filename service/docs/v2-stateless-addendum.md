# Backend contract V2: stateless engine addendum

For the Backend team. It lists what changes in your integration when the AI Engine runs stateless on Windows Server. The rest of the [V2 contract](backend-contract-v2.md) stays as it is: the same requests, signatures and callbacks.

**Status: proposed.** Production waits for your agreement. Record it under [Decisions](#decisions).

**Stateless** means the engine keeps jobs and their history in memory only. A restart or crash erases them. You stay the record of what was submitted and what finished.

## Summary of what you need to do

| # | Agreement | Your side |
|---|---|---|
| 1 | One engine per environment | Use one base URL. No load balancing |
| 2 | `POST /api/jobs` can answer `429` or `503` | Wait, then resend with the **same** jobId |
| 3 | New failure code `ENGINE_RESTARTING` | Resubmit with a **new** jobId |
| 4 | Watchdog for silent jobs | Check history; resubmit if the job is lost |
| 5 | Limited duplicate and history window | Never resend a finished jobId |
| 6 | Planned restarts are announced | Agree a maintenance window |
| 7 | API cost per job and per day | Optional: read history `cost`, `GET /api/costs`; agree the callback `cost` field |

## 1. One engine per environment

Each environment has one engine behind one base URL. Never load-balance between two engines: each knows only its own jobs, so a duplicate or a history request could reach the wrong one.

Example: staging has `https://ai-staging.example.com:9443/api/`, production has `https://ai.example.com:9443/api/`. Hosts and port are placeholders.

## 2. `POST /api/jobs` can fail before acceptance

| Status | `code` | When |
|---|---|---|
| `429` | `RATE_LIMITED` | The queue is full |
| `503` | `ENGINE_RESTARTING` | The engine is stopping for a restart |

Both carry `Retry-After` in seconds (30 by default). The job was **not** accepted. Wait, then send the same request with the same jobId. Sign it again, with a new timestamp.

During an update the connection can also be refused for a few seconds. Handle it the same way: wait and resend with the same jobId.

A jobId the engine already holds still answers `202` as a duplicate, even when the queue is full or the engine is stopping.

Queue full:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 30
X-Request-ID: 3f0c9a1e5b7d4c2a9e8f6b1d0a4c7e52
Content-Type: application/json

{
  "error": {
    "code": "RATE_LIMITED",
    "message": "The engine's queue is full. Retry later.",
    "details": {},
    "requestId": "3f0c9a1e5b7d4c2a9e8f6b1d0a4c7e52"
  },
  "code": "RATE_LIMITED",
  "stage": "enqueue",
  "reason": "The engine's queue is full. Retry later.",
  "requestId": "3f0c9a1e5b7d4c2a9e8f6b1d0a4c7e52"
}
```

Restarting:

```http
HTTP/1.1 503 Service Unavailable
Retry-After: 30
X-Request-ID: 9b2d4f6a8c0e41b3a5d7f9e1c3b5a708
Content-Type: application/json

{
  "error": {
    "code": "ENGINE_RESTARTING",
    "message": "The engine is restarting. Retry later.",
    "details": {},
    "requestId": "9b2d4f6a8c0e41b3a5d7f9e1c3b5a708"
  },
  "code": "ENGINE_RESTARTING",
  "stage": "enqueue",
  "reason": "The engine is restarting. Retry later.",
  "requestId": "9b2d4f6a8c0e41b3a5d7f9e1c3b5a708"
}
```

With diagnostics on, both bodies also carry `"retryable": true` and `"recommendedAction": "RETRY_REQUEST"`.

## 3. New failure code `ENGINE_RESTARTING`

A job that was accepted but did not finish before a planned restart is reported as failed, through the usual `PATCH /api/jobs/{jobId}/failed`. Submit it again with a **new** jobId.

Match on the `ENGINE_RESTARTING:` prefix, not on the text after it.

Without diagnostics:

```http
PATCH /api/jobs/6f2627b9-b395-4ad7-baf6-71cb49c65ad4/failed

{
  "reason": "ENGINE_RESTARTING: engine stopped before the job finished"
}
```

With diagnostics:

```http
PATCH /api/jobs/6f2627b9-b395-4ad7-baf6-71cb49c65ad4/failed

{
  "reason": "ENGINE_RESTARTING: engine stopped before the job finished",
  "diagnostics": {
    "stage": "failed",
    "reason": "ENGINE_RESTARTING: engine stopped before the job finished",
    "historyPath": "/api/jobs/6f2627b9-b395-4ad7-baf6-71cb49c65ad4/history",
    "code": "ENGINE_RESTARTING",
    "recommendedAction": "RETRY_NEW_JOB",
    "retryable": true
  }
}
```

Diagnostics stay optional and off by default, as in the current contract. The engine signs both forms as usual.

The engine has a short time to send these reports while it stops. If one does not reach you, the job is gone after the restart and the watchdog (item 4) finds it.

## 4. Watchdog for silent jobs

If a job has no terminal callback (`completed` or `failed`) **30 minutes** after its `202`, call the signed history endpoint: `GET /api/jobs/{jobId}/history`.

| History answers | Meaning | What to do |
|---|---|---|
| `404` | The engine lost the job | Submit it again with a new jobId |
| `200` | The engine still has it and will report it | Wait |

A job with a `200` answer may take a while:

| Phase | Time |
|---|---|
| Waiting in the queue | Up to about an hour at the default limits |
| Running | Up to `JOB_DEADLINE_SECONDS` (proposed: 2 hours) |
| Callback retries | About 30 minutes |

If nothing has arrived **4 hours** after the `202`, submit the job again with a new jobId. If the old job reports later, answer `409` with `errorCode` `JOB_SUPERSEDED`; the engine then stops sending it.

If the history call itself gets no answer (engine down or restarting), try again later. Only a `404` means the job is lost.

Example of a lost job:

```http
GET /api/jobs/6f2627b9-b395-4ad7-baf6-71cb49c65ad4/history
X-Timestamp: <current Unix seconds>
X-Signature: <hex HMAC>

HTTP/1.1 404 Not Found
X-Request-ID: 5e1a7c3b9d2f4a6e8b0c2d4f6a8e0b13
Content-Type: application/json

{
  "error": {
    "code": "NOT_FOUND",
    "message": "No job exists for this ID.",
    "details": {},
    "requestId": "5e1a7c3b9d2f4a6e8b0c2d4f6a8e0b13"
  },
  "code": "NOT_FOUND",
  "stage": "history",
  "reason": "No job exists for this ID.",
  "requestId": "5e1a7c3b9d2f4a6e8b0c2d4f6a8e0b13"
}
```

With diagnostics on, the body also carries `"retryable": false` and `"recommendedAction": "CHECK_REQUEST"`. Here that advice does not apply to the watchdog: submit the job again with a new jobId.

## 5. Duplicate and history window

The engine remembers a jobId, for duplicate detection and history, from its `POST` until **24 hours** after the job finishes. It does not forget a job while its terminal callback is still being retried. It never remembers across a restart.

This is the engine's half of the "deduplication retention window".

**Never send a jobId again after its terminal callback.** Sent later, it can be treated as a new job and processed (and paid for) again.

Example: job `6f26…5ad4` completes on Monday at 10:00. A repeated `POST` at 11:00 answers `202` as a duplicate. The same `POST` on Wednesday starts a new job.

## 6. Planned restarts are announced

We announce planned restarts, inside an agreed Windows Update window. The watchdog covers unplanned ones.

Example: "Window: Fridays 02:00 to 04:00 server time." Expect `503`, refused connections or `ENGINE_RESTARTING` failures during it.

## 7. API cost

Additive. Nothing you send or receive today changes unless you agree to the optional callback field.

### History: the `cost` event

When a job finishes, successful or failed, its history gets one more event: stage `cost`, outcome `recorded`. Every history event now has an optional `cost` field; it is `null` except on this event.

```json
{
  "id": 9,
  "at": "2026-12-29T10:15:02.114000Z",
  "stage": "cost",
  "outcome": "recorded",
  "reason": "API cost $0.0030 (2 paid calls, 1 unpriced)",
  "code": null,
  "durationMs": 0,
  "httpStatus": null,
  "requestId": null,
  "attempt": null,
  "causeCode": null,
  "imageQuality": null,
  "upstreamHttpStatus": null,
  "cost": {
    "usd": 0.003,
    "calls": 2,
    "cachedCalls": 0,
    "unpricedCalls": 1,
    "byProvider": {
      "gemini": {
        "usd": 0.003,
        "calls": 2,
        "unpricedCalls": 1,
        "inputTokens": 2010,
        "outputTokens": 400,
        "chars": 0,
        "audioMs": 0,
        "pages": 0,
        "images": 0
      }
    }
  }
}
```

`usd` sums the calls we could price. `unpricedCalls` counts the calls whose model is not in our price table: their cost is unknown, not $0. A cache hit costs nothing and is counted in `cachedCalls` only. A job the engine fails without running it (`ENGINE_RESTARTING`, the deadline) has no `cost` event.

### Callback: optional `cost` field

Only when we turn on `CALLBACK_INCLUDE_COST` (default off, after you agree): the `PATCH …/completed` and `PATCH …/failed` bodies carry the same `cost` object at the top level, next to `artifacts` or `reason`.

### `GET /api/costs`

Signed exactly like the other `/api` requests (`X-Timestamp`, `X-Signature` over `GET`, the path with its query, and the empty body).

| Query | Default | Rule |
|---|---|---|
| `from` | `to` | `YYYY-MM-DD` (UTC day) |
| `to` | today (UTC) | `YYYY-MM-DD`, not before `from`; at most 92 days in the range |

`401` when unsigned, `422` (`code: VALIDATION_ERROR`, `stage: validate`) on a bad date or range.

```json
{
  "code": "COSTS_READ",
  "from": "2026-12-28",
  "to": "2026-12-29",
  "totalUsd": 4.2183,
  "unpricedCalls": 3,
  "limitUsdPerDay": 50.0,
  "spentTodayUsd": 1.0402,
  "days": [
    {
      "date": "2026-12-28",
      "usd": 3.1781,
      "calls": 2140,
      "unpricedCalls": 3,
      "byProvider": {"gemini": {"usd": 3.1781, "calls": 2140, "unpricedCalls": 3}},
      "byJobType": {
        "PAGES_IMG_AND_TEXT_EXTRACTION": {"usd": 1.2, "calls": 1500, "unpricedCalls": 3},
        "PAGE_AUDIO_AND_TEXT_TIMING_GENERATION": {"usd": 1.9781, "calls": 640, "unpricedCalls": 0}
      }
    },
    {"date": "2026-12-29", "usd": 1.0402, "calls": 702, "unpricedCalls": 0, "byProvider": {}, "byJobType": {}}
  ],
  "pricesAsOf": "2026-10-21"
}
```

Every day of the range is listed, with zeros when nothing was spent. `byJobType` uses the engine's internal categories: `PAGES_IMG_AND_TEXT_EXTRACTION` for your `PAGE_TEXT_EXTRACTION` jobs, `PAGE_AUDIO_AND_TEXT_TIMING_GENERATION` for audio. `limitUsdPerDay` is `null` when no limit is set.

### Daily spend limit

When today's (UTC) spend reaches the limit, the engine stops making paid calls until 00:00 UTC. Jobs are **not** failed: they wait, and their history shows `processing` / `deferred` with code `COST_LIMIT_REACHED`. They resume after midnight UTC, or fail through the usual deadline (`JOB_DEADLINE_SECONDS`) if that comes first. One call already running may go past the limit by its own cost. The limit is per engine process; the Windows deployment runs one.

Calls on a model missing from our price table still count against the limit, at that provider's highest price. If a provider has no price at all while a limit is set, its calls are refused and the job fails with `COST_UNPRICED` (not retryable: we must fix the price table; resubmit after we tell you).

## Transport (revision 3, IIS front)

IIS on the engine's server receives HTTPS and forwards `/api/` to the engine. The engine itself listens only on the server's loopback address and cannot be reached directly. The IIS site, its certificate and its renewal task belong to this engine alone. No other site on the server is shared.

| Topic | What applies |
|---|---|
| URL | `https://<host name>:<port>/api/`. Today: `https://ai-engine.5.9.241.170.sslip.io:9447/api/` |
| Port | Chosen at deploy time. We give it to you in the deploy summary |
| Certificate | Public Let's Encrypt certificate for the host name. Normal TLS verification works, so you install nothing |
| Renewal | Automatic, by the engine's own renewal task, well before the 90-day expiry. Nothing changes for you |
| Host name | Required. A request to the bare IP address does not match the certificate |
| Plain HTTP | Not served. Port 80 answers only the Let's Encrypt challenge |
| Inbound access | Allowed only from the Backend's addresses. Send us your outbound IPs |
| Signing | Unchanged. IIS forwards the path and query byte for byte, so signatures still match |

Do not turn certificate verification off.

Example of what you receive after a deployment:

```json
{
  "url": "https://ai-engine.5.9.241.170.sslip.io:9447/api/",
  "port": 9447,
  "certificate": "Let's Encrypt, renewed automatically"
}
```

Only `/api/` is forwarded. The health, readiness and metrics endpoints are not reachable from outside. The site's root serves a console page and the Backend integration guide (`integration.html`).

Callbacks go from the engine to your API as before.

## Values to agree

| Value | Proposed | What it controls | Agreed value / date |
|---|---|---|---|
| Watchdog first check | 30 min after `202` | When you first call history | |
| Watchdog final resubmission | 4 h after `202` | When you give up and resubmit | |
| `JOB_DEADLINE_SECONDS` | 7200 | Longest a job may run | |
| `STATELESS_RETAIN_SECONDS` | 86400 | How long a finished job is remembered | |
| `STATELESS_MAX_QUEUED` | 100 | Waiting jobs before `429` | |
| Port | Chosen at deploy time | Where you connect | |
| Backend outbound IP list | From you | Who may connect | |

## Decisions

| Item | Decision | Owner | Date |
|---|---|---|---|
| | | | |
