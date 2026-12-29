"""Render the WinSW service definition for the AI engine from `host.toml`.

Standard library only: the installer runs this before and after the engine is installed.

    python render_service.py --host-config <host.toml> --out <root>\\services\\ai-engine [--port N]
        [--mode auto|tls|iis]
    python render_service.py --host-config <host.toml> --describe
    python render_service.py --host-config <host.toml> --iis-out <root>\\iis --port N

The first form writes `ai-engine.xml` into `--out` and `paths.json` (no secrets) beside that
folder. Without an `[iis]` table (mode `tls`) the service listens on every address on
`--port` (from `ports.py`), over HTTPS with the certificate `make_cert.py` writes into
`<root>\\services\\tls`. With `[iis]` (mode `iis`) it listens on 127.0.0.1:`--port` over plain
HTTP, behind the engine's own IIS site. `--mode` overrides the table (a rollback renders the
mode the previous release ran in). The second form prints what the installer needs to
create, again without secrets. The third copies the IIS site's files (every `iis/*.html` and
`iis/web.config` next to this script) into `--iis-out`, with the engine's port written into
`web.config`. The XML holds every secret, so no form ever prints it.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath

SERVICE_ID = "ai-engine"
DRAIN_SECONDS = 120
FLUSH_SECONDS = 30
# The drain, the callback flush and a 30 s margin.
STOP_TIMEOUT_SECONDS = DRAIN_SECONDS + FLUSH_SECONDS + 30
PLACEHOLDER = "__REPLACE_ME__"
DEFAULT_PORT = 9443  # ports.py PREFERRED

TOP_KEYS = frozenset(
    {
        "root",
        "workers",
        "max_queued",
        "service_account",
        "account_password",
        "env",
        "secrets",
        "tls",
        "firewall",
        "iis",
    }
)
# The firewall keyword for every address; it must be written out on its own to be used.
ANY_ADDRESS = "Any"
DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
DNS_NAME = re.compile(rf"(?=.{{1,253}}$){DNS_LABEL}(?:\.{DNS_LABEL})*")
# [iis] certificate: our own Let's Encrypt certificate through our own win-acme (default),
# or make_cert.py's self-signed one (CI and hosts that cannot reach Let's Encrypt).
IIS_CERTIFICATES = frozenset({"acme", "self-signed"})
# Every unassigned address, in an IIS binding.
IIS_ANY_IP = "*"
# The placeholder in iis/web.config for the engine's internal (loopback) port.
ENGINE_PORT_PLACEHOLDER = b"__ENGINE_PORT__"
# The forward of /api/*: the original, still-encoded URL, which the engine's HMAC signs.
ENGINE_REWRITE_TARGET = b'url="http://127.0.0.1:__ENGINE_PORT__{UNENCODED_URL}"'
# The site's pages: every *.html in iis/ (index.html is the default document).
IIS_PAGES = "*.html"
MODES = ("tls", "iis")
# Set by this kit (or from a top-level key), so `[env]` and `[secrets]` may not change them.
OWNED = frozenset(
    {
        "AI_ENGINE_ROLE",
        "JOB_STORE",
        "BACKEND_CONTRACT_V2",
        "AI_ENGINE_HOST",
        "AI_ENGINE_PORT",
        "AI_ENGINE_TLS_CERTFILE",
        "AI_ENGINE_TLS_KEYFILE",
        "STATELESS_WORKERS",
        "STATELESS_MAX_QUEUED",
        "STATELESS_DRAIN_SECONDS",
        "STATELESS_FLUSH_SECONDS",
        "PYTHONUTF8",
        "PYTHONUNBUFFERED",
        "SCRATCH_DIR",
        "TEMP",
        "TMP",
        "HF_HOME",
        "HF_HUB_OFFLINE",
        "LEGACY_REPO_ROOT",
        "COST_LEDGER_DIR",
    }
)
SECRET_SUFFIXES = ("_SECRET", "_KEY", "_TOKEN", "_PASSWORD")
HMAC_SECRETS = ("BACKEND_TO_AI_SECRET", "AI_TO_BACKEND_SECRET")
# Variables WinSW itself defines before it expands the values.
WINSW_VARIABLES = frozenset({"BASE", "SERVICE_ID", "WINSW_EXECUTABLE", "WINSW_SERVICE_ID"})


@dataclass(frozen=True)
class IisConfig:
    """`[iis]`: the engine sits behind its own IIS site, on its own name and port."""

    host_name: str
    ip: str
    certificate: str = "acme"
    # The status task deletes the site's logs (<root>\\logs\\iis) older than this.
    log_retention_days: int = 30


@dataclass(frozen=True)
class HostConfig:
    root: Path
    workers: int
    max_queued: int
    service_account: str
    account_password: str | None  # None for a gMSA
    env: Mapping[str, str]
    secrets: Mapping[str, str]
    # [tls]: names and addresses for the certificate; empty names mean the host's own.
    tls_names: tuple[str, ...] = ()
    tls_ips: tuple[str, ...] = ()
    # [firewall] allow: who may reach the port; None when the table is missing.
    firewall_allow: tuple[str, ...] | None = None
    # [iis]: None means the engine serves HTTPS itself (mode `tls`).
    iis: IisConfig | None = None

    @property
    def mode(self) -> str:
        return "tls" if self.iis is None else "iis"


@dataclass(frozen=True)
class Paths:
    scratch: Path
    tmp: Path
    models: Path
    logs: Path


def effective_paths(root: Path) -> Paths:
    return Paths(
        scratch=root / "state" / "scratch" / "backend-v2",
        tmp=root / "state" / "tmp",
        models=root / "models",
        logs=root / "logs" / SERVICE_ID,
    )


def tls_dir(root: Path) -> Path:
    """Where `make_cert.py` writes `cert.pem`, `key.pem` and `ai-engine.cer`."""
    return root / "services" / "tls"


def _account_parts(account: str) -> tuple[str, str]:
    """`(domain, user)` as WinSW wants them; `.` is this computer."""
    domain, separator, user = account.rpartition("\\")
    return (domain if separator else "."), user


def _bounded(data: Mapping[str, object], key: str, default: int, maximum: int) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= maximum:
        raise ValueError(f"{key} must be a whole number from 1 to {maximum}")
    return value


def _root(value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("root must be set to the install folder, e.g. 'D:\\ai-engine'")
    root = Path(value)
    windows = PureWindowsPath(value)
    if not (root.is_absolute() or windows.is_absolute()) or windows.drive.startswith("\\\\"):
        raise ValueError("root must be an absolute path on a local drive")
    if root.parent == root or "%" in value or ".." in windows.parts:
        raise ValueError("root must be a plain folder, not a drive, and hold no % or ..")
    return root


def _account(data: Mapping[str, object]) -> tuple[str, str | None]:
    account = data.get("service_account")
    if not isinstance(account, str) or not account:
        raise ValueError("service_account must name the account the service runs as")
    domain, user = _account_parts(account)
    if (
        not user
        or not domain
        or "@" in account
        or domain.upper() == "NT AUTHORITY"
        or user.lower() in {"localsystem", "system", "localservice", "networkservice"}
    ):
        raise ValueError(
            "service_account must be a dedicated account: DOMAIN\\name$ (gMSA) or "
            ".\\svc-ai-engine, never a built-in one"
        )
    password = data.get("account_password")
    if user.endswith("$"):
        if domain == ".":
            raise ValueError("service_account: a gMSA account needs its domain (DOMAIN\\name$)")
        if password is not None:
            raise ValueError("account_password must be left out: a gMSA account has none")
        return account, None
    if not isinstance(password, str) or not password:
        raise ValueError("account_password is required unless service_account is a gMSA")
    if password == PLACEHOLDER:
        raise ValueError("account_password still holds the placeholder")
    if any(ord(char) < 32 for char in password):
        raise ValueError("account_password holds a control character")
    return account, password


def _table(data: Mapping[str, object], name: str) -> dict[str, str]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ValueError(f"[{name}] must be a table")
    values: dict[str, str] = {}
    for key, value in table.items():
        upper = key.upper()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"[{name}] {key!r} is not a variable name")
        if upper in OWNED:
            raise ValueError(f"[{name}] {upper} is set by the kit and cannot be changed")
        if upper in values:
            raise ValueError(f"[{name}] {upper} appears twice")
        if name == "env" and upper.endswith(SECRET_SUFFIXES):
            raise ValueError(f"[env] {key} is a secret: move it to [secrets]")
        if isinstance(value, bool):
            value = str(value).lower()
        elif isinstance(value, int | float):
            value = str(value)
        if not isinstance(value, str):
            raise ValueError(f"[{name}] {key} must be a string or a number")
        if value == PLACEHOLDER:
            raise ValueError(f"[{name}] {key} still holds the placeholder")
        # XML cannot carry most control characters; a PEM belongs in a file.
        if any(ord(char) < 32 for char in value):
            raise ValueError(f"[{name}] {key} holds a control character")
        values[upper] = value
    return values


def _strings(table: Mapping[str, object], section: str, key: str) -> tuple[str, ...]:
    values = table.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise ValueError(f"[{section}] {key} must be a list of strings")
    return tuple(values)


def _section(data: Mapping[str, object], name: str, keys: frozenset[str]) -> dict[str, object]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ValueError(f"[{name}] must be a table")
    unknown = sorted(set(table) - keys)
    if unknown:
        raise ValueError(f"unknown key in [{name}]: {', '.join(unknown)}")
    return table


def _tls(data: Mapping[str, object]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    table = _section(data, "tls", frozenset({"names", "ips"}))
    names = _strings(table, "tls", "names")
    for name in names:
        if not DNS_NAME.fullmatch(name):
            raise ValueError(f"[tls] names: {name!r} is not a DNS name")
    ips = _strings(table, "tls", "ips")
    for ip in ips:
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError(f"[tls] ips: {ip!r} is not an IP address") from None
    return names, ips


def _firewall(data: Mapping[str, object]) -> tuple[str, ...] | None:
    """`[firewall] allow`: addresses or networks, or exactly `["Any"]`."""
    if "firewall" not in data:
        return None
    table = _section(data, "firewall", frozenset({"allow"}))
    if "allow" not in table:
        raise ValueError("[firewall] allow must list who may reach the engine")
    allow = _strings(table, "firewall", "allow")
    if not allow:
        raise ValueError("[firewall] allow is empty: nobody could reach the engine")
    if PLACEHOLDER in allow:
        raise ValueError("[firewall] allow still holds the placeholder")
    if ANY_ADDRESS in allow:
        if allow != (ANY_ADDRESS,):
            raise ValueError(f'[firewall] allow: "{ANY_ADDRESS}" must be the only entry')
        return allow
    for entry in allow:
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ValueError(
                f"[firewall] allow: {entry!r} is not an address or network (such as "
                '10.0.0.0/8), and "Any" must be written alone'
            ) from None
    return allow


def _iis(data: Mapping[str, object]) -> IisConfig | None:
    """`[iis]`: `host_name`, `ip` and optionally `certificate`."""
    if "iis" not in data:
        return None
    table = _section(
        data, "iis", frozenset({"host_name", "ip", "certificate", "log_retention_days"})
    )
    host_name = table.get("host_name")
    if not isinstance(host_name, str) or not host_name:
        raise ValueError("[iis] host_name must name the host the Backend calls")
    if host_name == PLACEHOLDER:
        raise ValueError("[iis] host_name still holds the placeholder")
    if not DNS_NAME.fullmatch(host_name):
        raise ValueError(f"[iis] host_name: {host_name!r} is not a DNS name")
    certificate = table.get("certificate", "acme")
    if certificate not in IIS_CERTIFICATES:
        raise ValueError(f"[iis] certificate must be one of {', '.join(sorted(IIS_CERTIFICATES))}")
    if certificate == "acme" and "." not in host_name:
        raise ValueError(
            "[iis] host_name must be a public DNS name (with a dot) for a Let's Encrypt "
            'certificate; use certificate = "self-signed" otherwise'
        )
    ip = table.get("ip")
    if not isinstance(ip, str) or not ip:
        raise ValueError(
            f'[iis] ip must be the IPv4 address of the https binding, or "{IIS_ANY_IP}"'
        )
    if ip == PLACEHOLDER:
        raise ValueError("[iis] ip still holds the placeholder")
    if ip != IIS_ANY_IP:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError(f"[iis] ip: {ip!r} is not an IP address") from None
        if address.version != 4:
            raise ValueError(f'[iis] ip: {ip!r} must be an IPv4 address, or "{IIS_ANY_IP}"')
    retention = _bounded(table, "log_retention_days", 30, 3650)
    return IisConfig(
        host_name=host_name.lower(),
        ip=ip,
        certificate=str(certificate),
        log_retention_days=retention,
    )


def _refuse_expandable(values: Mapping[str, str]) -> None:
    """WinSW 2.12 expands `%NAME%` in every `<env>` value and cannot escape it."""
    known = {name.upper() for name in (*os.environ, *values, *OWNED)} | WINSW_VARIABLES
    for key, value in values.items():
        # overlapping matches: an unknown name leaves its closing % to start the next one
        if any(name.upper() in known for name in re.findall(r"(?=%([^%]+)%)", value)):
            raise ValueError(
                f"{key} holds %NAME% of an existing variable, which the service wrapper "
                "would replace; use a value without it"
            )


def load_host_config(path: Path) -> HostConfig:
    """Read and check `host.toml`. Error messages name keys, never values."""
    # utf-8-sig: Notepad on Windows Server 2019 writes a byte-order mark
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    unknown = sorted(set(data) - TOP_KEYS)
    if unknown:
        raise ValueError(f"unknown key in host config: {', '.join(unknown)}")
    account, password = _account(data)
    env = _table(data, "env")
    secrets = _table(data, "secrets")
    both = sorted(set(env) & set(secrets))
    if both:
        raise ValueError(f"in both [env] and [secrets]: {', '.join(both)}")
    inbound, outbound = (secrets.get(name, "").strip() for name in HMAC_SECRETS)
    if not inbound or not outbound or inbound == outbound:
        raise ValueError(f"[secrets] needs distinct {' and '.join(HMAC_SECRETS)}")
    _refuse_expandable({**env, **secrets})
    tls_names, tls_ips = _tls(data)
    firewall_allow = _firewall(data)
    iis = _iis(data)
    return HostConfig(
        root=_root(data.get("root")),
        workers=_bounded(data, "workers", 4, 16),
        max_queued=_bounded(data, "max_queued", 100, 10_000),
        service_account=account,
        account_password=password,
        env=env,
        secrets=secrets,
        tls_names=tls_names,
        tls_ips=tls_ips,
        firewall_allow=firewall_allow,
        iis=iis,
    )


def _port(port: int) -> int:
    if not 1024 <= port <= 65535:
        raise ValueError("port must be from 1024 to 65535")
    return port


def _mode(cfg: HostConfig, mode: str | None) -> str:
    if mode is None or mode == "auto":
        return cfg.mode
    if mode not in MODES:
        raise ValueError(f"mode must be one of auto, {', '.join(MODES)}")
    return mode


def _listener(cfg: HostConfig, port: int, mode: str) -> dict[str, str]:
    if mode == "iis":
        # Behind our IIS site: plain HTTP on loopback only, never reachable from the network.
        return {"AI_ENGINE_HOST": "127.0.0.1", "AI_ENGINE_PORT": str(_port(port))}
    tls = tls_dir(cfg.root)
    # Its own port on every address; the engine answers only /api/ from the network.
    return {
        "AI_ENGINE_HOST": "0.0.0.0",
        "AI_ENGINE_PORT": str(_port(port)),
        "AI_ENGINE_TLS_CERTFILE": str(tls / "cert.pem"),
        "AI_ENGINE_TLS_KEYFILE": str(tls / "key.pem"),
    }


def _environment(cfg: HostConfig, port: int, mode: str | None = None) -> dict[str, str]:
    paths = effective_paths(cfg.root)
    return {
        "AI_ENGINE_ROLE": "stateless",
        "JOB_STORE": "memory",
        "BACKEND_CONTRACT_V2": "true",
        **_listener(cfg, port, _mode(cfg, mode)),
        "STATELESS_WORKERS": str(cfg.workers),
        "STATELESS_MAX_QUEUED": str(cfg.max_queued),
        "STATELESS_DRAIN_SECONDS": str(DRAIN_SECONDS),
        "STATELESS_FLUSH_SECONDS": str(FLUSH_SECONDS),
        "JOB_DEADLINE_SECONDS": "7200",  # `[env]` may override this one
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
        "SCRATCH_DIR": str(paths.scratch),
        "TEMP": str(paths.tmp),
        "TMP": str(paths.tmp),
        "HF_HOME": str(paths.models),
        "HF_HUB_OFFLINE": "1",
        "LEGACY_REPO_ROOT": str(cfg.root / "current" / "app"),
        # The API cost ledger, one file per UTC day. Inside logs\ai-engine, the one log
        # folder the service account may write; the engine creates it on first start.
        "COST_LEDGER_DIR": str(paths.logs / "costs"),
        **cfg.env,
        **cfg.secrets,
    }


def render_service(cfg: HostConfig, *, port: int = DEFAULT_PORT, mode: str | None = None) -> str:
    """The WinSW 2.x XML for the service; `mode` None or `auto` follows `[iis]`."""
    current = cfg.root / "current"
    service = ET.Element("service")

    def add(tag: str, text: str | None = None, parent: ET.Element = service, **attributes: str):
        element = ET.SubElement(parent, tag, attributes)
        element.text = text
        return element

    add("id", SERVICE_ID)
    add("name", "Reading First AI Engine")
    add("description", "OCR and audio jobs for the Reading First Backend (stateless).")
    add("executable", str(current / "venv" / "Scripts" / "python.exe"))
    add("arguments", "-m ai_engine.main")
    add("workingdirectory", str(current / "app"))
    add("startmode", "Automatic")
    add("delayedAutoStart")  # networking and time sync come up first
    for _ in range(3):
        add("onfailure", action="restart", delay="10 sec")
    add("resetfailure", "1 hour")
    add("stoptimeout", f"{STOP_TIMEOUT_SECONDS} sec")
    add("logpath", str(effective_paths(cfg.root).logs))
    log = add("log", mode="roll-by-size")
    add("sizeThreshold", "10240", log)  # KB
    add("keepFiles", "8", log)
    account = add("serviceaccount")
    domain, user = _account_parts(cfg.service_account)
    add("domain", domain, account)
    add("user", user, account)
    if cfg.account_password is not None:
        add("password", cfg.account_password, account)
    add("allowservicelogon", "true", account)
    for name, value in _environment(cfg, port, mode).items():
        add("env", name=name, value=value)
    ET.indent(service)
    return ET.tostring(service, encoding="unicode") + "\n"


def _write(path: Path, text: str) -> None:
    """Replace `path` in one step. The new file takes its folder's permissions."""
    partial = path.with_name(path.name + ".partial")
    try:
        partial.write_text(text, encoding="utf-8")
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def write_paths_json(cfg: HostConfig, out_dir: Path) -> None:
    """`paths.json` for the operations scripts. Paths only, never a secret."""
    services = cfg.root / "services"
    paths = {
        "root": cfg.root,
        "current": cfg.root / "current",
        "releases": cfg.root / "releases",
        "service_dir": services / SERVICE_ID,
        "host_config": services / "host.toml",
        "tls_dir": tls_dir(cfg.root),
        "tls_cert": tls_dir(cfg.root) / "cert.pem",
        "tls_key": tls_dir(cfg.root) / "key.pem",
        "tls_der": tls_dir(cfg.root) / "ai-engine.cer",
        "iis_dir": iis_dir(cfg.root),
        "win_acme_dir": cfg.root / "tools" / "win-acme",
        "iis_logs": cfg.root / "logs" / "iis",
        **asdict(effective_paths(cfg.root)),
    }
    text = json.dumps({key: str(value) for key, value in paths.items()}, indent=2)
    _write(out_dir / "paths.json", text + "\n")


