import asyncio
import json
import secrets
import socket
import tempfile
import time
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

from ai_engine.adapters.ai.tts import SyntheticTts
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.adapters.persistence.usage_store import InMemoryUsageSink
from ai_engine.api.app import create_app
from ai_engine.artifacts.tokenizer import tokenize
from ai_engine.config.settings import Settings
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker

from .backend import TEXT, Backend, check, sign


class Local(Settings):
    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, **kwargs):
        return (init_settings,)


class Server(uvicorn.Server):
    def capture_signals(self):
        return nullcontext()


@asynccontextmanager
async def endpoint(app, network):
    if not network:
        yield "http://127.0.0.1", httpx.ASGITransport(app=app)
        return
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = Server(
            uvicorn.Config(app, access_log=False, log_level="error", lifespan="off", ws="none")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Server stopped")
                await asyncio.sleep(0.005)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}", None
        finally:
            server.should_exit = True
            await task


async def run(case, report, network=False):
    report.update(case=case, events=[], callbacks=[], jobs=[], passed=False)
    b = Backend(case, report)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        async with endpoint(b.app, network) as (origin, transport):
            b.url = "https://storage.test"

            async def route(req):
                check(req.url.host == "storage.test", "Unexpected destination")
                req.url = httpx.URL(origin + req.url.raw_path.decode())

            cfg = Local(
                backend_contract_v2=True,
                backend_v2_diagnostics=True,
                backend_to_ai_secret=secrets.token_hex(),
                ai_to_backend_secret=b.key,
                backend_base_url=b.url,
                source_url_allowed_hosts=["storage.test"],
                source_url_require_https=False,
                source_url_resolve_and_check=False,
                ocr_engine="auto",
                tts_engine="synthetic",
                legacy_repo_root=Path(__file__).resolve().parents[3],
                job_store_path=root / "jobs.db",
                scratch_dir=root / "scratch",
                retry_base_delay_seconds=0.001,
                retry_max_delay_seconds=0.01,
                retry_total_budget_seconds=2,
                retry_max_attempts=2,
                ai_engine_log_level="ERROR",
            )
            async with (
                SqliteJobStore(cfg.job_store_path) as db,
                httpx.AsyncClient(
                    transport=transport, event_hooks={"request": [route]}, trust_env=False
                ) as client,
            ):
                app = create_app(settings=cfg, store=db, metrics=Metrics())
                async with (
                    endpoint(app, network) as (url, api_transport),
                    httpx.AsyncClient(
                        base_url=url, transport=api_transport, trust_env=False
                    ) as api,
                ):
                    await workflow(b, cfg, api, client)
    report.update(passed=True, durationMs=round(1000 * (time.monotonic() - b.start)))
    return b.files


