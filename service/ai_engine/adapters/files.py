"""Atomic replace and rename that outlast a file briefly held by another process.

On Windows, Defender or the search indexer can open a file the engine has just written,
and ``os.replace``/``os.rename`` then fail with ``PermissionError`` until it lets go.
On Linux neither call is blocked by an open handle, so the first attempt is the only one.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable

StrPath = str | os.PathLike[str]


def replace_with_retry(
    src: StrPath, dst: StrPath, *, attempts: int = 10, delay_seconds: float = 0.05
) -> None:
    """``os.replace``, retried on ``PermissionError``."""
    _retry(os.replace, src, dst, attempts, delay_seconds)


def rename_with_retry(
    src: StrPath, dst: StrPath, *, attempts: int = 10, delay_seconds: float = 0.05
) -> None:
    """``os.rename``, retried on ``PermissionError``."""
    _retry(os.rename, src, dst, attempts, delay_seconds)


def _retry(
    operation: Callable[[StrPath, StrPath], None],
    src: StrPath,
    dst: StrPath,
    attempts: int,
    delay_seconds: float,
) -> None:
    for _ in range(attempts - 1):
        try:
            operation(src, dst)
            return
        except PermissionError:
            time.sleep(delay_seconds)
    operation(src, dst)  # the last attempt: its error is the caller's
