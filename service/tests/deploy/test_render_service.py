"""The WinSW service definition rendered from `host.toml` (Windows deployment kit)."""

from __future__ import annotations

import json
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import pytest
import render_service as rs

from ai_engine.config.settings import Settings

from .conftest import KIT_DIR

INBOUND = "inbound-secret-value"
OUTBOUND = "outbound-secret-value"
PASSWORD = "account-password-value"
SECRET_VALUES = (INBOUND, OUTBOUND, PASSWORD)


def toml_text(root: Path, /, **overrides: object) -> str:
    """A valid host.toml; `env` and `secrets` are merged into the defaults."""
    env = {"BACKEND_BASE_URL": "https://backend.example.test"}
    env.update(overrides.pop("env", {}))
    secrets = {"BACKEND_TO_AI_SECRET": INBOUND, "AI_TO_BACKEND_SECRET": OUTBOUND}
    secrets.update(overrides.pop("secrets", {}))
    top: dict[str, object] = {
        "root": str(root),
        "service_account": r".\svc-ai-engine",
        "account_password": PASSWORD,
    }
    top.update(overrides)
    # JSON strings and integers are valid TOML values.
    lines = [f"{key} = {json.dumps(value)}" for key, value in top.items() if value is not None]
    for name, table in (("env", env), ("secrets", secrets)):
        lines.append(f"[{name}]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in table.items()]
    return "\n".join(lines) + "\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "ai-engine"


@pytest.fixture
def load(tmp_path: Path, root: Path) -> Callable[..., rs.HostConfig]:
    def make(**overrides: object) -> rs.HostConfig:
        path = tmp_path / "host.toml"
        path.write_text(toml_text(root, **overrides), encoding="utf-8")
        return rs.load_host_config(path)

    return make


def service(cfg: rs.HostConfig) -> ET.Element:
    return ET.fromstring(rs.render_service(cfg))


def env_of(cfg: rs.HostConfig) -> dict[str, str]:
    return {node.get("name"): node.get("value") for node in service(cfg).findall("env")}


def test_one_service_named_ai_engine(load):
    xml = service(load())
    assert xml.tag == "service"
    assert xml.findtext("id") == "ai-engine"
    assert xml.findtext("name")
    assert xml.findtext("description")


def test_service_runs_the_current_release(load, root):
    xml = service(load())
    current = root / "current"
    assert xml.findtext("executable") == str(current / "venv" / "Scripts" / "python.exe")
    assert xml.findtext("arguments") == "-m ai_engine.main"
    assert xml.findtext("workingdirectory") == str(current / "app")
    assert env_of(load())["LEGACY_REPO_ROOT"] == str(current / "app")


def test_service_starts_late_restarts_and_rolls_its_logs(load, root):
    xml = service(load())
    assert xml.findtext("startmode") == "Automatic"
    assert xml.find("delayedAutoStart") is not None
    assert [(n.get("action"), n.get("delay")) for n in xml.findall("onfailure")] == [
        ("restart", "10 sec")
    ] * 3
    assert xml.findtext("resetfailure") == "1 hour"
    assert xml.findtext("logpath") == str(root / "logs" / "ai-engine")
    log = xml.find("log")
    assert log.get("mode") == "roll-by-size"
    assert log.findtext("sizeThreshold") == "10240"
    assert log.findtext("keepFiles") == "8"


def test_service_runs_utf8_with_local_state(load, root):
    env = env_of(load())
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["SCRATCH_DIR"] == str(root / "state" / "scratch" / "backend-v2")
    assert env["TEMP"] == env["TMP"] == str(root / "state" / "tmp")
    assert env["HF_HOME"] == str(root / "models")
    assert env["HF_HUB_OFFLINE"] == "1"


def test_the_cost_ledger_is_kept_in_the_engines_log_folder(load, root):
    env = env_of(load())
    assert env["COST_LEDGER_DIR"] == str(root / "logs" / "ai-engine" / "costs")
    with pytest.raises(ValueError, match="COST_LEDGER_DIR"):
        load(env={"COST_LEDGER_DIR": "other"})
    settings = env_of(
        load(
            env={
                "COST_LIMIT_USD_PER_DAY": 25.5,
                "COST_LEDGER_RETENTION_DAYS": 30,
                "CALLBACK_INCLUDE_COST": True,
            }
        )
    )
    assert settings["COST_LIMIT_USD_PER_DAY"] == "25.5"
    assert settings["COST_LEDGER_RETENTION_DAYS"] == "30"
    assert settings["CALLBACK_INCLUDE_COST"] == "true"


def test_service_listens_on_its_own_tls_port(load, root):
    env = env_of(load())
    assert env["AI_ENGINE_ROLE"] == "stateless"
    assert env["JOB_STORE"] == "memory"
    assert env["BACKEND_CONTRACT_V2"] == "true"
    assert env["AI_ENGINE_HOST"] == "0.0.0.0"
    assert env["AI_ENGINE_PORT"] == "9443"
    assert env["AI_ENGINE_TLS_CERTFILE"] == str(root / "services" / "tls" / "cert.pem")
    assert env["AI_ENGINE_TLS_KEYFILE"] == str(root / "services" / "tls" / "key.pem")
    assert env["STATELESS_WORKERS"] == "4"
    assert env["STATELESS_MAX_QUEUED"] == "100"
    assert env["STATELESS_DRAIN_SECONDS"] == "120"
    assert env["STATELESS_FLUSH_SECONDS"] == "30"
    assert env["JOB_DEADLINE_SECONDS"] == "7200"


def test_host_values_reach_the_environment(load):
    env = env_of(
        load(
            workers=16,
            max_queued=10_000,
            env={"JOB_DEADLINE_SECONDS": 3600, "BACKEND_V2_DIAGNOSTICS": True},
            secrets={"GEMINI_API_KEY": "g-key"},
        )
    )
    assert env["STATELESS_WORKERS"] == "16"
    assert env["STATELESS_MAX_QUEUED"] == "10000"
    assert env["JOB_DEADLINE_SECONDS"] == "3600"
    assert env["BACKEND_V2_DIAGNOSTICS"] == "true"
    assert env["BACKEND_BASE_URL"] == "https://backend.example.test"
    assert env["BACKEND_TO_AI_SECRET"] == INBOUND
    assert env["AI_TO_BACKEND_SECRET"] == OUTBOUND
    assert env["GEMINI_API_KEY"] == "g-key"


def test_optional_stateless_limits_are_rendered_only_when_set(load):
    names = (
        "STATELESS_RETRY_AFTER_SECONDS",
        "STATELESS_RETAIN_SECONDS",
        "STATELESS_MAX_RETAINED_JOBS",
    )
    assert not set(names) & set(env_of(load()))
    env = env_of(load(env=dict.fromkeys(names, 600)))
    assert [env[name] for name in names] == ["600"] * 3


def test_stop_timeout_covers_the_drain(load):
    cfg = load()
    env = env_of(cfg)
    number, unit = service(cfg).findtext("stoptimeout").split()
    assert unit == "sec"
    budget = int(env["STATELESS_DRAIN_SECONDS"]) + int(env["STATELESS_FLUSH_SECONDS"]) + 30
    assert int(number) >= budget


def test_local_account_has_its_password_and_the_logon_right(load):
    account = service(load()).find("serviceaccount")
    assert account.findtext("domain") == "."
    assert account.findtext("user") == "svc-ai-engine"
    assert account.findtext("password") == PASSWORD
    assert account.findtext("allowservicelogon") == "true"


def test_gmsa_has_no_password(load):
    cfg = load(service_account="CORP\\svc-ai$", account_password=None)
    assert cfg.account_password is None
    account = service(cfg).find("serviceaccount")
    assert account.findtext("domain") == "CORP"
    assert account.findtext("user") == "svc-ai$"
    assert account.find("password") is None
    assert account.findtext("allowservicelogon") == "true"


@pytest.mark.parametrize(
    ("account", "password"),
    [
        (r".\svc-ai-engine", None),  # a user needs its password
        ("CORP\\svc-ai$", PASSWORD),  # a gMSA has none
        ("svc-ai$", None),  # a gMSA belongs to a domain
        ("LocalSystem", PASSWORD),
        (r"NT AUTHORITY\NetworkService", PASSWORD),
        ("", PASSWORD),
    ],
)
def test_unusable_service_accounts_are_refused(load, account, password):
    with pytest.raises(ValueError, match="account"):
        load(service_account=account, account_password=password)


def test_values_are_xml_escaped(load):
    awkward = "a<b&\"c'>d 100% é"
    cfg = load(secrets={"GEMINI_API_KEY": awkward}, account_password=awkward)
    assert env_of(cfg)["GEMINI_API_KEY"] == awkward
    assert service(cfg).find("serviceaccount").findtext("password") == awkward


@pytest.mark.parametrize("value", ["a%PATH%b", "x%scratch_dir%", "%BASE%"])
def test_values_winsw_would_expand_are_refused(load, monkeypatch, value):
    # WinSW 2.12 expands %NAME% in every <env> value and has no way to escape it.
    monkeypatch.setenv("PATH", "somewhere")
    with pytest.raises(ValueError, match="GEMINI_API_KEY") as caught:
        load(secrets={"GEMINI_API_KEY": value})
    assert value not in str(caught.value)


def test_percent_encoding_is_not_mistaken_for_a_variable(load):
    proxy = "http://user:p%40ss%21@proxy.example.test:8080"
    assert env_of(load(env={"HTTPS_PROXY": proxy}))["HTTPS_PROXY"] == proxy


def test_control_characters_are_refused(load):
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        load(secrets={"GEMINI_API_KEY": "line\nbreak"})


def test_rendered_scratch_path_is_already_final(load):
    env = env_of(load())
    settings = Settings(
        backend_contract_v2=True,
        backend_to_ai_secret=INBOUND,
        ai_to_backend_secret=OUTBOUND,
        scratch_dir=env["SCRATCH_DIR"],
    )
    assert settings.scratch_dir == Path(env["SCRATCH_DIR"])
    assert len(settings.scratch_dir.parts) >= 4


@pytest.mark.parametrize("workers", [0, 17])
def test_worker_count_is_bounded(load, workers):
    with pytest.raises(ValueError, match="workers"):
        load(workers=workers)


@pytest.mark.parametrize("max_queued", [0, 10_001])
def test_queue_length_is_bounded(load, max_queued):
    with pytest.raises(ValueError, match="max_queued"):
        load(max_queued=max_queued)


@pytest.mark.parametrize(
    "key", ["GEMINI_API_KEY", "BACKEND_TO_AI_SECRET", "X_TOKEN", "db_password"]
)
def test_secrets_in_the_env_section_are_refused(load, key):
    with pytest.raises(ValueError, match=r"\[secrets\]"):
        load(env={key: "value"})


@pytest.mark.parametrize(
    "key", ["AI_ENGINE_HOST", "job_store", "SCRATCH_DIR", "TEMP", "STATELESS_DRAIN_SECONDS"]
)
def test_values_the_kit_owns_cannot_be_overridden(load, key):
    with pytest.raises(ValueError, match=key.upper()):
        load(env={key: "other"})


def test_both_hmac_secrets_are_required_and_distinct(load, tmp_path, root):
    with pytest.raises(ValueError, match="AI_TO_BACKEND_SECRET"):
        load(secrets={"AI_TO_BACKEND_SECRET": INBOUND})
    with pytest.raises(ValueError, match="BACKEND_TO_AI_SECRET"):
        load(secrets={"BACKEND_TO_AI_SECRET": ""})


def test_misspelt_keys_are_refused(load):
    with pytest.raises(ValueError, match="worker_count"):
        load(worker_count=4)


def test_a_relative_root_is_refused(load):
    with pytest.raises(ValueError, match="root"):
        load(root="ai-engine")


def test_the_example_config_lists_every_key_and_must_be_filled_in(tmp_path):
    example = (KIT_DIR / "host.example.toml").read_text(encoding="utf-8")
    data = tomllib.loads(example)
    assert {"root", "workers", "max_queued", "service_account"} <= set(data)
    assert "account_password" in example
    assert {
        "BACKEND_TO_AI_SECRET",
        "AI_TO_BACKEND_SECRET",
        "GEMINI_API_KEY",
        "LIGHTON_API_KEY",
    } <= set(data["secrets"])
    path = tmp_path / "host.toml"
    path.write_text(example, encoding="utf-8")
    with pytest.raises(ValueError, match="placeholder"):
        rs.load_host_config(path)
    filled = example.replace('allow = ["__REPLACE_ME__"]', 'allow = ["10.0.0.0/8"]')
    for number in range(filled.count("__REPLACE_ME__")):
        filled = filled.replace("__REPLACE_ME__", f"filled-{number}", 1)
    path.write_text(filled, encoding="utf-8")
    cfg = rs.load_host_config(path)
    assert env_of(cfg)["OCR_ENGINE"] == "auto"
    assert cfg.firewall_allow == ("10.0.0.0/8",)


def test_paths_json_holds_paths_and_no_secrets(load, root, tmp_path):
    rs.write_paths_json(load(), tmp_path)
    text = (tmp_path / "paths.json").read_text(encoding="utf-8")
    paths = json.loads(text)
    assert paths["root"] == str(root)
    assert paths["scratch"] == str(root / "state" / "scratch" / "backend-v2")
    assert paths["logs"] == str(root / "logs" / "ai-engine")
    assert not any(secret in text for secret in SECRET_VALUES)


def test_command_line_writes_the_config_and_prints_no_secret(tmp_path, root, capsys):
    host = tmp_path / "host.toml"
    host.write_text(toml_text(root), encoding="utf-8")
    out = root / "services" / "ai-engine"
    assert rs.main(["--host-config", str(host), "--out", str(out)]) == 0
    assert ET.parse(out / "ai-engine.xml").getroot().findtext("id") == "ai-engine"
    assert (out.parent / "paths.json").is_file()
    assert sorted(p.name for p in out.iterdir()) == ["ai-engine.xml"]
    printed = capsys.readouterr()
    assert not any(secret in printed.out + printed.err for secret in SECRET_VALUES)
    assert "<service" not in printed.out + printed.err


def test_describe_tells_the_installer_what_to_create_without_secrets(tmp_path, root, capsys):
    host = tmp_path / "host.toml"
    host.write_text(toml_text(root), encoding="utf-8")
    assert rs.main(["--host-config", str(host), "--describe"]) == 0
    printed = capsys.readouterr().out
    described = json.loads(printed)
    assert described["root"] == str(root)
    assert described["account_domain"] == "."
    assert described["account_user"] == "svc-ai-engine"
    assert not any(secret in printed for secret in SECRET_VALUES)


def test_command_line_reports_a_bad_config_in_one_line(tmp_path, root, capsys):
    host = tmp_path / "host.toml"
    host.write_text(toml_text(root, workers=0), encoding="utf-8")
    assert rs.main(["--host-config", str(host), "--out", str(tmp_path / "out")]) == 1
    assert not (tmp_path / "out").exists()
    error = capsys.readouterr().err
    assert "workers" in error
    assert len(error.strip().splitlines()) == 1


def test_the_example_config_is_written_into_a_prepared_folder():
    """host.toml holds every secret: the folder is locked before it is written there."""
    header = (KIT_DIR / "host.example.toml").read_text(encoding="utf-8").split("\nroot")[0]
    assert "Deploy-AiEngine.ps1 -Prepare -Root D:\\ai-engine" in header
    assert "D:\\ai-engine\\services\\host.toml" in header
    assert header.index("-Prepare") < header.index("Copy this file")
    assert "rotate" in header


def test_the_chosen_port_is_rendered(load):
    xml = ET.fromstring(rs.render_service(load(), port=9500))
    env = {node.get("name"): node.get("value") for node in xml.findall("env")}
    assert env["AI_ENGINE_PORT"] == "9500"
    with pytest.raises(ValueError, match="port"):
        rs.render_service(load(), port=80)


@pytest.mark.parametrize("key", ["AI_ENGINE_TLS_CERTFILE", "ai_engine_tls_keyfile"])
def test_tls_files_are_owned_by_the_kit(load, key):
    with pytest.raises(ValueError, match=key.upper()):
        load(env={key: "C:\\elsewhere.pem"})


def test_command_line_takes_the_port_and_paths_json_names_the_tls_files(tmp_path, root):
    host = tmp_path / "host.toml"
    host.write_text(toml_text(root), encoding="utf-8")
    out = root / "services" / "ai-engine"
    assert rs.main(["--host-config", str(host), "--out", str(out), "--port", "9444"]) == 0
    xml = ET.parse(out / "ai-engine.xml").getroot()
    env = {node.get("name"): node.get("value") for node in xml.findall("env")}
    assert env["AI_ENGINE_PORT"] == "9444"
    paths = json.loads((out.parent / "paths.json").read_text(encoding="utf-8"))
    tls = root / "services" / "tls"
    assert paths["tls_dir"] == str(tls)
    assert paths["tls_cert"] == str(tls / "cert.pem")
    assert paths["tls_key"] == str(tls / "key.pem")
    assert paths["tls_der"] == str(tls / "ai-engine.cer")


def write_host(tmp_path: Path, root: Path, extra: str) -> Path:
    host = tmp_path / "host.toml"
    host.write_text(toml_text(root) + extra, encoding="utf-8")
    return host


def test_tls_and_firewall_tables_are_described(tmp_path, root, capsys):
    host = write_host(
        tmp_path,
        root,
        '[tls]\nnames = ["ai.corp.example"]\nips = ["10.0.0.15"]\n'
        '[firewall]\nallow = ["10.1.2.3", "10.2.0.0/16"]\n',
    )
    assert rs.main(["--host-config", str(host), "--describe"]) == 0
    described = json.loads(capsys.readouterr().out)
    assert described["tls_names"] == ["ai.corp.example"]
    assert described["tls_ips"] == ["10.0.0.15"]
    assert described["firewall_allow"] == ["10.1.2.3", "10.2.0.0/16"]


def test_a_missing_firewall_table_is_described_as_none(tmp_path, root, capsys):
    host = write_host(tmp_path, root, "")
    assert rs.main(["--host-config", str(host), "--describe"]) == 0
    described = json.loads(capsys.readouterr().out)
    assert described["firewall_allow"] is None
    assert described["tls_names"] == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[firewall]\nallow = ["Any", "10.0.0.1"]\n', "only entry"),
        ('[firewall]\nallow = ["any"]\n', "not an address"),
        ("[firewall]\nallow = []\n", "empty"),
        ("[firewall]\n", "allow must list"),
        ('[firewall]\nallow = ["10.0.0.1"]\nopen = true\n', "unknown key"),
        ('[tls]\nnames = ["bad name"]\n', "DNS name"),
        ('[tls]\nips = ["10.0.0.300"]\n', "IP address"),
    ],
)
def test_bad_tls_or_firewall_settings_are_refused(tmp_path, root, extra, message):
    with pytest.raises(ValueError, match=message):
        rs.load_host_config(write_host(tmp_path, root, extra))


def test_any_must_be_written_alone_to_open_the_port_to_everyone(tmp_path, root):
    cfg = rs.load_host_config(write_host(tmp_path, root, '[firewall]\nallow = ["Any"]\n'))
    assert cfg.firewall_allow == ("Any",)