def iis_dir(root: Path) -> Path:
    """The IIS site's own folder: index.html and web.config."""
    return root / "iis"


def render_web_config(template: bytes, port: int) -> bytes:
    """`web.config` with the engine's port; every other byte stays as committed.

    The engine signs the raw path and query, so the rewrite rule must stay exactly as
    written: only the placeholder is replaced (in the rule and in the comment naming it).
    """
    if ENGINE_REWRITE_TARGET not in template:
        raise ValueError("iis/web.config has no rewrite to the engine's loopback port")
    return template.replace(ENGINE_PORT_PLACEHOLDER, str(_port(port)).encode("ascii"))


def write_iis_site(out_dir: Path, port: int, *, source: Path | None = None) -> list[str]:
    """Copy the site's files into `out_dir`; returns the names that changed."""
    source = source or Path(__file__).resolve().parent / "iis"
    changed: list[str] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    names = sorted(path.name for path in source.glob(IIS_PAGES) if path.is_file())
    if "index.html" not in names:
        raise ValueError(f"{source} has no index.html")
    for name in [*names, "web.config"]:
        data = (source / name).read_bytes()
        if name == "web.config":
            data = render_web_config(data, port)
        target = out_dir / name
        try:
            same = target.read_bytes() == data
        except OSError:
            same = False
        if not same:
            partial = target.with_name(target.name + ".partial")
            try:
                partial.write_bytes(data)
                partial.replace(target)
            finally:
                partial.unlink(missing_ok=True)
            changed.append(name)
    return changed


