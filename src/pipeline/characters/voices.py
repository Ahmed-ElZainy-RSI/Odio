"""Fixed voices: each character gets ONE slot (cast role -> Gemini voice + style) for the whole book.

Priority, highest first:
  1. voice_mapping.json from an earlier run: locked, never reassigned (unless --reassign-voices).
  2. the book's existing cast.json, when its audio was already recorded: the role it already has, so the
     existing takes stay valid and nothing is paid twice. Not if that voice does not suit the character
     (a man in a woman's voice): then the rule decides and the change is listed for approval.
  3. the rule: a free slot of the character's gender and age group, preferring the slot made for its role
     (mother -> "mother", male teacher -> "man2"), never one already used by another speaking character of
     the same story. Different stories of a collection may reuse a slot (their characters never meet).
"""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from .lexicon import fold
from .models import (AgeGroup, Character, Gender, ReviewItem, Severity, VoiceAssignment, VoiceMapping,
                     VoiceSlot)

REPO = Path(__file__).resolve().parents[3]
REGISTRY = REPO / "config" / "voices.toml"
NARRATOR_SLOT = "narrator"


def load_slots(path: Path = REGISTRY) -> dict[str, VoiceSlot]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    slots = {}
    for s in data["slot"]:
        slots[s["slot"]] = VoiceSlot(slot=s["slot"], voice=s["voice"], gender=s["gender"], age_group=s["age_group"],
                                     style=s["style"], kind=s["kind"], prefer_roles=s.get("prefer_roles", []),
                                     auditioned=s.get("auditioned", False))
    return slots


def suits(slot: VoiceSlot, ch: Character) -> tuple[bool, str]:
    """Is this voice right for this character? Gender must match when known; a child is never voiced by an
    adult slot nor an adult by a child slot. Elderly characters may take an adult slot of their gender."""
    if slot.kind == "narrator":
        return False, "the narrator's voice is reserved"
    if ch.gender != Gender.unknown and slot.gender != ch.gender:
        return False, f"{ch.gender} character in a {slot.gender} voice"
    age = ch.age_group
    if age == AgeGroup.child and slot.age_group != AgeGroup.child:
        return False, f"child character in an {slot.age_group} voice"
    if age in (AgeGroup.adult, AgeGroup.elderly) and slot.age_group == AgeGroup.child:
        return False, f"{age} character in a child's voice"
    if age == AgeGroup.adult and slot.age_group == AgeGroup.elderly:
        return False, "adult character in an elderly voice"
    return True, ""


KIN_HEADS = {"والد", "والده", "ام", "اب", "ابو", "جد", "جده", "اخ", "اخت", "عم", "عمه", "خال", "خاله"}


def parse_who(names: str) -> list[str]:
    """«عاصم، شادي وهادي» -> 3 people; «والدة عمر ومهند» -> 1 person (one mother of two boys): a «و» splits
    names, but not the owners of a kinship noun."""
    out = []
    for part in names.split("،"):
        p = fold_spaced(part)
        if not p:
            continue
        if p.split()[0] in KIN_HEADS:
            out.append(p)
        else:
            out += [x for x in re.split(r"\s+و", p) if x.strip()]
    return [x.strip() for x in out if x.strip()]


def fold_spaced(s: str) -> str:
    return " ".join(fold(w) for w in s.split() if fold(w))


def _prior_roles(prior: dict | None, chars: list[Character], owners: dict[str, str]) -> dict[str, str]:
    """Character id -> the role the existing cast.json gave them, matched on the names in its «who»."""
    if not prior:
        return {}
    who = {role: parse_who(str(names)) for role, names in prior.get("who", {}).items()}
    out = {}
    for ch in chars:
        keys = {fold(ch.name)} | {fold(a) for a in ch.aliases}
        owner = owners.get(ch.id)
        for role, names in who.items():
            if role not in prior.get("roles", {}):
                continue
            hit = any(k and (k == n or (len(k) >= 3 and k in n.split())) for k in keys for n in names)
            if not hit and owner:  # «والدة ياسر» names the owner
                hit = any(fold(owner) in n and n.startswith(("والده", "ام")) for n in names)
            if hit:
                out[ch.id] = role
                break
    return out


