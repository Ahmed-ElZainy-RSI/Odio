"""Retrying replace/rename: Windows scanners and indexers hold files open for a moment."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from ai_engine.adapters.files import rename_with_retry, replace_with_retry


def _pair(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    return src, dst


def test_replace_retries_a_transient_sharing_violation(tmp_path, monkeypatch):
    src, dst = _pair(tmp_path)
    real, calls = os.replace, 0

    def flaky(a, b):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError("sharing violation")
        real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    replace_with_retry(src, dst)

    assert dst.read_bytes() == b"new" and calls == 3


def test_replace_gives_up_after_the_last_attempt(tmp_path, monkeypatch):
    calls = 0

    def locked(a, b):
        nonlocal calls
        calls += 1
        raise PermissionError(f"attempt {calls}")

    monkeypatch.setattr(os, "replace", locked)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with pytest.raises(PermissionError, match="attempt 10"):
        replace_with_retry(tmp_path / "src", tmp_path / "dst")

    assert calls == 10


def test_replace_does_not_retry_other_errors(tmp_path, monkeypatch):
    real, calls = os.replace, 0

    def counting(a, b):
        nonlocal calls
        calls += 1
        real(a, b)

    monkeypatch.setattr(os, "replace", counting)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with pytest.raises(FileNotFoundError):
        replace_with_retry(tmp_path / "missing", tmp_path / "dst")

    assert calls == 1


def test_rename_retries_a_transient_sharing_violation(tmp_path, monkeypatch):
    src, dst = tmp_path / "preparing", tmp_path / "published"
    src.mkdir()
    real, calls = os.rename, 0

    def flaky(a, b):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("sharing violation")
        real(a, b)

    monkeypatch.setattr(os, "rename", flaky)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    rename_with_retry(src, dst)

    assert dst.is_dir() and calls == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_replace_waits_for_a_reader_to_close(tmp_path):
    src, dst = _pair(tmp_path)
    # Python's open() does not share delete access on Windows.
    reader = dst.open("rb")
    closer = threading.Timer(0.15, reader.close)
    closer.start()
    try:
        replace_with_retry(src, dst)
    finally:
        closer.join()

    assert dst.read_bytes() == b"new"
