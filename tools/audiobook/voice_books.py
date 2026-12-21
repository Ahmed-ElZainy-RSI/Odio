"""THE FIXED WAY TO MAKE A BOOK (frozen 2026-12-12, user request: run it later without changing any code).

One command per book, from the Odio folder:

    python tools/audiobook/voice_books.py estimate --book الشجاعة                       (free: size + expected cost)
    python tools/audiobook/voice_books.py run --book الشجاعة --approve --budget-usd 0.30  (paid, Gemini TTS only)

or double-click / call  run_voice.bat الشجاعة 0.30

`run` does, in order, and skips what is already done (every paid recording is cached, so a stopped run that is
started again pays only for what it does not have yet):
  1. prepare  copy the book into result/audiobook_v1/voice/<book>/book (the original book is never touched)
              and set the ACTIVE narrator profile for every narrator line; a book made with an earlier profile
              is switched to the active one (its earlier file is kept in voice/<book>/versions/);
  2. record   Gemini TTS, voice Puck + the prompt the user chose by ear (2.4.0: the user's Arabic prompt,
              config/narrator_profile_v2.json, locked by its hashes), seed 576983389, takes of <= 1100 chars;
              approved character voices come
              from their saved takes; stops BEFORE the actual spend of the run passes --budget-usd, and before
              the project ledger passes its cap (result/audiobook_v1/spend_ledger.json);
  3. finish   loudness, word timing, page-boundary check on the real audio, <book>.html, and a playback check
              of the HTML (html_verify.json);
  3b. narrator  every narrator line measured on the page audio (2026-12-13, «صوت الراوى يكون مظبوط 100%»): a line
              off the narrator's 140 Hz (> +2 st or < -3 st, >= 2 s) is recorded again alone with a calm hint,
              else sentence by sentence, else with the closing-line hint; then one free re-cut and finish.
              Lines still off are in narrator_fix.json. Free check: `check-narrator --book X`;
              paid alone: `fix-narrator --book X --approve [--budget-usd 0.10]`;
  3c. copy    the book's HTML to Desktop/RSI Audiobooks/الجديد (where the user listens);
  4. dashboard/rsi-audiobook-dashboard.html is rebuilt (the book library), and the copy to send to others:
     للمدير/ (RSI-Library.html + each book's file, audio and images inside) and للمدير.zip.

A book that has never been staged (no result/audiobook_v1/دار الريادة/<book>/cast.registry.json) needs the
character/dialogue step first:  python tools/audiobook/run_audiobook.py analyze --book <book>

The single steps stay available: prepare | record | finish (same arguments).

A line the book's take skipped or garbled is recorded again on its own (paid, a few cents at most):
    python tools/audiobook/voice_books.py redo-line --book التسامح --page 25 --first 0 --approve --budget-usd 0.05
(--first: the index of the line's first word on the page, as in cast.json "lines"); the book is then cut again
from its saved takes (free) and finished. Speech the model adds that is not in the text is left out when a take
is cut (speak_by_role.cut_take) and listed per page ("left out, not in the text").
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(Path(__file__).resolve().parent)]

STAGED = REPO / "result" / "audiobook_v1" / "دار الريادة"
VOICE = REPO / "result" / "audiobook_v1" / "voice"   # under audiobook_v1: its spend counts in the ledger
GOLDEN = REPO / "result" / "دار الريادة" / "الأمانة"
SKIP = {"audio_before_level", "check_pages", "characters", "ocr", "raw"}


CHARACTER_SAMPLE = Path(__file__).resolve().parents[2] / "result" / "audiobook_v1" / "voice_samples" / "الثقة" / "book"
CHARACTER_PROMPTS = Path(__file__).resolve().parents[2] / "config" / "character_prompts"
# a cast role with no voice_id (the golden book's cast): its registry role by the cast's own role name
ROLE_BY_NAME = {"mother": "MOTHER", "father": "FATHER", "boy": "BOY_PRIMARY", "boy2": "BOY_SECONDARY",
                "boy3": "BOY_TERTIARY", "girl": "GIRL_SECONDARY", "girl2": "GIRL_TERTIARY",
                "little_girl": "GIRL_PRIMARY", "teacher": "FEMALE_TEACHER"}


def character_rules(name: str, role: dict) -> str:
    """The user's Arabic instructions for a character (config/character_prompts/ar_rules.txt), with the voice
    identity line of its registry role (identities.json): mother, father, boys, girls, teachers, men, any other."""
    reg = json.loads((Path(__file__).resolve().parents[2] / "config" / "voice_registry.json")
                     .read_text(encoding="utf-8"))["voices"]
    by_id = {v["voice_id"]: v["role"] for v in reg}
    by_voice = {}  # a cast with no voice_id (الأمانة): the registry role of its Gemini voice, when only one has it
    for v in reg:
        by_voice.setdefault(v.get("provider_voice_name"), set()).add(v["role"])
    one = {k: next(iter(r)) for k, r in by_voice.items() if k and len(r) == 1}
    kind = by_id.get(role.get("voice_id")) or ROLE_BY_NAME.get(name) or one.get(role.get("voice"))
    lines = json.loads((CHARACTER_PROMPTS / "identities.json").read_text(encoding="utf-8"))
    rules = (CHARACTER_PROMPTS / "ar_rules.txt").read_text(encoding="utf-8")
    return rules.replace("{identity}", lines.get(kind) or lines["_other"])


def apply_character_rules(cast: dict, dst: Path) -> None:
    """Every character gets the user's Arabic instructions (2026-12-13), and its pitch is matched to the sample
    the user chose them on (الثقة p10-13), not to الأمانة's older voices."""
    for r, role in cast["roles"].items():  # the user's instructions for every character (2026-12-13)
        if r != "narrator":
            role["rules_ar"] = character_rules(r, role)
    # with those instructions the voices come out higher than in الأمانة (the user chose them by ear on the
    # الثقة p10-13 sample, 2026-12-13): that sample is the pitch reference of the roles it has; the others none
    sample = json.loads((CHARACTER_SAMPLE / "takes" / "takes.json").read_text(encoding="utf-8"))
    ref_roles = sorted({t["role"] for t in sample if t.get("f0_hz")} & (set(cast["roles"]) - {"narrator"}))
    cast["voice_reference_roles"] = ref_roles
    cast["voice_reference_range"] = {r: v for r, v in (cast.get("voice_reference_range") or {}).items()
                                     if r in ref_roles}
    if ref_roles:
        cast["voice_reference"] = os.path.relpath(CHARACTER_SAMPLE, dst).replace("\\", "/")
    else:
        cast.pop("voice_reference", None)


