"""Read-only staging checks. No arbitrary server text enters the report."""

import io
import json
import re
import time
import wave
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from PIL import Image

from devtools.v2_lab.backend import sign

STAGES = set(
    [
        "authenticate",
        "enqueue",
        "worker",
        "storage.get",
        "image_quality",
        "ocr",
        "initialize_upload",
        "storage.put",
        "upload_text",
        "processing",
        "completed",
        "failed",
        "tokenize",
        "synthesis",
        "alignment",
        "upload_audio",
        "upload_timing",
        "refresh_download",
        "repair_audio",
        "repair_text",
        "repair_timing",
        "renew_audio",
        "renew_text",
        "renew_timing",
    ]
)
OUTCOMES = set(
    [
        "accepted",
        "duplicate",
        "started",
        "succeeded",
        "failed",
        "retrying",
        "skipped",
        "parked",
        "superseded",
    ]
)
FILES = ("image", "text", "audio", "timing")


def require(value):
    if not value:
        raise ValueError("Check failed")


def origin(url):
    u = urlsplit(url)
    require(
        u.scheme == "https"
        and u.hostname
        and re.fullmatch(r"https://[a-z0-9.-]+", url)
        and u.netloc == u.hostname
        and not u.path
        and not u.query
        and not u.fragment
    )
    return url


