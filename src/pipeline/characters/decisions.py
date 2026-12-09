"""Hand decisions (adjudication) for one book: <book>/characters_decisions.json.

The automatic analysis is right on most lines; the rest are settled by a reader. A decision is final: the
old cast and the LLM never override it, and it survives reruns (the file sits next to cast.json, outside the
regenerated characters/ folder, and is part of the run fingerprint).

{
  "new_characters": {                       # people the text does not name, e.g. «الشَّابُّ», «غَيْمَةٌ»
    "young_man": {"name": "الشاب", "gender": "male", "age_group": "adult", "role": "man",
                  "first": "p004w003"}
  },
  "lines": [
    {"first": "p011w015", "speaker": "narrator", "note": "two people say it together"},
    {"first": "p016w015", "last": "p016w024", "speaker": "adult_ca5937"},           # fix where it ends
    {"first": "p006w030", "last": "p006w052", "speaker": "mother_aa8530", "add": true} # a line it missed
  ]
}

«first» is the token id the line starts at (its position in the page records), «speaker» a character id
from characters.json, a «new_characters» key, or "narrator". Only spans change; the text never does.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .models import Appearance, Character, Evidence, SegmentKind
from .registry import Registry
from .speakers import Draft
from .text import Book

FILE = "characters_decisions.json"


class DecisionError(ValueError):
    pass


def load(book_dir: Path) -> dict | None:
    p = Path(book_dir) / FILE
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def apply(book: Book, reg: Registry, drafts: list[Draft], dec: dict | None) -> tuple[list[Draft], int]:
    """Returns the drafts with the decisions applied (sorted, non-overlapping) and how many lines were decided."""
    if not dec:
        return drafts, 0
    g_of = {t.id: t.g for t in book.toks}

    def g(tid: str) -> int:
        if tid not in g_of:
            raise DecisionError(f"{book.path.name}: token {tid} is not in the page records")
        return g_of[tid]

    for key, spec in (dec.get("new_characters") or {}).items():
        rkey = f"decided:{key}"
        if rkey in reg.characters:
            continue
        first = g(spec["first"])
        page = book.toks[first].page
        cid = f"{spec.get('role', 'character')}_{hashlib.sha1(rkey.encode()).hexdigest()[:6]}"
        reg.characters[rkey] = Character(
            id=cid, name=spec["name"], aliases=spec.get("aliases", []), gender=spec.get("gender", "unknown"),
            age_group=spec.get("age_group", "unknown"), role=spec.get("role", "character"),
            first_appearance=Appearance(page=page, token_id=spec["first"]), pages=[page],
            stories=[book.story_of(page)], mentions=1, confidence=1.0,
            evidence=[Evidence(kind="decision", detail=spec.get("note", "added by hand: unnamed in the text"))])
    for c in reg.characters.values():  # "characters": {"child_8b23d6": {"gender": "male", "age_group": "child"}}
        for field, value in ((dec.get("characters") or {}).get(c.id) or {}).items():
            if field not in {"name", "gender", "age_group", "role", "aliases"}:
                raise DecisionError(f"{book.path.name}: cannot set {field} of {c.id}")
            setattr(c, field, value)
            c.evidence.append(Evidence(kind="decision", detail=f"{field} set by a reader: {value}", weight=1.0))
    key_of = {c.id: k for k, c in reg.characters.items()}
    key_of.update({k.split(":", 1)[1]: k for k in reg.characters if k.startswith("decided:")})

    by_start = {d.start: d for d in drafts}
    n = 0
    for ln in dec.get("lines") or []:
        a = g(ln["first"])
        d = by_start.get(a)
        if ln.get("add"):
            if d is None:
                d = Draft(a, g(ln["last"]), SegmentKind(ln.get("kind", "direct")))
                drafts.append(d)
                by_start[a] = d
        elif d is None:
            raise DecisionError(f"{book.path.name}: no speech line starts at {ln['first']}")
        if "last" in ln:
            d.end = g(ln["last"])
        if "kind" in ln:
            d.kind = SegmentKind(ln["kind"])
        spk = ln["speaker"]
        if spk == "narrator":
            d.speaker = None
        elif spk in key_of:
            d.speaker = key_of[spk]
        else:
            raise DecisionError(f"{book.path.name}: unknown speaker {spk!r} at {ln['first']}")
        d.decided, d.confidence, d.method = True, 1.0, "decided"
        d.evidence.append(Evidence(kind="decision", detail=ln.get("note", f"settled by a reader: {spk}"),
                                   page=book.toks[a].page, token_id=ln["first"], weight=1.0))
        n += 1
    drafts.sort(key=lambda d: d.start)
    # a decided line that covers an automatic one whole (the reader joined two pieces) absorbs it
    drafts = [y for y in drafts if y.decided or not any(
        x.decided and x is not y and x.start <= y.start and y.end <= x.end for x in drafts)]
    for x, y in zip(drafts, drafts[1:]):
        if y.start <= x.end:
            if getattr(y, "decided", False) and not getattr(x, "decided", False) and y.end >= x.end:
                x.end = y.start - 1  # a decided line wins over the automatic one it overlaps
            else:
                raise DecisionError(f"{book.path.name}: lines overlap at {book.toks[y.start].id}")
    return [d for d in drafts if d.end >= d.start], n
