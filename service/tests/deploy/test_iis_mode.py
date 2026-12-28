"""IIS mode of the Windows deployment kit: config, rendering, site files and ports."""

from __future__ import annotations

import json
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import make_cert
import ports
import pytest
import render_service as rs
import status
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import pkcs12

from .conftest import KIT_DIR
from .test_render_service import SECRET_VALUES, toml_text

SERVER_IIS = (
    '[iis]\nhost_name = "ai-engine.5.9.241.170.sslip.io"\nip = "5.9.241.170"\n'
    "log_retention_days = 30\n"
)


def write_config(tmp_path: Path, root: Path, extra: str = SERVER_IIS) -> Path:
    path = tmp_path / "host.toml"
    path.write_text(toml_text(root) + extra, encoding="utf-8")
    return path


def env_of(xml: str) -> dict[str, str]:
    return {node.get("name"): node.get("value") for node in ET.fromstring(xml).findall("env")}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "ai-engine"


def test_the_server_settings_are_read(tmp_path, root):
    cfg = rs.load_host_config(write_config(tmp_path, root))
    assert cfg.mode == "iis"
    assert cfg.iis == rs.IisConfig(
        host_name="ai-engine.5.9.241.170.sslip.io",
        ip="5.9.241.170",
        certificate="acme",
        log_retention_days=30,
    )


def test_without_iis_the_mode_is_tls(tmp_path, root):
    cfg = rs.load_host_config(write_config(tmp_path, root, ""))
    assert cfg.mode == "tls"
    assert cfg.iis is None


def test_defaults_and_self_signed(tmp_path, root):
    extra = '[iis]\nhost_name = "LocalHost"\nip = "*"\ncertificate = "self-signed"\n'
    cfg = rs.load_host_config(write_config(tmp_path, root, extra))
    assert cfg.iis == rs.IisConfig("localhost", "*", "self-signed", 30)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[iis]\nip = "5.9.241.170"\n', "host_name"),
        ('[iis]\nhost_name = "bad name"\nip = "5.9.241.170"\n', "DNS name"),
        ('[iis]\nhost_name = "__REPLACE_ME__"\nip = "1.2.3.4"\n', "placeholder"),
        ('[iis]\nhost_name = "localhost"\nip = "1.2.3.4"\n', "public DNS name"),
        ('[iis]\nhost_name = "a.example"\n', "ip"),
        ('[iis]\nhost_name = "a.example"\nip = "1.2.3.400"\n', "IP address"),
        ('[iis]\nhost_name = "a.example"\nip = "::1"\n', "IPv4"),
        ('[iis]\nhost_name = "a.example"\nip = "1.2.3.4"\ncertificate = "x"\n', "certificate"),
        ('[iis]\nhost_name = "a.example"\nip = "1.2.3.4"\nport = 9447\n', "unknown key"),
        (
            '[iis]\nhost_name = "a.example"\nip = "1.2.3.4"\nlog_retention_days = 0\n',
            "log_retention",
        ),
        (
            '[iis]\nhost_name = "a.example"\nip = "1.2.3.4"\nlog_retention_days = 3651\n',
            "log_retention",
        ),
    ],
)
def test_bad_iis_settings_are_refused(tmp_path, root, extra, message):
    with pytest.raises(ValueError, match=message):
        rs.load_host_config(write_config(tmp_path, root, extra))


def test_iis_mode_listens_on_loopback_without_tls(tmp_path, root):
    cfg = rs.load_host_config(write_config(tmp_path, root))
    env = env_of(rs.render_service(cfg, port=9448))
    assert env["AI_ENGINE_HOST"] == "127.0.0.1"
    assert env["AI_ENGINE_PORT"] == "9448"
    assert "AI_ENGINE_TLS_CERTFILE" not in env
    assert "AI_ENGINE_TLS_KEYFILE" not in env


def test_the_mode_can_be_overridden_for_a_rollback(tmp_path, root):
    iis = rs.load_host_config(write_config(tmp_path, root))
    assert env_of(rs.render_service(iis, port=9447, mode="tls"))["AI_ENGINE_HOST"] == "0.0.0.0"
    tls = rs.load_host_config(write_config(tmp_path, root, ""))
    assert env_of(rs.render_service(tls, port=9548, mode="iis"))["AI_ENGINE_HOST"] == "127.0.0.1"
    with pytest.raises(ValueError, match="mode"):
        rs.render_service(tls, port=9548, mode="direct")


