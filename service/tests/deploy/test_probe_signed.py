"""The signed-request probe (Windows deployment kit)."""

from __future__ import annotations

from pathlib import Path

import httpx
import probe_signed
import pytest

from ai_engine.domain.signature import valid

SECRET = "probe-secret-value"


class Engine:
    """Checks each signature the way the engine does: over the raw path and query."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.targets: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.targets.append(request.url.raw_path)
        if not valid(
            self.secret,
            request.method,
            request.url.raw_path,
            request.headers.get("x-timestamp", ""),
            request.content,
            request.headers.get("x-signature", ""),
        ):
            return httpx.Response(401)
        return httpx.Response(422 if request.method == "POST" else 404)


def client_for(engine: Engine) -> httpx.Client:
    return httpx.Client(base_url="https://engine.test:9443", transport=httpx.MockTransport(engine))


def test_probe_passes_with_the_right_secret():
    engine = Engine(SECRET)
    with client_for(engine) as client:
        results = probe_signed.probe(client, SECRET)
    assert [result.status for result in results] == [422, 404, 404]
    assert probe_signed.passed(results)
    assert engine.targets[0] == b"/api/jobs"
    assert engine.targets[1].endswith(b"/history?after=0&limit=5")
    # sent and signed still encoded, as a proxy that decodes would break it
    assert engine.targets[2].endswith(b"/history?after=%30&limit=5")


def test_probe_detects_a_wrong_secret():
    with client_for(Engine("another-secret")) as client:
        results = probe_signed.probe(client, SECRET)
    assert [result.status for result in results] == [401, 401, 401]
    assert not probe_signed.passed(results)


def test_command_line_reads_the_secret_from_the_environment_and_never_prints_it(
    monkeypatch, capsys
):
    engine = Engine(SECRET)
    real_client = httpx.Client

    def fake_client(**kwargs):
        kwargs.pop("verify", None)
        return real_client(transport=httpx.MockTransport(engine), **kwargs)

    monkeypatch.setattr(probe_signed.httpx, "Client", fake_client)
    monkeypatch.setenv("BACKEND_TO_AI_SECRET", SECRET)
    assert probe_signed.main(["--base", "https://engine.test:9443"]) == 0
    out = capsys.readouterr()
    assert "probe passed" in out.out
    assert SECRET not in out.out + out.err
    monkeypatch.setenv("OTHER", "wrong")
    assert probe_signed.main(["--base", "https://engine.test:9443", "--secret-env", "OTHER"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_command_line_reads_the_secret_from_a_file(tmp_path: Path, monkeypatch, capsys):
    engine = Engine(SECRET)
    real_client = httpx.Client
    monkeypatch.setattr(
        probe_signed.httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(engine), **{k: v for k, v in kw.items() if k != "verify"}
        ),
    )
    path = tmp_path / "secret.txt"
    path.write_text(SECRET + "\n", encoding="utf-8")
    assert probe_signed.main(["--base", "https://e.test", "--secret-file", str(path)]) == 0
    assert SECRET not in capsys.readouterr().out


def test_command_line_reads_the_secret_from_the_host_config(tmp_path: Path, monkeypatch, capsys):
    engine = Engine(SECRET)
    real_client = httpx.Client
    monkeypatch.setattr(
        probe_signed.httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(engine), **{k: v for k, v in kw.items() if k != "verify"}
        ),
    )
    monkeypatch.delenv("BACKEND_TO_AI_SECRET", raising=False)
    host = tmp_path / "host.toml"
    host.write_text(f'root = "x"\n[secrets]\nBACKEND_TO_AI_SECRET = "{SECRET}"\n', encoding="utf-8")
    assert probe_signed.main(["--base", "https://e.test", "--host-config", str(host)]) == 0
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    host.write_text("[secrets]\n", encoding="utf-8")
    assert probe_signed.main(["--base", "https://e.test", "--host-config", str(host)]) == 1
    assert "BACKEND_TO_AI_SECRET" in capsys.readouterr().err


def test_command_line_refuses_a_missing_secret(monkeypatch, capsys):
    monkeypatch.delenv("BACKEND_TO_AI_SECRET", raising=False)
    assert probe_signed.main(["--base", "https://e.test"]) == 1
    assert "BACKEND_TO_AI_SECRET" in capsys.readouterr().err


def test_the_secret_cannot_be_given_on_the_command_line():
    with pytest.raises(SystemExit):
        probe_signed.main(["--base", "https://e.test", "--secret", SECRET])
