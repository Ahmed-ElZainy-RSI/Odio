"""Apply a book's reviewed fixes to its STAGED copy (result/audiobook_v1/دار الريادة/<book>/book), never the source.

    python tools/audiobook/book_fixes.py --book الثقة

Fixes live in config/book_fixes/<book>.json (one file per book, written after reading every page):
  "say":   {"<page>": {"<token index>": ["<printed>", "<spoken>"]}}  TTS-only pronunciation of a misprint;
           the printed text the reader shows is unchanged. The printed form is checked before anything is set.
  "lines": {"<page>": [[first, after_last, "<role>"]]}             direct human speech the cast missed
           (e.g. collective speech: the voice of one participant, APPROVED_BASELINE_V1). A line with the
           same span as an existing one recasts it (two characters of one story must not share a voice).
Safe to run again (idempotent).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "result" / "audiobook_v1" / "دار الريادة"
FIXES = REPO / "config" / "book_fixes"


def apply(name: str) -> dict:
    book = OUT / name / "book"
    fx = json.loads((FIXES / f"{name}.json").read_text(encoding="utf-8"))
    cast_p = book / "cast.json"
    cast = json.loads(cast_p.read_text(encoding="utf-8"))
    added = 0
    for page, lines in fx.get("lines", {}).items():
        cur = cast["lines"].setdefault(page, [])
        for ln in lines:
            if ln[2] not in cast["roles"]:
                raise SystemExit(f"p{page}: role {ln[2]} is not in the cast")
            if any(a < ln[1] and ln[0] < b for a, b, _ in cur if [a, b] != ln[:2]):
                raise SystemExit(f"p{page}: line {ln} overlaps {cur}")
            same_span = [c for c in cur if c[:2] == ln[:2]]
            if same_span and same_span[0][2] != ln[2]:     # recast: the same line, another approved voice
                same_span[0][2] = ln[2]
                added += 1
            elif not same_span:
                cur.append(ln)
                added += 1
        cur.sort()
    cast_p.write_text(json.dumps(cast, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    n = 0
    for page, fixes in fx.get("say", {}).items():
        p = book / f"p{int(page):03d}.json"
        rec = json.loads(p.read_text(encoding="utf-8"))
        for i, (printed, say) in fixes.items():
            tok = rec["tokens"][int(i)]
            if tok["txt"] != printed:
                raise SystemExit(f"{name} p{page} token {i} is {tok['txt']!r}, expected {printed!r}")
            if tok.get("say") != say:
                tok["say"] = say
                n += 1
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return {"book": name, "say_set": n, "lines_added": added}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", required=True)
    for name in ap.parse_args().book:
        print(apply(name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
