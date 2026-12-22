"""Extract only typed provider status codes. Raw SDK messages can include user data."""

import httpx

from ai_engine.domain.errors import FailureContext


def provider_failure(exc: Exception) -> FailureContext | None:
    status = next(
        (
            int(value)
            for value in (
                getattr(exc, "status_code", None),
                getattr(exc, "code", None),
                getattr(getattr(exc, "response", None), "status_code", None),
            )
            if isinstance(value, int) and 400 <= value <= 599
        ),
        None,
    )
    if status == 429:
        return FailureContext("PROVIDER_RATE_LIMITED", status)
    if status in (408, 504) or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return FailureContext("PROVIDER_TIMEOUT", status)
    return FailureContext("PROVIDER_ERROR", status) if status else None
