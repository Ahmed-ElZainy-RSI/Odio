"""Which pages of an already voiced book have a character in another voice? Local and free: no API.

    python tools/voice_drift.py "result/دار الريادة/الأمانة"
    python tools/voice_drift.py result --all            # every voiced book under result/
    python tools/voice_drift.py "<book>" --threshold 2.5

Measures the median pitch of every cast stretch (pipeline/voice_check.py) and compares it with the
role's reference: `f0_hz` in cast.json if set, else the median of that role over the whole book.
A stretch more than --threshold semitones away is listed, with the command that voices its pages
again (paid; run_speak_cast.py then re-asks any take that is still off). Writes <book>/voice_drift.json.

Pitch is one feature of a voice; a page that passes can still sound like someone else. Listen to the
listed pages, and to a few that passed, before re-voicing a whole series.
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from pipeline import voice_check  # noqa: E402

DEFAULT_THRESHOLD = 3.0
SKIP_ROLES = {"narrator"}  # a storyteller's pitch moves with the story; only characters are checked


def audit_book(book: Path, threshold: float = DEFAULT_THRESHOLD) -> dict:
    cast = json.loads((book / "cast.json").read_text(encoding="utf-8")) if (book / "cast.json").exists() else {}
    roles = cast.get("roles", {})
    stretches = []
    for f in sorted(book.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(f.read_text(encoding="utf-8"))
        wav = book / (rec.get("audio") or "")
        if rec.get("voice") != "cast" or not wav.is_file():
            continue
        stretches += [s for s in voice_check.audit_page(rec, wav) if s["f0_hz"]]
    by_role: dict[str, list[dict]] = {}
    for s in stretches:
        by_role.setdefault(s["role"], []).append(s)
    out = {"book": book.name, "threshold_st": threshold, "roles": {}, "off": [], "pages": []}
    for role, ss in by_role.items():
        given = roles.get(role, {}).get("f0_hz")
        ref = float(given) if given else statistics.median(s["f0_hz"] for s in ss)
        for s in ss:
            s["drift_st"] = round(voice_check.semitones(s["f0_hz"], ref), 2)
            s["f0_hz"] = round(s["f0_hz"], 1)
        out["roles"][role] = {"voice": ss[0]["voice"], "ref_hz": round(ref, 1),
                              "ref_from": "cast.json f0_hz" if given else "book median",
                              "stretches": len(ss),
                              "spread_st": round(max(s["drift_st"] for s in ss) - min(s["drift_st"] for s in ss), 2)}
        if role in SKIP_ROLES or len(ss) < 2 and not given:
            continue
        out["off"] += [s for s in ss if abs(s["drift_st"]) > threshold]
    out["off"].sort(key=lambda s: (s["page"], s["first"]))
    out["pages"] = sorted({s["page"] for s in out["off"]})
    (book / "voice_drift.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--all", action="store_true", help="every book under path that has cast.json")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    a = ap.parse_args()
    root = Path(a.path) if Path(a.path).is_absolute() else REPO / a.path
    books = sorted(p.parent for p in root.rglob("cast.json")) if a.all else [root]
    total = 0
    for book in books:
        r = audit_book(book, a.threshold)
        if not r["roles"]:
            continue
        print(f"\n{book.relative_to(REPO) if REPO in book.parents else book}")
        for role, info in sorted(r["roles"].items()):
            print(f"  {role:12} {info['voice']:12} ref {info['ref_hz']:6.1f} Hz ({info['ref_from']}), "
                  f"{info['stretches']} stretches, spread {info['spread_st']:.1f} st")
        for s in r["off"]:
            print(f"    p{s['page']:03d} {s['role']:10} {s['f0_hz']:6.1f} Hz  {s['drift_st']:+.1f} st  ({s['seconds']} s)")
        if r["pages"]:
            total += len(r["pages"])
            print(f"  listen, then re-voice by takes (paid, one take per character):"
                  f" python work/audio/run_books.py \"{book}\"")
    print(f"\n{total} page(s) to listen to")
    return 0


if __name__ == "__main__":
    sys.exit(main())
