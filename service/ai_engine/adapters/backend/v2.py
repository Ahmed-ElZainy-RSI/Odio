"""V2 backend calls. Only API requests carry HMAC headers."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from uuid import UUID

import httpx

from ai_engine.adapters.http.retry import RetryExhausted, RetryPolicy, send_with_retry
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import ArtifactType, CallbackKind
from ai_engine.domain.errors import (
    CallbackFailedError,
    ErrorCode,
    SourceUnavailableError,
    UploadFailedError,
)
from ai_engine.domain.job import ArtifactDescriptor
from ai_engine.domain.signature import signature


class BackendV2:
    def __init__(
        self,
        base_url: str,
        client: httpx.AsyncClient,
        secret: str,
        scratch: Path,
        policy: RetryPolicy,
    ):
        self.base = base_url.rstrip("/")
        self.client = client
        self.secret = secret
        self.spool = scratch / "pending-v2"
        self.policy = policy

    async def _api(
        self, method: str, path: str, code: ErrorCode, body: dict | None = None
    ) -> httpx.Response:
        async def attempt() -> httpx.Response:
            req = self.client.build_request(method, self.base + path, json=body)
            ts = str(int(time.time()))
            req.headers["X-Timestamp"] = ts
            req.headers["X-Signature"] = signature(
                self.secret, method, req.url.raw_path, ts, req.content
            )
            return await self.client.send(req, follow_redirects=False)

        return await send_with_retry(
            attempt,
            policy=self.policy,
            operation="backend.v2",
            code=code,
            retry_all_5xx=method == "PATCH",
        )

    async def get_download_url(self, file_id: str) -> str:
        try:
            response = await self._api(
                "GET", f"/api/files/{file_id}/get-download-url", ErrorCode.SOURCE_UNAVAILABLE
            )
            if response.status_code == 200:
                url = response.json()["url"]
                if isinstance(url, str) and url:
                    return url
        except (RetryExhausted, ValueError, KeyError, TypeError) as exc:
            raise SourceUnavailableError("download URL refresh failed") from exc
        raise SourceUnavailableError("no download URL returned")

    async def _put(self, ticket: dict, data: bytes) -> None:
        async def attempt() -> httpx.Response:
            return await self.client.put(
                ticket["url"],
                headers=ticket["requiredHeaders"],
                content=data,
                follow_redirects=False,
            )

        try:
            response = await send_with_retry(
                attempt, policy=self.policy, operation="storage.put", code=ErrorCode.UPLOAD_FAILED
            )
        except RetryExhausted as exc:
            raise UploadFailedError("storage retries exhausted") from exc
        if not response.is_success:
            raise UploadFailedError(f"storage returned {response.status_code}")

    async def upload_batch(
        self, job_id: UUID, descriptors: dict[ArtifactType, ArtifactDescriptor]
    ) -> dict[ArtifactType, str]:
        if not descriptors:
            return {}
        refs = {
            ("timing" if k is ArtifactType.JSON else k.value.lower()): d
            for k, d in descriptors.items()
        }
        body = {
            "jobId": str(job_id),
            "files": [
                {
                    "clientRef": ref,
                    "fileName": d.file_name,
                    "contentType": d.content_type,
                    "sizeInBytes": d.size_in_bytes,
                }
                for ref, d in refs.items()
            ],
        }
        try:
            response = await self._api(
                "POST", "/api/files/initialize-upload/batch", ErrorCode.UPLOAD_FAILED, body
            )
            if response.status_code != 200:
                raise UploadFailedError(f"batch initialization returned {response.status_code}")
            files = response.json()["files"]
            by_ref = {item["clientRef"]: item for item in files}
            if (
                by_ref.keys() != refs.keys()
                or len(files) != len(refs)
                or len({f["fileId"] for f in files}) != len(files)
            ):
                raise UploadFailedError("batch response does not match requested files")
            for item in files:
                if (
                    not isinstance(item["fileId"], str)
                    or not item["fileId"]
                    or not item["upload"]["url"]
                    or not isinstance(item["upload"]["requiredHeaders"], dict)
                ):
                    raise UploadFailedError("invalid upload ticket")
        except (RetryExhausted, ValueError, KeyError, TypeError) as exc:
            raise UploadFailedError("invalid batch upload response") from exc
        # The reconciler can retry after a worker restart. Use only local, known refs as paths.
        directory = self.spool / str(job_id)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        ids = {}
        for ref, d in refs.items():
            item = by_ref[ref]
            (directory / ref).write_bytes(d.payload)
            (directory / (ref + ".json")).write_text(json.dumps(item))
            await self._put(item["upload"], d.payload)
            ids[d.artifact_type] = item["fileId"]
        return ids

    async def send(self, envelope: CallbackEnvelope) -> None:
        if envelope.kind is CallbackKind.METADATA:
            raise CallbackFailedError("metadata is not supported in V2")
        completed = envelope.kind is CallbackKind.PAGE_COMPLETED
        if completed:
            types = tuple(kind for kind, _ in envelope.artifacts)
            allowed = (
                ((), (ArtifactType.TEXT,))
                if envelope.image_input
                else ((ArtifactType.AUDIO, ArtifactType.JSON),)
            )
            if types not in allowed:
                raise CallbackFailedError("unexpected V2 completion artifacts")
        suffix = "completed" if completed else "failed"
        path = f"/api/jobs/{envelope.job_id}/{suffix}"
        directory = self.spool / str(envelope.job_id)

        async def report() -> httpx.Response:
            try:
                return await self._api("PATCH", path, ErrorCode.CALLBACK_FAILED, envelope.body())
            except RetryExhausted as exc:
                raise CallbackFailedError("callback retries exhausted") from exc

        response = await report()
        if completed and response.status_code == 422:
            error = response.json()
            if error.get("errorCode") == "MISSING_ARTIFACTS":
                raise CallbackFailedError("backend rejected completion: MISSING_ARTIFACTS")
            if error.get("errorCode") == "FILE_NOT_UPLOADED":
                missing = set(error["fileIds"])
                if not missing or not missing.issubset({i for _, i in envelope.artifacts}):
                    raise CallbackFailedError("invalid missing file IDs")
                for ref in ("text", "audio", "timing"):
                    ticket = directory / (ref + ".json")
                    if ticket.exists():
                        item = json.loads(ticket.read_text())
                        if item["fileId"] in missing:
                            await self._put(item["upload"], (directory / ref).read_bytes())
                            missing.remove(item["fileId"])
                if missing:
                    raise CallbackFailedError("missing local upload ticket")
                response = await report()
        if response.status_code != 200:
            raise CallbackFailedError(f"V2 callback returned {response.status_code}")
        shutil.rmtree(directory, ignore_errors=True)
