"""The book's existing cast.json (one Gemini request per book, already paid for) as a second opinion.

Compared by *identity*, not by role name: the old cast's «who» says which names a role stands for, so a
segment agrees when the old cast gave its span the role of the same character. (Comparing role names would
call «السيد مجدي» a disagreement just because the old cast put a man in the female «teacher» voice.)

Metrics are measured on the local result *before* the second opinion touches it, so the reported local
accuracy is not inflated by the thing it is compared with.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .models import Evidence, ReviewItem, Segment, SegmentKind, SegmentStatus, Severity

PROMOTE = 0.1  # agreement adds this much confidence (two independent methods agree)


def load_prior(book_dir: Path) -> dict | None:
    p = Path(book_dir) / "cast.json"
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return data if isinstance(data.get("lines"), dict) else None


def prior_role(prior: dict, seg: Segment) -> str:
    """The old cast's role over this segment's tokens, by majority ('narrator' where it gave no role)."""
    votes: Counter = Counter()
    for r in seg.ranges:
        lines = prior["lines"].get(str(r.page), [])
        for i in range(r.first, r.after_last):
            role = next((ro for a, b, ro in lines if a <= i < b), "narrator")
            votes[role] += 1
    return votes.most_common(1)[0][0] if votes else "narrator"


def prior_spans(prior: dict) -> list[tuple[int, int, int, str]]:
    return [(int(p), a, b, ro) for p, ls in prior["lines"].items() for a, b, ro in ls]


def compare(segs: list[Segment], prior: dict, char_prior_role: dict[str, str],
            slot_of: dict[str, str] | None = None) -> dict:
    """How the local speakers compare with the old cast, line by line: by identity when the old cast's «who»
    names the character, else by the voice slot the character got (same role names, same registry)."""
    speech = [s for s in segs if s.kind != SegmentKind.narration]
    covered = set()
    rows = []
    for s in speech:
        role = prior_role(prior, s)
        who = s.char_id if s.status == SegmentStatus.accepted else s.candidate
        mine = (char_prior_role.get(who) or (slot_of or {}).get(who)) if who else None
        for r in s.ranges:
            for a, b, ro in [(a, b, ro) for a, b, ro in prior["lines"].get(str(r.page), [])
                             if a < r.after_last and b > r.first]:
                covered.add((r.page, a, b))
        rows.append({"segment": s.id, "page": s.page, "status": s.status, "kind": s.kind, "confidence": s.confidence,
                     "prior": role, "local": mine or ("narrator" if not who else "?"), "char": who,
                     "agree": role != "narrator" and mine == role})
    voiced_prior = [r for r in rows if r["prior"] != "narrator"]
    with_guess = [r for r in voiced_prior if r["char"]]
    accepted = [r for r in voiced_prior if r["status"] == "accepted"]
    missed = [x for x in prior_spans(prior) if (x[0], x[1], x[2]) not in covered]
    return {
        "prior_lines": sum(len(v) for v in prior["lines"].values()),
        "local_speech_segments": len(speech),
        "matched_lines": len(voiced_prior),
        "prior_lines_not_found_locally": len(missed),
        "speaker_agreement_any_confidence": _ratio(sum(r["agree"] for r in with_guess), len(with_guess)),
        "speaker_agreement_accepted": _ratio(sum(r["agree"] for r in accepted), len(accepted)),
        "accepted_lines": len(accepted),
        "local_only_speech": sum(1 for r in rows if r["prior"] == "narrator"),
        "rows": rows,
        "missed": [{"page": p, "first": a, "after_last": b, "role": ro} for p, a, b, ro in missed],
    }


def _ratio(a: int, b: int) -> dict:
    return {"agree": a, "of": b, "rate": round(a / b, 3) if b else None}


def reconcile(segs: list[Segment], prior: dict, char_prior_role: dict[str, str], threshold: float) -> list[ReviewItem]:
    """Two methods agree -> more confidence; they name different people -> the narrator reads it, for review."""
    review = []
    for s in segs:
        if s.kind in (SegmentKind.narration, SegmentKind.group) or s.method == "decided":
            continue  # a reader's decision is final
        who = s.char_id if s.status == SegmentStatus.accepted else s.candidate
        if not who:
            continue
        role = prior_role(prior, s)
        mine = char_prior_role.get(who)
        if role == "narrator" or mine is None:
            s.evidence.append(Evidence(kind="prior-cast", detail=f"old cast: {role}; no comparison possible"))
            continue
        if role == mine:
            s.confidence = round(min(0.97, s.confidence + PROMOTE), 3)
            s.evidence.append(Evidence(kind="prior-cast", detail=f"old cast agrees ({role})", weight=PROMOTE))
            # an unquoted line's end is a guess: accepted only when the old cast has exactly the same span
            same_span = all(any(a == r.first and b == r.after_last for a, b, _ in
                                prior["lines"].get(str(r.page), [])) for r in s.ranges)
            ok_kind = s.kind in (SegmentKind.direct, SegmentKind.thought) or same_span
            if s.status == SegmentStatus.review and s.confidence >= threshold and ok_kind:
                s.status, s.char_id, s.candidate = SegmentStatus.accepted, who, None
                if s.kind == SegmentKind.unquoted:
                    s.evidence.append(Evidence(kind="prior-cast", detail="old cast has exactly this span",
                                               weight=0.1))
        else:
            s.evidence.append(Evidence(kind="prior-cast", detail=f"old cast says {role}, local says {mine}",
                                       weight=-0.3))
            if s.status == SegmentStatus.accepted:
                s.status, s.candidate, s.char_id = SegmentStatus.review, who, "narrator"
            review.append(ReviewItem(kind="methods-disagree", severity=Severity.warning, page=s.page,
                                     segment_id=s.id, text=s.text[:120],
                                     message=f"old cast: {role}; local analysis: {mine}",
                                     suggestion="decide by reading the page; the narrator reads it meanwhile"))
    return review


def adopt_attributes(chars: list, char_prior_role: dict[str, str], slots: dict) -> dict[str, str]:
    """Where the text says nothing, the old cast's role says who someone is: «نجوى» read as the mother is an
    adult woman. Only an unknown gender or an age that was a default is filled in; what the text states
    (a title, a kinship noun, a verb) is never overridden, so a wrong old role cannot spread."""
    out = {}
    for c in chars:
        role = char_prior_role.get(c.id)
        if not role or role not in slots or role == "narrator":
            continue
        slot = slots[role]
        changed = []
        if c.gender == "unknown":
            c.gender = slot.gender
            changed.append(f"gender {slot.gender}")
        default_age = any(e.kind == "default-age" for e in c.evidence)
        if default_age and c.age_group != slot.age_group:
            c.age_group = slot.age_group
            c.evidence = [e for e in c.evidence if e.kind != "default-age"]
            changed.append(f"age {slot.age_group}")
            if c.role == "child" and slot.age_group != "child":
                c.role = "adult"
        if changed:
            c.evidence.append(Evidence(kind="prior-cast", detail=f"old cast reads them as «{role}»: "
                                       + ", ".join(changed), weight=0.1))
            out[c.name] = ", ".join(changed)
    return out