async def workflow(b, cfg, api, client):
    case = b.case

    class Ocr:
        def extract_page(self, *, page_image, pdf_path, page_number):
            b.count["ocr"] += 1
            return tokenize("" if case in ("F06", "F07") else TEXT, 1), None

    def transcribe(audio_path):
        return [dict(text=w, b=i * 350, e=(i + 1) * 350) for i, w in enumerate(TEXT.split())]

    def worker(db):
        return build_worker(
            settings=cfg,
            store=db,
            metrics=Metrics(),
            http_client=client,
            tts=SyntheticTts(),
            ocr=Ocr(),
            transcriber=transcribe,
            usage_sink=InMemoryUsageSink(),
        )

    async def request(method, path, data=None):
        stamp = str(int(time.time()))
        raw = json.dumps(data).encode() if data else b""
        key = "invalid" if case == "F02" else cfg.backend_to_ai_secret.get_secret_value()
        r = await api.request(
            method,
            path,
            content=raw,
            headers={
                "X-Timestamp": stamp,
                "X-Signature": sign(key, method, path, stamp, raw),
                "Content-Type": "application/json",
            },
        )
        result = r.json()
        b.log(method + " " + path, r.status_code, result.get("reason", ""))
        check(r.status_code == (401 if case == "F02" else 202 if data else 200), str(result)[:200])
        return result

    def connect():
        return SqliteJobStore(cfg.job_store_path, callback_backoff_base=0)

    for audio in (False, True):
        b.audio = audio
        b.job = str(uuid4())
        ref = "text" if audio else "image"
        payload = dict(
            jobId=b.job,
            jobType="PAGE_AUDIO_AND_TEXT_TIMING_GENERATION" if audio else "PAGE_TEXT_EXTRACTION",
            fileId=ref,
            sourceDownloadUrl=b.ticket(ref),
        )
        await request("POST", "/api/jobs", payload)
        async with connect() as db:
            if case == "F02":
                check(await db.claim_job("lab") is None, "Invalid submission queued")
                return
            if case == "F01":
                check(
                    (await request("POST", "/api/jobs", payload))["duplicate"], "Not deduplicated"
                )
            job = await db.claim_job("lab")
            check(str(job.job_id) == b.job and await db.claim_job("lab") is None, "Queue mismatch")
            item = dict(id=b.job, type=payload["jobType"], state="running")
            b.report["jobs"].append(item)
            w = worker(db)
            if audio and case == "F12":
                await w._process(job)
                b.log("Worker stopped after checkpoint", None)
            else:
                await w.run_job(job)
            if (case == "F12" and audio) or (case == "F13" and not audio):
                check(
                    any(not r.closed and not r.parked for r in await db.outbox_records()),
                    "Expected pending callback",
                )
                b.log("Pending callback persisted", None)
        async with connect() as db:
            await worker(db).drain_until_quiet()
            row = next(r for r in await db.outbox_records() if str(r.envelope.job_id) == b.job)
            parked = case == "F15" or (audio and case == "F18")
            check(
                bool(row.parked) == parked
                and bool(row.superseded_at) == (case == "F14")
                and bool(row.delivered) == (not parked and case != "F14"),
                "Unexpected outbox state",
            )
            failed = case in ("F05", "F07") or (audio and case == "F17")
            expected = None if parked or case == "F14" else "failed" if failed else "completed"
            check(b.committed.get(b.job) == expected, "Wrong terminal result")
            item["state"] = expected or ("parked" if parked else "superseded")
            pending = cfg.scratch_dir / "pending-v2" / b.job
            check(pending.exists() == parked, "Unexpected retained artifact state")
            if row.closed:
                check(not (cfg.scratch_dir / b.job / "source.bin").exists(), "Source retained")
            history = await request("GET", f"/api/jobs/{b.job}/history?after=0&limit=200")
            item["history"] = history["events"]
            check(item["history"], "No history")
            if failed:
                cause = b.report["callbacks"][-1]["diagnostics"]["causeCode"]
                check(
                    cause
                    == {
                        "F05": "INVALID_IMAGE_FORMAT",
                        "F07": "OCR_FALSE_BLANK_SUSPECTED",
                        "F17": "UPLOAD_FILE_ID_MISMATCH",
                    }[case],
                    str(cause),
                )
            if expected != "completed" or case == "F06":
                break
    events = b.report["events"]
    patches = [e for e in events if e["action"].startswith("PATCH")]
    expected_statuses = {
        "F08": [500, 200, 200],
        "F09": [429, 200, 200],
        "F10": [200, 422, 200],
        "F11": [200, 422, 200],
        "F13": [503, 503, 200, 200],
        "F14": [409],
        "F15": [409],
        "F16": [504, 200, 200],
        "F18": [200, 422],
    }.get(case, [200] * len(b.report["jobs"]))
    check([e["status"] for e in patches] == expected_statuses, "Unexpected delivery sequence")
    if case == "F18":
        check(patches[-1]["reason"] == "Token mismatch", "Wrong validation failure")
    if case in ("F03", "F04", "F17"):
        check(sum(e["status"] == 403 for e in events) == 1, "Expiry not exercised once")
    if case == "F06":
        check(not b.meta, "Blank page produced artifacts")
    check(b.count["ocr"] == int(case != "F05"), "Unexpected OCR count")
    if case == "F03":
        check(b.count["Refresh"] == 1, "Download not refreshed")
    if b.audio:
        check(
            b.count["GET text"] == b.count["PUT text"] == b.count["PUT audio"] == 1,
            "Repeated or missing transfer",
        )
        check(
            b.count["PUT timing"] == (2 if case in ("F04", "F10", "F11") else 1),
            "Incorrect timing upload count",
        )
