"""Quality gates: every check is mechanical, runs on every book, and fails loudly (constitution IV).

  coverage            every token of the book is in exactly one segment, in order: no sentence lost or repeated
  text-unchanged      a segment's text is its tokens' txt, and the page records are byte-for-byte as before
  order               segments follow the book; nothing is reordered
  no-invented-people  every character and every speaker points at real tokens of the book
  narrator-not-mixed  no character line contains a speech intro («قَالَ ...:») and every accepted quoted line
                      starts at « and ends at »
  voice-consistency   one character -> one voice in every line of the book, equal to voice_mapping.json
  distinct-voices     two speaking characters of one story never share a voice
  voice-suitability   gender and age of every assigned voice fit the character
  duplicates          two characters with the same or nearly the same name
  cast-compatible     cast.proposed.json is accepted by run_speak_cast.stretches on every page, and every role
                      has a voice and a style ending with the guard sentence
  low-confidence      lines below the threshold (read by the narrator until reviewed)
"""
from __future__ import annotations

from collections import defaultdict

from .lexicon import fold, verb_of
from .models import Check, Segment, SegmentKind, SegmentStatus, Severity, VoiceMapping
from .text import Book
from .voices import suits

STYLE_TAIL = "Speak only the text after the word Text"


def _stretches(n_tokens: int, lines: list) -> list[tuple[int, int, str]]:
    try:  # the real one, when the TTS stack is installed
        from pipeline.run_speak_cast import stretches
    except Exception:  # noqa: BLE001 - same algorithm (kept identical by test_characters_cast_compat)
        stretches = _stretches_copy
    return stretches(n_tokens, lines)


def _stretches_copy(n_tokens: int, lines: list) -> list[tuple[int, int, str]]:
    out, at = [], 0
    for first, last, role in sorted(lines):
        if first < at or last > n_tokens or first >= last:
            raise ValueError(f"line [{first}, {last}] of {role!r} doesn't fit {n_tokens} tokens")
        if first > at:
            out.append((at, first, "narrator"))
        out.append((first, last, role))
        at = last
    if at < n_tokens:
        out.append((at, n_tokens, "narrator"))
    return out


