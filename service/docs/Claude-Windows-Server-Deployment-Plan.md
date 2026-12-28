# Windows Server Deployment: Implementation Plan (Claude), revision 2: stateless pipeline

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run the Reading First AI Engine (`service/ai_engine`) natively on one Windows Server host as a stateless pipeline: one process, no database, nothing that outlives the process. It must still meet the V2 contract that the Backend team documented.

**Architecture:** A new role, `AI_ENGINE_ROLE=stateless`, runs the API, K worker loops and the callback outbox in one Python process around one in-memory job store. WinSW runs that process as a single Windows service. The engine serves HTTPS itself, with its own self-signed certificate, on a free port that the deploy script chooses; it shares no port, certificate, web server or firewall rule with other projects on the host (revision 3). The Backend stays the system of record:

- On a planned stop the engine drains. Running jobs finish, queued jobs report a retryable `ENGINE_RESTARTING` failure, and pending callbacks are flushed.
- After a crash the engine answers 404 for the jobs it lost, so the Backend resubmits them.

Linux and Docker keep today's durable mode unchanged.

**Tech Stack:**

- CPython 3.11 x64 and the existing `service/requirements.lock` (FastAPI, uvicorn 0.42, httpx, prometheus-client)
- WinSW 2.12.0
- TLS in uvicorn, with a certificate generated on the host by `cryptography` (already in the lock)
- PowerShell 5.1
- GitHub Actions `windows-2022` runners (Windows Server 2022)

**Spec:** Part A of this document. It rests on the Backend team's documents and on this branch (`feature/backend-contract-v2` at `36d9695`):

- From the Backend team:
  - `ai-engine-contract-v2 (3).html` (repo root), their V2 contract
  - `Stemp/reading-first-v2-backend-reply.txt`, their reply of 16 December
- Exchanged with them:
  - `service/docs/reading-first-v2-backend-decisions.html`
  - `service/docs/v2-backend-confirmation.html`
  - `service/docs/v2-api-guide.html`
- AI team:
  - `service/docs/backend-contract-v2.md` and `service/docs/backend-v2-release-review.md`
  - `service/docs/08-operations.md` and `service/docs/03-configuration.md`
  - `service/Dockerfile` and `.github/workflows/service-ci.yml`

**Status:** Revision 2, prepared by Claude on 2026-12-28. Nothing in the repo has been changed yet.

It replaces revision 1, a durable design in which separate API, worker and reconciler services share one SQLite file. FU-2 keeps that option open. The answers to revision 1's questions are applied:

- **Q1:** Windows Server, natively. No Linux VM.
- **Q3:** the engine fetches files only through URLs the Backend issues, or the Backend sends them. No private-network allowlist is needed, so revision 1's Task 6 is gone.
- **Q5:** the pipeline is stateless.

**How to read it:**

- **Part A** covers what I found, what I decided and what others must agree to. It is for the tech lead and the server admin, and §A.6 is for the Backend team.
- **Part B** contains the tasks. It is for whoever implements them.

## Global Constraints

- **Python:** CPython **3.11** x64, the minor version that the Docker image (`python:3.11-slim-bookworm`) and CI run.
- **Dependencies:** install only from `service/requirements.lock`, and only from wheels (`--only-binary=:all:`). Add no new runtime dependency. WinSW ships as a binary in the kit.
- **Linux unchanged:** every new setting defaults to today's behaviour (`AI_ENGINE_ROLE=api`, `AI_ENGINE_HOST=0.0.0.0`, no admission gate). The Docker build and the `lint-and-test` job must stay green after every task.
- **No durable state:**
  - The stateless role refuses any store except `JOB_STORE=memory`, and it requires `BACKEND_CONTRACT_V2=true`.
  - Working files live only under `SCRATCH_DIR` (`…\state\scratch\backend-v2`), and every start deletes them.
- **One instance:** run exactly one engine process per environment. Duplicate detection and history live in that process's memory.
- **Wire format:** unchanged, except for three additions that the Backend must accept first (§A.6):
  - `429` or `503` with `Retry-After` on `POST /api/jobs`
  - the failure code `ENGINE_RESTARTING`
  - history answering `404` after a restart
- **Stop budget:** `STATELESS_DRAIN_SECONDS` (120) + `STATELESS_FLUSH_SECONDS` (30) + a 30 s margin must not exceed the WinSW `<stoptimeout>` (180 sec).
- **Secrets:**
  - Never read, copy or package the `.env` file at the repo root.
  - Build the release zip from `git ls-files` only. The builder refuses `.env`, `.env.*`, `*.db`, `*.db-wal`, `*.db-shm`, `*.sqlite`, `*.pem`, `*.key` and `*.pfx`.
  - Presigned URLs and upload tickets are credentials: never log them, and never keep them past the process.
- **Python environment:** set `PYTHONUTF8=1` and `PYTHONUNBUFFERED=1` for the service.
- **V2 contract:**
  - `BACKEND_TO_AI_SECRET` must differ from `AI_TO_BACKEND_SECRET`.
  - `OCR_ENGINE` must be `auto` or `gemini`.
  - Signatures are valid for ±300 s, so the host clock must be NTP-synced.
- **Own resources only (revision 3):** the deploy script chooses a free TCP port (preferred 9443, then the first free one in 9443–9543), generates the engine's own certificate, and creates its own firewall rule group `AI Engine`. It never takes a port that is listening, reserved by Windows or HTTP.sys, or bound by IIS, and never reads, changes or reuses another project's certificate, binding or firewall rule. The chosen port is kept in `services\ports.json` so updates reuse it.
- **Ops endpoints:** `/metrics`, `/ready`, `/ops/*` and `/docs` answer only clients on the loopback address; every other client gets 404 for them.
- **Commits:** use the prefixes already in `git log` (`feat:`, `fix:`, `ci:`, `docs:`, `test:`). Make one commit wherever a step says "Commit".

## Review Focus

1. **A planned stop while jobs are running and queued:** a service stop, an update or a planned reboot.
   - Expected: each accepted job gets exactly one terminal callback. It is `completed` if the job finished within the drain window, and otherwise `failed` with `ENGINE_RESTARTING`.
   - During the drain, a new jobId gets `503` with `Retry-After`, and a known jobId still gets `202`.
   - Tests: Task 4 `test_drain_finishes_running_jobs_and_fails_queued_ones` and `test_drain_fails_a_job_that_outlives_the_window`. The Task 10 release smoke checks the log for `stateless.drained`.
2. **A crash, a forced kill or a power loss.**
   - Expected: no page image or upload ticket survives the next start.
   - The new process answers `404` on history for the jobs it lost, so the Backend's watchdog resubmits them.
   - Tests: Task 2 `test_startup_wipes_leftover_working_files`; Task 6 `test_restart_forgets_jobs_and_history_says_404`.
3. **A burst of submissions, and weeks without a restart.**
   - Expected: when the queue is full, `POST` answers `429` with `Retry-After`; the engine never queues more than its limit.
   - Memory stays bounded over time.
   - Tests: Task 3 `test_full_queue_returns_429_with_retry_after`, `test_duplicate_is_accepted_even_when_the_queue_is_full` and `test_memory_stays_bounded_over_many_jobs`; the Task 15 soak.
4. **Arabic text under the Windows code page.**
   - Expected: Windows and Linux write the same bytes. A cp1252 default never causes `UnicodeEncodeError` or garbled text.
   - Tests: Task 1 `test_every_text_open_names_its_encoding` together with the `windows-test` job; Task 8 `test_service_runs_utf8_with_local_state`.
5. **Signed requests over the engine's own HTTPS port.**
   - Expected: a valid signature never gets a 401, and the Backend can verify the engine's certificate by its fingerprint.
   - Test: Task 9 `probe_signed.py` against `https://localhost:<port>` with the generated certificate, run in CI and against the real server.

---

# Part A: Findings, decisions, agreements

## A.1 What "stateless" means in this plan

"We will work as stateless for the pipeline" can mean two designs. This plan takes the first one.

| | (a) Stateless engine, same contract (**chosen**) | (b) Synchronous direct calls |
| --- | --- | --- |
| What it is | The V2 asynchronous contract exactly as the Backend documented it, run by one process that keeps everything in memory | `POST /api/ocr` returns the text and `POST /api/audio` returns a WAV in the HTTP response. This is the untracked prototype `service/ai_engine/stateless.py`. |
| Meets the Backend's documents | Yes, plus the three additions in §A.6 | No. It has no jobId, callbacks, presigned uploads, timing JSON or history, so it needs a new contract. |
| Throughput | K jobs at a time (`STATELESS_WORKERS`) | One request at a time: a global lock answers 429 to a second request |
| Code change | A new role around code that already passes the V2 test suite | The prototype, plus everything the row above lists |

What the Backend sees with design (a):

| Situation | What the Backend sees | What the engine keeps |
| --- | --- | --- |
| Normal operation | `202`, then exactly one terminal callback per jobId | The job, its history and its jobId, in memory, until 24 h after the callback is acknowledged (`STATELESS_RETAIN_SECONDS`) |
| Queue full | `429` with `Retry-After` for a new jobId. A repeated jobId still gets `202`. | — |
| Planned stop: a service stop, an update or a planned reboot | For up to 150 s, new jobIds get `503` with `Retry-After`. Running jobs finish and report. Queued jobs, and running jobs that outlive the window, report `failed` with `ENGINE_RESTARTING: …`. | Nothing after the process exits |
| Crash, kill, power loss or unplanned reboot | Jobs in flight may never report, and history for them answers `404`. The watchdog in §A.6 resubmits them. | Nothing. The next start deletes the leftover working files. |

The choice has three costs:

- A crash repeats the paid OCR or TTS work for every job it loses.
- There can be only one instance, so there is no load balancing or failover between two hosts.
- `/ops/cost` and the verifier views cover only the jobs still in memory. The provider's billing console remains the record of spend.

## A.2 The Backend team's requirements, and where this branch stands

Most requirements are already implemented and tested on this branch. The stateless role changes how long the engine remembers a job, and what happens across a restart.

| Requirement in the Backend's documents | On this branch | What the stateless role changes | Task |
| --- | --- | --- | --- |
| HMAC-SHA256 in both directions, separate secrets, ±5 min | `deps.py:113-125`, `domain/signature.py:8` | Nothing: the engine terminates TLS itself, so the signed bytes arrive unchanged (revision 3). | 9 |
| `POST /api/jobs` returns 202. A repeated jobId returns 202 and is not queued twice. | `jobs.py:71`, `memory.py:56` | Duplicates are detected within the retention window, and not across a restart. New: `429` and `503` with `Retry-After`. | 3, 4, 12 |
| Exactly four fields: jobId, jobType, fileId, sourceDownloadUrl | `jobs.py:71` | Nothing | — |
| One JPEG or PNG, up to 40 MP and 200 MiB | V2 image handling | Nothing | — |
| An expired download URL triggers one signed `GET /api/files/{fileId}/get-download-url` | `backend-contract-v2.md:208-212` | Nothing | — |
| Uploads use `initialize-upload/batch`, clientRef matching and requiredHeaders. Renewal goes through the same endpoint with the same fileId. | `adapters/backend/v2.py`, `upload_checkpoint.py` | Tickets live in the scratch spool only while the process lives, and every start deletes them | 2, 5 |
| `PATCH …/completed` carries Text, or `[]` for a blank page, or Audio and JSON together | `v2.py:476-488` | Nothing | — |
| `422 FILE_NOT_UPLOADED`: re-upload only the named files. 5xx: repeat the call without regenerating. | `v2.py`, the callback outbox | Unchanged while the process lives. A planned stop flushes pending callbacks; a crash loses them, and the watchdog covers that. | 4, 12 |
| `PATCH …/failed` carries `"CODE: message"`; a retry needs a new jobId | `v2.py:493-495`, `failure_action` at `v2.py:85-107` | A new retryable code, `ENGINE_RESTARTING` | 3, 4, 12 |
| `409 JOB_SUPERSEDED` and `409 JOB_STATE_CONFLICT` (proposed) | `backend-contract-v2.md:195-202` | Nothing. `JOB_SUPERSEDED` is how the Backend stops a job it has already resubmitted under a new jobId. | 12 |
| Signed `GET /api/jobs/{jobId}/history?after=&limit=` | `jobs.py:116` | Answers `404` after a restart, or after the retention window | 3, 6, 12 |
| Diagnostics off by default | `BACKEND_V2_DIAGNOSTICS=false` | Nothing | — |
| UTF-8 `text.txt`, `audio.wav` and `timing.json` (schema 2.0) | the pipeline | Windows must produce the same bytes | 1 |
| Retention and cleanup ownership (item 06): "no scheduled purge today" | `backend-contract-v2.md:214` | A bounded window (24 h by default), and no files left on disk | 3, 12 |

