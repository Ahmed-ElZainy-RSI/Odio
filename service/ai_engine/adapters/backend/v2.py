"""V2 backend calls. Only API requests carry HMAC headers."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Awaitable, Callable, Iterator
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid4

import httpx

from ai_engine.adapters.backend.upload_checkpoint import UploadCheckpoint
from ai_engine.adapters.http.retry import (
    RetryExhausted,
    RetryPolicy,
    send_with_retry,
    upload_rejection,
)
from ai_engine.domain.callbacks import CallbackEnvelope
from ai_engine.domain.enums import ArtifactType, CallbackKind
from ai_engine.domain.errors import (
    PROGRAMMING_ERRORS,
    CallbackFailedError,
    CallbackRejected,
    CallbackSuperseded,
    ErrorCode,
    FailureContext,
    MissingArtifactsError,
    SourceUnavailableError,
    UploadFailedError,
)
from ai_engine.domain.job import ArtifactDescriptor
from ai_engine.domain.signature import signature
from ai_engine.observability import history
from ai_engine.observability.context import current_context
from ai_engine.observability.logging import get_logger
from ai_engine.ports.job_store import JobStore, LeaseLost, active_claim

log = get_logger(__name__)


def _error_payload(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _response_reason(response: httpx.Response, stage: str) -> str:
    # Only known codes can enter logs and history.
    if response.status_code == 409:
        code = _error_payload(response).get("errorCode")
        if code == "JOB_SUPERSEDED":
            return "JOB_SUPERSEDED: backend replaced the job"
        if code == "JOB_STATE_CONFLICT":
            return "JOB_STATE_CONFLICT: backend has a conflicting result"
        return "Backend reported an unrecognized conflict"
    if response.status_code == 422:
        code = _error_payload(response).get("errorCode")
        if code == "FILE_NOT_UPLOADED":
            return "FILE_NOT_UPLOADED: storage is missing a file or its size differs"
        if code == "MISSING_ARTIFACTS":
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


def failure_action(code: ErrorCode, cause: object, status: object) -> str:
    """Advice for a terminal job. The engine never resubmits it automatically."""
    if cause in ("OCR_TEXT_LOST", "OCR_FALSE_BLANK_SUSPECTED"):
        return "REVIEW_PAGE"
    if cause == "IMAGE_TOO_LARGE":
        return "RESIZE_IMAGE"
    if cause == "INVALID_IMAGE_FORMAT":
        return "CONVERT_IMAGE"
    if code == ErrorCode.SOURCE_INVALID:
        return "REPLACE_SOURCE"
    if cause in {"UPLOAD_FILE_ID_MISMATCH", "UPLOAD_ACCESS_DENIED"}:
        return "INVESTIGATE"
    if (
        isinstance(status, int)
        and 400 <= status < 500
        and status not in (408, 425, 429)
        and cause != "UPLOAD_URL_EXPIRED"
    ):
        return "INVESTIGATE"
    if code == ErrorCode.INTERNAL_ERROR or not code.retryable:
        return "INVESTIGATE"
    return "RETRY_NEW_JOB"


class _TicketRejected(UploadFailedError):
    """Storage denied the PUT. The URL may have expired."""


class BackendV2:
    def __init__(
        self,
        base_url: str,
        client: httpx.AsyncClient,
        secret: str,
        scratch: Path,
        policy: RetryPolicy,
        store: JobStore | None = None,
        *,
        diagnostics: bool = False,
        upload_renewal: bool = True,
        job_cost: Callable[[UUID], Awaitable[dict]] | None = None,
    ):
        # CALLBACK_INCLUDE_COST: adds the job's `cost` object to completed/failed bodies.
        self.job_cost = job_cost
        self.diagnostics = diagnostics
        self.upload_renewal = upload_renewal
        self.store = store
        self.base = base_url.rstrip("/")
        self.client = client
        self.secret = secret
        self.scratch = scratch
        self.spool = scratch / "pending-v2"
        self._scan: Iterator[UUID] | None = None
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
            if method == "POST":
                await self._check_claim()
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
                f"Download URL refresh failed after {exc.attempts} attempts ({exc.last_error})",
                context=exc.context("refresh_download", self.policy),
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceUnavailableError(
                "Download URL refresh returned HTTP 200 without a valid url"
            ) from exc
        raise SourceUnavailableError(
            f"Download URL refresh returned HTTP {response.status_code} without a usable url",
            context=FailureContext(status=response.status_code, stage="refresh_download"),
        )

    async def _put(self, ticket: dict, data: bytes) -> None:
        async def attempt() -> httpx.Response:
            await self._check_claim()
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
                f"Storage PUT failed after {exc.attempts} attempts ({exc.last_error})",
                context=exc.context("storage.put", self.policy),
            ) from exc
        if cause := upload_rejection(response):
            raise _TicketRejected(
                f"storage returned {response.status_code}",
                context=FailureContext(cause, response.status_code, "storage.put"),
            )
        if not response.is_success:
            raise UploadFailedError(
                f"storage returned {response.status_code}",
                context=FailureContext(status=response.status_code, stage="storage.put"),
            )

    async def _upload_ref(
        self,
        job_id: UUID,
        checkpoint: UploadCheckpoint,
        tickets: dict,
        done: set[str],
        ref: str,
        descriptor: ArtifactDescriptor,
    ) -> None:
        try:
            await self._put(tickets[ref]["upload"], descriptor.payload)
            return
        except _TicketRejected:
            if not self.upload_renewal:
                raise
        # One renewal per operation. Never substitute a different file in a recorded callback.
        async with history.stage(f"renew_{ref}", f"Renewed {ref} upload ticket."):
            fresh = (await self._initialize(job_id, {ref: descriptor}, renewal=True))[ref]
            if fresh["fileId"] != tickets[ref]["fileId"]:
                raise UploadFailedError(
                    "renewal changed fileId",
                    context=FailureContext("UPLOAD_FILE_ID_MISMATCH", 200, "initialize_upload"),
                )
            await self._check_claim()
            tickets[ref] = fresh
            checkpoint.save(tickets, done)
        await self._put(fresh["upload"], descriptor.payload)

    async def upload_batch(
        self, job_id: UUID, descriptors: dict[ArtifactType, ArtifactDescriptor]
    ) -> dict[ArtifactType, str]:
        await self._check_claim()
        refs = {
            ("timing" if k is ArtifactType.JSON else k.value.lower()): d
            for k, d in descriptors.items()
        }
        checkpoint = UploadCheckpoint(self.spool, job_id)
        await asyncio.to_thread(checkpoint.prepare, refs)
        return await self._continue_upload(job_id, checkpoint, refs)

    async def _check_claim(self) -> None:
        claim = active_claim.get()
        if claim and self.store and not await self.store.renew_job(claim):
            raise LeaseLost(str(claim.job_id))

    async def resume_upload(self, job_id: UUID, *, audio: bool) -> dict[ArtifactType, str] | None:
        checkpoint = UploadCheckpoint(self.spool, job_id)
        if not checkpoint.directory.exists():
            return None
        refs = await asyncio.to_thread(checkpoint.load)
        if audio != ("audio" in refs):
            raise UploadFailedError("checkpoint does not match job type")
        return await self._continue_upload(job_id, checkpoint, refs)

    async def _continue_upload(
        self, job_id: UUID, checkpoint: UploadCheckpoint, refs: dict[str, ArtifactDescriptor]
    ) -> dict[ArtifactType, str]:
        if not refs:
            return {}
        await self._check_claim()
        if checkpoint.progress.exists():
            tickets, done = checkpoint.read()
            if tickets.keys() != refs.keys():
                raise UploadFailedError("saved tickets do not match artifacts")
        else:
            tickets = await self._initialize(job_id, refs)
            await self._check_claim()
            done = set()
            checkpoint.save(tickets, done)
        ids = {}
        for ref, d in refs.items():
            item = tickets[ref]
            if ref not in done:
                async with history.stage(f"upload_{ref}", f"Uploaded {ref} artifact."):
                    await self._upload_ref(job_id, checkpoint, tickets, done, ref, d)
                await self._check_claim()
                done.add(ref)
                checkpoint.save(tickets, done)
            ids[d.artifact_type] = item["fileId"]
        return ids

    async def _initialize(
        self, job_id: UUID, refs: dict[str, ArtifactDescriptor], *, renewal: bool = False
    ) -> dict:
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
                reason="Storage rejected the PUT. Requesting a replacement upload ticket."
                if renewal
                else "OCR produced text for upload."
                if "text" in refs
                else "Narration and word timing are ready for upload.",
            )
            if response.status_code != 200:
                raise UploadFailedError(
                    f"batch initialization returned {response.status_code}",
                    context=FailureContext(status=response.status_code, stage="initialize_upload"),
                )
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
                f"Batch initialization failed after {exc.attempts} attempts ({exc.last_error})",
                context=exc.context("initialize_upload", self.policy),
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise UploadFailedError("invalid batch upload response") from exc
        return by_ref

    def _remove_files(self, job_id: UUID) -> None:
        # Only the two engine-owned UUID directories. Never touch backend storage.
        for root in (self.spool, self.scratch):
            directory = root / str(job_id)
            try:
                if root.is_symlink() or directory.is_symlink():
                    log.warning("outbox.cleanup_skipped_symlink", job_id=str(job_id))
                    continue
                if root == self.spool:
                    shutil.rmtree(directory)
                    continue
                # Remove only the source and markers created by the image/audio workers.
                if not directory.is_dir():
                    continue
                (directory / "source.bin").unlink(missing_ok=True)
                for part in directory.glob("source.*.part"):
                    tag = part.name.split(".")[1]
                    if len(tag) == 32 and all(c in "0123456789abcdef" for c in tag):
                        part.unlink(missing_ok=True)
                page = directory / "p001"
                if not page.is_symlink() and page.is_dir():
                    (page / "blank-verification.started").unlink(missing_ok=True)
                    if not any(page.iterdir()):
                        page.rmdir()
                if not any(directory.iterdir()):
                    directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("outbox.cleanup_failed", job_id=str(job_id), error=type(exc).__name__)

    async def release_local_files(self, job_id: UUID) -> None:
        """Called only after durable acknowledgement or explicit supersession."""
        try:
            if self.store is not None and job_id not in await self.store.closed_jobs({job_id}):
                return
            await asyncio.to_thread(self._remove_files, job_id)
        except Exception as exc:
            # Reconciliation retries cleanup. Never replay a persisted delivery for cleanup.
            log.warning("outbox.cleanup_deferred", job_id=str(job_id), error=type(exc).__name__)

    async def discard_local_files(self, job_id: UUID) -> None:
        """For a job the store has forgotten, which ``release_local_files`` cannot check."""
        try:
            await asyncio.to_thread(self._remove_files, job_id)
        except Exception as exc:
            log.warning("outbox.cleanup_failed", job_id=str(job_id), error=type(exc).__name__)

    def _local_jobs(self) -> Iterator[UUID]:
        for root in (self.scratch, self.spool):
            if not root.is_dir() or root.is_symlink():
                continue
            for entry in root.iterdir():
                try:
                    key = UUID(entry.name)
                except ValueError:
                    continue
                if str(key) == entry.name and not entry.is_symlink() and entry.is_dir():
                    yield key

    async def reconcile_local_files(self) -> None:
        """Retry interrupted cleanup in batches without inferring expiry from file age."""
        if self.store is None:
            return
        if self._scan is None:
            self._scan = self._local_jobs()
        batch = await asyncio.to_thread(list, islice(self._scan, 100))
        if len(batch) < 100:
            self._scan = None
        for key in await self.store.closed_jobs(set(batch)):
            await asyncio.to_thread(self._remove_files, key)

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

        body = envelope.body()
        if self.job_cost is not None:
            try:
                body["cost"] = await self.job_cost(envelope.job_id)
            except PROGRAMMING_ERRORS:
                raise
            except Exception as exc:
                # The callback matters more than its cost: send it without one.
                log.warning("callback.cost_unavailable", error=type(exc).__name__)
        if self.diagnostics:
            details: dict[str, str | int | dict] = {
                "stage": suffix,
                "reason": reason,
                "historyPath": f"/api/jobs/{envelope.job_id}/history",
            }
            details.update(envelope.measurements or {})
            if completed:
                details["code"] = (
                    "EMPTY_PAGE"
                    if not envelope.artifacts
                    else "OCR_COMPLETED"
                    if envelope.image_input
                    else "AUDIO_COMPLETED"
                )
                details["recommendedAction"] = "SKIP_AUDIO" if not envelope.artifacts else "NONE"
                checks = details.get("ocrChecks")
                if isinstance(checks, dict):
                    if checks.get("blankCheck") == "OCR_RECOVERED":
                        details["code"] = "OCR_RECOVERED"
                        details["reason"] = (
                            "Secondary OCR recovered text and the file was uploaded."
                        )
                    if checks.get("ocrWarnings"):
                        details["warningCode"] = "OCR_UNCERTAIN"
                        details["recommendedAction"] = "REVIEW_PAGE"
                if envelope.image_input and envelope.artifacts and details.get("reviewCount"):
                    details["warningCode"] = "OCR_UNCERTAIN"
                    details["recommendedAction"] = "REVIEW_PAGE"
                    details["reason"] = "OCR text uploaded. The verifier flagged words for review."
            else:
                assert envelope.reason is not None
                details["code"] = envelope.reason.code.value
                details["reason"] = body["reason"]
                if envelope.reason.context:
                    details.update(envelope.reason.context.fields())
                action = failure_action(
                    envelope.reason.code,
                    details.get("causeCode"),
                    details.get("upstreamHttpStatus"),
                )
                details["recommendedAction"] = action
                details["retryable"] = action == "RETRY_NEW_JOB"
            body["diagnostics"] = details

        async def report() -> httpx.Response:
            try:
                result = await self._api(
                    "PATCH",
                    path,
                    ErrorCode.CALLBACK_FAILED,
                    body,
                    stage=suffix,
                    reason=reason,
                    job_id=str(envelope.job_id),
                )
            except RetryExhausted as exc:
                raise CallbackFailedError(
                    f"{suffix} failed after {exc.attempts} attempts ({exc.last_error})"
                ) from exc

            status = result.status_code
            if status == 200:
                return result
            code = _error_payload(result).get("errorCode") if status in (409, 422) else None
            if status == 409 and code == "JOB_SUPERSEDED":
                raise CallbackSuperseded("Backend superseded this job")
            if status == 422 and completed:
                if code == "MISSING_ARTIFACTS":
                    raise MissingArtifactsError("backend rejected completion: MISSING_ARTIFACTS")
                if code == "FILE_NOT_UPLOADED":
                    return result
            if 400 <= status < 500 and status not in (408, 425, 429):
                rejection = (
                    "JOB_STATE_CONFLICT"
                    if status == 409 and code == "JOB_STATE_CONFLICT"
                    else f"HTTP_{status}"
                )
                raise CallbackRejected(_response_reason(result, suffix), rejection=rejection)
            raise CallbackFailedError(f"V2 callback returned {status}")

        response = await report()
        if response.status_code == 422:
            ids = _error_payload(response).get("fileIds")
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(i, str) and i for i in ids)
                or not set(ids).issubset({i for _, i in envelope.artifacts})
            ):
                raise CallbackRejected(
                    "Invalid missing file IDs", rejection="INVALID_MISSING_FILE_IDS"
                )
            missing = set(ids)
            checkpoint = UploadCheckpoint(self.spool, envelope.job_id)
            if checkpoint.progress.exists():
                tickets, done = checkpoint.read()
                payloads = await asyncio.to_thread(checkpoint.load)
            else:
                # Already-enqueued callbacks from the previous release have per-file tickets.
                tickets = {
                    ref: json.loads((directory / (ref + ".json")).read_bytes())
                    for ref in ("text", "audio", "timing")
                    if (directory / (ref + ".json")).exists()
                }
                payloads = None
            for ref in ("text", "audio", "timing"):
                item = tickets.get(ref)
                if item and item["fileId"] in missing:
                    async with history.stage(f"repair_{ref}", f"Re-uploaded {ref} artifact."):
                        if payloads is None:
                            await self._put(item["upload"], (directory / ref).read_bytes())
                        else:
                            await self._upload_ref(
                                envelope.job_id, checkpoint, tickets, done, ref, payloads[ref]
                            )
                    missing.remove(item["fileId"])
            if missing:
                raise CallbackRejected(
                    "Missing local upload ticket", rejection="MISSING_UPLOAD_TICKET"
                )
            reason = "Re-uploaded the files identified by FILE_NOT_UPLOADED. Retrying completion."
            response = await report()
        if response.status_code != 200:
            raise CallbackFailedError(f"V2 callback returned {response.status_code}")
