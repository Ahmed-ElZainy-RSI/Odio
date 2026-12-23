# 045 · Read-only V2 staging evidence

Use the [backend checklist](../../service/docs/v2-staging-checklist.html) to arrange a
nonblank test page and two backend-created jobs. Backend confirms that the
OCR text file is the audio input and the four file IDs belong to this run.
History alone cannot establish that relationship.

From `service/`, run the dashboard demo without credentials or network access.

```sh
.venv/bin/python -m devtools.v2_staging --output /tmp/v2-evidence
.venv/bin/python -m pytest -q tests/e2e/test_v2_staging.py
```

## Staging configuration

Inject these environment variables using your staging secret manager. Keep
credentials out of arguments, source control and the shared checklist.

| Variables | Values |
| --- | --- |
| V2_STAGE_AI, V2_STAGE_BACKEND, V2_STAGE_STORAGE | Three distinct trusted HTTPS origins, lowercase DNS names, default port, no trailing slash or path. Verify these are staging hosts before sending requests. |
| V2_STAGE_IN_KEY, V2_STAGE_OUT_KEY | Backend-to-AI and AI-to-backend signing keys, respectively. Use separate staging keys. |
| V2_STAGE_OCR_JOB, V2_STAGE_AUDIO_JOB | Two existing job UUIDs |
| V2_STAGE_IMAGE, V2_STAGE_TEXT, V2_STAGE_AUDIO, V2_STAGE_TIMING | Source image, OCR text, WAV and timing file IDs. Use 1–128 ASCII letters, digits, underscores or hyphens. |

```sh
.venv/bin/python -m devtools.v2_staging --preflight
.venv/bin/python -m devtools.v2_staging --live --output /tmp/v2-evidence
```

Preflight validates local configuration only. Live mode sends signed GETs to
both services and unsigned GETs to the pinned storage host. It follows no
redirects. It sends no job submissions, uploads or callbacks. It checks existing
PUT and callback outcomes through history. Test invalid signatures, deliberate
failures and replay separately in the joint rehearsal.

Open `demo/index.html` or `live/index.html` under the output directory. Each run
replaces its own report. The HTML embeds the downloadable JSON. History is
limited to 20 pages of 200 events per job. Check the first missing stage,
HTTP status and attempts. Untimed tokens require reader review. Live checks
limit image, text, WAV and timing downloads to 200, 2, 100 and 10 MiB respectively.
Larger samples need separate review. No content, arbitrary messages, signed
URLs, request headers or identifiers are exported.

Exit 0 means automated checks passed. Exit 1 means incomplete or failed evidence.
Exit 2 indicates invalid CLI configuration. Joint approval also requires backend
confirmation, reader tests, fault drills and rollback evidence from spec 038.