These stay open with the Backend whatever the platform:

- B1, page identity (Backend and reader)
- item 04, the image format
- item 05, diagnostics
- staging confirmation of the two 409 codes

## A.3 Findings

Each finding was checked on 2026-12-28 against this branch (file:line) or against official documentation.

| # | Finding | Evidence | Handled by |
| --- | --- | --- | --- |
| F1 | Docker on Windows Server runs Windows containers only; Linux containers on Windows (LCOW) is deprecated. So the Linux image cannot run there. | `Dockerfile:12,57` | D1 |
| F2 | Every pinned package has a CPython 3.11 `win_amd64` wheel: all 66 runtime, 80 dev and 72 pipeline packages. The server needs no compiler. | PyPI; `requirements.lock:9,65` | — |
| F3 | Production refuses `JOB_STORE=memory` ("a restart loses every job in flight"). No role runs the API and the workers in one process: `main()` knows api, worker and reconciler, and the reconciler exits when the store is in memory. | `settings.py:349`; `main.py:105-109,154-164` | Task 2 |
| F4 | The in-memory store and sinks never forget anything: jobs, history and outbox rows (`memory.py:42-47`), usage rows (`usage_store.py:38`) and verifier evidence (`verdict_store.py:23`). A process that runs for weeks grows without bound. | as listed | Task 3 |
| F5 | There is no admission limit. Every new job is stored and queued, so a burst queues without bound, and a crash loses the whole queue. | `accept_job.py:62`, `memory.py:56` | Task 3 |
| F6 | After a restart, nothing deletes the working files of jobs the new process does not know. Cleanup deletes only what `closed_jobs` reports, and `closed_jobs` ignores unknown ids. These files include page images and presigned upload tickets, which are credentials. | `memory.py:278-287`, `v2.py:464-474` | Task 2 |
| F7 | Graceful stop works only on Unix: `add_signal_handler` raises `NotImplementedError` on Windows. A single process adds a second problem: uvicorn captures SIGINT for itself, so the server would stop while the workers carry on. | `worker_loop.py:82-91`; the fix is shown in `devtools/v2_lab/runner.py:32-34` | Task 4 |
| F8 | The API binds to `0.0.0.0` (hard-coded), so port 9099 answers on every network interface, without TLS. | `main.py:30` | Task 2 |
| F9 | The default paths are POSIX. On Windows they silently become `\var\...` on the current drive. | `settings.py:136-140` | Task 8 |
| F10 | Windows defaults to the cp1252 text encoding, which cannot encode Arabic. Production code always passes `encoding=`, but 14 calls in tests and devtools do not (listed in Task 1). | grep | Tasks 1, 8 |
| F11 | Four atomic file replaces can fail with `PermissionError` when Defender or the search indexer has the target open. | `upload_checkpoint.py:25,47`, `cache_fs.py:55`, `source_fetcher.py:188` | Task 5 |
| F12 | V2 signs the method, the raw path and query, a timestamp and the body. If a proxy decodes the URL, or the clock drifts, every call returns 401. | `deps.py:113-125` | Tasks 8, 9 |
| F13 | python.org's last 3.11 Windows installer is 3.11.9. Later 3.11 releases are source-only, and 3.11 reaches end of life in October 2027. `uv` installs a relocatable CPython 3.11.12 for Windows. | python.org; `uv python list` | D6 |
| F14 | The first audio job downloads the faster-whisper `small` model (about 464 MB) into `HF_HOME`. A locked-down server may not be allowed to reach huggingface.co. | `src/pipeline/align_whisper.py:22`, `Dockerfile:47-48` | Tasks 7, 8 |
| F15 | In one process, the K workers share one Whisper model, created with the default `num_workers=1`. So audio alignment runs one page at a time. OCR and TTS are remote calls and are not affected. | `src/pipeline/align_whisper.py:22` | FU-3 |
| F16 | CI runs on `ubuntu-latest` only, so nothing tests the service on Windows today. | `service-ci.yml:46` | Task 1 |
| F17 | The repo root holds a live `.env` file (gitignored), and the startup guard checks only the working directory. | `settings.py:425-440`, `03-configuration.md:257` | Tasks 7, 8 |
| F18 | The untracked prototype `service/ai_engine/stateless.py` is design (b) in §A.1, not this plan's design, and the two names are easy to confuse. | `stateless.py` | D10 |

**Blocks every CI run, unrelated to Windows.** `service/tests/unit/test_page_retry.py` imports `ai_engine.domain.page_retry`, which was never committed. The test arrived in `3b75e6d` on 2026-11-23 as part of `specs/036-retry-failed-pages`. pytest stops at collection with `ModuleNotFoundError` on every platform. Before Task 1, settle this with the owner of spec 036: either land the module, or skip the file with a pointer to 036.

**Python 3.13 evidence.** I ran the service suite in a local Python 3.13.9 virtual environment: 987 passed, 38 skipped, 38 failed. All 38 failures are imports of `requests` and `google-genai`, which that environment lacked because it was not installed from the lock. None come from 3.13 itself. So 3.13 is a plausible later upgrade (FU-1), not yet a proven one.

## A.4 Decisions

