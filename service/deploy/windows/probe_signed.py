"""Check that signed requests reach the engine intact: none of three may get a 401.

    python probe_signed.py --base https://host:port --ca-file cert.pem
        [--secret-env BACKEND_TO_AI_SECRET | --secret-file <path> | --host-config <host.toml>]

The secret is the Backend's signing secret (`BACKEND_TO_AI_SECRET`). It is read from the
environment variable named by `--secret-env` (that variable by default), from the first
line of `--secret-file`, or from `[secrets]` in `--host-config`; never from the command
line, and it is never printed. Exits 0 when
the probe passes, 1 when a request got a 401 or could not be sent.
"""

from __future__ import annotations

import argparse
import os
import ssl
import sys
import time
import tomllib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

try:
    from ai_engine.domain.signature import signature
except ImportError:  # run from the kit folder: add only the engine of the detected layout
    _here = Path(__file__).resolve().parent
    _release = _here.parent / "app" / "service"  # <release>\deploy beside <release>\app
    _checkout = _here.parents[1]  # service\deploy\windows in a checkout
    if (_release / "ai_engine" / "domain" / "signature.py").is_file():
        sys.path.append(str(_release))
    elif (
        _here.parts[-2:] == ("deploy", "windows")
        and (_checkout / "ai_engine" / "domain" / "signature.py").is_file()
    ):
        sys.path.append(str(_checkout))
    else:
        raise SystemExit("probe_signed: the ai_engine package was not found") from None
    from ai_engine.domain.signature import signature

DEFAULT_SECRET_ENV = "BACKEND_TO_AI_SECRET"


@dataclass(frozen=True)
class ProbeResult:
    name: str
    status: int


def _send(
    client: httpx.Client,
    secret: str,
    method: str,
    url: str,
    *,
    params: str | None = None,
    body: bytes = b"",
) -> int:
    """Sign exactly the path and query httpx will put on the wire, then send."""
    request = client.build_request(
        method,
        url + (f"?{params}" if params else ""),
        content=body,
        headers={"Content-Type": "application/json"} if body else None,
    )
    timestamp = str(int(time.time()))
    request.headers["X-Timestamp"] = timestamp
    request.headers["X-Signature"] = signature(
        secret, method, request.url.raw_path, timestamp, body
    )
    return client.send(request).status_code


def probe(client: httpx.Client, secret: str) -> list[ProbeResult]:
    """Three signed requests: an invalid job, and history with a plain and an encoded query."""
    history = f"/api/jobs/{uuid.uuid4()}/history"
    requests = [
        ("POST /api/jobs (invalid body)", "POST", "/api/jobs", None, b"{}"),
        ("GET history ?after=0", "GET", history, "after=0&limit=5", b""),
        ("GET history ?after=%30", "GET", history, "after=%30&limit=5", b""),
    ]
    return [
        ProbeResult(name, _send(client, secret, method, url, params=params, body=body))
        for name, method, url, params, body in requests
    ]


def passed(results: Sequence[ProbeResult]) -> bool:
    return all(result.status != 401 for result in results)


def _secret(args: argparse.Namespace) -> str:
    if args.host_config is not None:
        # utf-8-sig: Notepad on Windows Server 2019 writes a byte-order mark
        data = tomllib.loads(args.host_config.read_text(encoding="utf-8-sig"))
        table = data.get("secrets", {})
        value = table.get(DEFAULT_SECRET_ENV, "") if isinstance(table, dict) else ""
        secret = value.strip() if isinstance(value, str) else ""
        if not secret:
            raise ValueError(f"no {DEFAULT_SECRET_ENV} in [secrets] of {args.host_config}")
        return secret
    if args.secret_file is not None:
        lines = args.secret_file.read_text(encoding="utf-8-sig").splitlines()
        secret = lines[0].strip() if lines else ""
    else:
        secret = os.environ.get(args.secret_env, "").strip()
    if not secret:
        source = args.secret_file or f"${args.secret_env}"
        raise ValueError(f"no signing secret in {source}")
    return secret


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe the engine with signed requests.")
    parser.add_argument("--base", required=True, help="https://host:port")
    parser.add_argument("--ca-file", type=Path, help="the engine's cert.pem")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--secret-env", default=DEFAULT_SECRET_ENV, help="variable holding it")
    source.add_argument("--secret-file", type=Path, help="file holding it on its first line")
    source.add_argument("--host-config", type=Path, help="host.toml holding it in [secrets]")
    args = parser.parse_args(argv)
    try:
        secret = _secret(args)
        verify = ssl.create_default_context(cafile=args.ca_file) if args.ca_file else True
        with httpx.Client(base_url=args.base, verify=verify, timeout=30, trust_env=False) as client:
            results = probe(client, secret)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"probe_signed: {exc}", file=sys.stderr)
        return 1
    for result in results:
        print(f"{result.status} {result.name}")
    ok = passed(results)
    print("probe passed" if ok else "probe FAILED: a signed request got 401")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