def configure(env):
    cfg = {
        k: env["V2_STAGE_" + k].strip()
        for k in (
            "AI",
            "BACKEND",
            "STORAGE",
            "IN_KEY",
            "OUT_KEY",
            "OCR_JOB",
            "AUDIO_JOB",
            "IMAGE",
            "TEXT",
            "AUDIO",
            "TIMING",
        )
    }
    require(all(cfg.values()) and cfg["IN_KEY"] != cfg["OUT_KEY"])
    origins = [origin(cfg[k]) for k in ("AI", "BACKEND", "STORAGE")]
    require(len(set(origins)) == 3)
    for field in ("OCR_JOB", "AUDIO_JOB"):
        cfg[field] = str(UUID(cfg[field]))
    require(cfg["OCR_JOB"] != cfg["AUDIO_JOB"])
    ids = [cfg[f.upper()] for f in FILES]
    require(len(set(ids)) == 4 and all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", x) for x in ids))
    return cfg


def number(value):
    return value if type(value) is int and 0 <= value <= 10**9 else None


def summarize(events, kind, report):
    rows = []
    report["history"][kind] = rows
    for e in events:
        rows.append(
            dict(
                stage=e["stage"] if e["stage"] in STAGES else "other",
                outcome=e["outcome"] if e["outcome"] in OUTCOMES else "other",
                status=number(e.get("httpStatus")),
                ms=number(e.get("durationMs")),
                attempt=number(e.get("attempt")),
            )
        )
    stages = ["authenticate", "enqueue", "storage.get"]
    stages += ["ocr"] if kind == "OCR" else ["tokenize", "synthesis", "alignment"]
    stages += ["initialize_upload", "storage.put"]
    stages += ["upload_text"] if kind == "OCR" else ["upload_audio", "storage.put", "upload_timing"]
    stages += ["processing", "completed"]
    codes = {
        "enqueue": {202},
        "storage.get": {200},
        "initialize_upload": {200},
        "storage.put": {200, 201, 204},
        "completed": {200},
    }
    sequence = iter(rows)
    for stage in stages:
        outcome = "accepted" if stage == "enqueue" else "succeeded"
        if not any(
            r["stage"] == stage
            and r["outcome"] == outcome
            and r["status"] in codes.get(stage, {None})
            for r in sequence
        ):
            report["missing"][kind] = stage
            return False
    return not any(r["stage"] == "failed" and r["status"] == 200 for r in rows)


def validate(files):
    with Image.open(io.BytesIO(files["image"])) as image:
        require(image.format in ("PNG", "JPEG") and image.width * image.height <= 40_000_000)
        image.verify()
    words = files["text"].decode("utf8").split()
    data = json.loads(files["timing"])
    require(words and data["schema_version"] == "2.0" and len(data["tokens"]) == len(words))
    with wave.open(io.BytesIO(files["audio"])) as stream:
        meta = data["audio"]
        require(
            (stream.getframerate(), stream.getnchannels(), stream.getsampwidth() * 8)
            == (meta["sample_rate_hz"], meta["channels"], meta["bit_depth"])
        )
        frames = stream.getnframes()
        require(
            frames > 0
            and len(stream.readframes(frames))
            == frames * stream.getnchannels() * stream.getsampwidth()
        )
        duration = round(frames * 1000 / stream.getframerate())
        require(abs(data["duration_ms"] - duration) <= 1)
    untimed = 0
    last = 0
    for i, (word, token) in enumerate(zip(words, data["tokens"], strict=True)):
        require(token["txt"] == word and token["id"] == f"w{i:03}")
        if "t" not in token:
            require("t_src" not in token)
            untimed += 1
            continue
        start, end = token["t"]
        require(
            number(start) is not None
            and number(end) is not None
            and last <= start < end <= duration
        )
        last = end
    return untimed


async def fetch(client, url, report, label, limit, key=None):
    headers = {}
    if key:
        stamp = str(int(time.time()))
        headers = {
            "X-Timestamp": stamp,
            "X-Signature": sign(key, "GET", httpx.URL(url).raw_path.decode(), stamp, b""),
        }
    client.cookies.clear()
    async with client.stream("GET", url, headers=headers) as response:
        report["requests"].append(dict(check=label, status=response.status_code))
        require(response.status_code == 200)
        body = bytearray()
        async for chunk in response.aiter_bytes():
            require(len(body) + len(chunk) <= limit)
            body.extend(chunk)
        return bytes(body)


async def history(client, cfg, kind, report):
    job = cfg[kind + "_JOB"]
    after = 0
    events = []
    for _ in range(20):
        url = f"{cfg['AI']}/api/jobs/{job}/history?after={after}&limit=200"
        page = json.loads(await fetch(client, url, report, kind + " history", 2**20, cfg["IN_KEY"]))
        require(page["jobId"] == job)
        events.extend(page["events"])
        cursor = page["nextAfter"]
        if cursor is None:
            return summarize(events, kind, report)
        require(type(cursor) is int and cursor > after)
        after = cursor
    raise ValueError("Too many pages")


async def download(client, cfg, name, report):
    url = cfg["BACKEND"] + "/api/files/" + cfg[name.upper()] + "/get-download-url"
    ticket = json.loads(await fetch(client, url, report, name + " refresh", 65536, cfg["OUT_KEY"]))[
        "url"
    ]
    target = httpx.URL(ticket)
    require(
        target.scheme == "https"
        and not target.userinfo
        and not target.fragment
        and target.port is None
        and "https://" + target.host == cfg["STORAGE"]
    )
    return await fetch(
        client,
        ticket,
        report,
        name + " GET",
        {"image": 200, "audio": 100, "text": 2, "timing": 10}[name] * 2**20,
    )


def new_report(mode):
    return dict(mode=mode, checks={}, requests=[], history={}, missing={})


def failure(exc):
    if isinstance(exc, httpx.TimeoutException):
        return "Request timed out"
    if isinstance(exc, httpx.HTTPError):
        return "Transport error"
    return "Unexpected response or invalid data"


async def audit(cfg, transport=None):
    report = new_report("Staging")
    checks = report["checks"]
    errors = report["missing"]
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False, timeout=15
    ) as client:
        for kind in ("OCR", "AUDIO"):
            try:
                checks[kind + " history"] = await history(client, cfg, kind, report)
            except Exception as exc:
                errors[kind] = failure(exc)
                checks[kind + " history"] = False
        files = {}
        for name in FILES:
            try:
                files[name] = await download(client, cfg, name, report)
                checks[name + " download"] = bool(files[name])
            except Exception as exc:
                errors[name] = failure(exc)
                checks[name + " download"] = False
        try:
            report["untimed"] = validate(files)
            checks["Artifact consistency"] = True
        except Exception:
            checks["Artifact consistency"] = False
    return report