| # | Decision | Why | Rejected |
| --- | --- | --- | --- |
| D1 | **Run natively as a Windows service.** | Q1. Every dependency has a Windows wheel (F2), paths use `pathlib`, nothing forks, and `uvloop` is already left out on Windows. | Windows containers: they need a new base image that CI does not test. WSL2: it has no service supervision. |
| D2 | **WinSW 2.12.0** wraps the process. | One exe and one XML file. On stop it sends Ctrl+C, waits for `<stoptimeout>`, then ends the process. It restarts on failure, rolls logs by size, and runs under a gMSA or a local account. | NSSM 2.24 (unmaintained since 2017). A pywin32 service class. Task Scheduler (no stop signal). |
| D3 | **One low-privilege service account.** Use a gMSA (group Managed Service Account: a domain account whose password Windows rotates) if the host is domain-joined. Otherwise, a local `svc-ai-engine` with only the "Log on as a service" right. | Least privilege. Task 8 sets the folder permissions. | LocalSystem; a personal account. |
| D4 | **One process with `AI_ENGINE_ROLE=stateless`.** The API, `STATELESS_WORKERS` worker loops (default 4) and one callback delivery loop share one `InMemoryJobStore`. Run one instance per environment. | Stateless means no store outside the process, so the API and the workers must share memory. Blocking work already runs in threads (`run_page_task.py:229,248,252`, `run_audio_job.py:193,200`), so the API stays responsive. One process also means one `/metrics`. | Separate API and worker services: they can coordinate only through a shared store, which is state. |
| D5 | **Superseded by revision 3** (the engine serves TLS itself on its own port with its own certificate; nothing shared with other projects). Revision 2 chose **IIS with URL Rewrite and ARR** (IIS's reverse-proxy module) on port 443 with the organisation's certificate. Forward only `^api/`, rewritten to `http://127.0.0.1:9099{UNENCODED_URL}`. | Native to Windows, familiar to admins, uses the Windows certificate store, and passes the signed bytes unchanged. | uvicorn serving TLS itself (certificate files renewed by hand). nginx for Windows (its own documentation calls it beta). |
| D6 | **CPython 3.11.12 x64 from `uv python install`**, shipped in the kit. | The same minor version as Docker and CI, so test results carry over. It has more security fixes than 3.11.9 and needs no installer. | python.org 3.11.9, unless policy requires the installer. 3.13 now (FU-1). 3.14 (numpy 2.2.6 has no cp314 wheel). |
| D7 | **V2 contract only** (`BACKEND_CONTRACT_V2=true`). | It is the contract the Backend documented, and the stateless role requires it. | V1. |
| D8 | **One release zip, built on the `windows-2022` runner from `git ls-files`.** It carries the wheels, WinSW, the scripts and a SHA-256 manifest, and optionally Python and the Whisper model. | Reproducible, installable without internet, and it cannot contain `.env` (F17). | Building or cloning on the server. |
| D9 | **Secrets live in `D:\ai-engine\services\host.toml`** and in the generated WinSW XML. Only Administrators, SYSTEM and the service account can read them. | Works everywhere today. | Machine-wide environment variables (every process can read them). A vault, if one exists (Q7, FU-4). |
| D10 | **The direct prototype `ai_engine/stateless.py` stays out of the production path.** Its owner decides whether to keep it as a local demo, renamed to `direct.py` (its script is already `ai-engine-direct`), or to delete it. This plan does not touch it. | It needs a new Backend contract (F18). | Shipping it as the stateless pipeline. |
| D11 | **A planned stop drains.** New jobIds get 503. Running jobs get `STATELESS_DRAIN_SECONDS` (120) to finish. Every job still open reports `ENGINE_RESTARTING`. Callbacks then get `STATELESS_FLUSH_SECONDS` (30) to go out. | Every accepted job gets an answer, so the Backend does not wait for its watchdog. | Exiting at once: every job in flight becomes a watchdog case. Persisting the queue: that is state. |
| D12 | **Bounded memory.** At most `STATELESS_MAX_QUEUED` (100) jobs wait in the queue; after that, new jobs get 429. A closed job is forgotten `STATELESS_RETAIN_SECONDS` (86400) after its callback is acknowledged, and at most `STATELESS_MAX_RETAINED_JOBS` (50,000) jobs are held. Open jobs, and jobs with a parked callback, are never forgotten. | F4 and F5. | Unbounded memory. A time window with no cap. |

## A.5 Target layout

```text
Backend ──HTTPS:<own port, chosen at deploy>──► firewall group "AI Engine" (Backend addresses only)
                         │  own self-signed certificate (Backend pins its fingerprint)
                         ▼
  ai-engine  (one Windows service, one Python process, TLS on 0.0.0.0:<port>;
              /metrics, /ready, /ops, /docs answer loopback only)
    API ──────────────┐
    worker loops 1..K ├── one in-memory job store: jobs, history, callback outbox
    outbox delivery ──┘
          │──► Gemini; storage through presigned URLs; Backend callbacks (signed HTTPS)
  working files: D:\ai-engine\state\scratch\backend-v2   (deleted at every start)
```

```text
D:\ai-engine\
  python\3.11.12\                 CPython, shared by every release
  releases\<version>\             app\ (service, src, tools, config), venv\, wheels\, bin\, deploy\, MANIFEST.json
  current  ═junction═►  releases\<version>
  services\host.toml              site settings and secrets     Admins + SYSTEM full, service account read
  services\ai-engine\             ai-engine.exe (WinSW) and ai-engine.xml, same permissions
  services\paths.json             effective paths (no secrets), read by the scripts
  state\scratch\backend-v2\       page images, partial downloads, pending-v2 upload tickets; service account only
  state\tmp\                      TEMP and TMP for the service
  models\                         HF_HOME (faster-whisper small, seeded from the kit)
  logs\ai-engine\                 WinSW stdout/stderr (JSON lines), rolled by size
```

Nothing under `state\` needs a backup. The scratch path already ends in `backend-v2` because the V2 settings move `SCRATCH_DIR` into a `backend-v2` subfolder unless it already ends there (`settings.py:87-92`).

## A.6 What the Backend team must agree to

Task 12 writes these up for the Backend team as `service/docs/v2-stateless-addendum.md`. Start it now: it gates production, not development.

1. **One engine per environment,** behind one base URL. Never load-balance between two engines.
2. **`POST /api/jobs` can fail before acceptance.**
   - It answers `429` when the queue is full and `503` while the engine restarts, both with `Retry-After` in seconds.
   - During an update the connection can also be refused for a few seconds while the new process starts.
   - In every case, send the same request with the same jobId again after the delay. This matches the contract's existing rule for errors before acceptance ("RETRY_REQUEST using the original job ID").
3. **A new failure code, `ENGINE_RESTARTING`.**
   - A job that was accepted but not finished before a planned restart reports `failed` with `"ENGINE_RESTARTING: …"`.
   - With diagnostics on, it carries `retryable: true` and `recommendedAction: RETRY_NEW_JOB`.
   - Submit the job again with a new jobId.
4. **A watchdog for silent jobs.** If a job has no terminal callback 30 minutes after its 202, call the signed history endpoint for it.
   - **`404`:** the engine has lost the job in a crash. Submit it again with a new jobId.
   - **`200`:** the engine still has the job and will report it. The job may first wait in the queue (up to about an hour at the default limits), then has `JOB_DEADLINE_SECONDS` (proposed: 2 h in stateless mode) to finish, and its callback is retried for about 30 minutes. If nothing has arrived 4 hours after the 202, submit the job again with a new jobId. If the old job reports later, answer `409 JOB_SUPERSEDED`.
5. **The duplicate and history window.**
   - The engine remembers a jobId from its POST until 24 h after its terminal callback is acknowledged, and never across a restart.
   - This is the engine's half of item 06, and of the "deduplication retention window" in B2.
   - Never send a jobId again after its terminal callback: a jobId sent again later is treated as a new job.
6. **Planned restarts are announced** for an agreed Windows Update window. The watchdog in item 4 covers unplanned ones.

## A.7 Effort

| Phase | Tasks | Estimate |
| --- | --- | --- |
| 1. Code | 1–6 | 5–7 developer-days |
| 2. Windows kit | 7–11 | 3–5 developer-days. There is one service and no database, so this is less than in revision 1. |
| 3. Backend agreement and rollout | 12–16 | 1–2 weeks elapsed, mostly waiting on people and the soak test |

Task 12 can start today, alongside Phases 1 and 2.

## A.8 Open questions for the server admin

| # | Question | What changes with the answer |
| --- | --- | --- |
| Q2 | Which Windows Server version and edition? Server Core or Desktop Experience? | Needs 2019 (build 17763) or later. Server Core is fine. |
| Q4 | Is there an outbound proxy? Does the network inspect TLS? | **Proxy:** set `HTTPS_PROXY` and `NO_PROXY` in `host.toml`. **TLS inspection:** export the inspecting root CA as PEM and set `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE`, because Python trusts certifi, not the Windows store. |
| Q6 | Is the server domain-joined? What monitoring and log tools run on Windows here (SCOM, Zabbix, Prometheus with windows_exporter, Datadog, Splunk)? | **Domain-joined:** use a gMSA. **Prometheus:** scrape `127.0.0.1:9099/metrics` through a local agent. **Neither:** rely on the Task 10 Event Log alerts. |
| Q7 | Is there a secret vault this host can read? | **Yes:** FU-4 replaces D9. |
| Q8 | What volume is expected: pages per day, the peak hour, the share of audio? | Sets `STATELESS_WORKERS`, `STATELESS_MAX_QUEUED` and the server size (Task 13), and decides whether FU-3 is needed. |

Q1, Q3 and Q5 are answered (see Status). Revision 1's Q9 about backups is dropped, because nothing persists.

---

# Part B: Tasks

## Phase 1: Code changes

These changes work on every platform and leave the existing roles unchanged.

### Task 1: Run the test suites on Windows; always pass an explicit encoding

**Files:**

- Create: `service/tests/unit/test_text_encoding.py`
- Modify (add `encoding="utf-8"`):
  - `service/devtools/v2_lab/__main__.py:91`
  - `service/devtools/v2_staging/__main__.py:28,29,30`
  - `service/tests/unit/test_config.py:89`
  - `service/tests/unit/test_docker_context.py:18,27`
  - `src/tests/test_ensemble_review.py:110`
  - `src/tests/test_review_context.py:203`
  - `src/tests/test_score_corrections.py:110,113,115,126,127`
- Modify: `.github/workflows/service-ci.yml` (new job `windows-test`)

**Interfaces:**

- Produces: the CI job `windows-test` (`runs-on: windows-2022`). Tasks 4 and 5 put their Windows-only tests there, marked `pytest.mark.skipif(sys.platform != "win32", reason=...)`.

- [ ] **Step 1: Write the failing test.** `find_text_io_without_encoding(roots)` lives in the test module. It parses every `.py` file under `service/ai_engine`, `service/devtools`, `service/tests` and `src` (skipping `.venv`) with `ast`, and collects every call that opens a file in text mode without `encoding=`:
  - `open(...)` or `<x>.open(...)` with no mode (the second positional argument or `mode=`), or with a constant mode that contains no `"b"`
  - `<x>.read_text(...)` and `<x>.write_text(...)`
  - `tempfile.*TemporaryFile(...)` with a constant text mode (their default mode is binary)

```python
def test_every_text_open_names_its_encoding():
    offenders = find_text_io_without_encoding(ROOTS)
    assert offenders == [], "\n".join(offenders)  # each entry: "path:line call"
```

- [ ] **Step 2: Run it.** `cd service && python -m pytest tests/unit/test_text_encoding.py -q`. Expected: FAIL, listing the 14 calls above.
- [ ] **Step 3: Add `encoding="utf-8"` to the 14 calls.**
- [ ] **Step 4: Run it again.** Expected: PASS. Then run `pytest -q` in `service/` and `pytest src/tests -q` at the root; the results must match those from before the change.
- [ ] **Step 5: Add the `windows-test` job** to `service-ci.yml`.
  - Settings: `runs-on: windows-2022`, `timeout-minutes: 30`, and the same triggers and workflow-level `env` as `lint-and-test`.
  - Steps: checkout; `actions/setup-python@v5` with Python 3.11 and the pip cache keyed on both locks; the same "Install (from the locks…)" step as the Linux job; then `pytest -q` with `working-directory: service`, then `pytest src/tests -q`.
  - Leave out lint, the lock check and Docker; the Linux job covers them.
  - **Do not set `PYTHONUTF8`** in this job: it must exercise the real cp1252 default.
- [ ] **Step 6: Push the branch and sort the Windows failures.** The failures should fall into these classes:

  | Failure class | Fix |
  | --- | --- |
  | Tests that assert POSIX path strings | Compare `Path` objects instead. |
  | Tests that reopen a `NamedTemporaryFile` that is still open | Use `delete=False` and unlink explicitly. |
  | Signal tests | Mark `xfail(strict=True, reason="Task 4")`. |
  | File-replace contention | Mark `xfail(strict=True, reason="Task 5")`. |

  Any other failure in `service/ai_engine` or `src/pipeline` is a new finding. Stop and raise it; do not skip it.
- [ ] **Step 7: Commit.** `ci: run the service and pipeline suites on Windows Server 2022; name text encodings`

### Task 2: The stateless role: one process, one in-memory store

**Files:**

- Modify: `service/ai_engine/config/settings.py`:
  - `:43-46` (`Role`)
  - `:69-70` (new fields next to `ai_engine_port`)
  - a model validator next to `_known_store` (`:322-327`)
  - `config_problems` (`:337-370`)
- Modify: `service/ai_engine/main.py:19-34` (`run_api` binds `ai_engine_host`) and `:154-164` (dispatch to `run_stateless`)
- Create: `service/ai_engine/stateless_runtime.py`
- Create: `service/tests/e2e/v2_fakes.py`. Move the fakes out of `test_v2` (`tests/e2e/test_backend_v2.py`): the nested `Ocr` class (`:121`), the storage and Backend handler, and `headers()` (`:25`). Tasks 4 and 6 reuse them.
- Modify: `service/.env.example` and `service/docs/03-configuration.md` (one row per new variable), and `service/docs/08-operations.md` (a short "Stateless role" section that points to §A.1 of this plan)
- Test: `service/tests/unit/test_config.py`; create `service/tests/unit/test_stateless_runtime.py` and `service/tests/e2e/test_stateless_runtime.py` (not the prototype's `tests/e2e/test_stateless.py`)

**Interfaces:**

- Consumes:
  - `create_app(*, settings, store, metrics, budget, usage, verdicts) -> FastAPI` (`api/app.py:40`). When `store=` is given, its lifespan neither opens nor closes anything (`owns_store`, `app.py:75-137`), so the runtime owns the shared objects.
  - `build_worker(*, settings, store, metrics, http_client, tts=, transcriber=, ocr=, budget=, usage_sink=, verdict_store=, ...) -> WorkerContext` (`worker.py:167`), and the loop builders `WorkerContext.loop` and `WorkerContext.reconcile_loop` (`worker.py:121-149`). Both wrap `WorkerLoop` (`application/worker_loop.py:38`), which skips reconciling when `reconcile` is `None` (`worker_loop.py:142`).
  - `build_rate_budget(settings=, metrics=)`, `build_usage_sink(settings=)` and `build_verdict_store(settings=)`, which return the in-memory variants when `JOB_STORE=memory`.
  - `METRICS` from `ai_engine.observability.metrics`.
- Produces:
  - `Role.STATELESS = "stateless"`.
  - `Settings.ai_engine_host: str = "0.0.0.0"` (env `AI_ENGINE_HOST`), used by `run_api` and by the runtime.
  - `Settings.stateless_workers: int = 4` (env `STATELESS_WORKERS`, 1..32).
  - Validation: with `ai_engine_role=stateless`, `job_store` must be `memory` and `backend_contract_v2` must be true, otherwise `Settings()` raises. `config_problems()` stops reporting the memory store for this role only.
  - `class StatelessEngine` in `stateless_runtime.py`:
    - `__init__(self, settings: Settings, *, http_client: httpx.AsyncClient, metrics: Metrics, **build_overrides: object) -> None`. It creates `InMemoryJobStore(lease_seconds=settings.worker_lease_seconds)`, one budget, one usage sink and one verdict store, then `self.app = create_app(...)` and `self.context = build_worker(...)` around those same objects. `build_overrides` go to `build_worker`; tests pass `ocr=`, `tts=` and `transcriber=`.
    - Attributes: `settings`, `store`, `app`, `context`.
    - `stop(self) -> None`: idempotent; sets the shutdown event.
    - `async run(self, *, sockets: list[socket.socket] | None = None) -> None`:
      - Serves `self.app` with uvicorn on `sockets`, or on `settings.ai_engine_host:settings.ai_engine_port` when `sockets` is `None`.
      - Runs `settings.stateless_workers` worker loops named `f"{socket.gethostname()}-{os.getpid()}-{i}"`. Build them like `WorkerContext.loop`, but with `reconcile=None` and a `drain` that does nothing, so they only claim and run jobs.
      - Runs one delivery loop: `context.reconcile_loop(worker_name=f"{socket.gethostname()}-{os.getpid()}-delivery", reconcile_every_ticks=max(1, settings.reconcile_interval_seconds))`. It claims nothing, drains the outbox on every tick (about once a second), and reconciles every `reconcile_interval_seconds` ticks.
      - After `stop()`, it asks every loop to stop, waits for them, stops the server and returns. Task 4 replaces this stop with the drain.
    - Only one loop delivers. `pending_callbacks` hands the same row to every caller (`memory.py:331-343`), so two drainers in one process could send the same callback, with its uploads, at the same time. `BackendV2.reconcile_local_files` also keeps a single directory scan (`v2.py:464-474`). One delivery loop per store follows the same rule as one reconciler per store (`main.py:95-97`).
    - The server is a `uvicorn.Server` subclass whose `capture_signals` returns `contextlib.nullcontext()`, as in `devtools/v2_lab/runner.py:32-34`, so that only the runtime handles signals. Configure it with `uvicorn.Config(self.app, log_config=None, access_log=False, ws="none")`.
  - `wipe_working_dirs(scratch_dir: Path, *, temp_dir: Path | None = None) -> int` in `stateless_runtime.py`:
    - Deletes every entry inside `scratch_dir`, keeping the folder itself (and creating it if it is missing).
    - When `temp_dir` is given, also deletes the `ai-engine-align-*` folders in it, which alignment leaves behind after a crash (`adapters/ai/aligner_whisper.py:111`). `run_stateless` passes `tempfile.gettempdir()`; tests pass a folder of their own, so a parallel test run never loses its files.
    - Returns the number of entries deleted.
    - Raises `UnsafeWipeError(ValueError)` unless `scratch_dir` is absolute, is named `backend-v2`, and has at least four parts. `D:\ai-engine\state\scratch\backend-v2` passes; `C:\x\backend-v2` and `/backend-v2` do not.
  - `run_stateless() -> None` in `main.py`, plus a `Role.STATELESS` case in `main()`:
    1. `assert_no_dotenv_on_disk()`, `get_settings()`, `settings.require_secrets()` and `configure_logging(role="stateless")`.
    2. `wipe_working_dirs(settings.scratch_dir, temp_dir=Path(tempfile.gettempdir()))`, logging `stateless.wiped` with the count.
    3. Open an `httpx.AsyncClient` with the same timeouts as `run_worker` (`main.py:57-62`), and run `StatelessEngine(settings, http_client=client, metrics=METRICS).run()`.
    4. Close the store, budget, usage sink and verdict store, as `run_worker` does (`main.py:79-83`).

- [ ] **Step 1: Write the failing tests.** Build `Settings()` directly, the way the neighbouring tests do.

```python
# tests/unit/test_config.py
def test_stateless_role_requires_the_memory_store_and_v2(monkeypatch):
    monkeypatch.setenv("AI_ENGINE_ROLE", "stateless")
    monkeypatch.setenv("BACKEND_CONTRACT_V2", "true")
    monkeypatch.setenv("JOB_STORE", "sqlite")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.setenv("JOB_STORE", "memory")
    monkeypatch.setenv("BACKEND_CONTRACT_V2", "false")
    with pytest.raises(ValidationError):
        Settings()


def test_memory_store_is_a_production_problem_except_for_the_stateless_role():
    ...
    # production settings that are otherwise clean:
    # role=stateless + memory -> no problem mentions JOB_STORE; role=api + memory -> one does


def test_api_host_defaults_to_all_interfaces():
    assert Settings().ai_engine_host == "0.0.0.0"


def test_run_api_binds_the_configured_host(monkeypatch):
    ...
    # AI_ENGINE_HOST=127.0.0.1; stub uvicorn.run (capture kwargs) and assert_no_dotenv_on_disk
    # assert captured["host"] == "127.0.0.1"


# tests/unit/test_stateless_runtime.py
def test_startup_wipes_leftover_working_files(tmp_path):
    scratch = tmp_path / "state" / "scratch" / "backend-v2"
    ticket = scratch / "pending-v2" / str(uuid4()) / "ticket.json"
    ticket.parent.mkdir(parents=True)
    ticket.write_text("{}", encoding="utf-8")
    (scratch / "page.png").write_bytes(b"x")
    align = tmp_path / "tmp" / "ai-engine-align-x"
    align.mkdir(parents=True)
    assert wipe_working_dirs(scratch, temp_dir=tmp_path / "tmp") >= 3
    assert scratch.is_dir() and list(scratch.iterdir()) == []
    assert not align.exists()


@pytest.mark.parametrize("bad", ["relative/backend-v2", "/backend-v2", "{tmp}/a/b/scratch"])
def test_wipe_refuses_a_suspicious_path(bad, tmp_path):
    with pytest.raises(UnsafeWipeError):
        wipe_working_dirs(Path(bad.format(tmp=tmp_path)))


# tests/e2e/test_stateless_runtime.py
async def test_one_process_accepts_and_completes_a_v2_job(tmp_path):
    ...
    # settings as test_v2 builds them (tests/e2e/test_backend_v2.py:38-48), plus
    #   ai_engine_role="stateless", job_store="memory", stateless_workers=2
    # worker client: httpx.MockTransport over the v2_fakes storage + Backend handler, recording every PATCH
    # engine = StatelessEngine(settings, http_client=client, metrics=Metrics(),
    #                          ocr=Ocr(), tts=SyntheticTts(), transcriber=perfect_transcriber(ARABIC_TEXT))
    # serve on an ephemeral 127.0.0.1 socket; a signed PAGE_TEXT_EXTRACTION POST over real HTTP -> 202
    # within 10 s the fake records PATCH /api/jobs/{id}/completed
    # GET /metrics on the same port contains ai_engine_jobs_accepted_total and ai_engine_outbox_pending
    # engine.stop(); the run task ends within 5 s
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/unit/test_config.py tests/unit/test_stateless_runtime.py tests/e2e/test_stateless_runtime.py -q -k "stateless or api_host or binds or wipe"`. Expected: FAIL.
- [ ] **Step 3: Implement** the settings, `stateless_runtime.py` and `run_stateless`, and move the fakes into `v2_fakes.py`. Document `AI_ENGINE_HOST` (default `0.0.0.0`; Windows sets `127.0.0.1` behind IIS) and `STATELESS_WORKERS`.
- [ ] **Step 4: Run them again,** then the whole service suite. Expected: PASS, with no other test changed except for the imports in `test_backend_v2.py`.
- [ ] **Step 5: Commit.** `feat: stateless role runs the API and workers in one process on the in-memory store`

### Task 3: Bound the memory and the queue

**Files:**

- Modify: `service/ai_engine/adapters/persistence/memory.py` (three methods), `usage_store.py:36-46` and `verdict_store.py:21-26` (`forget`)
- Modify: `service/ai_engine/domain/errors.py` (one code and two errors) and `service/ai_engine/api/errors.py:92-101` (`Retry-After`)
- Create: `service/ai_engine/api/admission.py`
- Modify:
  - `service/ai_engine/api/routers/jobs.py:68-115` (the V2 `create_page_job` route)
  - `service/ai_engine/observability/metrics.py` (two gauges)
  - `service/ai_engine/config/settings.py`
  - `service/ai_engine/stateless_runtime.py`
  - `service/.env.example` and `service/docs/03-configuration.md`
- Test: `service/tests/unit/test_memory_retention.py` and `service/tests/api/test_admission.py`

**Interfaces:**

- Consumes: `StatelessEngine` (Task 2); `OutboxRecord.closed`, which is true once a row is delivered or superseded (`domain/callbacks.py:129`); `JobState.is_terminal`; `JOBS_ACCEPTED` (`metrics.py:28`).
- Produces:
  - Settings, with env names that are the field names in upper case:
    - `stateless_max_queued: int = 100` (≥ 1)
    - `stateless_retry_after_seconds: int = 30` (≥ 1)
    - `stateless_retain_seconds: int = 86_400` (≥ 60)
    - `stateless_max_retained_jobs: int = 50_000` (≥ 100)
  - `async InMemoryJobStore.queued_count() -> int` (jobs in `QUEUED`) and `async InMemoryJobStore.retained_jobs() -> int` (every job held). Like the store's existing methods, every new store method in this plan is `async`.
  - `async InMemoryJobStore.evict_closed(*, retain_seconds: float, max_jobs: int, now: datetime | None = None) -> list[UUID]`:
    - A job is *closed* when its state is terminal, it has at least one outbox row, and every one of its rows is `closed`.
    - It first evicts every closed job whose `updated_at` is at least `retain_seconds` old.
    - Then, while more than `max_jobs` jobs remain, it evicts closed jobs, oldest `updated_at` first.
    - It never evicts an open job, or a job with a pending or parked callback.
    - Eviction removes the job's entries from `_jobs`, `_pages`, `_history`, `_artifacts`, `_outbox` and `_outbox_keys`. The method returns the evicted ids.
  - `InMemoryUsageSink.forget(job_ids: Collection[str]) -> int` and `InMemoryVerdictStore.forget(job_ids: Collection[str]) -> int` drop the rows for those jobs and return how many they dropped.
  - `ErrorCode.ENGINE_RESTARTING`: HTTP 503, retryable, with the safe message `"The engine restarted before this job finished. Submit it again with a new jobId."`.
    - Add it to `_HTTP_STATUS`, `_RETRYABLE` and `_SAFE_MESSAGE` (`domain/errors.py:94-146`).
    - `failure_action` (`v2.py:85-107`) then returns `RETRY_NEW_JOB` for it, with no change there.
  - `EngineBusyError(AiEngineError)` (code `RATE_LIMITED`) and `EngineDrainingError(AiEngineError)` (code `ENGINE_RESTARTING`). Each carries `retry_after_seconds: float`, following `RateLimitedError` (`domain/errors.py:261-279`).
  - `_domain_error` (`api/errors.py:92`) adds a `Retry-After` header, in whole seconds rounded up, when the exception has `retry_after_seconds > 0`.
  - `class AdmissionGate` in `api/admission.py`:
    - `__init__(self, store: InMemoryJobStore, *, max_queued: int, retry_after_seconds: int, metrics: Metrics)`
    - the attribute `draining: bool = False`, which Task 4 sets
    - `async admit(self, job_id: UUID, job_type: str) -> None`, which checks in this order:
      1. If `await store.get(job_id)` finds the job, return. A repeated jobId keeps today's 202 path.
      2. If `draining`, count `JOBS_ACCEPTED{outcome="draining"}` and raise `EngineDrainingError`.
      3. If `await store.queued_count() >= max_queued`, count `JOBS_ACCEPTED{outcome="busy"}` and raise `EngineBusyError`.
  - `StatelessEngine` builds `AdmissionGate(store, max_queued=settings.stateless_max_queued, retry_after_seconds=settings.stateless_retry_after_seconds, metrics=metrics)` as `self.gate` and sets it as `app.state.gate`.
  - When `request.app.state.gate` exists, the V2 route calls `await gate.admit(...)` before `accept_job(...)`. Only `StatelessEngine` sets `app.state.gate`, so the other roles are unchanged. Add 429 to the route's documented responses.
  - `StatelessEngine` runs a housekeeping task every `settings.reconcile_interval_seconds`:
    1. `evict_closed(...)`
    2. `forget(...)` on the usage sink and the verdict store, with the evicted ids as strings
    3. set the new gauges `JOBS_QUEUED = "ai_engine_jobs_queued"` and `JOBS_RETAINED = "ai_engine_jobs_retained"`

`admit` checks and then accepts in two steps, so two new jobs that arrive at the same moment can each overshoot `max_queued` by one. That is acceptable for a soft limit; say so in a comment.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/unit/test_memory_retention.py
async def test_evicts_closed_jobs_after_the_retention_window():
    ...
    # accept, claim, set COMPLETED, enqueue a callback, mark it delivered;
    # evict_closed(retain_seconds=60, max_jobs=100, now=<61 s later>) == [job_id]
    # get(job_id) is None and history(job_id, after=0, limit=10) == []


async def test_never_evicts_open_or_parked_jobs():
    ...
    # a QUEUED job, a RUNNING job, and a FAILED job whose callback is parked:
    # evict_closed(retain_seconds=0, max_jobs=100) == []


async def test_cap_evicts_the_oldest_closed_jobs_first():
    ...
    # five closed jobs updated at t0..t4: evict_closed(retain_seconds=10**9, max_jobs=3) evicts t0 and t1


async def test_memory_stays_bounded_over_many_jobs():
    store = InMemoryJobStore()
    for n in range(5_000):
        await run_one_job_to_delivered(store)  # accept -> claim -> COMPLETED -> callback delivered
        if n % 100 == 0:
            await store.evict_closed(retain_seconds=0, max_jobs=200)
    await store.evict_closed(retain_seconds=0, max_jobs=200)
    assert await store.retained_jobs() <= 200
    assert len(await store.outbox_records()) <= 200


async def test_forget_drops_usage_and_verdicts_of_evicted_jobs(): ...


def test_engine_restarting_is_retryable_and_advises_a_new_job():
    assert ErrorCode.ENGINE_RESTARTING.retryable
    assert failure_action(ErrorCode.ENGINE_RESTARTING, None, None) == "RETRY_NEW_JOB"


# tests/api/test_admission.py: V2 settings, and
# app.state.gate = AdmissionGate(store, max_queued=2, retry_after_seconds=30, metrics=Metrics())
async def test_full_queue_returns_429_with_retry_after():
    ...
    # two new jobs -> 202, 202; a third new jobId -> 429 with headers["Retry-After"] == "30"


async def test_duplicate_is_accepted_even_when_the_queue_is_full():
    ...
    # with the queue full, the first jobId again -> 202, and queued_count() is still 2


async def test_draining_gate_returns_503_for_new_jobs_only():
    ...
    # gate.draining = True: a new jobId -> 503 with Retry-After and code ENGINE_RESTARTING;
    # a known jobId -> 202
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/unit/test_memory_retention.py tests/api/test_admission.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** If the suite keeps an OpenAPI snapshot or a list of error codes, add `ENGINE_RESTARTING` to it. Document the four settings.
- [ ] **Step 4: Run them again,** then the whole service suite. Expected: PASS.
- [ ] **Step 5: Commit.** `feat: bound the stateless engine's memory and queue (429 with Retry-After)`

### Task 4: Drain on stop, on Windows and on Linux

**Files:**

- Modify:
  - `service/ai_engine/stateless_runtime.py`
  - `service/ai_engine/adapters/persistence/memory.py` (two methods)
  - `service/ai_engine/config/settings.py`
  - `service/ai_engine/main.py` (`run_stateless`)
  - `service/.env.example` and `service/docs/03-configuration.md`
- Test: `service/tests/unit/test_stateless_runtime.py` and `service/tests/e2e/test_stateless_runtime.py`
- Create: `service/tests/e2e/stateless_child.py`, a helper script for the Windows test (not a test module)

**Interfaces:**

- Consumes:
  - `StatelessEngine` (Task 2)
  - `AdmissionGate.draining` and `ErrorCode.ENGINE_RESTARTING` (Task 3)
  - `WorkerLoop.request_stop()` and `context.drainer.drain()`
  - `store.callback_counts(max_attempts) -> (pending, parked)`, `store.terminal_callback(job_id)`, `store.enqueue_callback(...)` and `store.set_job_state(...)`
  - `CallbackKind.JOB_FAILED`. V2 sends every kind other than `PAGE_COMPLETED` as `failed` (`v2.py:476-479`).
- Produces:
  - Settings `stateless_drain_seconds: int = 120` (0..600) and `stateless_flush_seconds: int = 30` (0..300).
  - `async InMemoryJobStore.open_jobs() -> list[Job]` returns the jobs whose state is not terminal.
  - `async InMemoryJobStore.expedite_callbacks() -> int` sets `next_attempt_at` to now on every pending row that is not parked, and returns the count.
  - `install_stop_handlers(stop: Callable[[], None]) -> list[str]` in `stateless_runtime.py`. Call it from inside the running event loop.
    - It first tries `loop.add_signal_handler` for SIGTERM and SIGINT.
    - Where that raises `NotImplementedError` or `RuntimeError` (Windows), it registers `signal.signal` handlers for SIGINT, which is what WinSW's Ctrl+C delivers, and for SIGBREAK. Each handler calls `loop.call_soon_threadsafe(stop)`.
    - It returns the names of the signals it handled; `run_stateless` logs them as `stateless.signals`.
  - `fail_unfinished(store: InMemoryJobStore, reason: FailureReason) -> int`.
    - For every job in `open_jobs()` whose `terminal_callback` is `None`, it enqueues a `JOB_FAILED` envelope with `reason`, then sets the job to `FAILED` with the same reason.
    - It leaves jobs that already have a terminal callback for the flush.
    - It returns how many jobs it failed.
  - `@dataclass(frozen=True) class DrainReport` with the fields `failed_restarting: int` and `undelivered: int`. The engine keeps it as `StatelessEngine.drain_report: DrainReport | None`.
  - The stop path of `StatelessEngine.run()` becomes the drain, in this order:
    1. Set `gate.draining = True`.
    2. Call `request_stop()` on every worker loop. Wait up to `stateless_drain_seconds` for them, then cancel any still running and await them. Meanwhile the delivery loop keeps sending callbacks.
    3. Call `fail_unfinished(store, FailureReason(ErrorCode.ENGINE_RESTARTING, "engine stopped before the job finished"))`.
    4. Stop the delivery loop and await it, so that the flush is the only sender.
    5. Flush for up to `stateless_flush_seconds`. Each round calls `fail_unfinished` again, then `expedite_callbacks()`, then `context.drainer.drain()`. The repeat catches a POST that passed `admit` just before step 1 but was stored after step 3. Stop when `callback_counts(...)` reports nothing pending; otherwise sleep 2 s and start another round. `failed_restarting` counts the jobs failed in steps 3 and 5 together.
    6. Log `stateless.drained` with both counts. If `undelivered > 0`, also log `stateless.undelivered` at error level with those job ids (never their URLs), so operators can tell the Backend.
    7. Stop the server and return.
  - `run_stateless` handles one more case. If threads are still busy 5 s after `run()` returns (a provider call that ignores cancellation), it logs `stateless.forced_exit`, flushes stdout and stderr, and calls `os._exit(0)`. Nothing is lost, because the drain has already reported every job.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/unit/test_stateless_runtime.py
async def test_stop_handlers_fall_back_to_signal_signal(monkeypatch):
    running = asyncio.get_running_loop()
    monkeypatch.setattr(running, "add_signal_handler", raise_not_implemented)
    installed = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))
    stopped = asyncio.Event()
    assert "SIGINT" in install_stop_handlers(stopped.set)
    installed[signal.SIGINT](signal.SIGINT, None)
    await asyncio.wait_for(stopped.wait(), 1)


