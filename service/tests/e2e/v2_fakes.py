"""Fakes for Backend V2: request signing, an OCR engine, and storage plus Backend over HTTP.

``FakeBackend`` is an ``httpx.MockTransport`` handler. With no arguments it serves any number
of jobs and accepts everything. ``case`` (with ``job_id``) selects one of the scenarios of
``test_backend_v2``, with its injected faults and stricter assertions.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import time
from uuid import UUID

import httpx
from PIL import Image

from ai_engine.artifacts.tokenizer import tokenize
from tests.e2e.test_job_a_end_to_end import BACKEND
from tests.e2e.test_job_b_end_to_end import ARABIC_TEXT


def headers(secret, method, path, body, age=0):
    timestamp = str(int(time.time()) - age)
    message = f"{method}\n{path}\n{timestamp}\n{hashlib.sha256(body).hexdigest()}"
    return {
        "X-Timestamp": timestamp,
        "X-Signature": hmac.digest(secret, message.encode(), "sha256").hex(),
        "Content-Type": "application/json",
    }


class Ocr:
    """Returns the same text for every image."""

    def __init__(self, text: str = ARABIC_TEXT) -> None:
        self.text = text
        self.calls: list[int] = []

    def extract_page(self, *, page_image, pdf_path, page_number):
        assert pdf_path is None and page_image.startswith(b"\x89PNG")
        self.calls.append(page_number)
        return tokenize(self.text, 1), None


class FakeBackend:
    def __init__(
        self,
        *,
        job_id: UUID | None = None,
        case: str | None = None,
        extensions: bool = False,
    ) -> None:
        self.job_id = job_id
        self.case = case
        self.extensions = extensions
        self.puts: list[tuple[str, bytes]] = []
        self.batches: list[dict] = []
        self.batch_requests: list[bytes] = []
        self.reports: list[dict] = []
        self.signed_reports: list[bytes] = []
        #: every terminal PATCH received, as (jobId, "completed" | "failed", body)
        self.patches: list[tuple[str, str, dict]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        target = req.url.path
        assert "authorization" not in req.headers
        if target in ("/source", "/fresh") or req.method == "PUT":
            return self._storage(req, target)
        return self._backend(req, target)

    def _storage(self, req: httpx.Request, target: str) -> httpx.Response:
        case = self.case
        assert not any(h.startswith("x-ai-") for h in req.headers)
        assert "x-signature" not in req.headers and "x-timestamp" not in req.headers
        if req.method == "PUT":
            ref = target[1:]
            assert req.headers["x-ticket"] == ref
            assert int(req.headers["Content-Length"]) == len(req.content)
            assert any(
                f["clientRef"] == ref
                and f["sizeInBytes"] == len(req.content)
                and f["contentType"] == req.headers["Content-Type"]
                for batch in self.batches
                for f in batch["files"]
            )
            self.puts.append((target, req.content))
            if (
                self.extensions
                and len(self.batches) == 1
                and (target == "/text" or (self.reports and target == "/timing"))
            ):
                return httpx.Response(403)
            if case is not None and len(self.batches) > 1:
                assert req.headers["x-renewed"] == "yes"
                assert req.url.query == b"fresh"
            return httpx.Response(200)
        if case is not None and target == "/source":
            return httpx.Response(403)
        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(buf, "PNG")
        return httpx.Response(
            200,
            content=ARABIC_TEXT.encode()
            if case == "audio"
            else b"bad"
            if case == "invalid"
            else buf.getvalue(),
        )

    def _backend(self, req: httpx.Request, target: str) -> httpx.Response:
        case, extensions = self.case, self.extensions
        audio = case == "audio"
        job_id = req.headers["x-ai-job-id"]
        assert self.job_id is None or job_id == str(self.job_id)
        assert req.headers["x-request-id"] and req.headers["x-ai-reason"]
        assert req.headers["x-ai-stage"] == {
            "get-download-url": "refresh_download",
            "batch": "initialize_upload",
        }.get(target.split("/")[-1], target.split("/")[-1])
        if target.endswith("/completed") and case == "empty":
            assert "Skip audio" in req.headers["x-ai-reason"]
        if target.endswith("/completed") and audio and self.reports:
            assert "Re-uploaded" in req.headers["x-ai-reason"]
        ts = req.headers["x-timestamp"]
        msg = f"{req.method}\n{target}\n{ts}\n{hashlib.sha256(req.content).hexdigest()}"
        assert req.headers["x-signature"] == hmac.digest(b"out", msg.encode(), "sha256").hex()
        if target == "/api/files/source/get-download-url":
            assert req.method == "GET" and req.content == b""
            return httpx.Response(200, json={"url": BACKEND + "/fresh"})
        body = json.loads(req.content)
        if target == "/api/files/initialize-upload/batch":
            return self._batch(req, body, job_id)
        assert req.method == "PATCH"
        suffix = target.rsplit("/", 1)[-1]
        assert target == f"/api/jobs/{job_id}/{suffix}" and suffix in ("completed", "failed")
        if case is not None:
            assert suffix == ("failed" if case == "invalid" else "completed")
        self.signed_reports.append(req.content)
        if extensions:
            self._check_diagnostics(body, job_id)
        self.reports.append(body)
        self.patches.append((job_id, suffix, body))
        if audio and len(self.reports) == 1:
            return httpx.Response(
                422, json={"errorCode": "FILE_NOT_UPLOADED", "fileIds": ["timing"]}
            )
        if case == "text" and len(self.reports) <= 2:
            return httpx.Response(503 if len(self.reports) == 1 else 599)
        return httpx.Response(200)

    def _batch(self, req: httpx.Request, body: dict, job_id: str) -> httpx.Response:
        audio = self.case == "audio"
        assert req.method == "POST" and set(body) == {"jobId", "files"}
        assert body["jobId"] == job_id
        self.batch_requests.append(req.content)
        if audio and self.extensions and len(self.batch_requests) == 1:
            raise httpx.ReadTimeout("Batch response lost", request=req)
        earlier = [b for b in self.batches if b["jobId"] == job_id]
        entries = {f["clientRef"]: f for f in body["files"]}
        if earlier:
            assert self.extensions and len(earlier) == 1
            assert body["files"] == [earlier[0]["files"][-1]]
        elif self.case is not None:
            assert set(entries) == ({"audio", "timing"} if audio else {"text"})
        for ref, entry in entries.items():
            assert set(entry) == {"clientRef", "fileName", "contentType", "sizeInBytes"}
            assert (
                entry["fileName"]
                == {"audio": "audio.wav", "timing": "timing.json", "text": "text.txt"}[ref]
            )
            assert (
                entry["contentType"].split(";")[0]
                == {"audio": "audio/wav", "timing": "application/json", "text": "text/plain"}[ref]
            )
        self.batches.append(body)
        renewed = bool(earlier)
        return httpx.Response(
            200,
            json={
                "files": [
                    {
                        "clientRef": ref,
                        "fileId": ref,
                        "upload": {
                            "url": BACKEND + "/" + ref + ("?fresh" if renewed else ""),
                            "requiredHeaders": {
                                "x-ticket": ref,
                                **({"x-renewed": "yes"} if renewed else {}),
                                "Content-Length": str(entries[ref]["sizeInBytes"]),
                                "Content-Type": entries[ref]["contentType"],
                            },
                        },
                    }
                    for ref in reversed([f["clientRef"] for f in body["files"]])
                ]
            },
        )

    def _check_diagnostics(self, body: dict, job_id: str) -> None:
        case = self.case
        info = body.pop("diagnostics")
        assert info["historyPath"] == f"/api/jobs/{job_id}/history"
        assert (
            info["code"]
            == {
                "invalid": "SOURCE_INVALID",
                "empty": "EMPTY_PAGE",
                "text": "OCR_COMPLETED",
                "audio": "AUDIO_COMPLETED",
            }[case]
        )
        if case in ("text", "empty"):
            assert info["imageQuality"]["warnings"] == ["LOW_RESOLUTION", "LOW_CONTRAST"]
            assert info["imageQuality"]["ocrFormat"] == "PNG"
        else:
            assert "imageQuality" not in info
        assert info["reason"]
        assert info["recommendedAction"] == {
            "invalid": "CONVERT_IMAGE",
            "empty": "SKIP_AUDIO",
        }.get(case, "NONE")
        if case == "invalid":
            assert info["causeCode"] == "INVALID_IMAGE_FORMAT"
        assert info["durationMs"] >= 0 and info["attempt"] == 1
        if case != "invalid":
            assert info["wordCount"] == (0 if case == "empty" else len(ARABIC_TEXT.split()))
        else:
            assert info["stage"] == "ocr"
        if case == "audio":
            assert info["audioDurationMs"] > 0
        if case == "invalid":
            assert info["reason"] == body["reason"] and info["retryable"] is False
