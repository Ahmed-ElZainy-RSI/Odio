# 044 · Offline V2 contract lab

Run from `service/` with the development environment installed.

```sh
.venv/bin/python -m devtools.v2_lab
.venv/bin/python -m devtools.v2_lab --check --report /tmp/v2-report.json
.venv/bin/python -m devtools.v2_lab --check F04
.venv/bin/python -m pytest tests/e2e/test_v2_lab.py
```

Open [the dashboard](http://127.0.0.1:9110). Opening an empty dashboard runs HAPPY.
Run all scenarios, select a result and inspect jobs, history and callbacks.
Download the report and individual files before launching another suite.
The latest suite stays in memory until replaced or the server stops.
The CLI returns a nonzero exit code on any unexpected outcome.
The tests use in-process ASGI. The CLI and dashboard use temporary loopback HTTP servers.

## Acceptance criteria

The backend owns orchestration. The engine receives four fields per job and no book
context. A synthetic PNG and fixed Arabic OCR fixture exercise the real image,
worker, SQLite, upload and callback paths. Only accepted nonempty text starts
audio. Its input is the stored UTF-8 file. Synthetic WAV tones and injected
transcription exercise alignment. Validate duration, ordered word IDs, text and
intervals. The simulator signs requests independently, checks signed callbacks,
returns reversed batches and rejects storage requests carrying engine credentials.
Each run uses isolated settings, ephemeral signing keys and a temporary database.
The worker client routes only storage.test to the local simulator.

| Case | Expected evidence |
| --- | --- |
| HAPPY | Two completed jobs and three valid artifacts |
| F01 | Duplicate submissions queue no extra work |
| F02 | Bad signature returns 401 and no job |
| F03 | Image GET expires, refresh succeeds once |
| F04 | Only the timing PUT needs renewal |
| F05 | Corrupt image fails before OCR |
| F06 | Blank completes without uploads or audio |
| F07 | Suspicious empty OCR fails with a specific cause |
| F08–09 | 500 and 429 trigger identical callback replay |
| F10–11 | Missing or truncated timing object gets selective repair |
| F12 | Worker stops after persisting the audio callback and a new worker drains it |
| F13 | Two 503 responses leave a pending callback that survives reopening SQLite |
| F14 | Superseded callback closes and releases files |
| F15 | State conflict parks and retains files |
| F16 | Gateway returns 504 after commit, replay produces one logical completion |
| F17 | Changed file ID on renewal fails without uploading to the replacement |
| F18 | Corrupted word ID causes validation rejection and parking |

A pass means the expected outcome occurred. F12 uses a controlled stop at the
outbox boundary. F16 models a lost acknowledgement with a gateway response.
Retry delays are shortened. This suite does not measure model accuracy, production
retry timing or compatibility with live backend and object storage deployments.