async def test_fail_unfinished_skips_jobs_that_already_reported():
    ...
    # a QUEUED job, and a RUNNING job with a PAGE_COMPLETED callback already enqueued:
    # fail_unfinished(...) == 1; the second job's only outbox row is still the PAGE_COMPLETED one


# tests/e2e/test_stateless_runtime.py: the Task 2 fakes, stateless_workers=1
async def test_drain_finishes_running_jobs_and_fails_queued_ones():
    ...
    # the fake OCR blocks on a threading.Event; POST jobs A, B, C -> 202 each; wait until OCR has started A
    # engine.stop()
    # POST a new jobId D -> 503 with Retry-After; POST A again -> 202
    # release the OCR; the run task ends
    # Backend reports: A -> [completed]; B and C -> [failed], reason starting "ENGINE_RESTARTING: "; nothing for D
    # engine.drain_report == DrainReport(failed_restarting=2, undelivered=0)


async def test_drain_fails_a_job_that_outlives_the_window():
    ...
    # stateless_drain_seconds=0; the OCR is not released before the run task ends
    # A -> [failed] with "ENGINE_RESTARTING: ..."; run() returns within stateless_flush_seconds + 2 s
    # release the OCR in teardown


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console control events")
def test_ctrl_break_drains_and_exits_zero():
    ...
    # Popen([sys.executable, "tests/e2e/stateless_child.py"], cwd=<service dir>,
    #       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, stdout=PIPE)
    # the child runs StatelessEngine with the fakes on an ephemeral port, calls install_stop_handlers(engine.stop),
    # prints "ready", and prints "drained" once run() returns
    # after "ready": os.kill(child.pid, signal.CTRL_BREAK_EVENT)
    # expect exit code 0 within 20 s, and "drained" in the output
