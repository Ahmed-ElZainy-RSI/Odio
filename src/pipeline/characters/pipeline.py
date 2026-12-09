"""One book, twelve stages, in order:

   1 load book            2 extract existing OCR text    3 analyze story context (stories, quotes)
   4 detect characters    5 resolve aliases              6 build the character registry
   7 extract dialogue     8 identify speakers            9 assign fixed voices
  10 validate             11 export JSON                 12 analysis report

Idempotent: the same page records + config + code give byte-identical characters/dialogues/voice_mapping/
cast.proposed files (only the report carries a timestamp). Resumable: a book whose inputs are unchanged since
its last complete run is skipped (state.json holds the fingerprint); paid LLM answers are cached per request.
Read-only on the book: page records and cast.json are never written.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import PIPELINE_VERSION, llm, prior as prior_mod, voices
from .models import (Character, Evidence, Importance, ReviewItem, RunConfig, SegmentKind, SegmentStatus,
                     Severity)
from .registry import build_registry
from . import decisions as decisions_mod
from .speakers import Attributor, learn_genders, speech_drafts, to_segments
from .text import load_book, scan_quotes
from .validate import run_checks

log = logging.getLogger("characters")
OUT = "characters"
FILES = ("characters.json", "dialogues.json", "voice_mapping.json", "character_analysis_report.json",
         "review_required.json", "cast.proposed.json")


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False) + "\n"


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _hash_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16] if p.exists() else "-"


def fingerprint(book_dir: Path, source_hash: str, cfg: RunConfig) -> str:
    code = sorted(Path(__file__).parent.glob("*.py"))
    h = hashlib.sha256()
    for part in [PIPELINE_VERSION, source_hash, cfg.model_dump_json(), _hash_file(voices.REGISTRY),
                 _hash_file(book_dir / "cast.json"), _hash_file(book_dir / decisions_mod.FILE)] + [_hash_file(p) for p in code]:
        h.update(str(part).encode())
    return h.hexdigest()[:16]


def process_book(book_dir: Path, cfg: RunConfig, force: bool = False, reassign: bool = False,
                 client=None) -> dict:
    book_dir = Path(book_dir)
    out = book_dir / OUT
    out.mkdir(exist_ok=True)
    timings: dict[str, float] = {}
    t0 = time.perf_counter()

    def stage(name: str) -> None:
        nonlocal t0
        now = time.perf_counter()
        timings[name] = round((now - t0) * 1000, 1)
        t0 = now
        log.info("stage", extra={"book": book_dir.name, "stage": name, "ms": timings[name]})

    # 1-2 load the book and its existing OCR text (read-only)
    book = load_book(book_dir)
    stage("01-load-book+02-extract-text")
    fp = fingerprint(book_dir, book.source_hash, cfg)
    state_path = out / "state.json"
    if not force and state_path.exists() and all((out / f).exists() for f in FILES):
        st = json.loads(state_path.read_text(encoding="utf-8"))
        if st.get("fingerprint") == fp and st.get("complete"):
            log.info("up to date", extra={"book": book_dir.name})
            return {"book": book_dir.name, "skipped": True, **st.get("summary", {})}
    write_atomic(state_path, _dump({"fingerprint": fp, "complete": False}))

    # 3 context: stories and quoted spans
    quotes = scan_quotes(book)
    stage("03-analyze-context")
    # 4-6 characters, aliases, registry
    reg = build_registry(book, quotes.quotes)
    owners = {reg.characters[k].id: reg.names.get(k.split(":", 2)[2][5:], "")
              for k in reg.characters if k.startswith("noun:") and k.split(":", 2)[2].startswith("name:")}
    prior = prior_mod.load_prior(book_dir) if cfg.use_prior_cast else None
    slots = voices.load_slots()
    char_prior_role = voices._prior_roles(prior, list(reg.characters.values()), owners) if prior else {}
    adopted = prior_mod.adopt_attributes(list(reg.characters.values()), char_prior_role, slots)
    stage("04-06-characters-aliases-registry")
    # 7 dialogue segments
    drafts = speech_drafts(book, reg, quotes.quotes)
    stage("07-extract-dialogue")
    # 8 speakers: two passes, the second with the genders the first one learned from the verbs
    Attributor(book, reg).run(drafts)
    learned = learn_genders(reg, drafts)
    drafts = speech_drafts(book, reg, quotes.quotes)
    att = Attributor(book, reg)
    att.run(drafts)
    drafts, n_decided = decisions_mod.apply(book, reg, drafts, decisions_mod.load(book_dir))
    verb_gender = {}
    segs = to_segments(book, reg, drafts, cfg.threshold)
    density = 1000 * len(drafts) / max(1, len(book.toks))
    narrative = density >= cfg.narrative_min_density
    if not narrative:  # an encyclopedia's quotations are read by the narrator, not by voices
        for s in segs:
            if s.kind != SegmentKind.narration:
                s.status, s.char_id, s.candidate, s.method = SegmentStatus.narrator, "narrator", None, "non-narrative-book"
                s.evidence.append(Evidence(kind="book-type", detail=f"{density:.1f} speech lines per 1,000 words "
                                           f"(< {cfg.narrative_min_density}): non-narrative, narrator only"))
    for s in segs:  # the verb's gender per segment, for the LLM answer check
        d = next((d for d in drafts if book.pages[s.ranges[0].page][s.ranges[0].first].g == d.start), None)
        verb_gender[s.id] = d.verb.gender if d and d.verb else None
    chars = _finalise_characters(reg, segs)
    local_only = [s.model_copy(deep=True) for s in segs]  # measured before the second opinion touches it
    review: list[ReviewItem] = []
    if not narrative:
        review.append(ReviewItem(kind="book-type", severity=Severity.info,
                                 message=f"non-narrative book ({density:.1f} speech lines per 1,000 words): "
                                         "read by the narrator only", suggestion="confirm it is not a story"))
    if prior:
        review += prior_mod.reconcile(segs, prior, char_prior_role, cfg.threshold)
    # always priced (free); sent only with --llm on
    llm_summary = llm.run(book, segs, [c for c in chars if c.speaks or c.mentions >= 2], cfg, out,
                          verb_gender, client=client)
    review += llm_summary.pop("review", [])
    chars = _finalise_characters(reg, segs)
    stage("08-identify-speakers")

    # 9 voices
    existing = None if reassign else voices.load_mapping(out / "voice_mapping.json")
    mapping, vreview = voices.assign(book.title, chars, slots, existing, prior, owners, reassign=reassign)
    review += vreview
    slot_of = {a.char_id: a for a in mapping.characters}
    for s in segs:
        if s.status == SegmentStatus.accepted and s.char_id in slot_of:
            s.voice_id, s.voice = slot_of[s.char_id].slot, slot_of[s.char_id].voice
        elif s.status == SegmentStatus.accepted and s.char_id != "narrator":  # no voice left: narrator reads it
            s.status, s.candidate, s.char_id = SegmentStatus.review, s.char_id, "narrator"
            s.voice_id, s.voice = mapping.narrator.slot, mapping.narrator.voice
        else:
            s.voice_id, s.voice = mapping.narrator.slot, mapping.narrator.voice
    for c in chars:
        c.voice_id = slot_of[c.id].slot if c.id in slot_of else None
    comparison = (prior_mod.compare(local_only, prior, char_prior_role, {k: v.slot for k, v in slot_of.items()})
                  if prior else None)
    stage("09-assign-voices")

    # 10 validate
    cast = cast_proposed(book, chars, segs, mapping, slots, cfg)
    after = load_book(book_dir).source_hash
    checks = run_checks(book, chars, segs, mapping, slots, cast, after, reg.possible_duplicates)
    stage("10-validate")

    # review list
    for s in segs:
        if s.status == SegmentStatus.review:
            who = next((c for c in chars if c.id == s.candidate), None)
            review.append(ReviewItem(
                kind="low-confidence" if s.kind != SegmentKind.group else "group-speech",
                severity=Severity.warning, page=s.page, segment_id=s.id, char_id=s.candidate, text=s.text[:160],
                message=(f"{s.kind}: best guess {who.name if who else 'none'} ({s.confidence:.2f}, {s.method}); "
                         "the narrator reads it for now"),
                suggestion="; ".join(e.detail for e in s.evidence[-3:])[:240]))
    for c in checks:
        if not c.passed and c.severity in ("error", "warning"):
            review.append(ReviewItem(kind=f"check:{c.name}", severity=c.severity, message=c.detail))

    # 11 export
    narrator = Character(id="narrator", name="الراوي", gender="male", age_group="adult", role="narrator",
                         importance=Importance.narrator, voice_id=mapping.narrator.slot, speaks=True,
                         lines=sum(1 for s in segs if s.char_id == "narrator"), confidence=1.0,
                         evidence=[Evidence(kind="rule", detail="every word no character says")])
    kept = [c for c in chars if c.speaks or c.mentions >= 2 or c.role not in {"child", "character"}]
    dropped = [c for c in chars if c not in kept]
    write_atomic(out / "characters.json", _dump({
        "book": book.title, "version": PIPELINE_VERSION,
        "stories": [s.model_dump() for s in book.stories],
        "characters": [narrator.model_dump()] + [c.model_dump() for c in kept]}))
    write_atomic(out / "dialogues.json", _dump({
        "book": book.title, "version": PIPELINE_VERSION, "threshold": cfg.threshold,
        "note": "every token of the book is in exactly one segment, in order; ranges are pNNN.json token "
                "indexes [first, after_last) and ids, the same anchors the word highlighting and audio use",
        "segments": [s.model_dump() for s in segs]}))
    write_atomic(out / "voice_mapping.json", _dump(mapping.model_dump()))
    write_atomic(out / "cast.proposed.json", _dump(cast))
    review_sorted = sorted(review, key=lambda r: ({"error": 0, "warning": 1, "info": 2}[r.severity], r.page or 0))
    write_atomic(out / "review_required.json", _dump({
        "book": book.title, "count": len(review_sorted),
        "items": [r.model_dump() for r in review_sorted]}))
    stage("11-export")

    # 12 report
    summary = _summary(book, chars, segs, checks, llm_summary, comparison, len(review_sorted))
    summary["book_type"] = "story" if narrative else "non-narrative"
    summary["decided_lines"] = n_decided
    summary["speech_per_1000_words"] = round(density, 1)
    report = {
        "book": book.title, "path": str(book_dir), "version": PIPELINE_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_hash": book.source_hash, "fingerprint": fp, "config": cfg.model_dump(),
        "stories": [{"index": s.index, "title": s.title, "pages": [s.pages[0], s.pages[-1]]} for s in book.stories],
        "quotes": {"total": len(quotes.quotes), "stray_closing": len(quotes.stray_close),
                   "unclosed": len(quotes.unclosed)},
        "summary": summary,
        "characters": [{"id": c.id, "name": c.name, "gender": c.gender, "age_group": c.age_group, "role": c.role,
                        "importance": c.importance, "voice_id": c.voice_id, "lines": c.lines,
                        "mentions": c.mentions, "stories": c.stories} for c in kept],
        "discarded_candidates": [{"name": c.name, "mentions": c.mentions, "why": "one mention, never speaks"}
                                 for c in dropped],
        "genders_learned_from_verbs": {reg.characters[k].name: g for k, g in learned.items()},
        "attributes_from_existing_cast": adopted,
        "confidence_histogram": _histogram([s.confidence for s in segs if s.kind != SegmentKind.narration]),
        "checks": [c.model_dump() for c in checks],
        "comparison_with_existing_cast": ({k: v for k, v in comparison.items() if k not in ("rows",)}
                                          if comparison else None),
        "cost": {"paid_calls": llm_summary.get("calls_made", 0), "actual_usd": llm_summary.get("actual_usd", 0.0),
                 "llm": {k: v for k, v in llm_summary.items()},
                 "audio": "none generated: this stage never calls TTS"},
        "timings_ms": timings,
    }
    write_atomic(out / "character_analysis_report.json", _dump(report))
    stage("12-report")
    write_atomic(state_path, _dump({"fingerprint": fp, "complete": True, "summary": summary}))
    return {"book": book_dir.name, "skipped": False, **summary}


def _finalise_characters(reg, segs) -> list[Character]:
    lines = Counter(s.char_id for s in segs if s.status == SegmentStatus.accepted and s.char_id != "narrator")
    cands = Counter(s.candidate for s in segs if s.status == SegmentStatus.review and s.candidate)
    chars = list(reg.characters.values())
    for c in chars:
        c.lines = lines.get(c.id, 0)
        c.speaks = bool(c.lines or cands.get(c.id))
    for story in {st for c in chars for st in c.stories}:
        inside = [c for c in chars if story in c.stories]
        top = max(inside, key=lambda c: (c.lines, c.mentions), default=None)
        for c in inside:
            imp = (Importance.main if c is top and c.mentions >= 3 else
                   Importance.secondary if c.speaks or c.mentions >= 3 else Importance.minor)
            if [Importance.minor, Importance.secondary, Importance.main].index(imp) > \
                    [Importance.minor, Importance.secondary, Importance.main].index(Importance(c.importance)):
                c.importance = imp
    return sorted(chars, key=lambda c: (c.first_appearance.page if c.first_appearance else 0, c.id))


def cast_proposed(book, chars, segs, mapping, slots, cfg) -> dict:
    """cast.json as speak_by_role.py reads it (roles, lines), plus additive keys (FR-011 of spec 037)."""
    by_char = {a.char_id: a for a in mapping.characters}
    lines: dict[str, list] = {}
    for s in segs:
        if s.status == SegmentStatus.accepted and s.char_id in by_char:
            for r in s.ranges:
                lines.setdefault(str(r.page), []).append([r.first, r.after_last, by_char[s.char_id].slot])
    used = {mapping.narrator.slot} | {ln[2] for ls in lines.values() for ln in ls}
    who: dict[str, list[str]] = {}
    for a in mapping.characters:
        if a.slot in used:
            who.setdefault(a.slot, []).append(a.name)
    roles = {k: {"voice": slots[k].voice, "style": slots[k].style} for k in slots if k in used}
    return {
        "who": {k: "، ".join(v) for k, v in who.items()},
        "roles": roles,
        "lines": dict(sorted(lines.items(), key=lambda kv: int(kv[0]))),
        "characters": [{"id": a.char_id, "name": a.name, "role": a.slot} for a in mapping.characters],
        "auto": {"by": f"pipeline.characters {PIPELINE_VERSION} (local analysis"
                       + (f" + {cfg.llm_model}" if cfg.llm == "on" else "") + ")",
                 "threshold": cfg.threshold,
                 "found": sum(len(v) for v in lines.values()),
                 "review": sum(1 for s in segs if s.status == SegmentStatus.review)},
    }


def _histogram(xs: list[float]) -> dict:
    bands = {"0.9-1.0": 0, "0.8-0.9": 0, "0.7-0.8": 0, "0.5-0.7": 0, "0.0-0.5": 0}
    for x in xs:
        k = ("0.9-1.0" if x >= 0.9 else "0.8-0.9" if x >= 0.8 else "0.7-0.8" if x >= 0.7
             else "0.5-0.7" if x >= 0.5 else "0.0-0.5")
        bands[k] += 1
    return bands


def _summary(book, chars, segs, checks, llm_summary, comparison, n_review) -> dict:
    speech = [s for s in segs if s.kind != SegmentKind.narration]
    out = {
        "pages": len(book.pages), "tokens": len(book.toks), "stories": len(book.stories),
        "characters": sum(1 for c in chars if c.speaks or c.mentions >= 2 or c.role not in {"child", "character"}),
        "speaking": sum(1 for c in chars if c.speaks),
        "speech_lines": len(speech),
        "accepted": sum(1 for s in speech if s.status == SegmentStatus.accepted),
        "review": sum(1 for s in speech if s.status == SegmentStatus.review),
        "review_items": n_review,
        "checks_failed": [c.name for c in checks if not c.passed and c.severity == "error"],
        "paid_calls": llm_summary.get("calls_made", 0), "actual_usd": llm_summary.get("actual_usd", 0.0),
        "llm_estimate_usd": llm_summary.get("estimated_usd"),
    }
    if comparison:
        out["agree_with_existing_cast"] = comparison["speaker_agreement_any_confidence"]
        out["agree_accepted"] = comparison["speaker_agreement_accepted"]
    return out
