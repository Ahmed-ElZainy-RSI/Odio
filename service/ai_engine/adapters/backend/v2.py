"""V2 backend calls. Only API requests carry HMAC headers."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from uuid import UUID, uuid4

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
from ai_engine.observability import history
from ai_engine.observability.context import current_context
from ai_engine.observability.logging import get_logger

log = get_logger(__name__)


def _response_reason(response: httpx.Response, stage: str) -> str:
    # Only use known error codes. Arbitrary upstream messages may contain credentials.
    if response.status_code == 422:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("errorCode") == "FILE_NOT_UPLOADED":
                return "FILE_NOT_UPLOADED: storage is missing a file or its size differs"
            if payload.get("errorCode") == "MISSING_ARTIFACTS":
                return "MISSING_ARTIFACTS: required artifacts are absent"
    if response.status_code == 200:
        return {
            "refresh_download": "Backend answered the download URL request",
            "initialize_upload": "Backend answered the upload ticket request",
            "completed": "Backend acknowledged the completed job",
            "failed": "Backend acknowledged the failure report",
        }[stage]
    if response.status_code >= 500:
        return "Backend server error"
    return {
        401: "Backend rejected authentication",
        403: "Backend denied access",
        404: "Backend resource not found",
        422: "Backend rejected the payload",
        429: "Backend rate limit reached",
    }.get(response.status_code, "Unexpected backend status")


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
        self,
        method: str,
        path: str,
        code: ErrorCode,
        body: dict | None = None,
        *,
        stage: str,
        reason: str,
        job_id: str | None = None,
    ) -> httpx.Response:
        attempts = 0

        async def attempt() -> httpx.Response:
            nonlocal attempts
            attempts += 1
            request_id = uuid4().hex
            req = self.client.build_request(method, self.base + path, json=body)
            req.headers["X-Request-ID"] = request_id
            req.headers["X-AI-Stage"] = stage
            req.headers["X-AI-Reason"] = reason
            job = job_id or current_context().get("job_id")
            if job:
                req.headers["X-AI-Job-ID"] = job
            ts = str(int(time.time()))
            req.headers["X-Timestamp"] = ts
            req.headers["X-Signature"] = signature(
                self.secret, method, req.url.raw_path, ts, req.content
            )
            fields = dict(
                stage=stage, request_id=request_id, job_id=job, attempt=attempts, action=reason
            )
            start = time.monotonic()
            try:
                response = await self.client.send(req, follow_redirects=False)
            except httpx.HTTPError as exc:
                await history.record(
                    stage,
                    "failed",
                    type(exc).__name__,
                    start,
                    attempt=attempts,
                    request_id=request_id,
                    code=type(exc).__name__,
                )
                log.warning("backend.exchange", **fields, status=None, reason=type(exc).__name__)
                raise
            result = _response_reason(response, stage)
            await history.record(
                stage,
                "succeeded" if response.status_code == 200 else "failed",
                f"{reason} {result}",
                start,
                http_status=response.status_code,
                request_id=request_id,
                attempt=attempts,
            )
            record = log.info if response.status_code == 200 else log.warning
            record(
                "backend.exchange",
                **fields,
                status=response.status_code,
                reason=result,
            )
            return response

        return await send_with_retry(
            attempt,
            policy=self.policy,
            operation=f"backend.v2.{stage}",
            code=code,
            retry_all_5xx=method == "PATCH",
        )

    async def get_download_url(self, file_id: str) -> str:
        try:
            response = await self._api(
                "GET",
                f"/api/files/{file_id}/get-download-url",
                ErrorCode.SOURCE_UNAVAILABLE,
                stage="refresh_download",
                reason="Storage rejected the source URL. Requesting a fresh URL.",
            )
            if response.status_code == 200:
                url = response.json()["url"]
                if isinstance(url, str) and url:
                    return url
        except RetryExhausted as exc:
            raise SourceUnavailableError(
                f"Download URL refresh failed after {exc.attempts} attempts ({exc.last_error})"
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceUnavailableError(
                "Download URL refresh returned HTTP 200 without a valid url"
            ) from exc
        raise SourceUnavailableError(
            f"Download URL refresh returned HTTP {response.status_code} without a usable url"
        )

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
            raise UploadFailedError(
                f"Storage PUT failed after {exc.attempts} attempts ({exc.last_error})"
            ) from exc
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
                "POST",
                "/api/files/initialize-upload/batch",
                ErrorCode.UPLOAD_FAILED,
                body,
                stage="initialize_upload",
                job_id=str(job_id),
                reason="OCR produced text for upload."
                if ArtifactType.TEXT in descriptors
                else "Narration and word timing are ready for upload.",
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
        except RetryExhausted as exc:
            raise UploadFailedError(
                f"Batch initialization failed after {exc.attempts} attempts ({exc.last_error})"
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise UploadFailedError("invalid batch upload response") from exc
        # The reconciler can retry after a worker restart. Use only local, known refs as paths.
        directory = self.spool / str(job_id)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        ids = {}
        for ref, d in refs.items():
            item = by_ref[ref]
            (directory / ref).write_bytes(d.payload)
            (directory / (ref + ".json")).write_text(json.dumps(item))
            async with history.stage(f"upload_{ref}", f"Uploaded {ref} artifact."):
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

        if not completed:
            assert envelope.reason is not None
            reason = f"{envelope.reason.code.value}: {envelope.reason.code.safe_message}"
        elif not envelope.artifacts:
            reason = "OCR succeeded with no text. Skip audio generation."
        elif envelope.image_input:
            reason = "OCR succeeded and the text file was uploaded."
        else:
            reason = "Narration and timing files were uploaded."

        async def report() -> httpx.Response:
            try:
                return await self._api(
                    "PATCH",
                    path,
                    ErrorCode.CALLBACK_FAILED,
                    envelope.body(),
                    stage=suffix,
                    reason=reason,
                    job_id=str(envelope.job_id),
                )
            except RetryExhausted as exc:
                raise CallbackFailedError(
                    f"{suffix} failed after {exc.attempts} attempts ({exc.last_error})"
                ) from exc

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
                            async with history.stage(
                                f"repair_{ref}", f"Re-uploaded {ref} artifact."
                            ):
                                await self._put(item["upload"], (directory / ref).read_bytes())
                            missing.remove(item["fileId"])
                if missing:
                    raise CallbackFailedError("missing local upload ticket")
                reason = (
                    "Re-uploaded the files identified by FILE_NOT_UPLOADED. Retrying completion."
                )
                response = await report()
        if response.status_code != 200:
            raise CallbackFailedError(f"V2 callback returned {response.status_code}")
        shutil.rmtree(directory, ignore_errors=True)