def test_describe_names_the_mode_and_the_iis_settings(tmp_path, root, capsys):
    path = write_config(tmp_path, root)
    assert rs.main(["--host-config", str(path), "--describe"]) == 0
    out = capsys.readouterr().out
    described = json.loads(out)
    assert described["mode"] == "iis"
    assert described["iis"] == {
        "host_name": "ai-engine.5.9.241.170.sslip.io",
        "ip": "5.9.241.170",
        "certificate": "acme",
        "log_retention_days": 30,
    }
    assert not any(secret in out for secret in SECRET_VALUES)
    path = write_config(tmp_path, root, "")
    assert rs.main(["--host-config", str(path), "--describe"]) == 0
    described = json.loads(capsys.readouterr().out)
    assert described["mode"] == "tls"
    assert described["iis"] is None


def test_command_line_renders_iis_mode_and_names_its_folders(tmp_path, root):
    path = write_config(tmp_path, root)
    out = root / "services" / "ai-engine"
    assert rs.main(["--host-config", str(path), "--out", str(out), "--port", "9448"]) == 0
    env = env_of((out / "ai-engine.xml").read_text(encoding="utf-8"))
    assert (env["AI_ENGINE_HOST"], env["AI_ENGINE_PORT"]) == ("127.0.0.1", "9448")
    paths = json.loads((root / "services" / "paths.json").read_text(encoding="utf-8"))
    assert paths["iis_dir"] == str(root / "iis")
    assert paths["iis_logs"] == str(root / "logs" / "iis")
    assert paths["win_acme_dir"] == str(root / "tools" / "win-acme")
    out_tls = tmp_path / "tls-out"
    argv = ["--host-config", str(path), "--out", str(out_tls), "--port", "9447", "--mode", "tls"]
    assert rs.main(argv) == 0
    env = env_of((out_tls / "ai-engine.xml").read_text(encoding="utf-8"))
    assert env["AI_ENGINE_HOST"] == "0.0.0.0"


def test_web_config_gets_the_port_and_nothing_else_changes():
    template = (KIT_DIR / "iis" / "web.config").read_bytes()
    rendered = rs.render_web_config(template, 9448)
    assert b"__ENGINE_PORT__" not in rendered
    # The forward of /api/* is byte-exact: the raw, still-encoded URL the engine signs.
    assert b'url="http://127.0.0.1:9448{UNENCODED_URL}" appendQueryString="false"' in rendered
    assert b'<match url="^api/" />' in rendered
    assert rendered == template.replace(b"__ENGINE_PORT__", b"9448")
    ET.fromstring(rendered)


def test_web_config_without_the_engine_rewrite_is_refused():
    with pytest.raises(ValueError, match="rewrite"):
        rs.render_web_config(b"<configuration/>", 9448)
    template = (KIT_DIR / "iis" / "web.config").read_bytes()
    with pytest.raises(ValueError, match="port"):
        rs.render_web_config(template, 80)


def test_every_page_and_web_config_are_written_once(tmp_path, root):
    path = write_config(tmp_path, root)
    site = root / "iis"
    assert rs.main(["--host-config", str(path), "--iis-out", str(site), "--port", "9448"]) == 0
    pages = sorted(p.name for p in (KIT_DIR / "iis").glob("*.html"))
    assert "index.html" in pages
    for page in pages:
        assert (site / page).read_bytes() == (KIT_DIR / "iis" / page).read_bytes()
    assert b"127.0.0.1:9448{UNENCODED_URL}" in (site / "web.config").read_bytes()
    assert rs.write_iis_site(site, 9448) == []
    assert rs.write_iis_site(site, 9549) == ["web.config"]
    assert not list(site.glob("*.partial"))


def test_a_source_without_index_html_is_refused(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "web.config").write_bytes((KIT_DIR / "iis" / "web.config").read_bytes())
    with pytest.raises(ValueError, match=r"index\.html"):
        rs.write_iis_site(tmp_path / "out", 9448, source=source)


