"""Status alerts for the Windows service (`service/deploy/windows/status.py`)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
import status
from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest

GB = 1024**3
PENDING = "ai_engine_outbox_pending"
PARKED = "ai_engine_outbox_parked"
FORCE_FAILED = 'ai_engine_pages_total{outcome="force_failed"}'
BUDGET = "ai_engine_provider_budget_exhausted_total"
BUSY = 'ai_engine_jobs_accepted_total{outcome="busy"}'


def snap(metrics: dict[str, float] | None = None, **overrides: object) -> status.Snapshot:
    values: dict[str, object] = {
        "ready": True,
        "metrics": metrics or {},
        "private_bytes": 1 * GB,
        "ram_bytes": 16 * GB,
        "free_disk_bytes": 100 * GB,
        "log_events": (),
        "cert_days_left": 700.0,
    }
    values.update(overrides)
    return status.Snapshot(**values)  # type: ignore[arg-type]


def ids(alerts: list[status.Alert]) -> list[int]:
    return sorted(alert.event_id for alert in alerts)


def test_a_healthy_snapshot_raises_nothing():
    assert status.evaluate(snap(), None) == []
    assert status.evaluate(snap({PENDING: 0, BUSY: 3}), snap({PENDING: 0, BUSY: 3})) == []


def test_not_ready_is_an_error():
    alerts = status.evaluate(snap(ready=False), None)
    assert ids(alerts) == [1002]
    assert alerts[0].level == "Error"


def test_outbox_pending_alerts_only_on_the_second_run():
    first = snap({PENDING: 1})
    assert status.evaluate(first, None) == []
    assert ids(status.evaluate(snap({PENDING: 1}), first)) == [1003]
    assert status.evaluate(snap({PENDING: 1}), snap({PENDING: 0})) == []


def test_parked_callbacks_alert_at_once():
    assert ids(status.evaluate(snap({PARKED: 1}), None)) == [1004]


def test_counter_increase_alerts():
    last = snap({FORCE_FAILED: 1, BUDGET: 0, BUSY: 2})
    alerts = status.evaluate(snap({FORCE_FAILED: 2, BUDGET: 1, BUSY: 3}), last)
    assert ids(alerts) == [1005, 1006, 1007]
    levels = {alert.event_id: alert.level for alert in alerts}
    assert levels == {1005: "Error", 1006: "Warning", 1007: "Warning"}


def test_counters_without_a_last_run_do_not_alert():
    assert status.evaluate(snap({FORCE_FAILED: 4, BUSY: 9}), None) == []


def test_counter_reset_is_not_an_alert():
    assert status.evaluate(snap({BUSY: 0}), snap({BUSY: 5})) == []
    # Reset by a restart, then risen again since: compared with 0.
    assert ids(status.evaluate(snap({BUSY: 1}), snap({BUSY: 5}))) == [1007]


def test_resource_alerts():
    assert ids(status.evaluate(snap(free_disk_bytes=9 * GB), None)) == [1008]
    assert ids(status.evaluate(snap(private_bytes=int(16 * GB * 0.61)), None)) == [1008]
    assert status.evaluate(snap(private_bytes=int(16 * GB * 0.59)), None) == []


def test_lost_callbacks_in_the_log_alert():
    for event in ("stateless.undelivered", "stateless.forced_exit"):
        assert ids(status.evaluate(snap(log_events=(event,)), None)) == [1009]
    assert status.evaluate(snap(log_events=("stateless.drained",)), None) == []


def test_certificate_expiry_warns():
    alerts = status.evaluate(snap(cert_days_left=29.5), None)
    assert ids(alerts) == [1010]
    assert alerts[0].level == "Warning"
    assert status.evaluate(snap(cert_days_left=31.0), None) == []
    assert status.evaluate(snap(cert_days_left=None), None) == []


def test_metrics_are_parsed_from_the_exposition_and_summed_per_label():
    registry = CollectorRegistry()
    pages = Counter("ai_engine_pages", "pages", ["outcome", "engine"], registry=registry)
    pages.labels("force_failed", "gemini").inc(2)
    pages.labels("force_failed", "textlayer").inc(1)
    pages.labels("ok", "gemini").inc(5)
    Gauge(PENDING, "pending", registry=registry).set(3)
    metrics = status.parse_metrics(generate_latest(registry).decode())
    assert metrics[FORCE_FAILED] == 3
    assert metrics["ai_engine_pages_total"] == 8
    assert metrics[PENDING] == 3
    assert not any(key.endswith("_created") for key in metrics)


def test_log_events_are_read_since_the_last_offset(tmp_path: Path):
    log = tmp_path / "ai-engine.out.log"
    log.write_text('{"event": "stateless.drained"}\n', encoding="utf-8")
    events, offsets = status.read_log_events(tmp_path, {})
    assert events == ["stateless.drained"]
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"event": "stateless.undelivered", "job_ids": []}\n')
    events, offsets = status.read_log_events(tmp_path, offsets)
    assert events == ["stateless.undelivered"]
    assert status.read_log_events(tmp_path, offsets)[0] == []
    # A rolled (shorter) file is read from the start.
    log.write_text('{"event": "stateless.forced_exit"}\n', encoding="utf-8")
    assert status.read_log_events(tmp_path, offsets)[0] == ["stateless.forced_exit"]


def test_certificate_days_left(tmp_path: Path):
    import make_cert

    info = make_cert.make_certificate(tmp_path, names=["localhost"], ips=["127.0.0.1"], days=40)
    days = status.cert_days_left(Path(info.cert_path))
    assert days is not None and 39 < days <= 40
    assert status.cert_days_left(tmp_path / "missing.pem") is None


def test_command_line_saves_the_snapshot_and_alerts_on_the_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    exposition = f"# TYPE {PENDING} gauge\n{PENDING} 2.0\n"
    answers = {"/ready": (200, '{"status":"ready"}'), "/metrics": (200, exposition)}
    monkeypatch.setattr(status, "fetch", lambda url, ca_file, path: answers[path])
    state = tmp_path / "status-last.json"
    logs = tmp_path / "logs"
    logs.mkdir()
    argv = [
        "--url",
        "https://127.0.0.1:9443",
        "--state",
        str(state),
        "--log-dir",
        str(logs),
        "--private-bytes",
        str(GB),
        "--ram-bytes",
        str(16 * GB),
        "--disk-free-bytes",
        str(100 * GB),
    ]
    assert status.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"ready": True, "alerts": []}
    assert json.loads(state.read_text(encoding="utf-8"))["metrics"][PENDING] == 2.0
    assert status.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert [alert["event_id"] for alert in printed["alerts"]] == [1003]


def test_command_line_reports_an_engine_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def refuse(url: str, ca_file: Path | None, path: str) -> tuple[int, str]:
        raise OSError("connection refused")

    monkeypatch.setattr(status, "fetch", refuse)
    argv = ["--url", "https://127.0.0.1:9443", "--state", str(tmp_path / "s.json")]
    assert status.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ready"] is False
    assert [alert["event_id"] for alert in printed["alerts"]] == [1002]


def test_wait_ready_polls_until_200(monkeypatch: pytest.MonkeyPatch, capsys):
    answers = iter([OSError("refused"), (503, "starting"), (200, "ready")])

    def fake(url: str, ca_file: Path | None, path: str) -> tuple[int, str]:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(status, "fetch", fake)
    monkeypatch.setattr(status.time, "sleep", lambda seconds: None)
    assert status.main(["--url", "https://127.0.0.1:9443", "--wait-ready", "60"]) == 0
    assert "200" in capsys.readouterr().out


def test_wait_ready_gives_up(monkeypatch: pytest.MonkeyPatch, capsys):
    clock = iter(dt.timedelta(seconds=s).total_seconds() for s in range(0, 1000, 10))
    monkeypatch.setattr(status, "fetch", lambda url, ca_file, path: (503, "not ready"))
    monkeypatch.setattr(status.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(status.time, "sleep", lambda seconds: None)
    assert status.main(["--url", "https://127.0.0.1:9443", "--wait-ready", "60"]) == 1
    assert "not ready" in capsys.readouterr().err