def describe(cfg: HostConfig) -> dict[str, object]:
    """What the installer needs from `host.toml`, without any secret."""
    domain, user = _account_parts(cfg.service_account)
    paths = {key: str(value) for key, value in asdict(effective_paths(cfg.root)).items()}
    return {
        "root": str(cfg.root),
        "account_domain": domain,
        "account_user": user,
        **paths,
        "tls_names": list(cfg.tls_names),
        "tls_ips": list(cfg.tls_ips),
        "firewall_allow": None if cfg.firewall_allow is None else list(cfg.firewall_allow),
        "mode": cfg.mode,
        "iis": None if cfg.iis is None else asdict(cfg.iis),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the AI engine's WinSW service.")
    parser.add_argument("--host-config", required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--out", type=Path, help="the service folder, <root>\\services\\ai-engine")
    action.add_argument("--describe", action="store_true", help="print the non-secret settings")
    action.add_argument("--iis-out", type=Path, help="the IIS site's folder, <root>\\iis")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="from ports.py")
    parser.add_argument("--mode", choices=("auto", *MODES), default="auto")
    args = parser.parse_args(argv)
    try:
        cfg = load_host_config(args.host_config)
        if args.describe:
            print(json.dumps(describe(cfg)))
            return 0
        if args.iis_out is not None:
            changed = write_iis_site(args.iis_out, args.port)
            print(f"iis site files: {', '.join(changed) if changed else 'unchanged'}")
            return 0
        xml = render_service(cfg, port=args.port, mode=args.mode)
        args.out.mkdir(parents=True, exist_ok=True)
        _write(args.out / f"{SERVICE_ID}.xml", xml)
        write_paths_json(cfg, args.out.parent)
    except (OSError, ValueError) as exc:
        print(f"render_service: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {args.out / f'{SERVICE_ID}.xml'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
