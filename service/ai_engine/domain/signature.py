"""Backend contract v2 signs the raw request, including the encoded query string."""

import hashlib
import hmac
import time


def signature(secret: str, method: str, target: bytes, timestamp: str, body: bytes) -> str:
    message = b"\n".join(
        (method.encode(), target, timestamp.encode(), hashlib.sha256(body).hexdigest().encode())
    )
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def valid(
    secret: str, method: str, target: bytes, timestamp: str, body: bytes, supplied: str
) -> bool:
    if not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 12:
        return False
    if abs(int(time.time()) - int(timestamp)) > 300:
        return False
    return supplied.isascii() and hmac.compare_digest(
        signature(secret, method, target, timestamp, body), supplied
    )
