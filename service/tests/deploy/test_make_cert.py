"""The engine's own self-signed certificate (Windows deployment kit)."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
from pathlib import Path

import make_cert
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def test_certificate_has_the_names_and_a_fingerprint(tmp_path: Path):
    info = make_cert.make_certificate(
        tmp_path, names=["ai.example.test", "localhost"], ips=["127.0.0.1", "10.0.0.5"]
    )
    assert info.cert_path == tmp_path / "cert.pem"
    assert info.key_path == tmp_path / "key.pem"
    assert info.der_path == tmp_path / "ai-engine.cer"
    cert = x509.load_pem_x509_certificate(info.cert_path.read_bytes())
    assert x509.load_der_x509_certificate(info.der_path.read_bytes()) == cert
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "ai.example.test"
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["ai.example.test", "localhost"]
    assert san.get_values_for_type(x509.IPAddress) == [
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("10.0.0.5"),
    ]
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)
    assert cert.public_key().curve.name == "secp256r1"
    now = dt.datetime.now(dt.UTC)
    assert now - dt.timedelta(minutes=6) < cert.not_valid_before_utc < now
    assert info.not_after == cert.not_valid_after_utc
    assert (info.not_after - now).days in (729, 730)
    expected = cert.fingerprint(hashes.SHA256()).hex(":").upper()
    assert info.sha256_fingerprint == expected
    assert len(expected.split(":")) == 32
    key_text = info.key_path.read_text(encoding="utf-8")
    assert key_text.startswith("-----BEGIN PRIVATE KEY-----")  # PKCS#8, unencrypted
    serialization.load_pem_private_key(key_text.encode(), password=None)


def test_certificate_needs_renewal_near_expiry_or_new_names(tmp_path: Path):
    names, ips = ["localhost"], ["127.0.0.1"]
    assert make_cert.needs_renewal(tmp_path / "cert.pem", names=names, ips=ips)  # missing
    info = make_cert.make_certificate(tmp_path, names=names, ips=ips)
    assert not make_cert.needs_renewal(info.cert_path, names=names, ips=ips)
    assert make_cert.needs_renewal(info.cert_path, names=["other"], ips=ips)
    assert make_cert.needs_renewal(info.cert_path, names=names, ips=["127.0.0.2"])
    assert make_cert.needs_renewal(info.cert_path, names=names, ips=[])
    soon = make_cert.make_certificate(tmp_path, names=names, ips=ips, days=10)
    assert make_cert.needs_renewal(soon.cert_path, names=names, ips=ips)
    assert not make_cert.needs_renewal(soon.cert_path, names=names, ips=ips, within_days=5)


def test_command_line_prints_the_certificate_and_never_the_key(tmp_path: Path, capsys):
    out = tmp_path / "tls"
    args = ["--out", str(out), "--name", "localhost", "--ip", "127.0.0.1"]
    assert make_cert.main(args) == 0
    printed = capsys.readouterr().out
    first = json.loads(printed)
    key_text = (out / "key.pem").read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in printed
    assert key_text.splitlines()[1] not in printed
    assert first["cert_path"] == str(out / "cert.pem")
    assert first["der_path"] == str(out / "ai-engine.cer")
    # Still good: kept as it is.
    assert make_cert.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    # --force, or new names: replaced.
    assert make_cert.main([*args, "--force"]) == 0
    forced = json.loads(capsys.readouterr().out)
    assert forced["sha256_fingerprint"] != first["sha256_fingerprint"]
    assert make_cert.main([*args, "--name", "ai.example.test"]) == 0
    renamed = json.loads(capsys.readouterr().out)
    assert renamed["sha256_fingerprint"] != forced["sha256_fingerprint"]