```

The Windows test sends CTRL_BREAK because Windows cannot send CTRL_C to a process group. The Task 10 release smoke covers WinSW's Ctrl+C.

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/unit/test_stateless_runtime.py tests/e2e/test_stateless_runtime.py -q -k "stop or drain or fail_unfinished or ctrl"`. Expected: FAIL.
- [ ] **Step 3: Implement** the settings, the two store methods, `install_stop_handlers`, `fail_unfinished` and the drain, and wire `install_stop_handlers(engine.stop)` into `run_stateless`. Document the two settings.
- [ ] **Step 4: Run them again.** Expected: PASS here and in `windows-test`. Remove any `xfail(reason="Task 4")` added in Task 1.
- [ ] **Step 5: Commit.** `feat: drain the stateless engine on stop (ENGINE_RESTARTING for unfinished jobs)`

### Task 5: Make atomic replaces survive antivirus and indexers

**Files:**

- Create: `service/ai_engine/adapters/files.py`
- Modify: `service/ai_engine/adapters/backend/upload_checkpoint.py:25,47`, `service/ai_engine/adapters/persistence/cache_fs.py:55`, `service/ai_engine/adapters/storage/source_fetcher.py:188`
- Test: `service/tests/unit/test_files.py`

**Interfaces:**

- Produces:
  - `replace_with_retry(src: str | os.PathLike[str], dst: str | os.PathLike[str], *, attempts: int = 10, delay_seconds: float = 0.05) -> None` wraps `os.replace`.
  - `rename_with_retry(...)`, with the same signature, wraps `os.rename`. It is for the directory swap at `upload_checkpoint.py:47`.
- Behaviour:
  - Both functions retry only on `PermissionError`, which is how Windows reports sharing violations and denied access.
  - They sleep `delay_seconds` between attempts and re-raise the last error.
  - Any other `OSError` propagates at once.
  - The worst case is 0.5 s, and these call sites already block on file I/O.

- [ ] **Step 1: Write the failing tests.** Stub `time.sleep` in the first three.

```python
def test_replace_retries_a_transient_sharing_violation(tmp_path, monkeypatch):
    # os.replace raises PermissionError twice, then the real one runs
    assert dst.read_bytes() == b"new" and calls == 3

def test_replace_gives_up_after_the_last_attempt(tmp_path, monkeypatch):
    # always PermissionError -> raised; calls == 10

def test_replace_does_not_retry_other_errors(tmp_path, monkeypatch):
    # FileNotFoundError -> raised; calls == 1

@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_replace_waits_for_a_reader_to_close(tmp_path):
    # hold dst open for reading (Python's open() does not share delete access on Windows);
    # a thread closes it after 0.15 s
    replace_with_retry(src, dst)
    assert dst.read_bytes() == b"new"
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/unit/test_files.py -q`. Expected: FAIL, because the module does not exist yet.
- [ ] **Step 3: Implement** both functions, then switch the four call sites to them.
- [ ] **Step 4: Run the tests and the full suite.** Expected: PASS on Linux and in `windows-test`. Remove any `xfail(reason="Task 5")`.
- [ ] **Step 5: Commit.** `fix: retry atomic replaces blocked by antivirus or indexers (Windows)`

### Task 6: Run the V2 contract suite and the lab on the in-memory store

**Files:**

- Modify: `service/tests/e2e/test_backend_v2.py:37-49,340-343` (run `test_v2` on both stores)
- Modify: `service/devtools/v2_lab/__main__.py:84-86` (`--store`), `service/devtools/v2_lab/runner.py:60-160` (run on `StatelessEngine` for `--store memory`)
- Modify: `service/tests/e2e/test_v2_lab.py:8` (run `test_lab` on both stores)
- Test: `service/tests/e2e/test_stateless_runtime.py`

**Interfaces:**

- Consumes: `StatelessEngine` and `wipe_working_dirs` (Task 2), and the drain (Task 4).
- Produces:
  - `test_v2` gains a `store_kind` parameter, `"sqlite"` or `"memory"`. The memory variant builds `InMemoryJobStore(callback_backoff_base=0)`, and reads history from that same store instead of reopening the file (`:342`).
  - `python -m devtools.v2_lab --check ALL --store memory --report <path>` runs every case in one process on the in-memory store.
    - The exception is F12 (restart before delivery), which needs a store that survives a restart. The report marks it "not applicable: stateless".
    - `--store sqlite`, the default, is unchanged.
  - `test_lab(case, store)`: the memory variant expects F12 to be reported as not applicable and every other case to pass.

