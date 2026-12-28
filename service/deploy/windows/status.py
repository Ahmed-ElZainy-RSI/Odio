"""Health checks for the AI engine's Windows service, as Event Log alerts.

    python status.py --url https://127.0.0.1:<port> --ca-file <tls>\\cert.pem
        --state <root>\\services\\status-last.json --log-dir <root>\\logs\\ai-engine
        --private-bytes N --ram-bytes N --disk-free-bytes N
    python status.py --url https://127.0.0.1:<port> --ca-file <tls>\\cert.pem --wait-ready 60

Behind IIS the engine answers plain HTTP on loopback: `--url http://127.0.0.1:<internal
port>`, no `--ca-file`, and `--cert-days-left N` gives the days left on the IIS site's
certificate (read from the Windows store by Get-AiEngineStatus.ps1).

The first form reads `/ready` and `/metrics` (loopback only), the log lines written since the
last run and the certificate's expiry, prints `{"ready": ..., "alerts": [...]}` and saves the
snapshot to `--state`. Get-AiEngineStatus.ps1 adds Event 1001 (service not running) and
writes the alerts to the Application log. The second form waits until `/ready` answers 200
and exits 0, or exits 1 after the given number of seconds. Nothing here reads a secret.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from prometheus_client.parser import text_string_to_metric_families

GB = 1024**3
MIN_FREE_DISK_BYTES = 10 * GB
MAX_RAM_SHARE = 0.60
CERT_WARN_DAYS = 30
PENDING = "ai_engine_outbox_pending"
PARKED = "ai_engine_outbox_parked"
FORCE_FAILED = 'ai_engine_pages_total{outcome="force_failed"}'
BUDGET = "ai_engine_provider_budget_exhausted_total"
BUSY = 'ai_engine_jobs_accepted_total{outcome="busy"}'
LOG_EVENTS = ("stateless.drained", "stateless.undelivered", "stateless.forced_exit")
LOST = frozenset({"stateless.undelivered", "stateless.forced_exit"})


@dataclass(frozen=True)
class Alert:
    event_id: int
    level: Literal["Error", "Warning"]
    message: str


@dataclass(frozen=True)
class Snapshot:
    ready: bool
    metrics: Mapping[str, float]
    private_bytes: int
    ram_bytes: int
    free_disk_bytes: int
    log_events: Sequence[str] = ()
    cert_days_left: float | None = None
    log_offsets: Mapping[str, int] = field(default_factory=dict)


def parse_metrics(text: str) -> dict[str, float]:
    """Each sample's name, and `name{label="value"}` per label, summed over the rest."""
    metrics: dict[str, float] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.name.endswith("_created"):
                continue
            keys = [sample.name] + [f'{sample.name}{{{k}="{v}"}}' for k, v in sample.labels.items()]
            for key in keys:
                metrics[key] = metrics.get(key, 0.0) + sample.value
    return metrics


def _rose(key: str, now: Snapshot, last: Snapshot | None) -> bool:
    if last is None:
        return False
    current, before = now.metrics.get(key, 0.0), last.metrics.get(key, 0.0)
    # Lower than last time: a restart reset it, so anything above 0 is new.
    return current > 0 if current < before else current > before


def evaluate(now: Snapshot, last: Snapshot | None) -> list[Alert]:
    alerts: list[Alert] = []
    if not now.ready:
        alerts.append(Alert(1002, "Error", "/ready does not answer 200"))
    if now.metrics.get(PENDING, 0) > 0 and last is not None and last.metrics.get(PENDING, 0) > 0:
        alerts.append(Alert(1003, "Error", "callbacks have been pending on two runs in a row"))
    if now.metrics.get(PARKED, 0) > 0:
        alerts.append(Alert(1004, "Error", "callbacks are parked: the Backend did not take them"))
    if _rose(FORCE_FAILED, now, last):
        alerts.append(Alert(1005, "Error", "pages were force-failed since the last run"))
    if _rose(BUDGET, now, last):
        alerts.append(Alert(1006, "Warning", "a provider call budget ran out since the last run"))
    if _rose(BUSY, now, last):
        alerts.append(Alert(1007, "Warning", "the queue was full: jobs were refused as busy"))
    low_disk = now.free_disk_bytes < MIN_FREE_DISK_BYTES
    high_ram = now.ram_bytes > 0 and now.private_bytes > MAX_RAM_SHARE * now.ram_bytes
    if low_disk or high_ram:
        what = "less than 10 GB free on the install drive" if low_disk else ""
        if high_ram:
            what = (what + "; " if what else "") + "the engine uses more than 60% of RAM"
        alerts.append(Alert(1008, "Warning", what))
    lost = sorted({event for event in now.log_events if event in LOST})
    if lost:
        alerts.append(Alert(1009, "Error", f"the log shows {', '.join(lost)} since the last run"))
    if now.cert_days_left is not None and now.cert_days_left < CERT_WARN_DAYS:
        alerts.append(
            Alert(
                1010,
                "Warning",
                f"the engine's certificate expires in {now.cert_days_left:.0f} days: run "
                "Deploy-AiEngine.ps1 -RenewCertificate and give the Backend the new .cer",
            )
        )
    return alerts


