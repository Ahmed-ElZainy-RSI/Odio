"""Choose the AI engine's own HTTPS port: one that nothing else on the host uses or reserves.

Standard library only. PowerShell gathers the facts and passes them in as JSON:

    python ports.py --facts <facts.json> [--previous N] [--strict-previous]
        [--first N --last N --preferred N] [--avoid N ...]

`facts.json` holds `listening` (ports in the Listen state), `excluded_ranges` (the text of
`netsh int ipv4 show excludedportrange protocol=tcp`, or a list of `[start, end]` pairs),
`http_sys` (the text of `netsh http show urlacl` and `netsh http show servicestate`, or a
list of ports) and `iis_bindings` (a list of ports, of OTHER sites). In IIS mode it may also
hold `own_ports` (the ports of our own IIS site's bindings: ours, never "taken") and
`own_host_name` (HTTP.sys registrations for our host name are our site's). Missing keys mean
"none". It prints the chosen port.

The default range is the public one, 9443-9543 (preferred 9443). In IIS mode the engine's
internal loopback port comes from 9548-9598 (preferred 9548), avoiding the public port, and
`--strict-previous` keeps the previous internal port only while nothing at all listens on it
(our service is stopped by then).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

PREFERRED = 9443
FIRST = 9443
LAST = 9543
# The engine's loopback port behind IIS.
INTERNAL_PREFERRED = 9548
INTERNAL_FIRST = 9548
INTERNAL_LAST = 9598


class NoFreePortError(RuntimeError):
    """Every port in the range is taken or reserved."""


@dataclass(frozen=True)
class PortFacts:
    listening: frozenset[int] = frozenset()
    excluded_ranges: tuple[tuple[int, int], ...] = ()
    http_sys: frozenset[int] = frozenset()
    iis_bindings: frozenset[int] = frozenset()
    # Our own IIS site's binding ports: they are ours to keep, whoever listens on them.
    own_ports: frozenset[int] = frozenset()

    def is_free(self, port: int, *, ignore_listening: bool = False) -> bool:
        if port in self.own_ports:
            return True
        if not ignore_listening and port in self.listening:
            return False
        if port in self.http_sys or port in self.iis_bindings:
            return False
        return not any(start <= port <= end for start, end in self.excluded_ranges)


def parse_excluded_ranges(text: str) -> tuple[tuple[int, int], ...]:
    """The ranges in `netsh int ipv4 show excludedportrange protocol=tcp` output.

    Data lines are `start end`, optionally followed by `*` (an administered exclusion).
    """
    ranges = []
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s*\*?\s*", line)
        if match:
            start, end = int(match[1]), int(match[2])
            ranges.append((min(start, end), max(start, end)))
    return tuple(ranges)


def parse_urlacl_ports(text: str) -> frozenset[int]:
    """Ports of the URLs in `netsh http show urlacl` or `netsh http show servicestate`.

    Matches `scheme://host:port/` and the `IP:port` form of SSL bindings.
    """
    ports = {int(port) for port in re.findall(r"https?://[^\s/:]+:(\d+)", text, re.IGNORECASE)}
    ports |= {int(port) for port in re.findall(r"(?:\d{1,3}\.){3}\d{1,3}:(\d+)", text)}
    ports |= {int(port) for port in re.findall(r"\]:(\d+)", text)}  # [::]:port
    return frozenset(port for port in ports if 0 < port < 65536)


def without_host(text: str, host_name: str) -> str:
    """HTTP.sys listing lines that do not name `host_name` (our own site's registrations)."""
    needle = host_name.lower()
    return "\n".join(line for line in text.splitlines() if needle not in line.lower())


def choose_port(
    facts: PortFacts,
    *,
    preferred: int = PREFERRED,
    first: int = FIRST,
    last: int = LAST,
    previous: int | None = None,
    strict_previous: bool = False,
    avoid: frozenset[int] = frozenset(),
) -> int:
    """Keep `previous` if it is still ours to use, else `preferred`, else the lowest free port.

    The caller passes `previous` only after stopping our service, so a listener still on it
    is ours on its way out; reservations by others still rule it out. With
    `strict_previous` a listener rules it out too. Ports in `avoid` are never chosen.
    """

    def usable(port: int, *, ignore_listening: bool = False) -> bool:
        return port not in avoid and facts.is_free(port, ignore_listening=ignore_listening)

    if previous is not None and usable(previous, ignore_listening=not strict_previous):
        return previous
    if usable(preferred):
        return preferred
    for port in range(first, last + 1):
        if usable(port):
            return port
    raise NoFreePortError(f"no free TCP port in {first}-{last}")


def _ports(value: object) -> frozenset[int]:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        return parse_urlacl_ports(value)
    if not isinstance(value, Iterable):
        raise ValueError("expected a list of ports")
    return frozenset(int(port) for port in value)


def facts_from_json(data: Mapping[str, object]) -> PortFacts:
    own_host = data.get("own_host_name")
    http_sys = data.get("http_sys")
    if isinstance(own_host, str) and own_host and isinstance(http_sys, str):
        http_sys = without_host(http_sys, own_host)
    excluded = data.get("excluded_ranges")
    if excluded is None:
        ranges: tuple[tuple[int, int], ...] = ()
    elif isinstance(excluded, str):
        ranges = parse_excluded_ranges(excluded)
    else:
        ranges = tuple((int(start), int(end)) for start, end in excluded)  # type: ignore[union-attr]
    return PortFacts(
        listening=_ports(data.get("listening")),
        excluded_ranges=ranges,
        http_sys=_ports(http_sys),
        iis_bindings=_ports(data.get("iis_bindings")),
        own_ports=_ports(data.get("own_ports")),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Choose the AI engine's HTTPS port.")
    parser.add_argument("--facts", required=True, type=Path, help="JSON file from PowerShell")
    parser.add_argument("--previous", type=int, help="the port the engine used last time")
    parser.add_argument(
        "--strict-previous", action="store_true", help="a listener on --previous rules it out"
    )
    parser.add_argument("--first", type=int, default=FIRST)
    parser.add_argument("--last", type=int, default=LAST)
    parser.add_argument("--preferred", type=int, default=PREFERRED)
    parser.add_argument("--avoid", type=int, action="append", default=[], help="never this port")
    args = parser.parse_args(argv)
    try:
        if not 1024 <= args.first <= args.preferred <= args.last <= 65535:
            raise ValueError("need 1024 <= --first <= --preferred <= --last <= 65535")
        # utf-8-sig: Windows PowerShell 5.1 writes a byte-order mark
        data = json.loads(args.facts.read_text(encoding="utf-8-sig"))
        chosen = choose_port(
            facts_from_json(data),
            preferred=args.preferred,
            first=args.first,
            last=args.last,
            previous=args.previous,
            strict_previous=args.strict_previous,
            avoid=frozenset(args.avoid),
        )
        print(chosen)
    except (OSError, ValueError, TypeError, NoFreePortError) as exc:
        print(f"ports: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