- [ ] **Step 1: Write the failing test,** and parametrize `test_v2` and `test_lab` as above.

```python
async def test_restart_forgets_jobs_and_history_says_404(tmp_path):
    ...
    # engine A, on scratch folder S, accepts job J; then its run task is cancelled with no drain (a crash)
    # wipe_working_dirs(S) removes A's files for J
    # engine B (a new StatelessEngine, same settings): signed GET /api/jobs/{J}/history?after=0&limit=5 -> 404
    # a signed POST of J to B -> 202, and B's history for J starts again at JOB_ACCEPTED
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/e2e/test_backend_v2.py tests/e2e/test_v2_lab.py tests/e2e/test_stateless_runtime.py -q`. Expected: FAIL for the memory variants and the new test.
- [ ] **Step 3: Implement** `--store` in the lab and the `store_kind` fixture.
- [ ] **Step 4: Run them again.** Expected: PASS. Then run `python -m devtools.v2_lab --check ALL --store memory --report <scratchpad>/lab.html`; every case passes except F12, which is marked not applicable.
- [ ] **Step 5: Commit.** `test: run the V2 contract suite and the lab on the stateless store`

## Phase 2: Windows kit (`service/deploy/windows/`)

Rule for this phase: put the logic in Python modules that pytest checks on every CI run. Use PowerShell only for what needs Windows: the service, permissions, junctions, firewall rules and scheduled tasks. The release smoke at the end of Task 10 proves the PowerShell end to end on Windows Server 2022.

```text
service/deploy/windows/
  build_release.py      Task 7      render_service.py     Task 8
  host.example.toml     Task 8      ports.py, make_cert.py Task 9
  probe_signed.py       Task 9      status.py             Task 10
  scripts/Install-AiEngine.ps1 (8)  Start-, Stop-, Get-AiEngineStatus.ps1, Update-AiEngine.ps1 (10)
service/tests/deploy/
  conftest.py  (puts service/deploy/windows on sys.path)
  test_build_release.py  test_render_service.py  test_probe_signed.py  test_status.py
```

### Task 7: Release builder

**Files:**

- Create: `service/deploy/windows/build_release.py`, `service/tests/deploy/conftest.py`, `service/tests/deploy/test_build_release.py`
- Modify: `.github/workflows/service-ci.yml`: new job `windows-release` (this task adds the build half)

**Interfaces:**

- Produces:
  - `FORBIDDEN: tuple[str, ...]`: the patterns in Global Constraints, matched against the file name.
  - `is_forbidden(relpath: str) -> bool`
  - `tracked_files(repo_root: Path, roots: Sequence[str] = ("service", "src", "tools", "config")) -> list[str]`: lists files with `git ls-files -z`, then drops `service/tests/`, `src/tests/`, and anything `is_forbidden` (for example `service/.env.example`).
  - `class ReleaseError(Exception)`
  - `build_release(repo_root: Path, out_dir: Path, version: str, *, wheelhouse: Path, winsw_exe: Path, python_dir: Path | None = None, models_dir: Path | None = None) -> Path`
  - CLI: `python build_release.py --version V --wheelhouse DIR --winsw EXE --out DIR [--python DIR] [--models DIR]`
- `build_release` writes `out_dir/ai-engine-<version>-win-amd64.zip`:
  - Contents: `app/` (the tracked files), `wheels/`, `bin/WinSW-x64.exe`, `deploy/` (this folder), and optionally `python/` and `models/`.
  - `MANIFEST.json` holds `version`, `git_sha`, `built_at` (UTC, ISO 8601), `excluded` (paths dropped by `is_forbidden`) and `files` (zip path → SHA-256).
  - It raises `ReleaseError` if tracked files have uncommitted changes, or if any zip entry `is_forbidden`. That second check runs after staging, so it also covers the wheelhouse and models folders.
  - `devtools/` ships inside `app/service/`. The lab imports only `ai_engine`, FastAPI, Starlette, httpx, uvicorn and Pillow, so the self-test in Task 10 runs without `tests/`.

- [ ] **Step 1: Write the failing tests.** `git_repo` is a fixture that builds a temporary git repository.

```python
@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        ("service/.env.example", True),
        ("config/jobs.db-wal", True),
        ("certs/a.pfx", True),
        ("service/ai_engine/main.py", False),
        ("config/prices.toml", False),
    ],
)
def test_is_forbidden(path, expected):
    assert is_forbidden(path) is expected


def test_release_holds_tracked_files_only(git_repo, tmp_path):
    # tracked: service/x.py, service/.env.example, config/jobs.db (force-added); untracked: .env
    names = ZipFile(
        build_release(git_repo, tmp_path, "1", wheelhouse=..., winsw_exe=...)
    ).namelist()
    assert "app/service/x.py" in names
    assert [n for n in names if is_forbidden(n)] == []


def test_manifest_hashes_match_the_zip(git_repo, tmp_path):
    ...
    # every manifest entry equals the sha256 of its member


def test_release_refuses_uncommitted_changes(git_repo, tmp_path):
    ...
    # edit a tracked file -> ReleaseError
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/deploy/test_build_release.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement `build_release.py`.**
- [ ] **Step 4: Run them again.** Expected: PASS.
- [ ] **Step 5: Add the build half of `windows-release`** to `service-ci.yml`.
  - Triggers: needs `windows-test`; runs on pushes to `dev` and `main`, and on `workflow_dispatch`.
  - Steps:
    1. Set up Python 3.11, then `pip install -r service/requirements.lock` and `pip install --no-deps -e service`.
    2. Build the wheelhouse: `pip download -r service/requirements.lock --only-binary=:all: -d wheels`, then `pip wheel --no-deps service -w wheels`. Resolve the wheels on Windows: `pip download --platform` still evaluates environment markers for the OS it runs on.
    3. Download WinSW 2.12.0 `WinSW-x64.exe` from its GitHub release, and check it against a SHA-256 pinned in the workflow. Record the hash when you first verify the download.
    4. Seed the model cache: with `HF_HOME=models`, run `python -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"`.
    5. Fetch Python: `uv python install 3.11.12 --install-dir pydist`.
    6. Run `build_release.py` with `--python` and `--models`, and upload the zip as a workflow artifact.
- [ ] **Step 6: Commit.** `feat: Windows release builder (git-tracked files, wheelhouse, manifest)`

### Task 8: Generate the service config; write the installer

**Files:**

- Create: `service/deploy/windows/render_service.py`, `service/deploy/windows/host.example.toml`, `service/deploy/windows/scripts/Install-AiEngine.ps1`
- Test: `service/tests/deploy/test_render_service.py`

**Interfaces:**

- Consumes: `Settings` (to prove the generated scratch path is already final), and every setting named in Tasks 2–4.
- Produces:
  - `@dataclass(frozen=True) class HostConfig` with these fields:
    - `root: Path`
    - `workers: int` and `max_queued: int`
    - `service_account: str`, and `account_password: str | None` (`None` for a gMSA)
    - `env: Mapping[str, str]`
    - `secrets: Mapping[str, str]`: both HMAC secrets and the provider keys; one process needs all of them
  - `load_host_config(path: Path) -> HostConfig` reads TOML with `tomllib`.
    - It refuses `workers` outside 1..16 and `max_queued` outside 1..10,000.
    - It refuses any `[env]` key ending in `_SECRET`, `_KEY`, `_TOKEN` or `_PASSWORD`, because those belong in `[secrets]`.
  - `effective_paths(root: Path) -> Paths` returns `scratch = root\state\scratch\backend-v2`, `tmp = root\state\tmp` and `models = root\models`.
  - `render_service(cfg: HostConfig) -> str` returns the WinSW XML for the service id `ai-engine`. It is built with `xml.etree.ElementTree`, so values are escaped.
  - `write_paths_json(cfg: HostConfig, out_dir: Path) -> None` writes `paths.json` for the scripts.
  - CLI: `python render_service.py --host-config <host.toml> --out <root>\services\ai-engine`

What the generated XML contains (WinSW 2.x elements):

- **Process:** `<executable>{root}\current\venv\Scripts\python.exe</executable>`, `<arguments>-m ai_engine.main</arguments>`, `<workingdirectory>{root}\current\app</workingdirectory>`
- **Start:** `<startmode>Automatic</startmode>` and `<delayedAutoStart/>`, so networking and time sync are up first.
- **Restart:** `<onfailure action="restart" delay="10 sec"/>` three times, and `<resetfailure>1 hour</resetfailure>`.
- **Stop timeout:** `<stoptimeout>180 sec</stoptimeout>`, which covers the drain, the flush and a margin.
- **Logs:** `<logpath>{root}\logs\ai-engine</logpath>` and `<log mode="roll-by-size">` with `sizeThreshold` 10240 (KB) and `keepFiles` 8.
- **Account:** `<serviceaccount>` holds either `DOMAIN` and `name$` (gMSA, no password), or `.` and `svc-ai-engine` with its password and `<allowservicelogon>true</allowservicelogon>`.
- **Environment:** one `<env>` element per variable:

| Variable | Value |
| --- | --- |
| `AI_ENGINE_ROLE`, `JOB_STORE`, `BACKEND_CONTRACT_V2` | `stateless`, `memory`, `true` |
| `AI_ENGINE_HOST`, `AI_ENGINE_PORT` | `127.0.0.1`, `9099` |
| `STATELESS_WORKERS`, `STATELESS_MAX_QUEUED` | from `host.toml` (defaults 4 and 100) |
| `STATELESS_DRAIN_SECONDS`, `STATELESS_FLUSH_SECONDS` | `120`, `30` |
| `JOB_DEADLINE_SECONDS` | `7200` (§A.6 item 4), unless Task 12 agrees on another value |
| `PYTHONUTF8`, `PYTHONUNBUFFERED` | `1`, `1` |
| `SCRATCH_DIR` | `{root}\state\scratch\backend-v2` |
| `TEMP`, `TMP` | `{root}\state\tmp` |
| `HF_HOME`, `HF_HUB_OFFLINE` | `{root}\models`, `1` |
| `LEGACY_REPO_ROOT` | `{root}\current\app` |
| `host.toml [env]` | `BACKEND_BASE_URL`, `SOURCE_URL_ALLOWED_HOSTS`, `OCR_ENGINE`, proxy and CA settings, … |
| `host.toml [secrets]` | `BACKEND_TO_AI_SECRET`, `AI_TO_BACKEND_SECRET`, `GEMINI_API_KEY`, `LIGHTON_API_KEY` |

- [ ] **Step 1: Write the failing tests.**

```python
def test_one_service_named_ai_engine():           # ElementTree.fromstring(xml).findtext("id") == "ai-engine"
def test_service_runs_utf8_with_local_state():    # PYTHONUTF8 == "1"; SCRATCH_DIR and TEMP under root\state
def test_service_is_stateless_on_loopback():      # role stateless, JOB_STORE memory, V2 true, host 127.0.0.1
def test_stop_timeout_covers_the_drain():         # stoptimeout seconds >= DRAIN + FLUSH + 30
def test_values_are_xml_escaped():                # a secret 'a<b&"c' round-trips through ElementTree
def test_rendered_scratch_path_is_already_final(): # Settings(V2 on, SCRATCH_DIR=<rendered>) leaves it unchanged

@pytest.mark.parametrize("workers", [0, 17])
def test_worker_count_is_bounded(workers):        # load_host_config -> ValueError

def test_secrets_in_the_env_section_are_refused():  # [env] GEMINI_API_KEY -> ValueError
```

