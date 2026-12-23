"""Independent, single-page V2 backend and ticket storage for the offline lab."""

import hashlib
import hmac
import io
import json
import secrets
import time
import wave
from collections import Counter

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from PIL import Image

TEXT = "طَارَ الْعُصْفُورُ فَوْقَ الشَّجَرَةِ"
CASES = {"HAPPY": "Image to audio"}
CASES.update(
    {
        f"F{i:02}": s
        for i, s in enumerate(
            [
                "Duplicate submission",
                "Invalid signature",
                "Expired download",
                "Expired timing upload",
                "Corrupt image",
                "Blank page",
                "Suspicious empty OCR",
                "Callback 500",
                "Rate limit 429",
                "Missing timing file",
                "Wrong timing size",
                "Restart before delivery",
                "Backend outage",
                "Superseded job",
                "State conflict",
                "Lost acknowledgement",
                "Changed file ID",
                "Invalid timing",
            ],
            1,
        )
    }
)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sign(key, method, target, stamp, body):
    digest = hashlib.sha256(body).hexdigest()
    return hmac.digest(
        key.encode(), f"{method}\n{target}\n{stamp}\n{digest}".encode(), "sha256"
    ).hex()


def validate_audio(files):
    with wave.open(io.BytesIO(files["audio"])) as wav:
        frames = wav.getnframes()
        check(
            (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
            and frames > 0
            and len(wav.readframes(frames)) == frames * 2,
            "Invalid WAV",
        )
        duration = round(frames * 1000 / wav.getframerate())
    data = json.loads(files["timing"])
    check(
        data["schema_version"] == "2.0" and abs(data["duration_ms"] - duration) <= 1,
        "Invalid timing header",
    )
    end = 0
    words = files["text"].decode().split()
    check(len(words) == len(data["tokens"]), "Token count")
    for i, (word, t) in enumerate(zip(words, data["tokens"], strict=True)):
        check(t["id"] == f"w{i:03}" and t["txt"] == word, "Token mismatch")
        start, stop = t["t"]
        check(end <= start < stop <= duration, "Invalid interval")
        end = stop


class Backend:
    def __init__(self, case, report):
        self.case = case
        self.report = report
        self.start = time.monotonic()
        self.key = secrets.token_hex()
        self.meta = {}
        self.tickets = {}
        self.count = Counter()
        self.committed = {}
        self.replays = {}
        self.app = FastAPI()
        self.app.add_api_route("/{path:path}", self.handle, methods=["GET", "POST", "PUT", "PATCH"])
        image = Image.new("RGB", (200, 200), "white")
        if case != "F06":
            image.paste("black", (30, 60, 170, 80))
        buf = io.BytesIO()
        image.save(buf, "PNG")
        self.files = {"image": b"broken" if case == "F05" else buf.getvalue()}

    def log(self, action, status, reason=""):
        self.count[action] += 1
        self.count[self.job, action] += 1
        self.report["events"].append(
            dict(
                ms=round((time.monotonic() - self.start) * 1000),
                action=action,
                status=status,
                reason=reason,
                jobId=self.job,
                attempt=self.count[self.job, action],
            )
        )

    def ticket(self, ref):
        token = secrets.token_hex(16)
        self.tickets[token] = ref
        return self.url + "/storage/" + token

    async def handle(self, path: str, request: Request):
        body = await request.body()
        method = request.method
        h = request.headers
        if path.startswith("storage/"):
            token = path.split("/")[-1]
            ref = self.tickets.get(token)
            action = f"{method} {ref}"
            if not ref or any(
                k.startswith("x-ai-") or k in ("authorization", "x-signature", "x-timestamp")
                for k in h
            ):
                return Response(status_code=403)
            if method == "GET":
                status = (
                    403 if ref == "image" and self.case == "F03" and not self.count[action] else 200
                )
                self.log(action, status)
                return Response(self.files[ref] if status == 200 else b"", status)
            meta = self.meta[ref]
            check(
                method == "PUT"
                and h["x-ticket"] == token
                and h["content-type"] == meta["contentType"]
                and len(body) == meta["sizeInBytes"],
                "Bad PUT",
            )
            if ref == "timing" and self.case in ("F04", "F17") and not self.count[action]:
                self.log(action, 403, "Expired")
                return Response(status_code=403)
            self.files[ref] = body
            self.log(action, 200)
            return Response()
        stamp = h.get("x-timestamp", "")
        target = request.url.path + ("?" + request.url.query if request.url.query else "")
        if (
            not stamp.isdecimal()
            or abs(time.time() - int(stamp)) > 300
            or not hmac.compare_digest(
                sign(self.key, method, target, stamp, body), h.get("x-signature", "")
            )
        ):
            self.log("Signature rejected", 401)
            return Response(status_code=401)
        if method == "GET" and path == "api/files/image/get-download-url":
            self.log("Refresh", 200)
            return {"url": self.ticket("image")}
        payload = json.loads(body)
        if method == "POST" and path == "api/files/initialize-upload/batch":
            check(payload["jobId"] == self.job, "Wrong job")
            rows = []
            for item in payload["files"]:
                ref = item["clientRef"]
                check(self.meta.setdefault(ref, item) == item, "Metadata changed")
                url = self.ticket(ref)
                fid = (
                    "replacement"
                    if self.case == "F17" and ref == "timing" and self.count["PUT timing"]
                    else ref
                )
                rows.append(
                    dict(
                        clientRef=ref,
                        fileId=fid,
                        upload=dict(
                            url=url,
                            requiredHeaders={
                                "X-Ticket": url.split("/")[-1],
                                "Content-Type": item["contentType"],
                            },
                        ),
                    )
                )
            self.log("Batch", 200, ",".join(r["clientRef"] for r in rows))
            return {"files": rows[::-1]}
        outcome = path.split("/")[-1]
        check(
            method == "PATCH"
            and outcome in ("completed", "failed")
            and path == f"api/jobs/{self.job}/{outcome}",
            "Unexpected callback",
        )
        check(self.replays.setdefault(self.job, body) == body, "Callback changed on replay")
        return self.callback(outcome, payload)

    def callback(self, outcome, payload):
        case = self.case
        action = "PATCH " + outcome
        n = self.count[action]
        self.report["callbacks"].append(payload)

        def reply(status, code="", **extra):
            self.log(action, status, code or payload["diagnostics"]["reason"])
            return JSONResponse(dict(errorCode=code, **extra) if code else {}, status)

        if outcome == "completed":
            expected = (
                {"audio": "Audio", "timing": "JSON"}
                if self.audio
                else ({} if case == "F06" else {"text": "Text"})
            )
            check(
                sorted((a["fileId"], a["artifactType"]) for a in payload["artifacts"])
                == sorted(expected.items()),
                "Wrong artifact set",
            )
            if case in ("F10", "F11") and self.audio and n == 1:
                if case == "F10":
                    del self.files["timing"]
                else:
                    self.files["timing"] = self.files["timing"][:-1]
            missing = [
                k
                for k in expected
                if k not in self.files or len(self.files[k]) != self.meta[k]["sizeInBytes"]
            ]
            if missing:
                return reply(422, "FILE_NOT_UPLOADED", fileIds=missing)
            if self.audio:
                if case == "F18":
                    self.files["timing"] = self.files["timing"].replace(b"w000", b"x000", 1)
                try:
                    validate_audio(self.files)
                except ValueError as exc:
                    return reply(422, str(exc))
            elif expected:
                check(self.files["text"].decode().strip() == TEXT, "Text mismatch")
            if not n and case in ("F08", "F09"):
                return reply(500 if case == "F08" else 429, "Retry")
            if case == "F13" and n < 2:
                return reply(503, "Unavailable")
            if case in ("F14", "F15"):
                return reply(409, "JOB_SUPERSEDED" if case == "F14" else "JOB_STATE_CONFLICT")
        self.committed.setdefault(self.job, outcome)
        if case == "F16" and not n:
            return reply(504, "Gateway lost acknowledgement")
        return reply(200)
