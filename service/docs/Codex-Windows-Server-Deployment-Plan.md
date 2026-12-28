# Codex Windows Server Deployment Plan

**Reading First · Native Windows · Direct stateless service · OpenAI Codex**

This revision targets one native Windows process. No Ubuntu, Hyper-V, Docker, SQLite, queue, worker or reconciler is required for direct mode. The existing asynchronous V2 application remains available separately until backend migration.

## 1. Contract to agree with backend

Backend keeps the original image, page identity, progress, generated files, retry limits and cost accounting. AI receives only the bytes needed for the current operation. One request ends with one response. Restarting the engine between the two calls is safe because backend supplies the complete text.

| Call | Body | Successful response |
| --- | --- | --- |
| POST /api/ocr | Raw JPEG or PNG, matching Content-Type, up to 10 MiB and 16 million pixels | 200 JSON with text and reason. An empty string means no text detected. Review it before declaring a page blank. |
| POST /api/audio | UTF-8 text/plain, 1–3000 characters after trimming | 200 audio/wav with X-AI-Reason. Backend stores the bytes. |
| GET /health | None | 200 process liveness only |

Use X-Timestamp and X-Signature with BACKEND_TO_AI_SECRET and the existing V2 signing algorithm over the exact bytes. Sign each POST. Do not put credentials in browser code. A 401 means verify the signature and clock. Check 413, 415 and 422 inputs before retrying. A 429 indicates a busy process. Transport failures, 408 and provider failures (502–504) require bounded retry with backoff and a cost check. Failures include a JSON reason.

This is a new synchronous integration. It has no job ID, duplicate ledger, callbacks, upload tickets, timing JSON or history lookup. A lost response may lead to a repeated paid call. Backend must track attempts and results. If reader highlighting is required, agree on a separate stateless timing response before migrating that workflow.

## 2. Local demonstration

From service/ use a Python 3.11+ environment with the service dependencies and Pillow. Install Tesseract with ara and eng traineddata and eSpeak NG on PATH for local mode. Set TESSDATA_PREFIX to the model folder if needed. These are installed program resources. No page or audio files are written by the engine.

Run the following in Windows PowerShell from service/ with a prepared virtual environment.

~~~powershell
Get-Command tesseract, espeak-ng
tesseract --list-langs
.\.venv\Scripts\python.exe -B -m ai_engine.stateless --demo
~~~

Open http://127.0.0.1:9120 on the same machine. Upload an image, extract and review its text, then generate and play the WAV. Downloads are optional browser actions. Clear the page to release the preview. The demo is unsigned and local only. Never forward it through IIS.

For Gemini, install the service AI dependencies, make src/pipeline available via LEGACY_REPO_ROOT, provision GEMINI_API_KEY in the process environment and append --provider gemini. Confirm approved model names via OCR_GEMINI_MODEL, TTS_GEMINI_MODEL and TTS_GEMINI_VOICE. This sends content to the provider and may incur charges. Local eSpeak is a functional test voice.

## 3. Native Windows staging

1. Confirm Windows Server version and CPU, memory, service-account rights, clock synchronization, TLS certificate and outbound provider policy. Check Python package compatibility on the actual Windows machine. Keep application releases and the virtual environment read-only to the service identity. Install only the chosen provider's dependencies.
2. Set BACKEND_TO_AI_SECRET through the service secret manager. Run the following signed mode under a Windows service wrapper with automatic startup, restart on failure, graceful shutdown and a restricted identity. Choose local or gemini explicitly. No --demo flag.
   
   ~~~powershell
   .\.venv\Scripts\python.exe -B -m ai_engine.stateless --provider local --port 9120
   ~~~

3. Configure IIS with a reverse proxy on HTTPS 443 to loopback port 9120. Permit backend callers only. Preserve raw request bytes, query and signing headers. Set body size and timeouts for the approved limits. Disable request/response body tracing, caching and disk spooling. Confirm proxy and OS behavior on Windows before promising zero disk writes.
4. Retain only rotated operational logs. Exclude request bodies, audio, OCR content, signing headers and credentials. Monitor latency, status counts, timeouts, RAM, provider spend and 429 responses. A process admits one active operation. Load test before adding processes and enforce fleet-wide limits on backend.
5. Run tests/e2e/test_stateless.py and real Arabic and English samples. Verify invalid signatures, wrong formats, blank pages, provider failure, interrupted responses, restart, memory recovery and lack of persisted page data. Confirm WAV playback and compare OCR and speech quality with approved samples. Test Gemini separately with a spend limit.

## 4. Release and rollback

Start with one backend-controlled test page. Keep the old V2 routes separate and drain their pending work before retirement. Never discard the old queue to switch modes. Enable direct calls gradually once backend accepts the new contract. To roll back, stop routing new direct requests, reconcile uncertain outcomes on backend, then revert to the last tested service release or the existing V2 integration. No direct-mode database restore is needed.

Windows installation, IIS, service lifecycle, load tests and paid provider calls require staging verification.