- [ ] **Step 2: Run them.** `cd service && python -m pytest tests/deploy/test_render_service.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement `render_service.py` and `host.example.toml`.** The example lists every key with a comment and uses placeholders for the secrets.
- [ ] **Step 4: Run them again.** Expected: PASS.
- [ ] **Step 5: Write `Install-AiEngine.ps1 -Zip <path> -HostConfig <path> [-SkipIis]`.** Each step fails with a plain message. Running the script again with the same zip changes nothing except regenerating the XML.
  1. **Preflight:**
     - The shell is elevated.
     - The Windows Server build is 17763 or later.
     - The target drive is a fixed NTFS volume.
     - `LongPathsEnabled=1`; if it is not, set it and say so.
     - `msvcp140.dll` is in System32; if it is not, stop and ask for the VC++ 2015–2022 x64 redistributable, which onnxruntime and ctranslate2 need.
     - `w32tm /query /status` reports a time source other than `Local CMOS Clock` or `Free-running System Clock`.
     - At least 20 GB is free.
     - Port 9099 is free.
     - No `.env` exists under the root or its parent folders.
     - The zip's `MANIFEST.json` hashes verify.
  2. **Layout and permissions** as in §A.5. Turn off inherited permissions on `services\` and `state\`.
  3. **Python:** copy `python\` to `{root}\python\<version>` unless it is already there.
  4. **Release:**
     - Unpack to `releases\<version>`.
     - Create the virtual environment at its final path with `python -m venv releases\<version>\venv`; a venv cannot be moved later.
     - `pip install --no-index --find-links wheels -r app\service\requirements.lock`
     - `pip install --no-index --no-deps wheels\ai_engine-*.whl`
     - `pip check`
  5. **Models:** copy `models\` to `{root}\models` unless it is already there.
  6. **Junction:** point `current` at `releases\<version>`.
  7. **Service:** run `render_service.py`, copy `bin\WinSW-x64.exe` to `services\ai-engine\ai-engine.exe` next to `ai-engine.xml`, then run `ai-engine.exe install`.
  8. **IIS:** see Task 9 (skipped with `-SkipIis`).
  9. **Scheduled task and Event Log source:** see Task 10.
  10. **Start:** run `Start-AiEngine.ps1` and print the `/ready` result.
- [ ] **Step 6: Commit.** `feat: render the stateless WinSW service from host.toml; Windows installer`

> **Revision 3 (2026-12-28):** at the user's request the deployment uses nothing shared with other projects: no IIS, its own port, its own certificate and its own firewall rules, all automated by one script. Tasks 9 and 10 below replace the IIS-based versions.

### Task 9: Own HTTPS endpoint: free port, own certificate, TLS in the engine

**Files:**

- Modify: `service/ai_engine/config/settings.py`, `service/ai_engine/stateless_runtime.py`, `service/ai_engine/api/app.py` (or a small middleware module next to it)
- Create: `service/deploy/windows/ports.py`, `service/deploy/windows/make_cert.py`, `service/deploy/windows/probe_signed.py`
- Modify: `service/deploy/windows/render_service.py` (TLS and port variables), `service/.env.example`, `service/docs/03-configuration.md`
- Test: `service/tests/unit/test_config.py`, `service/tests/e2e/test_stateless_runtime.py`, `service/tests/deploy/test_ports.py`, `service/tests/deploy/test_make_cert.py`, `service/tests/deploy/test_probe_signed.py`, `service/tests/deploy/test_render_service.py`

**Interfaces:**

- Produces, in the engine:
  - Settings `ai_engine_tls_certfile: Path | None = None` and `ai_engine_tls_keyfile: Path | None = None` (env `AI_ENGINE_TLS_CERTFILE`, `AI_ENGINE_TLS_KEYFILE`). Both or neither, otherwise `Settings()` raises. Linux defaults are unchanged.
  - `StatelessEngine` passes `ssl_certfile` and `ssl_keyfile` to `uvicorn.Config` when they are set.
  - `ops_paths_loopback_only`: for the stateless role, a request to any path outside `/api/` from a client whose address is not loopback (`127.0.0.1`, `::1`) gets 404. `/api/` is unaffected. Other roles are unchanged.
- Produces, in `ports.py` (pure logic; PowerShell gathers the facts and passes them in as JSON):
  - `@dataclass(frozen=True) class PortFacts`: `listening: frozenset[int]`, `excluded_ranges: tuple[tuple[int, int], ...]` (from `netsh int ipv4 show excludedportrange protocol=tcp`), `http_sys: frozenset[int]` (ports in `netsh http show urlacl` and `netsh http show servicestate`), `iis_bindings: frozenset[int]`.
  - `parse_excluded_ranges(text: str) -> tuple[tuple[int, int], ...]` and `parse_urlacl_ports(text: str) -> frozenset[int]`.
  - `choose_port(facts: PortFacts, *, preferred: int = 9443, first: int = 9443, last: int = 9543, previous: int | None = None) -> int`: `previous` if it is still free or is listening only because of our own service (the caller passes `previous` only after stopping our service); else `preferred` if free; else the lowest free port in `first..last`; else raise `NoFreePortError`. A port is free when it is in none of the four sets.
  - CLI: `python ports.py --facts <json> [--previous N]` prints the chosen port.
- Produces, in `make_cert.py`:
  - `make_certificate(out_dir: Path, *, names: Sequence[str], ips: Sequence[str], days: int = 730) -> CertInfo`: ECDSA P-256 self-signed certificate, subject `CN=<first name>`, SANs for every name and IP, `serverAuth` EKU, valid from now − 5 min. Writes `key.pem` (PKCS#8, unencrypted; the folder's ACL protects it), `cert.pem`, and `ai-engine.cer` (DER, for the Backend). `CertInfo` holds the paths, `sha256_fingerprint` (colon-separated upper-case hex) and `not_after`.
  - `needs_renewal(cert_pem: Path, *, names, ips, within_days: int = 30) -> bool`: true if the file is missing, expires within the window, or its SANs differ.
  - CLI: `python make_cert.py --out <dir> --name <dns>... --ip <addr>... [--force]` prints `CertInfo` as JSON (never the key).
- Produces `probe_signed.py`: as before (three signed requests; passes when none returns 401), with `--base https://host:port` and `--ca-file cert.pem`. It signs `request.url.raw_path` from `client.build_request(...)` so it signs exactly what it sends.
- `render_service.py` sets `AI_ENGINE_HOST=0.0.0.0`, `AI_ENGINE_PORT=<chosen>`, `AI_ENGINE_TLS_CERTFILE` and `AI_ENGINE_TLS_KEYFILE` under `{root}\services\tls\`, read from `paths.json`/arguments; tests updated (`test_service_is_stateless_on_loopback` becomes `test_service_listens_on_its_own_tls_port`).

- [ ] **Step 1: Write the failing tests.**

```python
def test_tls_files_come_in_pairs(monkeypatch): ...  # only CERTFILE set -> ValidationError
async def test_engine_serves_https_with_its_own_certificate(tmp_path):
    ...
    # make_certificate(tmp_path, names=["localhost"], ips=["127.0.0.1"]); StatelessEngine with TLS on an
    # ephemeral port; httpx with verify=<cert.pem>: signed POST -> 202; plain-http request fails


async def test_ops_paths_answer_loopback_only(): ...  # /metrics from 10.0.0.5 -> 404; from 127.0.0.1 -> 200
def test_choose_port_skips_every_kind_of_taken_port(): ...  # listening, excluded range, http.sys, IIS
def test_choose_port_keeps_the_previous_port(): ...
def test_choose_port_raises_when_the_range_is_full(): ...
def test_parse_excluded_ranges_reads_netsh_output(): ...  # real netsh sample text, including the "*" admin marker
def test_certificate_has_the_names_and_a_fingerprint(tmp_path): ...
def test_certificate_needs_renewal_near_expiry_or_new_names(tmp_path): ...
def test_probe_passes_with_the_right_secret(): ...
def test_probe_detects_a_wrong_secret(): ...
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Keep the key file out of logs and stdout. Document the two TLS settings.
- [ ] **Step 4: Run them again,** then the whole service suite. Expected: PASS here and in `windows-test`.
- [ ] **Step 5: Commit.** `feat: own HTTPS endpoint (free port, self-signed certificate, TLS in the engine)`

### Task 10: One deploy script, operations, and an end-to-end CI run

**Files:**

- Create: `service/deploy/windows/scripts/Deploy-AiEngine.ps1`, `Stop-AiEngine.ps1`, `Start-AiEngine.ps1`, `Get-AiEngineStatus.ps1`, `Uninstall-AiEngine.ps1`
- Create: `service/deploy/windows/status.py`, `service/tests/deploy/test_status.py`
- Modify: `Install-AiEngine.ps1` (called by the deploy script; keep its functions), `service-ci.yml` (`windows-release` gains the end-to-end smoke)

**Interfaces:**

