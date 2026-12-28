"""Choosing the engine's own port (Windows deployment kit)."""

from __future__ import annotations

import json
from pathlib import Path

import ports
import pytest

NETSH_EXCLUDED = """
Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
      5357        5357
      9443        9445
     50000       50059     *

* - Administered port exclusions.

"""

NETSH_URLACL = """
URL Reservations:
-----------------

    Reserved URL            : http://+:80/Temporary_Listen_Addresses/
        User: \\Everyone
            Listen: Yes
            Delegate: No
            SDDL: D:(A;;GX;;;WD)

    Reserved URL            : https://+:9446/
        User: NT AUTHORITY\\NETWORK SERVICE
            Listen: Yes
            Delegate: No
"""

NETSH_SERVICESTATE = """
Snapshot of HTTP service state (Server Session View):
    Server session ID: FF00000120000001
        URL groups:
        URL group ID: FE00000140000001
            Registered URLs:
                HTTP://LOCALHOST:5985/WSMAN/
                HTTPS://*:9447/
"""


def test_parse_excluded_ranges_reads_netsh_output():
    assert ports.parse_excluded_ranges(NETSH_EXCLUDED) == (
        (5357, 5357),
        (9443, 9445),
        (50000, 50059),
    )
    assert ports.parse_excluded_ranges("") == ()


def test_parse_urlacl_ports_reads_both_netsh_listings():
    assert ports.parse_urlacl_ports(NETSH_URLACL) == {80, 9446}
    assert ports.parse_urlacl_ports(NETSH_SERVICESTATE) == {5985, 9447}
    assert ports.parse_urlacl_ports("IP:port : 0.0.0.0:9448\nIP:port : [::]:9449") == {
        9448,
        9449,
    }


def test_choose_port_prefers_9443_when_it_is_free():
    assert ports.choose_port(ports.PortFacts()) == 9443


def test_choose_port_skips_every_kind_of_taken_port():
    facts = ports.PortFacts(
        listening=frozenset({9443}),
        excluded_ranges=((9444, 9445),),
        http_sys=frozenset({9446}),
        iis_bindings=frozenset({9447}),
    )
    assert ports.choose_port(facts) == 9448
    for taken in range(9443, 9448):
        assert not facts.is_free(taken)


def test_choose_port_keeps_the_previous_port():
    # Still listening: our own service, stopped just before; the caller guarantees that.
    facts = ports.PortFacts(listening=frozenset({9500}))
    assert ports.choose_port(facts, previous=9500) == 9500
    assert ports.choose_port(ports.PortFacts(), previous=9501) == 9501
    # Someone else reserved it meanwhile: move on.
    reserved = ports.PortFacts(http_sys=frozenset({9500}))
    assert ports.choose_port(reserved, previous=9500) == 9443


def test_choose_port_raises_when_the_range_is_full():
    facts = ports.PortFacts(excluded_ranges=((9443, 9543),))
    with pytest.raises(ports.NoFreePortError):
        ports.choose_port(facts)


def test_command_line_reads_powershell_json_and_prints_the_port(tmp_path: Path, capsys):
    facts = {
        "listening": [9443],
        "excluded_ranges": NETSH_EXCLUDED,
        "http_sys": NETSH_URLACL + NETSH_SERVICESTATE,
        "iis_bindings": [9448],
    }
    path = tmp_path / "facts.json"
    # Windows PowerShell 5.1 writes a byte-order mark
    path.write_text(json.dumps(facts), encoding="utf-8-sig")
    assert ports.main(["--facts", str(path)]) == 0
    assert capsys.readouterr().out.strip() == "9449"
    assert ports.main(["--facts", str(path), "--previous", "9600"]) == 0
    assert capsys.readouterr().out.strip() == "9600"


def test_command_line_reports_a_full_range(tmp_path: Path, capsys):
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"excluded_ranges": [[1, 65535]]}), encoding="utf-8")
    assert ports.main(["--facts", str(path)]) == 1
    assert "9443-9543" in capsys.readouterr().err
