"""Produce an offline evidence dashboard. Only --live sends staging requests."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from devtools.v2_lab.runner import run

from .audit import audit, configure, new_report, summarize, validate


async def demo():
    result = {}
    files = await run("HAPPY", result)
    report = new_report("Offline demo")
    for kind, job in zip(("OCR", "AUDIO"), result["jobs"], strict=True):
        report["checks"][kind + " history"] = summarize(job["history"], kind, report)
    report["untimed"] = validate(files)
    report["checks"]["Artifact consistency"] = True
    return report


def write(report, output):
    output.mkdir(parents=True, exist_ok=True)
    data = json.dumps(report, indent=2)
    (output / "report.json").write_text(data, encoding="utf-8")
    template = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    (output / "index.html").write_text(
        template.replace("/*REPORT*/null", data.replace("<", "\\u003c")), encoding="utf-8"
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--live", action="store_true", help="Signed GETs to the configured staging origins"
    )
    mode.add_argument("--preflight", action="store_true", help="Validate environment locally")
    parser.add_argument("--output", type=Path, default=Path("v2-evidence"))
    args = parser.parse_args()
    if args.live or args.preflight:
        try:
            cfg = configure(os.environ)
        except (KeyError, ValueError):
            parser.error("Invalid staging configuration. See specs/045-v2-staging/spec.md.")
        if args.preflight:
            print("Configuration valid. No connections made.")
            return 0
        report = await audit(cfg)
    else:
        report = await demo()
    folder = args.output / ("live" if args.live else "demo")
    write(report, folder)
    print(report["mode"], folder / "index.html")
    return int(not all(report["checks"].values()))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
