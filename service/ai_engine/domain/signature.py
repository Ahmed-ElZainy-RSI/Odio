"""Backend contract v2 signs the raw request, including the encoded query string."""

import hashlib
import hmac
import time


def signature(secret: str, method: str, target: bytes, timestamp: str, body: bytes) -> str:
    message = b"\n".join(
        (method.encode(), target, timestamp.encode(), hashlib.sha256(body).hexdigest().encode())
    )
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_error(
    secret: str, method: str, target: bytes, timestamp: str, body: bytes, supplied: str
) -> str | None:
    if not timestamp or not supplied:
        return "Both X-Timestamp and X-Signature are required"
    if not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 12:
        return "X-Timestamp must be Unix seconds"
    if abs(int(time.time()) - int(timestamp)) > 300:
        return "X-Timestamp differs from server time by more than 300 seconds"
    if not supplied.isascii() or not hmac.compare_digest(
        signature(secret, method, target, timestamp, body), supplied
    ):
        return "Signature does not match the request method, target, timestamp and body"
    return None


def valid(
    secret: str, method: str, target: bytes, timestamp: str, body: bytes, supplied: str
) -> bool:
    return signature_error(secret, method, target, timestamp, body, supplied) is None