- Consumes: Task 8's installer functions and `paths.json`; Task 9's `ports.py`, `make_cert.py`, `probe_signed.py`; Task 6's self-test `python -m devtools.v2_lab --check ALL --store memory --report <logs>\selftest-<version>.json` (about 90 s; allow 5 minutes); Task 4's log events `stateless.drained`, `stateless.undelivered`, `stateless.forced_exit`.
- `Deploy-AiEngine.ps1 -Prepare -Root <path>` passes through to the installer's `-Prepare` (creates the locked `services` folder for `host.toml`).
- `Deploy-AiEngine.ps1 -Rollback -Root <path>` switches back to the previous release with the same port and certificate.
- `Deploy-AiEngine.ps1 -Zip <path> -HostConfig <path> [-Root D:\ai-engine] [-RenewCertificate]` does everything in one run and is safe to run again:
  1. Preflight and folder security (Task 8).
  2. If our service exists, stop it with the drain (`Stop-AiEngine.ps1`).
  3. **Port:** gather `PortFacts` (`Get-NetTCPConnection -State Listen`, the two `netsh` outputs, and IIS bindings only if the WebAdministration module exists, read-only), run `ports.py` with `--previous` from `services\ports.json`, and save the result there.
  4. **Certificate:** names from `host.toml [tls] names` (default: the host's DNS name and FQDN) and `ips`; run `make_cert.py` into `services\tls\` (ACL: Administrators, SYSTEM, service account read) unless `needs_renewal` is false and `-RenewCertificate` is absent.
  5. **Firewall:** remove and recreate only rules in the group `AI Engine`: inbound TCP on the chosen port, `RemoteAddress` from `host.toml [firewall] allow` (required; refuse to open to `Any` unless `allow = ["Any"]` is written explicitly).
  6. Install or update the release (Task 8), render the service with the port and TLS paths, start it, and wait for `https://127.0.0.1:<port>/ready` (verified with `cert.pem`) to return 200 within 60 s.
  7. Self-test the release offline (step 5 of Task 8's update path), then run `probe_signed.py --base https://localhost:<port> --ca-file cert.pem`.
  8. On failure after an update, roll back: previous release, same port and certificate, restart, exit 1.
  9. Print the summary and write it to `services\deploy-summary.json`: URL (`https://<name>:<port>/api/`), port, certificate fingerprint, the `.cer` path to give the Backend, its expiry date, the service account, and the log folder. No secrets.
- `Uninstall-AiEngine.ps1 -Root <path> [-KeepData]`: stops (drain) and deletes our service, removes only the `AI Engine` firewall group, and deletes the root unless `-KeepData`. It touches nothing else.
- `status.py` and Event IDs 1001–1009 as in revision 2 (Event 1002 checks `/ready` over HTTPS with `cert.pem`); `Get-AiEngineStatus.ps1 [-Alert]` and the scheduled task `AiEngine-Status` every 5 minutes as SYSTEM.

| Event ID | Level | Condition |
| --- | --- | --- |
| 1001 | Error | The service is not running |
| 1002 | Error | `/ready` does not return 200 |
| 1003 | Error | `ai_engine_outbox_pending > 0` on two runs in a row |
| 1004 | Error | `ai_engine_outbox_parked > 0` |
| 1005 | Error | `ai_engine_pages_total{outcome="force_failed"}` rose |
| 1006 | Warning | `ai_engine_provider_budget_exhausted_total` rose |
| 1007 | Warning | `ai_engine_jobs_accepted_total{outcome="busy"}` rose |
| 1008 | Warning | Less than 10 GB free, or the process uses more than 60% of RAM |
| 1009 | Error | `stateless.undelivered` or `stateless.forced_exit` in the log since the last run |
| 1010 | Warning | The certificate expires within 30 days |

- [ ] **Step 1: Write the failing tests** for `status.py` (as revision 2, plus `test_certificate_expiry_warns`).
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement `status.py`; write the scripts.** PowerShell 5.1, thin, logic in Python; the PowerShell parse check covers them.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: End-to-end smoke in `windows-release`,** after the build, on windows-2022:
  1. Occupy port 9443 with a dummy listener first, so the script must pick another port.
  2. Write a test `host.toml` (random secrets, `[firewall] allow = ["127.0.0.1"]`), run `Deploy-AiEngine.ps1 -Prepare`, then `Deploy-AiEngine.ps1`.
  3. Expect: a port other than 9443 in `deploy-summary.json`; `/ready` 200 over HTTPS with the generated certificate; the probe passes; `/metrics` refused from a non-loopback address is not testable on one host, so assert the middleware test from Task 9 instead.
  4. `Stop-AiEngine.ps1`: the log contains `stateless.drained` (WinSW's Ctrl+C reaches the drain).
  5. Deploy a second zip (different version label): same port and same fingerprint; `/ready` 200.
  6. Deploy a copy of the second zip with one byte changed: expect a refusal before anything running is touched (manifest hash), exit code 1, and `/ready` still 200.
  7. `Deploy-AiEngine.ps1 -Rollback`: the first release runs again on the same port; `/ready` 200.
  8. `Uninstall-AiEngine.ps1`: the service, the firewall group and the root are gone; the dummy listener on 9443 is untouched.
- [ ] **Step 6: Commit.** `feat: one-command Windows deploy (own port, certificate and firewall rule), operations and end-to-end CI`

### Task 11: Runbook

**Files:**

- Create: `service/docs/09-windows-deployment.md`
- Modify: `service/docs/08-operations.md` (a Windows paragraph: a service account instead of uid 10001, folders instead of volumes, the Event IDs) and `service/README.md` (add a link)

- [ ] **Step 1: Write the runbook.** Sections:
  - Prerequisites, with the answers to Q2, Q4 and Q6–Q8, and the Task 12 agreement, recorded.
  - Installation.
  - `host.toml` reference: every key.
  - Daily operation: start, stop (what the drain does and how long it takes), status, and where the logs are.
  - Planned reboots and Windows Update: always run `Stop-AiEngine.ps1` first. WinSW 2.12 has no pre-shutdown hook, so during an OS shutdown the service gets only seconds. That cuts the drain short, and the Backend sees a crash.
  - Update and rollback.
  - What a crash loses, and how the Backend recovers (§A.1, §A.6).
  - Monitoring: the Event IDs and metrics.
  - Capacity: when and how to raise `STATELESS_WORKERS` or `STATELESS_MAX_QUEUED`.
  - Troubleshooting:

    | Symptom | Cause and fix |
    | --- | --- |
    | `refusing to start: …\.env exists` | A `.env` file is in the release folder or a parent; delete it. |
    | `UnsafeWipeError` at start | `SCRATCH_DIR` is not the expected `…\state\scratch\backend-v2`; fix `host.toml`. |
    | `PermissionError [WinError 32]` | Defender or the indexer is holding a file; check the scan exclusions. |
    | Every V2 call returns 401 | The clock is off: run `w32tm /resync`. |
    | The Backend cannot connect or rejects the certificate | Check the `AI Engine` firewall group's allowed addresses, and give the Backend the current `ai-engine.cer` or its fingerprint from `deploy-summary.json`. |
    | Frequent 429s (Event 1007) | The queue is full. Check CPU and memory, then raise `STATELESS_WORKERS` or `STATELESS_MAX_QUEUED`. |
    | The first audio job fails with a Hugging Face error | The model cache is not seeded, or `HF_HUB_OFFLINE` is wrong. |
    | `/ready` returns 503 on `config` | Print `config_problems()` with the service's environment. |
    | Event 1009 | Callbacks were lost at exit. Send the listed job ids to the Backend; its watchdog covers them too. |

- [ ] **Step 2: Test the runbook with a fresh reader.** Someone who has not seen this plan follows it on a clean Windows Server 2022 VM during Task 14, and marks every step where they needed outside help. Fix each of those steps.
- [ ] **Step 3: Commit.** `docs: Windows Server deployment runbook (stateless)`

## Phase 3: Backend agreement and rollout

This phase is mostly people and servers. Task 12 is the only one that produces a file.

### Task 12: Agree the stateless behaviour with the Backend team

**Files:**

- Create: `service/docs/v2-stateless-addendum.md`, written for the Backend team

- [ ] **Step 1: Write the addendum** with the six items of §A.6. Give each item one example:
  - a 429 and a 503 response with `Retry-After`, in the API's existing error envelope (`api/errors.py:88`)
  - an `ENGINE_RESTARTING` `failed` body, with and without diagnostics
  - a history 404

  List the five values to agree on: the watchdog's first check (30 min) and its final resubmission (4 h), `JOB_DEADLINE_SECONDS` (7200), `STATELESS_RETAIN_SECONDS` (86400) and `STATELESS_MAX_QUEUED` (100).
- [ ] **Step 2: Review it with the Backend owner** named in `v2-backend-confirmation.html`. Record each decision and its date in the addendum, and copy any changed value into `host.example.toml` (Task 8).
- [ ] **Step 3: Commit.** `docs: stateless engine addendum to the V2 contract`

### Task 13: Provision the server

- [ ] Record the answers to Q2, Q4 and Q6–Q8 at the top of `09-windows-deployment.md`.
- [ ] Install Windows Server 2022 Standard (or 2025); Server Core is fine.
  - Starting size: 8 vCPU, 16 GB RAM, and a 100 GB SSD data volume `D:` formatted NTFS.
  - Basis: at K=4 the process should peak at about 2–3 GB. Decoding a 40-megapixel page takes about 160 MB per worker, Whisper `small` int8 about 0.5 GB, and each retained job a few kilobytes. The soak in Task 15 measures the real figure.
  - Raise K after the soak, not before. Revise the size once Q8 is answered.
- [ ] Set up the service account: join the domain and create a gMSA, or create the local `svc-ai-engine` with "Log on as a service".
- [ ] Sync the clock with `w32tm`, either to the domain hierarchy or to the organisation's NTP servers.
- [ ] Nothing web-server related to install: the engine serves HTTPS itself on its own port with its own certificate (revision 3).
- [ ] Configure the firewall:
  - Inbound: the deploy script's own rule group `AI Engine` opens only the engine's chosen port, from the Backend's addresses (`host.toml [firewall] allow`).
  - Outbound HTTPS: the Backend base URL, the storage hosts in its presigned URLs, `generativelanguage.googleapis.com` for Gemini, and LightOn if it is used.
  - Proxy: as decided under Q4.
- [ ] Ask the security team for real-time-scan exclusions on `D:\ai-engine\state\`. Task 5 handles whatever still gets blocked.
- [ ] Agree the Windows Update window with the Backend team (§A.6 item 6), and run `Stop-AiEngine.ps1` before every planned reboot.

### Task 14: First installation and offline self-test

- [ ] Download the release zip from a `windows-release` run, copy it to the server, and check its SHA-256.
- [ ] Create `services\host.toml` from `host.example.toml`. Get the secrets from whoever holds them, never from the repo's `.env`.
- [ ] Run `Install-AiEngine.ps1 -Zip … -HostConfig …`. Expected: `/ready` returns 200 on `127.0.0.1:9099`.
- [ ] Self-test the installed release: `python -m devtools.v2_lab --check ALL --store memory --report D:\ai-engine\logs\selftest.html`. Expected: every case passes, and F12 is marked not applicable.
- [ ] Run `Stop-AiEngine.ps1`. Expected: the log shows `stateless.drained` well within 180 s. Then start the service again.
- [ ] Run `Stop-AiEngine.ps1`, then reboot the server. Expected: the service comes back (delayed automatic start), `/ready` returns 200, and `Get-AiEngineStatus.ps1` reports no problems.
- [ ] From the Backend's network, run `probe_signed.py --base https://<public name>`. Expected: pass.

### Task 15: Staging with the Backend team

- [ ] Run `python -m devtools.v2_staging --preflight`, then `--live`, against the staging Backend.
- [ ] Work through sections 01–03 of `service/docs/v2-staging-checklist.html` together with the Backend team.
- [ ] Run these drills. After each one, check that every jobId got at most one terminal callback, and that every job the Backend submitted ends with a result, under its first jobId or a new one.

  | Drill | Expected |
  | --- | --- |
  | `Stop-AiEngine.ps1` with one job running and three queued | The running job completes. The queued ones report `ENGINE_RESTARTING`, and the Backend resubmits them with new jobIds. |
  | `Stop-Process -Force` in the middle of a job, then start the service | `state\scratch\backend-v2` is empty after the start, history answers 404, and the Backend's watchdog resubmits the job, which completes. |
  | Submit three times `STATELESS_MAX_QUEUED` jobs at once | 429 with `Retry-After` and Event 1007; the Backend retries and every job completes. |
  | The Backend answers 503 to callbacks for 10 minutes | The callbacks are delivered after recovery, and none is parked. |
  | Run a full antivirus scan during jobs | The jobs complete. |
  | Move the clock forward by 6 minutes | Calls return 401 and an alert appears; the service recovers after `w32tm /resync`. |

- [ ] Run a 24-hour soak test at the expected volume (Q8) with `STATELESS_RETAIN_SECONDS=3600`, so that retention reaches a steady state after the first hour. Expected:
  - Private memory and `ai_engine_jobs_retained` stay flat from hour 2 onwards.
  - No callbacks are parked, and `force_failed` stays at 0.
  - From the plateau, work out the memory per retained job, and check that production's agreed window fits in RAM with room to spare.

### Task 16: Production gate

- [ ] B1 and B2 from `backend-v2-release-review.md` are closed by their owners.
- [ ] The Backend team has agreed the addendum (Task 12), and its retries and watchdog are live in production.
- [ ] The Backend team has signed off Task 15.
- [ ] The on-call engineer has done one installation, one update and one rollback using only the runbook.
- [ ] Event IDs 1001–1009 reach the monitoring tool (Q6). Test this by stopping the service, which must raise 1001.
- [ ] Cut over by following the rollout section of `backend-contract-v2.md`, with `AI_ENGINE_ROLE=stateless`.

## Follow-ups (outside this plan)

- **FU-1, Python 3.13:** move Docker and Windows together, before 3.11's end of life in October 2027. Add 3.13 to both CI jobs first; every locked package already has a cp313 Windows wheel.
- **FU-2, Durable mode on Windows:** needed if the Backend cannot accept §A.6, or later needs a second instance or no lost work after a crash. The code already supports it on Linux: SQLite in WAL mode, shared by separate API, worker and reconciler roles. On Windows it would add per-process metrics, backups and schema-aware upgrades; revision 1 of this plan worked these out.
- **FU-3, Parallel audio alignment:** if the soak shows audio jobs waiting on alignment (F15), pass `num_workers=<STATELESS_WORKERS>` to `WhisperModel` at `src/pipeline/align_whisper.py:22`. The workers share the weights, so memory barely grows; CPU use does.
- **FU-4, Vault:** move the secrets into a vault if Q7 is yes.
- **FU-5, Unused settings:** `WORKER_JOB_CONCURRENCY` and `WORKER_PAGE_CONCURRENCY` (`settings.py:166-168`) are never read. Remove them, or document that `STATELESS_WORKERS` is the setting in this mode.
- **FU-6, Direct synchronous API:** design (b) in §A.1, only if the Backend asks for it. It needs its own contract, timing JSON, real concurrency and the same signing.