def assign(book: str, chars: list[Character], slots: dict[str, VoiceSlot], existing: VoiceMapping | None,
           prior: dict | None, owners: dict[str, str], reassign: bool = False) -> tuple[VoiceMapping, list[ReviewItem]]:
    review: list[ReviewItem] = []
    locked = {a.char_id: a for a in existing.characters} if existing and not reassign else {}
    prior_roles = _prior_roles(prior, chars, owners)
    used: dict[int, set[str]] = {}
    out: dict[str, VoiceAssignment] = {}
    speaking = sorted([c for c in chars if c.speaks], key=lambda c: (-c.lines, c.first_appearance.page
                                                                     if c.first_appearance else 0))

    def take(ch: Character, slot: VoiceSlot, source: str, note: str = "") -> None:
        out[ch.id] = VoiceAssignment(char_id=ch.id, name=ch.name, slot=slot.slot, voice=slot.voice, style=slot.style,
                                     gender=ch.gender, age_group=ch.age_group, source=source, note=note)
        for st in ch.stories:
            used.setdefault(st, set()).add(slot.slot)

    for ch in speaking:  # 1. locked
        if ch.id in locked and locked[ch.id].slot in slots:
            slot = slots[locked[ch.id].slot]
            ok, why = suits(slot, ch)
            if ok:  # keep where the voice first came from, so a rerun writes the same bytes
                take(ch, slot, locked[ch.id].source, locked[ch.id].note)
            else:  # the character was corrected (e.g. a child, not a man): the lock was a mistake, choose again
                review.append(ReviewItem(kind="voice-changed", severity=Severity.info, char_id=ch.id,
                                         message=f"{ch.name}: locked voice {slot.slot} ({slot.voice}) no longer "
                                                 f"fits ({why}); a suitable voice is chosen again"))
    for ch in speaking:  # 2. the voice it already has in recorded audio
        if ch.id in out or ch.id not in prior_roles or prior_roles[ch.id] not in slots:
            continue
        slot = slots[prior_roles[ch.id]]
        ok, why = suits(slot, ch)
        clash = any(slot.slot in used.get(st, set()) for st in ch.stories)
        if ok and not clash:
            take(ch, slot, "cast.json", "keeps the voice of the existing recording")
        else:
            review.append(ReviewItem(
                kind="unsuitable-voice" if not ok else "voice-clash", severity=Severity.error, char_id=ch.id,
                message=f"{ch.name}: the existing cast.json reads them as «{slot.slot}» ({slot.voice}): "
                        + (why if not ok else "another speaker of the same story already has that voice"),
                suggestion="the proposal gives a suitable voice; re-recording this role is paid: needs approval"))
    for ch in speaking:  # 3. the rule
        if ch.id in out:
            continue
        cands = []
        for slot in slots.values():
            ok, _ = suits(slot, ch)
            if not ok or any(slot.slot in used.get(st, set()) for st in ch.stories):
                continue
            pref = slot.prefer_roles
            rank = (0 if ch.role in pref else 1, pref.index(ch.role) if ch.role in pref else 9,
                    0 if slot.auditioned else 1, list(slots).index(slot.slot))
            cands.append((rank, slot))
        if not cands and ch.age_group == AgeGroup.elderly:  # an old character may take an adult voice
            relaxed = ch.model_copy(update={"age_group": AgeGroup.adult})
            cands = [((1, 9, 0 if s.auditioned else 1, list(slots).index(s.slot)), s) for s in slots.values()
                     if suits(s, relaxed)[0] and not any(s.slot in used.get(st, set()) for st in ch.stories)]
        if cands:
            slot = sorted(cands, key=lambda x: x[0])[0][1]
            note = "" if slot.auditioned else "voice not auditioned yet: listen before paying"
            take(ch, slot, "rule", note)
            if ch.gender == Gender.unknown:
                review.append(ReviewItem(kind="unknown-gender", severity=Severity.warning, char_id=ch.id,
                                         message=f"{ch.name}: gender not stated in the text; voice {slot.slot} "
                                                 "was chosen without it", suggestion="confirm the gender"))
        else:
            review.append(ReviewItem(kind="no-voice", severity=Severity.error, char_id=ch.id,
                                     message=f"{ch.name}: no free suitable voice in its story; the narrator reads "
                                             "their lines", suggestion="add a slot to config/voices.toml"))
    n = slots[NARRATOR_SLOT]
    narrator = VoiceAssignment(char_id="narrator", name="الراوي", slot=n.slot, voice=n.voice, style=n.style,
                               gender=n.gender, age_group=n.age_group, source="config/voices.toml")
    return VoiceMapping(book=book, version="1", narrator=narrator,
                        characters=sorted(out.values(), key=lambda a: a.char_id)), review


def load_mapping(path: Path) -> VoiceMapping | None:
    if not path.exists():
        return None
    return VoiceMapping.model_validate(json.loads(path.read_text(encoding="utf-8")))