def test_extra_pages_are_copied(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    for name in ("index.html", "web.config"):
        (source / name).write_bytes((KIT_DIR / "iis" / name).read_bytes())
    (source / "integration.html").write_text("<html></html>", encoding="utf-8")
    (source / "notes.txt").write_text("not served", encoding="utf-8")
    written = rs.write_iis_site(tmp_path / "out", 9448, source=source)
    assert written == ["index.html", "integration.html", "web.config"]
    assert not (tmp_path / "out" / "notes.txt").exists()


def test_the_kit_ships_the_site_files():
    assert (KIT_DIR / "iis" / "index.html").is_file()
    assert (KIT_DIR / "iis" / "web.config").is_file()
    assert (KIT_DIR / "scripts" / "AiEngine.Iis.ps1").is_file()


def test_the_example_documents_the_iis_table():
    example = (KIT_DIR / "host.example.toml").read_text(encoding="utf-8")
    # Commented out: without it the engine serves HTTPS itself.
    assert "iis" not in tomllib.loads(example)
    starts = ("# [iis]", "# host_name", "# ip =", "# certificate", "# log_retention")
    lines = [line.removeprefix("# ") for line in example.splitlines() if line.startswith(starts)]
    table = tomllib.loads("\n".join(lines))["iis"]
    assert set(table) == {"host_name", "ip", "certificate", "log_retention_days"}


# --- ports -----------------------------------------------------------------

SERVER_SERVICESTATE = """
        URL group ID: FE00000140000002
            Registered URLs:
                HTTPS://AI-ENGINE.5.9.241.170.SSLIP.IO:9447/
                HTTP://AI-ENGINE.5.9.241.170.SSLIP.IO:80/
                HTTPS://OTHER.EXAMPLE:9450/
"""


def test_our_own_binding_is_ours_not_taken():
    facts = ports.facts_from_json(
        {
            "listening": [80, 443, 9447],
            "http_sys": SERVER_SERVICESTATE,
            "iis_bindings": [80, 443, 9450],
            "own_ports": [80, 9447],
            "own_host_name": "ai-engine.5.9.241.170.sslip.io",
        }
    )
    assert facts.http_sys == {9450}
    assert ports.choose_port(facts, previous=9447) == 9447
    assert facts.is_free(9447)
    assert not facts.is_free(9450)


def test_without_own_ports_a_registered_port_is_taken():
    facts = ports.facts_from_json({"http_sys": SERVER_SERVICESTATE, "listening": [9447]})
    assert ports.choose_port(facts, previous=9447) == 9443


def test_the_internal_port_is_kept_avoids_the_public_one_and_must_be_idle():
    internal = {
        "preferred": ports.INTERNAL_PREFERRED,
        "first": ports.INTERNAL_FIRST,
        "last": ports.INTERNAL_LAST,
        "strict_previous": True,
        "avoid": frozenset({9447}),
    }
    facts = ports.PortFacts()
    # The server's hand-built internal port is kept.
    assert ports.choose_port(facts, previous=9448, **internal) == 9448
    # A fresh server: the internal range.
    assert ports.choose_port(facts, **internal) == 9548
    # Something else listens there now (our service is already stopped): move.
    busy = ports.PortFacts(listening=frozenset({9448, 9548}))
    assert ports.choose_port(busy, previous=9448, **internal) == 9549
    # Never the public port.
    assert ports.choose_port(facts, previous=9447, **internal) == 9548


def test_command_line_chooses_the_internal_port(tmp_path: Path, capsys):
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"listening": [9548]}), encoding="utf-8-sig")
    args = ["--facts", str(path), "--first", "9548", "--last", "9598", "--preferred", "9548"]
    assert ports.main([*args, "--avoid", "9549"]) == 0
    assert capsys.readouterr().out.strip() == "9550"
    assert ports.main([*args, "--previous", "9448", "--strict-previous"]) == 0
    assert capsys.readouterr().out.strip() == "9448"
    assert ports.main([*args, "--previous", "9548", "--strict-previous"]) == 0
    assert capsys.readouterr().out.strip() == "9549"
    assert ports.main(["--facts", str(path), "--first", "9600", "--last", "9500"]) == 1
    assert "first" in capsys.readouterr().err


# --- self-signed certificate for IIS, status ----------------------------------


def test_make_cert_writes_a_pfx_for_iis(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("TEST_PFX_PASSWORD", "pfx-secret-value")
    out = tmp_path / "tls"
    argv = ["--out", str(out), "--name", "localhost", "--pfx-password-env", "TEST_PFX_PASSWORD"]
    assert make_cert.main(argv) == 0
    printed = capsys.readouterr().out
    assert "pfx-secret-value" not in printed
    result = json.loads(printed)
    pfx = Path(result["pfx_path"])
    assert pfx == out / "ai-engine.pfx"
    key, cert, extra = pkcs12.load_key_and_certificates(pfx.read_bytes(), b"pfx-secret-value")
    assert key is not None and cert is not None and not extra
    assert cert.fingerprint(hashes.SHA256()).hex(":").upper() == result["sha256_fingerprint"]


def test_make_cert_refuses_an_empty_pfx_password(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.delenv("TEST_PFX_PASSWORD", raising=False)
    argv = ["--out", str(tmp_path), "--name", "localhost"]
    argv += ["--pfx-password-env", "TEST_PFX_PASSWORD"]
    assert make_cert.main(argv) == 1
    assert "password" in capsys.readouterr().err


def test_status_takes_the_iis_certificate_days(monkeypatch, capsys):
    monkeypatch.setattr(status, "fetch", lambda url, ca_file, path: (200, ""))
    assert status.main(["--url", "http://127.0.0.1:9448", "--cert-days-left", "12.5"]) == 0
    alerts = json.loads(capsys.readouterr().out)["alerts"]
    assert [alert["event_id"] for alert in alerts] == [1010]
    assert status.main(["--url", "http://127.0.0.1:9448", "--cert-days-left", "80"]) == 0
    assert json.loads(capsys.readouterr().out)["alerts"] == []