def run_checks(book: Book, chars: list, segs: list[Segment], mapping: VoiceMapping, slots: dict,
               cast: dict, source_hash_after: str, possible_duplicates: list[tuple[str, str]]) -> list[Check]:
    checks: list[Check] = []

    def add(name: str, bad: list, sev: Severity = Severity.error, ok_detail: str = "") -> None:
        checks.append(Check(name=name, passed=not bad, severity=sev if bad else Severity.info,
                            detail="; ".join(map(str, bad[:8])) if bad else ok_detail, count=len(bad)))

    # coverage + order + text
    ids = [t.id for t in book.toks]
    seg_ids: list[str] = []
    bad_text = []
    for s in segs:
        toks = []
        for r in s.ranges:
            row = book.pages[r.page]
            toks += row[r.first: r.after_last]
            if row[r.first].id != r.first_id or row[r.after_last - 1].id != r.last_id:
                bad_text.append(f"{s.id}: range ids do not match the page")
        seg_ids += [t.id for t in toks]
        if " ".join(t.txt for t in toks) != s.text:
            bad_text.append(f"{s.id}: text differs from its tokens")
    missing = len(set(ids) - set(seg_ids))
    dup = len(seg_ids) - len(set(seg_ids))
    add("coverage", ([f"{missing} token(s) in no segment"] if missing else []) +
        ([f"{dup} token(s) in two segments"] if dup else []), ok_detail=f"{len(ids)} tokens, each once")
    add("order", [] if seg_ids == ids else ["segments are not in book order"], ok_detail="book order kept")
    if source_hash_after != book.source_hash:
        bad_text.append("page records changed during the run")
    add("text-unchanged", bad_text, ok_detail="segment text == page tokens; page records untouched")

    # people
    tok_ids = set(ids)
    char_ids = {c.id for c in chars}
    bad = [f"{c.name}: first appearance {c.first_appearance.token_id} not in the book" for c in chars
           if not c.first_appearance or c.first_appearance.token_id not in tok_ids]
    bad += [f"{s.id}: speaker {s.char_id} is not a known character" for s in segs
            if s.char_id != "narrator" and s.char_id not in char_ids]
    bad += [f"{s.id}: accepted with no evidence" for s in segs if s.status == SegmentStatus.accepted
            and s.char_id != "narrator" and not s.evidence]
    add("no-invented-people", bad, ok_detail=f"{len(chars)} characters, all found in the text")

    # narrator not mixed into a character's voice
    bad = []
    for s in segs:
        if s.status != SegmentStatus.accepted or s.char_id == "narrator":
            continue
        words = s.text.split()
        if s.kind in (SegmentKind.direct, SegmentKind.thought) and s.method != "decided":
            if not words[0].lstrip("\"'(").startswith("«") or "»" not in words[-1]:
                bad.append(f"{s.id}: accepted quote does not start at « and end at »")
        for i, w in enumerate(words[1:-1], 1):
            if verb_of(w) and any(x.rstrip("»").endswith(":") for x in words[i: i + 4]) and not \
                    any("«" in x for x in words[:i]):
                bad.append(f"{s.id}: contains a speech intro «{' '.join(words[i:i + 3])}»")
                break
    add("narrator-not-mixed", bad, ok_detail="no narration inside a character's line")

    # voices
    by_char = {a.char_id: a for a in mapping.characters}
    bad = []
    voices_of: dict[str, set[str]] = defaultdict(set)
    for s in segs:
        if s.status == SegmentStatus.accepted and s.char_id != "narrator":
            voices_of[s.char_id].add(s.voice_id or "")
            if s.char_id in by_char and s.voice_id != by_char[s.char_id].slot:
                bad.append(f"{s.id}: voice {s.voice_id} != mapping {by_char[s.char_id].slot}")
    bad += [f"{cid}: {len(v)} voices {sorted(v)}" for cid, v in voices_of.items() if len(v) > 1]
    add("voice-consistency", bad, ok_detail=f"{len(voices_of)} speaking characters, one voice each")

    story_slots: dict[tuple[int, str], set[str]] = defaultdict(set)
    cmap = {c.id: c for c in chars}
    for a in mapping.characters:
        for st in cmap[a.char_id].stories if a.char_id in cmap else []:
            story_slots[(st, a.slot)].add(a.char_id)
    add("distinct-voices", [f"story {st}: {sl} shared by {len(c)} characters" for (st, sl), c in story_slots.items()
                            if len(c) > 1], ok_detail="distinct voices within every story")

    bad = []
    for a in mapping.characters:
        if a.char_id in cmap and a.slot in slots:
            ok, why = suits(slots[a.slot], cmap[a.char_id])
            if not ok:
                bad.append(f"{a.name}: {a.slot} ({a.voice}): {why}")
    add("voice-suitability", bad, ok_detail="every voice fits its character's gender and age")

    names: dict[str, list[str]] = defaultdict(list)
    for c in chars:
        names[fold(c.name)].append(c.id)
    bad = [f"same name «{k}» on {v}" for k, v in names.items() if len(v) > 1 and k]
    bad += [f"«{a[5:]}» / «{b[5:]}» differ by one letter (OCR variant or two people?)" for a, b in possible_duplicates]
    add("duplicates", bad, Severity.warning, ok_detail="no duplicate characters")

    # cast.json compatibility
    bad = []
    for n, row in book.pages.items():
        lines = cast["lines"].get(str(n), [])
        try:
            parts = _stretches(len(row), lines)
            if sum(b - a for a, b, _ in parts) != len(row):
                bad.append(f"p{n}: stretches do not cover the page")
        except ValueError as e:
            bad.append(f"p{n}: {e}")
        bad += [f"p{n}: role {r} has no voice" for _, _, r in lines if r not in cast["roles"]]
    bad += [f"role {r}: style lacks the guard sentence" for r, v in cast["roles"].items()
            if STYLE_TAIL not in v.get("style", "") or not v.get("voice")]
    add("cast-compatible", bad, ok_detail="speak_by_role.py / run_speak_cast.py read it as is")

    low = [s for s in segs if s.status == SegmentStatus.review]
    checks.append(Check(name="low-confidence", passed=True, severity=Severity.info if not low else Severity.warning,
                        detail=f"{len(low)} line(s) read by the narrator until reviewed", count=len(low)))
    return checks