def prepare(name: str) -> Path:
    from pipeline import narrator_profile as npf
    # الأمانة lives in its source folder (the golden book): copied, never changed (user request 2026-12-12:
    # the same narrator in every book)
    src = GOLDEN if name == GOLDEN.name else STAGED / name / "book"
    dst = VOICE / name / "book"
    if dst.exists():
        raise SystemExit(f"{dst} exists: not overwritten")
    shutil.copytree(src, dst, ignore=lambda d, names: [n for n in names if n in SKIP or n.endswith(".html")])
    for f in dst.rglob("usage.jsonl"):  # the source's spend is already counted: the copy starts its own log
        f.rename(f.with_name("usage.jsonl.source_copy"))
    cast = json.loads((dst / "cast.json").read_text(encoding="utf-8"))
    for k in ("narrator_profile", "narrator_take_max_chars", "identity_check"):
        cast.pop(k, None)
    cast["voice_reference"] = os.path.relpath(GOLDEN, dst).replace("\\", "/")
    cast["voice_reference_roles"] = [r for r in cast.get("voice_reference_roles") or [] if r != "narrator"]
    cast["voice_reference_range"] = {r: v for r, v in (cast.get("voice_reference_range") or {}).items()
                                     if r != "narrator"}
    if not cast["voice_reference_roles"]:
        cast.pop("voice_reference", None)
    cast = npf.apply_to_cast(cast, npf.load())
    cast.pop("identity_check", None)
    apply_character_rules(cast, dst)
    (dst / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{name}: prepared {dst}  (narrator {cast['narrator_profile']['version']} "
          f"{cast['narrator_profile']['prompt_variant']})")
    return dst


def _state(dst: Path, state: str, why: str = "") -> None:
    """recording | stopped | recorded: what the dashboard shows for a book being made (read by build_library)."""
    from datetime import datetime, timezone
    (dst / "record_state.json").write_text(json.dumps(
        {"state": state, "why": why, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        ensure_ascii=False, indent=1), encoding="utf-8")


def record(name: str, budget: float) -> int:
    import run_audiobook as ra
    from pipeline import speak_by_role, usage
    dst = VOICE / name / "book"
    speak_by_role.BUDGET = ra.ledger_budget(budget, ra.measured_cost()["usd_per_char"], None, run_cap_usd=budget,
                                            book=dst)  # this book's own spend: books may record side by side
    before, started = ra.ledger_spent(), ra.now()
    _state(dst, "recording")
    try:
        with usage.recording(dst, "tts-gemini-takes"):
            summary = speak_by_role.voice_book(speak_by_role.make_client(), dst)
    except speak_by_role.BudgetExceeded as e:
        _state(dst, "stopped", str(e))
        total = ra.ledger_note("voice (stopped)", name, before, book=dst, since=started)
        print(f"STOPPED before passing the budget: {e}. This run ${total['run_usd']:.4f}; ledger ${total['usd']}")
        return 2
    _state(dst, "recorded")
    # this book's own spend (another book may be recording at the same time); the ledger total counts every book
    total = ra.ledger_note("voice", name, before, book=dst, since=started)
    print(f"{name}: {summary['takes']} takes; this run ${total['run_usd']:.4f}; "
          f"ledger ${total['usd']}, ${total['left_usd']} left")
    for t in summary["check"]:
        print(f"  CHECK {t['take']}: {'; '.join(t['problems'])}")
    return 0


REDO_TRIES = 3  # takes of the line at most (each a new seed); an empty answer is retried inside a take for free
WORD_FOUND = 0.6  # a word of the line counts as said when this much of its letters is in what Whisper heard


_UNITS = {"واحد": 1, "احد": 1, "احدي": 1, "اثنان": 2, "اثنين": 2, "اثنا": 2, "اثني": 2, "اثن": 2, "ثلاث": 3,
          "ثلاثه": 3, "اربع": 4, "اربعه": 4, "خمس": 5, "خمسه": 5, "ست": 6, "سته": 6, "سبع": 7, "سبعه": 7,
          "ثمان": 8, "ثماني": 8, "ثمانيه": 8, "تسع": 9, "تسعه": 9, "عشر": 10, "عشره": 10}
_TENS = {"عشرين": 20, "عشرون": 20, "ثلاثين": 30, "ثلاثون": 30, "اربعين": 40, "اربعون": 40, "خمسين": 50,
         "خمسون": 50, "ستين": 60, "ستون": 60, "سبعين": 70, "سبعون": 70, "ثمانين": 80, "ثمانون": 80,
         "تسعين": 90, "تسعون": 90}


def heard_numbers(words: list[str]) -> list[int]:
    """The numbers in what Whisper heard, spoken as words («إثنان وعشرين» = 22, «إحدى عشر» = 11), in order."""
    out, cur = [], None
    for w in words:
        tens = _TENS.get(w) or (w[:1] == "و" and _TENS.get(w[1:]))
        if tens and cur is not None and cur < 10:
            out[-1], cur = cur + tens, None
        elif tens:
            out.append(tens); cur = None
        elif w in ("عشر", "عشره") and cur is not None and cur < 10:
            out[-1], cur = cur + 10, None
        elif w in _UNITS:
            out.append(_UNITS[w]); cur = _UNITS[w]
        else:
            cur = None
    return out


def missing_words(line) -> list[str]:
    """The line's words not found in what Whisper heard of it, compared as one string of letters: Whisper joins,
    splits and respells the words of a short line («أتل ولدان للعمراضي» for «أَتَىَ الوَلَدَانِ للعَمِّ «رَاضِي»», التسامح
    p25 2026-12-12: three complete takes that word-by-word matching called 2-3 of 7 words heard)."""
    from difflib import SequenceMatcher
    from pipeline import page_boundary as pb
    words = [pb.norm(w) for t in line.tokens for w in (t.get("say") or t["txt"]).split() if pb.norm(w)]
    # a number printed as digits is spoken as words: the numbers heard must be the printed ones, in order
    # («22 - 24» read «إثنان وعشرين إلى سبعة وعشرين», حسن الخلق p2 2026-12-13)
    digits = [w for w in words if w.isdigit()]
    out = []
    if digits:
        heard = heard_numbers([pb.norm(w["text"]) for w in line.words])
        k = 0
        for d in digits:
            while k < len(heard) and heard[k] != int(d):
                k += 1
            if k == len(heard):
                out.append(d)
            else:
                k += 1
        words = [w for w in words if not w.isdigit()]
    want = "".join(words)
    hit = [False] * len(want)
    got = "".join(pb.norm(w["text"]) for w in line.words)
    for a, _, n in SequenceMatcher(None, want, got, autojunk=False).get_matching_blocks():
        hit[a:a + n] = [True] * n
    at = 0
    for w in words:
        if sum(hit[at:at + len(w)]) < WORD_FOUND * len(w):
            out.append(w)
        at += len(w)
    return out


CALM_HINT = "اقرأ هذه الجملة بطبقة صوتك الهادئة المعتادة نفسها، دون رفع الصوت أو الانفعال."


def _calm_style(role: dict, extra: str = "") -> dict:
    """The role with CALM_HINT (and an extra sentence) before TEXT:, for one line only; voice and seed unchanged."""
    head, tail = role["style"].rsplit("TEXT:", 1)
    return {**role, "style": head + CALM_HINT + (" " + extra if extra else "") + "\n\nTEXT:" + tail}


def redo_line(name: str, page: int, first: int, budget: float, pitch_hz: float | None = None,
              calm: bool = False, recut: bool = True, hint: str = "", round_: int = 0) -> int:
    """ONE line recorded again on its own (paid, user approval each time), with its role's own voice and prompt,
    exactly as speak_by_role records any take (cache, seeds, ledger checks before every request). For a line the
    book's take skipped or garbled (التسامح p25, 2026-12-12: the narrator skipped «أَتَىَ الوَلَدَانِ للعَمِّ
    «رَاضِي»»). A take is kept when every word of the line is in what Whisper heard of it (missing_words);
    speech the model adds that is not in the line is left out by cut_take. The take goes into cast.json
    "line_overrides", then the book is cut again from its saved takes (free) and finished."""
    import run_audiobook as ra
    from pipeline import run_speak_cast, speak_by_role as sbr, usage
    dst = VOICE / name / "book"
    cast = json.loads((dst / "cast.json").read_text(encoding="utf-8"))
    _, by_role = sbr.plan(dst, cast)
    line = next((ln for lines in by_role.values() for ln in lines if (ln.page, ln.first) == (page, first)), None)
    if line is None:
        raise SystemExit(f"{name}: no line starts at page {page}, word {first} (cast.json lines)")
    prof = cast.get("narrator_profile")
    sbr.MAX_PAID, sbr.REF_RANGE = cast.get("max_paid_tries"), None
    sbr.V2 = {"model": prof["model"], "version": prof["version"], "roles": {sbr.NARRATOR}} if prof else None
    sbr.IDENTITY, sbr.IDENTITY_ROLES = None, set()
    sbr.BUDGET = ra.ledger_budget(budget, ra.measured_cost()["usd_per_char"], None, run_cap_usd=budget, book=dst)
    role = cast["roles"][line.role]
    base = run_speak_cast.role_seed(line.role, role)
    said = [t for t in line.tokens if any(ch.isalnum() for ch in t["txt"])]
    print(f"{name} p{page}:{first} ({line.role}, {role['voice']}): «{line.text}»")
    before, started, kept = ra.ledger_spent(), ra.now(), None
    client = sbr.make_client()
    try:
        with usage.recording(dst, "tts-gemini-takes"):
            # round_: a line the listening review still flags after a re-record gets new seeds, never the cached ones
            for k in range(round_ * REDO_TRIES, (round_ + 1) * REDO_TRIES):
                # the role's own seeds first (as its book take had), then new ones; voice and prompt never change
                r = role if k == 0 else {**role, "seed": base + 7919 * k}
                if calm and line.role == sbr.NARRATOR:  # one sentence before the text, for this line only
                    r = _calm_style(r, hint)
                elif hint:  # what the listening review heard wrong, said once before the text (this line only)
                    # before the style's last «TEXT:» / «Text:» marker (characters write it «Text:»)
                    at = max(r["style"].rfind("TEXT:"), r["style"].rfind("Text:"))
                    if at >= 0:
                        r = {**r, "style": r["style"][:at] + hint + "\n\n" + r["style"][at:]}
                    else:  # a style with no marker: the hint is added to it
                        r = {**r, "style": r["style"].rstrip() + " " + hint}
                try:
                    info = sbr.record_take(client, line.role, r, [line], dst / "takes", f"{line.role}-p{page}w{first}")
                except sbr.NoAudioReturned as e:
                    print(f"  take {k + 1}: no audio ({e})")
                    continue
                missing = missing_words(line)
                ok = bool(said) and not missing
                # pitch_hz: the narrator's own pitch (2026-12-13: a line read with emotion came out 3-5 st higher,
                # «like a woman's voice»): the line is kept only within MATCH_ST of it
                if pitch_hz:
                    from pipeline import voice_check
                    f0 = voice_check.median_f0(line.pcm, sbr.SAMPLE_RATE)
                    off = 12 * math.log2(f0 / pitch_hz) if f0 else 99.0
                    print(f"  take {k + 1}: pitch {f0 and round(f0)} Hz ({off:+.1f} st)")
                    # higher than MATCH_ST is what the user heard as «صوت ست»; lower is kept down to LOW_ST (the
                    # approved books read their narrator at 119-150 Hz)
                    if off > sbr.MATCH_ST or off < LOW_ST:
                        ok = False
                print(f"  take {k + 1}: {info['file']}  heard «{' '.join(w['text'] for w in line.words)}»"
                      + (f"; missing {missing}" if missing else "; every word said")
                      + (f"; left out «{line.report['unscripted_after']}»" if line.report.get("unscripted_after") else "")
                      + ("" if ok else "  NOT KEPT"))
                if ok:
                    kept = info["file"]
                    break
    except sbr.BudgetExceeded as e:
        print(f"STOPPED before passing the budget: {e}")
    total = ra.ledger_note("redo line", f"{name} p{page}:{first}", before, book=dst, since=started)
    print(f"  this run ${total['run_usd']:.4f}; ledger ${total['usd']}, ${total['left_usd']} left")
    if kept is None:
        print("  no take of the line was kept: the book is unchanged")
        return 2
    cast.setdefault("line_overrides", {})[f"{page}:{first}"] = {
        "file": kept, "text": line.text,
        "why": f"re-recorded alone, {ra.now()[:10]}" + (f" ({hint})" if hint else " (the book's take skipped words)")}
    (dst / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    if not recut:  # fix_narrator: several lines first, then one re-cut and finish
        return 0
    rc = record(name, 0.0)  # every take is saved: the book is cut again with the new line for free
    return rc or finish(name)


# ---- the narrator's pitch, line by line (2026-12-13; the user: «الصوت الراوى يكون مظبوط 100%») ----------------
# Gemini reads some narrator lines with emotion 2-4 semitones higher than the rest («تحس انة صوت ست»: الشجاعة
# p5-6), mostly exclamations and the closing «العِبْرَةُ:». After a book is finished every narrator line is measured
# on the page audio; a line off the narrator's pitch is recorded again on its own (calm hint, pitch gate), then,
# if it still comes out high, sentence by sentence, then with the closing-line hint and more seeds. One free
# re-cut and finish at the end. What could not be fixed is listed in narrator_fix.json and printed.
NARRATOR_HZ = 140.0   # Puck with the 2.5.0 prompt, measured over the approved books
HIGH_ST, LOW_ST, MIN_LINE_S = 2.0, -3.0, 2.0  # a line of >= 2 s above +2 st or below -3 st is recorded again
FIX_BUDGET = 0.10     # USD per book for these line fixes (each line costs about $0.002-0.01)
CLOSING_HINT = ("هذه خاتمة القصة: اقرأها بنبرة الراوي الرزينة المنخفضة نفسها التي قرأت بها القصة كلها، "
                "لا بنبرة الوعظ أو الحماس.")
NEW_DIR = Path.home() / "Desktop" / "RSI Audiobooks" / "الجديد"  # the user listens here (2026-12-13)


def off_pitch_narrator_lines(name: str) -> list[dict]:
    """Every narrator line of the finished book, measured on its page audio (free, local), that is off pitch."""
    from pipeline import speaker_id as sid
    d = VOICE / name / "book"
    out = []
    for f in sorted(d.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(f.read_text(encoding="utf-8"))
        wav = d / "audio" / f"{f.stem}.wav"
        if not rec.get("voice_check") or not wav.exists():
            continue
        x, toks = None, rec.get("tokens", [])
        for part in rec["voice_check"]:
            if part.get("role") != "narrator":
                continue
            ts = [t["t"] for t in toks[part["first"]:part["last"]] if t.get("t")]
            if not ts:
                continue
            x = sid.read_wav(wav) if x is None else x
            a, b = min(t[0] for t in ts), max(t[1] for t in ts)
            if (b - a) / 1000 < MIN_LINE_S:
                continue
            f0 = sid.f0_hz(x[a * sid.RATE // 1000:b * sid.RATE // 1000])
            if not f0:
                continue
            st = 12 * math.log2(f0 / NARRATOR_HZ)
            if st > HIGH_ST or st < LOW_ST:
                out.append({"page": rec["page"], "first": part["first"], "f0": round(f0), "st": round(st, 1),
                            "s": round((b - a) / 1000, 1)})
    return out


def sentence_cuts(tokens: list[dict]) -> list[int]:
    """Where a line splits into its sentences: after each token ending a sentence or a heading («العِبْرَةُ:»)."""
    from pipeline import speak_by_role as sbr
    ends = (*sbr.SENTENCE_END, ":")
    return [k + 1 for k, t in enumerate(tokens[:-1]) if t["txt"].rstrip("»\"')،,").endswith(ends)]


def split_line(name: str, page: int, first: int, budget: float, extra_hint: str = "", tries: int = REDO_TRIES) -> int:
    """ONE narrator line that stays too high when read whole: each sentence of it recorded alone (calm hint, pitch
    gate), the parts joined with the usual pause into one override take for the line (الشجاعة p5 and p12,
    2026-12-13). No re-cut here (fix_narrator does one at the end). 0 kept, 2 not."""
    import wave
    import run_audiobook as ra
    from pipeline import run_speak_cast, speak_by_role as sbr, usage, voice_check
    dst = VOICE / name / "book"
    cast = json.loads((dst / "cast.json").read_text(encoding="utf-8"))
    _, by_role = sbr.plan(dst, cast)
    line = next((ln for ln in by_role.get(sbr.NARRATOR, []) if (ln.page, ln.first) == (page, first)), None)
    if line is None:
        raise SystemExit(f"{name}: no narrator line starts at page {page}, word {first}")
    at = sentence_cuts(line.tokens)
    if not at:
        print(f"  p{page}:{first}: one sentence only, not split")
        return 2
    cuts = [0] + at + [len(line.tokens)]
    parts = [sbr.Line(page, first + a, first + b, line.role, line.tokens[a:b]) for a, b in zip(cuts, cuts[1:])]
    prof = cast.get("narrator_profile")
    sbr.MAX_PAID, sbr.REF_RANGE = cast.get("max_paid_tries"), None
    sbr.V2 = {"model": prof["model"], "version": prof["version"], "roles": {sbr.NARRATOR}} if prof else None
    sbr.IDENTITY, sbr.IDENTITY_ROLES = None, set()
    sbr.BUDGET = ra.ledger_budget(budget, ra.measured_cost()["usd_per_char"], None, run_cap_usd=budget, book=dst)
    role = cast["roles"][sbr.NARRATOR]
    base = run_speak_cast.role_seed(sbr.NARRATOR, role)
    calm = _calm_style(role, extra_hint)
    print(f"{name} p{page}:{first} in {len(parts)} parts" + (" (closing-line hint)" if extra_hint else ""))
    before, started, good = ra.ledger_spent(), ra.now(), []
    client = sbr.make_client()
    try:
        with usage.recording(dst, "tts-gemini-takes"):
            for part in parts:
                print(f"  part «{part.text}»")
                for k in range(tries):
                    r = calm if k == 0 else {**calm, "seed": base + 7919 * k}
                    try:
                        sbr.record_take(client, sbr.NARRATOR, r, [part], dst / "takes", f"narrator-p{page}w{part.first}s")
                    except sbr.NoAudioReturned as e:
                        print(f"    take {k + 1}: no audio ({e})")
                        continue
                    missing = missing_words(part)
                    f0 = voice_check.median_f0(part.pcm, sbr.SAMPLE_RATE)
                    off = 12 * math.log2(f0 / NARRATOR_HZ) if f0 else None
                    # one short word («العِبْرَةُ:») has too little voice to measure: the joined line is measured
                    short = len(part.pcm) < 2 * sbr.SAMPLE_RATE * 1.5
                    ok = not missing and (abs(off) <= sbr.MATCH_ST if off is not None else short)
                    print(f"    take {k + 1}: pitch {f0 and round(f0)} Hz"
                          + (f" ({off:+.1f} st)" if off is not None else "")
                          + (f"; missing {missing}" if missing else "") + ("" if ok else "  NOT KEPT"))
                    if ok:
                        good.append(part)
                        break
                else:
                    break
    except sbr.BudgetExceeded as e:
        print(f"STOPPED before passing the budget: {e}")
    total = ra.ledger_note("split line", f"{name} p{page}:{first}", before, book=dst, since=started)
    print(f"  this run ${total['run_usd']:.4f}; ledger ${total['usd']}, ${total['left_usd']} left")
    if len(good) < len(parts):
        print(f"  p{page}:{first}: a part was not kept: the line is unchanged")
        return 2
    sbr._join_into(line, good)
    f0 = voice_check.median_f0(line.pcm, sbr.SAMPLE_RATE)
    if not f0 or abs(12 * math.log2(f0 / NARRATOR_HZ)) > sbr.MATCH_ST:
        print(f"  p{page}:{first}: joined at {f0 and round(f0)} Hz, still off: the line is unchanged")
        return 2
    fname = f"narrator-p{page}w{first}split-1.wav"
    with wave.open(str(dst / "takes" / fname), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sbr.SAMPLE_RATE)
        w.writeframes(line.pcm)
    (dst / "takes" / fname).with_suffix(".json").write_text(json.dumps({"words": line.words}, ensure_ascii=False),
                                                           encoding="utf-8")
    print(f"  p{page}:{first}: joined, {round(f0)} Hz -> {fname}")
    cast.setdefault("line_overrides", {})[f"{page}:{first}"] = {
        "file": fname, "text": line.text, "why": f"read sentence by sentence, {ra.now()[:10]} (too high read whole)"}
    (dst / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


def fix_narrator(name: str, budget: float = FIX_BUDGET) -> list[dict]:
    """Every narrator line off pitch in the finished book recorded again (paid, a few cents; inside the run the
    user approved), then one free re-cut and finish. Returns the lines still off afterwards."""
    import run_audiobook as ra
    dst = VOICE / name / "book"
    lines = off_pitch_narrator_lines(name)
    print(f"{name}: {len(lines)} narrator line(s) off pitch" + "".join(
        f"\n  p{x['page']}:{x['first']} {x['f0']} Hz ({x['st']:+} st, {x['s']} s)" for x in lines))
    if not lines:
        (dst / "narrator_fix.json").write_text(json.dumps({"fixed": [], "left": []}), encoding="utf-8")
        return []
    start, fixed = ra.ledger_spent()["usd"], []
    for x in lines:
        left = budget - (ra.ledger_spent()["usd"] - start)
        if left <= 0.005:
            print(f"{name}: the line-fix budget ${budget} is spent; the other lines are left as they are")
            break
        rc = redo_line(name, x["page"], x["first"], left, pitch_hz=NARRATOR_HZ, calm=True, recut=False)
        if rc:
            rc = split_line(name, x["page"], x["first"], left)
        if rc:
            rc = split_line(name, x["page"], x["first"], left, extra_hint=CLOSING_HINT, tries=5)
        if not rc:
            fixed.append(x)
    if fixed:
        record(name, 0.0)  # free: the book is cut again from its saved takes with the new lines
        finish(name)
    still = off_pitch_narrator_lines(name)
    (dst / "narrator_fix.json").write_text(json.dumps({"fixed": fixed, "left": still}, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    print(f"{name}: narrator lines fixed {len(fixed)}; still off {len(still)}"
          + "".join(f"\n  STILL OFF p{x['page']}:{x['first']} {x['f0']} Hz ({x['st']:+} st)" for x in still))
    return still


def to_new_dir(name: str) -> None:
    """The finished book copied where the user listens (Desktop/RSI Audiobooks/الجديد, local, not OneDrive)."""
    html = VOICE / name / "book" / f"{name}.html"
    if html.exists():
        NEW_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy(html, NEW_DIR / html.name)
        print(f"{name}: copied to {NEW_DIR / html.name}")


def finish(name: str) -> int:
    import finish_book
    import verify_html
    finish_book.OUT = VOICE
    verify_html.BOOKS = VOICE
    finish_book.finish(name)
    r = verify_html.verify(name)
    return 1 if r["problems"] else 0


def revoice_if_needed(name: str) -> bool:
    """A book already made with an earlier narrator profile gets the active one (user, 2026-12-12: the chosen
    voice in every book). Its finished file is moved to voice/<book>/versions/<book>_<old>.html (kept), the
    cast's narrator becomes the active profile's (from 2.5.0 the characters also get the user's instructions),
    and revoice.json marks when this version started (the book's
    usage.jsonl is never renamed: the spend ledger reads it). Character voices are not touched."""
    from datetime import datetime, timezone
    from pipeline import narrator_profile as npf
    dst = VOICE / name / "book"
    cast = json.loads((dst / "cast.json").read_text(encoding="utf-8"))
    p = npf.load()
    cur = (cast.get("narrator_profile") or {}).get("version")
    if cur == p["version"]:
        return False
    html = dst / f"{name}.html"
    if html.exists():
        keep = dst.parent / "versions" / f"{name}_{cur}.html"
        keep.parent.mkdir(exist_ok=True)
        shutil.move(str(html), keep)
    for k in ("narrator_profile", "narrator_take_max_chars", "identity_check"):
        cast.pop(k, None)
    (dst.parent / "versions").mkdir(exist_ok=True)
    shutil.copy(dst / "cast.json", dst.parent / "versions" / f"cast_{cur}.json")  # the cast of the kept version
    cast = npf.apply_to_cast(cast, p)
    cast.pop("identity_check", None)
    if p["version"] >= "2.5.0":  # 2.5.0 came with the user's new character instructions (2026-12-13)
        apply_character_rules(cast, dst)
        # a line re-recorded alone is the earlier narrator's voice: the new takes read every line again
        dropped = cast.pop("line_overrides", None)
        if dropped:
            print(f"{name}: line overrides of {cur} dropped (re-read by the new takes): {sorted(dropped)}")
    (dst / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    (dst / "revoice.json").write_text(json.dumps(
        {"from": cur, "to": p["version"], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{name}: narrator {cur} -> {p['version']} ({p['active_prompt']}); the {cur} book is kept in versions/")
    return True


def estimate(name: str) -> dict:
    """Narrator characters, takes and the expected cost, before anything is paid (free)."""
    import run_audiobook as ra
    from pipeline import speak_by_role as sbr
    d = VOICE / name / "book"
    if not d.exists():
        d = GOLDEN if name == GOLDEN.name else STAGED / name / "book"
    cast = json.loads((d / "cast.json").read_text(encoding="utf-8"))
    _, by = sbr.plan(d, cast)
    lines = by.get(sbr.NARRATOR, [])
    chars = sum(len(ln.text) + len(sbr.LINE_BREAK) for ln in lines)
    from pipeline import narrator_profile as npf
    takes = len(sbr.split_into_takes(lines, npf.load()["segmentation"]["narrator_take_max_chars"]))
    # measured on الثقة 2026-12-12: $0.2162 for 4,930 narrator chars (the char-based estimate runs ~2x low)
    usd = chars * 0.2162 / 4930
    left = ra.ledger_spent()["left_usd"]
    print(f"{name}: narrator {chars} chars in {takes} takes; expected ~${usd:.2f} (range ${usd * 0.8:.2f}-"
          f"${usd * 1.4:.2f}); ledger has ${left} left")
    return {"chars": chars, "takes": takes, "usd": usd, "left": left}


def run(name: str, budget: float, copy: bool = True) -> int:
    if not (VOICE / name / "book" / "cast.json").exists():
        if name != GOLDEN.name and not (STAGED / name / "book" / "cast.json").exists():
            import run_audiobook as ra
            ra.stage(name)  # needs `run_audiobook.py analyze --book <name>` once before
        prepare(name)
    else:
        revoice_if_needed(name)  # the active narrator profile everywhere (a no-op when it already is)
    # the narrator's pitch is checked on every take (speak_by_role.reference_pitch): a take further than
    # MATCH_ST from it is recorded again with another seed
    f = VOICE / name / "book" / "cast.json"
    cast = json.loads(f.read_text(encoding="utf-8"))
    if cast.get("narrator_pitch_hz") != NARRATOR_HZ:
        cast["narrator_pitch_hz"] = NARRATOR_HZ
        f.write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    rc = record(name, budget)
    if rc:
        return rc
    try:
        finish(name)
    except SystemExit as e:  # the page-boundary check stopped the book: nothing is copied for the user
        print(f"{name}: finish stopped: {e}")
        return 1
    try:
        still = fix_narrator(name)
    except SystemExit as e:
        print(f"{name}: finish after the narrator line fixes stopped: {e}")
        return 1  # every narrator line on the narrator's own pitch
    problems = json.loads((VOICE / name / "book" / "html_verify.json").read_text(encoding="utf-8"))["problems"]
    rc = 1 if problems or still else 0
    if copy:  # the pipeline copies only a book the listening review approved (tools/audiobook/book_pipeline.py)
        to_new_dir(name)
    import build_library
    build_library.main()
    build_library.share([build_library.book(t) for t in build_library.order()])  # للمدير/ + للمدير.zip
    return rc


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["estimate", "run", "prepare", "revoice", "record", "finish", "redo-line",
                                    "check-narrator", "fix-narrator"])
    ap.add_argument("--book", action="append", required=True)
    ap.add_argument("--approve", action="store_true")
    ap.add_argument("--budget-usd", type=float)
    ap.add_argument("--page", type=int, help="redo-line: the page of the line")
    ap.add_argument("--first", type=int, help="redo-line: the index of the line's first word on its page")
    a = ap.parse_args()
    rc = 0
    for b in a.book:
        if a.cmd == "redo-line":
            if not a.approve or a.budget_usd is None or a.page is None or a.first is None:
                raise SystemExit("paid: redo-line needs --page, --first, --approve and --budget-usd")
            rc |= redo_line(b, a.page, a.first, a.budget_usd)
        elif a.cmd == "check-narrator":  # free: the narrator lines off pitch in the finished book
            for x in off_pitch_narrator_lines(b):
                print(f"{b} p{x['page']}:{x['first']} {x['f0']} Hz ({x['st']:+} st, {x['s']} s)")
        elif a.cmd == "fix-narrator":
            if not a.approve:
                raise SystemExit("paid: fix-narrator needs --approve (and --budget-usd, default $%.2f)" % FIX_BUDGET)
            rc |= 1 if fix_narrator(b, a.budget_usd or FIX_BUDGET) else 0
            to_new_dir(b)
        elif a.cmd == "estimate":
            estimate(b)
        elif a.cmd == "run":
            if not a.approve or a.budget_usd is None:
                raise SystemExit("paid: needs --approve and --budget-usd (see `estimate` first)")
            rc |= run(b, a.budget_usd)
        elif a.cmd == "prepare":
            prepare(b)
        elif a.cmd == "revoice":
            revoice_if_needed(b)
        elif a.cmd == "record":
            if not a.approve or a.budget_usd is None:
                raise SystemExit("paid: needs --approve and --budget-usd")
            rc |= record(b, a.budget_usd)
        else:
            rc |= finish(b)
    return rc


if __name__ == "__main__":
    sys.exit(main())