def read_log_events(log_dir: Path, offsets: Mapping[str, int]) -> tuple[list[str], dict[str, int]]:
    """The events in `LOG_EVENTS` written to `*.log` since `offsets`, and the new offsets."""
    events: list[str] = []
    new_offsets: dict[str, int] = {}
    for path in sorted(log_dir.glob("*.log")):
        try:
            with path.open("rb") as handle:
                size = handle.seek(0, 2)
                start = offsets.get(path.name, 0)
                start = 0 if start > size else start
                handle.seek(start)
                data = handle.read(size - start)
        except OSError:
            continue
        new_offsets[path.name] = start + len(data)
        for line in data.decode("utf-8", errors="replace").splitlines():
            events += [event for event in LOG_EVENTS if event in line]
    return events, new_offsets


def cert_days_left(cert_pem: Path) -> float | None:
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(cert_pem.read_bytes())
    except (OSError, ValueError, ImportError):
        return None
    left = cert.not_valid_after_utc - dt.datetime.now(dt.UTC)
    return left.total_seconds() / 86400


def fetch(url: str, ca_file: Path | None, path: str) -> tuple[int, str]:
    """GET `url + path` straight (no proxy), checking the engine's own certificate."""
    context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    try:
        with opener.open(url.rstrip("/") + path, timeout=10) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _load_last(state: Path) -> Snapshot | None:
    try:
        data = json.loads(state.read_text(encoding="utf-8-sig"))
        return Snapshot(
            ready=bool(data["ready"]),
            metrics={str(k): float(v) for k, v in data["metrics"].items()},
            private_bytes=int(data["private_bytes"]),
            ram_bytes=int(data["ram_bytes"]),
            free_disk_bytes=int(data["free_disk_bytes"]),
            log_offsets={str(k): int(v) for k, v in data.get("log_offsets", {}).items()},
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _save(state: Path, snapshot: Snapshot) -> None:
    data = asdict(snapshot)
    data["log_events"] = list(snapshot.log_events)
    partial = state.with_name(state.name + ".partial")
    partial.write_text(json.dumps(data, indent=2), encoding="utf-8")
    partial.replace(state)


def wait_ready(url: str, ca_file: Path | None, seconds: float) -> int:
    deadline = time.monotonic() + seconds
    last = "no answer"
    while True:
        try:
            code, body = fetch(url, ca_file, "/ready")
            if code == 200:
                print(f"{url}/ready -> 200 {body}")
                return 0
            last = f"{code} {body}"
        except (OSError, ssl.SSLError) as exc:
            last = str(exc)
        if time.monotonic() >= deadline:
            message = f"/ready did not answer 200 within {seconds:.0f} s: {last}"
            print(f"status: {message}", file=sys.stderr)
            return 1
        time.sleep(1)


def check(args: argparse.Namespace) -> int:
    last = _load_last(args.state) if args.state else None
    try:
        code, _ = fetch(args.url, args.ca_file, "/ready")
        ready = code == 200
    except (OSError, ssl.SSLError):
        ready = False
    metrics: dict[str, float] = {}
    try:
        code, text = fetch(args.url, args.ca_file, "/metrics")
        if code == 200:
            metrics = parse_metrics(text)
    except (OSError, ssl.SSLError, ValueError):
        metrics = {}
    events: list[str] = []
    offsets: dict[str, int] = {}
    if args.log_dir is not None:
        events, offsets = read_log_events(args.log_dir, last.log_offsets if last else {})
    now = Snapshot(
        ready=ready,
        metrics=metrics,
        private_bytes=args.private_bytes,
        ram_bytes=args.ram_bytes,
        free_disk_bytes=args.disk_free_bytes,
        log_events=tuple(events),
        cert_days_left=(
            args.cert_days_left
            if args.cert_days_left is not None
            else cert_days_left(args.ca_file)
            if args.ca_file
            else None
        ),
        log_offsets=offsets,
    )
    alerts = evaluate(now, last)
    if args.state:
        _save(args.state, now)
    print(json.dumps({"ready": ready, "alerts": [asdict(alert) for alert in alerts]}))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the AI engine and list its alerts.")
    parser.add_argument("--url", required=True, help="https://127.0.0.1:<port>")
    parser.add_argument("--ca-file", type=Path, help="the engine's cert.pem")
    parser.add_argument("--wait-ready", type=float, metavar="SECONDS")
    parser.add_argument("--state", type=Path, help="the last snapshot (written back)")
    parser.add_argument("--log-dir", type=Path)
    parser.add_argument("--private-bytes", type=int, default=0)
    parser.add_argument("--ram-bytes", type=int, default=0)
    parser.add_argument("--disk-free-bytes", type=int, default=MIN_FREE_DISK_BYTES)
    parser.add_argument(
        "--cert-days-left", type=float, help="days left on the IIS certificate (IIS mode)"
    )
    args = parser.parse_args(argv)
    if args.wait_ready is not None:
        return wait_ready(args.url, args.ca_file, args.wait_ready)
    return check(args)


if __name__ == "__main__":
    raise SystemExit(main())
