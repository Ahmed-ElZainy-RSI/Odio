"""The AI engine's own self-signed TLS certificate.

    python make_cert.py --out <root>\\services\\tls --name <dns>... --ip <addr>... [--force]
        [--pfx-password-env NAME]

Writes `key.pem` (PKCS#8, unencrypted: the folder's ACL protects it), `cert.pem` and
`ai-engine.cer` (DER, for the Backend to trust), then prints the certificate's paths,
SHA-256 fingerprint and expiry as JSON. It never prints the key. Without `--force` it keeps
a certificate that is valid for more than 30 days and has the same names. With
`--pfx-password-env NAME` it also writes `ai-engine.pfx`, protected with the password in that
environment variable, for the deploy script to import into IIS's certificate store (IIS mode
with `certificate = "self-signed"`); the deploy script deletes it after the import.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

KEY_FILE = "key.pem"
CERT_FILE = "cert.pem"
DER_FILE = "ai-engine.cer"
PFX_FILE = "ai-engine.pfx"


@dataclass(frozen=True)
class CertInfo:
    key_path: Path
    cert_path: Path
    der_path: Path
    sha256_fingerprint: str
    not_after: dt.datetime

    def to_json(self) -> dict[str, str]:
        return {
            "key_path": str(self.key_path),
            "cert_path": str(self.cert_path),
            "der_path": str(self.der_path),
            "sha256_fingerprint": self.sha256_fingerprint,
            "not_after": self.not_after.isoformat(),
        }


def _fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex(":").upper()


def _info(out_dir: Path, cert: x509.Certificate) -> CertInfo:
    return CertInfo(
        key_path=out_dir / KEY_FILE,
        cert_path=out_dir / CERT_FILE,
        der_path=out_dir / DER_FILE,
        sha256_fingerprint=_fingerprint(cert),
        not_after=cert.not_valid_after_utc,
    )


def _sans(names: Sequence[str], ips: Sequence[str]) -> list[x509.GeneralName]:
    return [
        *(x509.DNSName(name) for name in names),
        *(x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips),
    ]


def _write(path: Path, data: bytes) -> None:
    partial = path.with_name(path.name + ".partial")
    try:
        partial.write_bytes(data)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def make_certificate(
    out_dir: Path, *, names: Sequence[str], ips: Sequence[str], days: int = 730
) -> CertInfo:
    """An ECDSA P-256 self-signed server certificate for `names` and `ips`."""
    if not names:
        raise ValueError("at least one DNS name is required")
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(_sans(names, ips)), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    _write(
        out_dir / KEY_FILE,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    _write(out_dir / CERT_FILE, cert.public_bytes(serialization.Encoding.PEM))
    _write(out_dir / DER_FILE, cert.public_bytes(serialization.Encoding.DER))
    return _info(out_dir, cert)


def _load(cert_pem: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(cert_pem.read_bytes())


def needs_renewal(
    cert_pem: Path, *, names: Sequence[str], ips: Sequence[str], within_days: int = 30
) -> bool:
    """True if the certificate is missing, unreadable, expiring soon, or for other names."""
    try:
        cert = _load(cert_pem)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (OSError, ValueError, x509.ExtensionNotFound):
        return True
    expires_soon = cert.not_valid_after_utc - dt.datetime.now(dt.UTC) < dt.timedelta(
        days=within_days
    )
    have_names = set(san.get_values_for_type(x509.DNSName))
    have_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    want_ips = {str(ipaddress.ip_address(ip)) for ip in ips}
    return expires_soon or have_names != set(names) or have_ips != want_ips


def write_pfx(out_dir: Path, password: bytes) -> Path:
    """`ai-engine.pfx` from `key.pem` and `cert.pem`, in the PKCS#12 form every Windows
    Server release imports (3DES and SHA-1 MAC: the password, not the cipher, guards it on
    its way to the store, and the file is deleted after the import)."""
    if not password:
        raise ValueError("the PFX password is empty")
    key = serialization.load_pem_private_key((out_dir / KEY_FILE).read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("key.pem is not an EC key")
    cert = _load(out_dir / CERT_FILE)
    encryption = (
        serialization.PrivateFormat.PKCS12.encryption_builder()
        .kdf_rounds(50000)
        .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
        .hmac_hash(hashes.SHA1())
        .build(password)
    )
    data = pkcs12.serialize_key_and_certificates(b"ai-engine", key, cert, None, encryption)
    path = out_dir / PFX_FILE
    _write(path, data)
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Make the AI engine's TLS certificate.")
    parser.add_argument("--out", required=True, type=Path, help="<root>\\services\\tls")
    parser.add_argument("--name", action="append", required=True, help="a DNS name (repeat)")
    parser.add_argument("--ip", action="append", default=[], help="an IP address (repeat)")
    parser.add_argument("--days", type=int, default=730)
    parser.add_argument("--force", action="store_true", help="replace a certificate still good")
    parser.add_argument(
        "--pfx-password-env", metavar="NAME", help="also write ai-engine.pfx with this password"
    )
    args = parser.parse_args(argv)
    try:
        cert_pem = args.out / CERT_FILE
        key_pem = args.out / KEY_FILE
        if (
            args.force
            or not key_pem.is_file()
            or needs_renewal(cert_pem, names=args.name, ips=args.ip)
        ):
            info = make_certificate(args.out, names=args.name, ips=args.ip, days=args.days)
        else:
            info = _info(args.out, _load(cert_pem))
        result = info.to_json()
        if args.pfx_password_env:
            password = os.environ.get(args.pfx_password_env, "")
            result["pfx_path"] = str(write_pfx(args.out, password.encode("utf-8")))
    except (OSError, ValueError) as exc:
        print(f"make_cert: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
