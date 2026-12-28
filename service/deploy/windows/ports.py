"""Choose the AI engine's own HTTPS port: one that nothing else on the host uses or reserves.

Standard library only. PowerShell gathers the facts and passes them in as JSON:

    python ports.py --facts <facts.json> [--previous N]

`facts.json` holds `listening` (ports in the Listen state), `excluded_ranges` (the text of
`netsh int ipv4 show excludedportrange protocol=tcp`, or a list of `[start, end]` pairs),
`http_sys` (the text of `netsh http show urlacl` and `netsh http show servicestate`, or a
list of ports) and `iis_bindings` (a list of ports). Missing keys mean "none". It prints the
chosen port.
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


class NoFreePortError(RuntimeError):
    """Every port in the range is taken or reserved."""


@dataclass(frozen=True)
class PortFacts:
    listening: frozenset[int] = frozenset()
    excluded_ranges: tuple[tuple[int, int], ...] = ()
    http_sys: frozenset[int] = frozenset()
    iis_bindings: frozenset[int] = frozenset()

    def is_free(self, port: int, *, ignore_listening: bool = False) -> bool:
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


def choose_port(
    facts: PortFacts,
    *,
    preferred: int = PREFERRED,
    first: int = FIRST,
    last: int = LAST,
    previous: int | None = None,
) -> int:
    """Keep `previous` if it is still ours to use, else `preferred`, else the lowest free port.

    The caller passes `previous` only after stopping our service, so a listener still on it
    is ours on its way out; reservations by others still rule it out.
    """
    if previous is not None and facts.is_free(previous, ignore_listening=True):
        return previous
    if facts.is_free(preferred):
        return preferred
    for port in range(first, last + 1):
        if facts.is_free(port):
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
        http_sys=_ports(data.get("http_sys")),
        iis_bindings=_ports(data.get("iis_bindings")),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Choose the AI engine's HTTPS port.")
    parser.add_argument("--facts", required=True, type=Path, help="JSON file from PowerShell")
    parser.add_argument("--previous", type=int, help="the port the engine used last time")
    args = parser.parse_args(argv)
    try:
        # utf-8-sig: Windows PowerShell 5.1 writes a byte-order mark
        data = json.loads(args.facts.read_text(encoding="utf-8-sig"))
        print(choose_port(facts_from_json(data), previous=args.previous))
    except (OSError, ValueError, TypeError, NoFreePortError) as exc:
        print(f"ports: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
