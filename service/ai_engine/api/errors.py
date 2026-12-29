"""Exception handlers producing the single error envelope."""

from __future__ import annotations

import math

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.responses import Response

from ai_engine.domain.errors import AiEngineError, ErrorCode
from ai_engine.observability.context import current_context
from ai_engine.observability.logging import get_logger

log = get_logger(__name__)


def _envelope(
    code: ErrorCode, message: str, details: dict | None = None, request_id: str | None = None
) -> dict:
    return {
        "error": {
            "code": code.value,
            "message": message,
            "details": details or {},
            "requestId": request_id,
        }
    }


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None) or current_context().get("request_id")


def _failure(
    request: Request, code: ErrorCode, message: str, details: dict | None = None
) -> JSONResponse:
    request_id = _request_id(request)
    content = _envelope(code, message, details, request_id)
    headers = {}
    if request.app.state.settings.backend_contract_v2 and request.url.path.startswith("/api/"):
        request.state.result_code = code.value
        stage = {
            ErrorCode.AUTHENTICATION_ERROR: "authenticate",
            ErrorCode.VALIDATION_ERROR: "validate",
        }.get(
            code,
            "history"
            if request.url.path.endswith("/history")
            else "costs"
            if request.url.path.endswith("/costs")
            else "enqueue",
        )
        reason = message
        if details and details.get("fields"):
            field = details["fields"][0]
            location = ".".join(field["loc"])
            reason = f"{location}: {field['msg']}"[:512]
        content.update(code=code.value, stage=stage, reason=reason, requestId=request_id)
        if request.app.state.settings.backend_v2_diagnostics:
            content.update(
                retryable=code.retryable,
                recommendedAction="RETRY_REQUEST" if code.retryable else "CHECK_REQUEST",
            )
        if request_id:
            headers["X-Request-ID"] = request_id
    return JSONResponse(status_code=code.http_status, content=content, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def _routing_error(request: Request, exc: HTTPException) -> Response:
        if not request.app.state.settings.backend_contract_v2 or not request.url.path.startswith(
            "/api/"
        ):
            return await http_exception_handler(request, exc)
        code, reason = {
            404: ("NOT_FOUND", "Unknown AI API endpoint. Use POST /api/jobs."),
            405: ("METHOD_NOT_ALLOWED", "Use POST for submission or GET for job history."),
        }.get(exc.status_code, ("REQUEST_ERROR", "The AI API could not handle this request."))
        rid = _request_id(request)
        advice = {}
        if request.app.state.settings.backend_v2_diagnostics:
            advice = {"retryable": False, "recommendedAction": "CHECK_REQUEST"}
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "code": code,
                "stage": "route",
                **advice,
                "reason": reason,
                "requestId": rid,
                "error": {"code": code, "message": reason, "details": {}, "requestId": rid},
            },
        )

    @app.exception_handler(AiEngineError)
    async def _domain_error(request: Request, exc: AiEngineError) -> JSONResponse:
        code = exc.reason.code
        log.warning(
            "request.failed",
            error_code=code.value,
            detail=exc.reason.detail,
            path=request.url.path,
        )
        response = _failure(request, code, exc.reason.detail or code.safe_message)
        retry_after = getattr(exc, "retry_after_seconds", 0)
        if retry_after > 0:
            response.headers["Retry-After"] = str(math.ceil(retry_after))
        return response

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Surface which field failed, without echoing the submitted value back -- the body
        # can contain a presigned URL.
        details = {
            "fields": [
                {
                    "loc": [str(part) for part in error.get("loc", [])],
                    "msg": error.get("msg", ""),
                }
                for error in exc.errors()
            ][:10]
        }
        code = ErrorCode.VALIDATION_ERROR
        log.warning("request.invalid", path=request.url.path, field_count=len(exc.errors()))
        return _failure(request, code, code.safe_message, details)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        code = ErrorCode.INTERNAL_ERROR
        # The stack trace goes to our logs, keyed by request id -- never to the caller.
        log.error(
            "request.unhandled",
            path=request.url.path,
            exc_type=type(exc).__name__,
            exc_info=exc,
        )
        return _failure(request, code, code.safe_message)
