"""Cast a book's characters onto the Global Voice Registry: deterministic, no per-page choice, no randomness.

Input: the book's characters/characters.json (spec 038, speaker lines adjudicated by hand) plus
config/casting_overrides.json (casting decisions a person made after reading the story, with evidence).
Output: one global voice id per speaking character, with the reason.

Rules (the registry's "casting" block is the data):
  1. class: the role decides (mother -> MOTHER, teacher -> TEACHER/<gender>, tree -> TREE, ...). Any other
     role goes by age and gender, and a child is a BOY/GIRL even if its role says "adult".
  2. order: characters who speak more are cast first (then first appearance, then id): the main boy of a
     story gets BOY_PRIMARY.
  3. no clash: each character takes the first voice of its class chain that no other character sharing a
     story with it already has. Two boys talking get BOY_PRIMARY and BOY_SECONDARY; two mothers get MOTHER
     and ADULT_WOMAN. A character keeps one voice for the whole book.
  4. locks: the golden book's characters keep the voice of their approved recording; an override may also
     pin a voice. A lock is never moved by rule 3.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pipeline import voice_registry

REPO = Path(__file__).resolve().parents[2]
OVERRIDES = REPO / "config" / "casting_overrides.json"
NARRATOR_ID = "narrator"


@dataclass
class Cast:
    char_id: str
    name: str
    voice_id: str
    cls: str
    reason: str
    status: str                     # golden-locked | override | rule | needs-review
    flags: list = field(default_factory=list)


def load_overrides(path: Path = OVERRIDES) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def classify(c: dict, reg: dict, ov: dict | None = None) -> tuple[str, list[str]]:
    ov = ov or {}
    rules = reg["casting"]
    if ov.get("class"):
        return ov["class"], []
    role = ov.get("role") or c.get("role") or ""
    age = ov.get("age_group") or c.get("age_group")
    gender = ov.get("gender") or c.get("gender")
    flags = []
    cls = rules["role_class"].get(role)
    if cls == "TEACHER":
        if gender not in ("male", "female"):
            flags.append("teacher of unknown gender: cast as male")
        return f"TEACHER/{'female' if gender == 'female' else 'male'}", flags
    if cls:
        return cls, flags
    if age == "child":
        if gender not in ("male", "female"):
            flags.append("child of unknown gender: cast as a boy")
        return ("GIRL" if gender == "female" else "BOY"), flags
    if age in ("elderly", "elder") and gender != "female":
        return "ELDERLY_MAN", flags
    if gender not in ("male", "female"):
        flags.append("adult of unknown gender: cast as a man")
    return f"ADULT/{'female' if gender == 'female' else 'male'}", flags


def golden_locks(book_dir: Path, reg: dict) -> dict[str, str]:
    """char_id -> voice id of the voice its lines were actually recorded with (the approved audio)."""
    by_voice = {p["provider_voice_name"]: p["voice_id"] for p in reg["voices"]
                if p["approval_status"] == voice_registry.APPROVED}
    dl = json.loads((book_dir / "characters" / "dialogues.json").read_text(encoding="utf-8"))
    cast_of = {}
    for p in book_dir.glob("p[0-9][0-9][0-9].json"):
        rec = json.loads(p.read_text(encoding="utf-8"))
        cast_of[rec["page"]] = rec.get("cast") or []
    votes: dict[str, dict[str, int]] = {}
    for s in dl["segments"]:
        if s["kind"] == "narration" or s["char_id"] == NARRATOR_ID:
            continue
        for r in s["ranges"]:
            for a, b, _role, voice in cast_of.get(r["page"], []):
                overlap = min(b, r["after_last"]) - max(a, r["first"])
                if overlap > 0 and voice in by_voice:
                    v = votes.setdefault(s["char_id"], {})
                    v[by_voice[voice]] = v.get(by_voice[voice], 0) + overlap
    return {cid: max(v, key=v.get) for cid, v in votes.items()}


def first_page(c: dict) -> int:
    fa = c.get("first_appearance") or {}
    return fa.get("page") or (min(c["pages"]) if c.get("pages") else 9999)


def cast_book(characters: list[dict], reg: dict, overrides: dict | None = None,
              locks: dict[str, str] | None = None) -> dict[str, Cast]:
    overrides, locks = overrides or {}, locks or {}
    chains = reg["casting"]["class_chain"]
    known = voice_registry.profiles(reg)
    speaking = [c for c in characters if c.get("speaks") and c["id"] != NARRATOR_ID]
    speaking.sort(key=lambda c: (-(c.get("lines") or 0), first_page(c), c["id"]))
    out: dict[str, Cast] = {}
    stories = {c["id"]: set(c.get("stories") or []) for c in speaking}

    def taken_by_neighbours(cid: str) -> set[str]:
        return {x.voice_id for other, x in out.items() if stories[other] & stories[cid]}

    for c in speaking:  # locks first: they are fixed points the others must avoid
        ov = overrides.get(c["id"], {})
        cls, flags = classify(c, reg, ov)
        if c["id"] in locks:
            out[c["id"]] = Cast(c["id"], c["name"], locks[c["id"]], cls, "approved recording (golden book)",
                                "golden-locked", flags)
        elif ov.get("voice_id"):
            out[c["id"]] = Cast(c["id"], c["name"], ov["voice_id"], cls, ov.get("reason", "override"),
                                "override", flags)
    for c in speaking:
        if c["id"] in out:
            continue
        ov = overrides.get(c["id"], {})
        cls, flags = classify(c, reg, ov)
        chain = chains.get(cls) or chains["ADULT/male"]
        if chain == ["V001"]:  # narrator-first (production profile): non-human speech is narration
            out[c["id"]] = Cast(c["id"], c["name"], "V001", cls, f"{cls}: read by the narrator (narrator-first)",
                                "narrator-first", flags)
            continue
        busy = taken_by_neighbours(c["id"])
        free = [v for v in chain if v not in busy]
        if free:
            vid = free[0]
            why = (f"{cls}: first voice of its class" if vid == chain[0]
                   else f"{cls}: {', '.join(chain[:chain.index(vid)])} already speak(s) in the same story")
        else:
            vid = chain[0]
            why = f"{cls}: every voice of the class is taken in the story"
            flags = flags + ["voice shared with another speaker of the same story"]
        status = "override" if ov else "rule"
        if ov:
            why = f"{why}; override: {ov.get('reason', '')}"
        if flags:
            status = "needs-review"
        out[c["id"]] = Cast(c["id"], c["name"], vid, cls, why, status, flags)
    for x in out.values():
        if x.voice_id not in known:
            raise ValueError(f"{x.name}: voice {x.voice_id} is not in the registry")
    return out


_DIAC = re.compile(r"[ً-ٰٟـ]")


def plain(s: str) -> str:
    return _DIAC.sub("", s or "").strip()
