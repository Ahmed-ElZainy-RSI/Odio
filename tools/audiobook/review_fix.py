"""From the listening review to fixed lines (2026-12-20, the user: «صحّح جميع أخطاء النطق والتشكيل والإعراب والقراءة،
دون حذف أو تكرار أو تغيير النص الأصلي ... أعد تسجيل المقاطع التي تحتوي على أخطاء فقط، ولا تعتمد أي كتاب قبل التأكد»).

Each finding Gemini reported (review/verdict.json) is placed on the line it is in (by its words, else by its time
in the page audio); the line is recorded again ALONE, with its own voice and prompt plus one sentence saying what
was heard wrong (voice_books.redo_line: a new seed each round, the narrator also on its 140 Hz). The text is never
changed. Then the book is cut again from its saved takes (free) and finished, and Gemini listens to the pages
that changed. A line still flagged gets another round with new seeds, at most ROUNDS. A book is approved only
when no page has a finding that blocks it and the HTML check passes.

Not fixed by a re-record, and reported instead: a character's voice that is the cast's choice (a boy performed
by an adult voice, two boys alike: the user decides the cast), and highlight sync alone (out_of_sync: the finish
step times the words again; a line still out of sync is reported).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROUNDS = 3
SPEECH = {"mispronounced", "wrong_tashkeel", "wrong_irab"}           # fixed whatever their severity
READING = {"skipped_words", "added_words", "repeated_words", "cut_off", "glitch", "noise", "not_fusha",
           "unnatural_emotion", "too_fast", "too_slow", "uneven", "bad_pause", "long_silence", "volume_jump"}
NARRATOR_VOICE = {"voice_changed", "inconsistent_voice", "narrator_changed", "narrator_sounds_female",
                  "narrator_sounds_child", "wrong_voice"}
# 2026-12-20: out_of_sync is re-recorded too: a take with a click and a long silence before the speech (الغضب
# والجدال p3) threw the word timing off by a second; a clean take is timed again by the finish
NOT_BY_RERECORD: set = set()

_DIAC = re.compile(r"[ً-ْٰـ]")
_PUNCT = re.compile(r"[^\w\s]")


def norm(s: str) -> str:
    return " ".join(_PUNCT.sub(" ", _DIAC.sub("", s or "")).replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
                    .replace("ة", "ه").replace("ى", "ي").split())


def seconds(mmss: str | None) -> float | None:
    m = re.match(r"^\s*(\d+):(\d+(?:\.\d+)?)\s*$", mmss or "")
    return int(m.group(1)) * 60 + float(m.group(2)) if m else None


def locate(ps: list, f: dict) -> list:
    """The line(s) a finding is about: the line of its page holding its words, else the line playing at its time.
    A leftover of a word at the very start of a page (glitch at 00:00) comes from the previous page's last line:
    both are returned."""
    page = [p for p in ps if p.page == f["page"]]
    if not page:
        return []
    w = norm(f.get("words"))
    hits = [p for p in page if w and w in norm(p.text)] if w else []
    if not hits and w:  # the words may run over two lines: the line holding most of them
        words = set(w.split())
        best = max(page, key=lambda p: len(words & set(norm(p.text).split())))
        hits = [best] if words & set(norm(best.text).split()) else []
    t = seconds(f.get("time"))
    if not hits and t is not None:
        ms = t * 1000
        hits = [min(page, key=lambda p: 0 if p.start_ms <= ms <= p.end_ms else min(abs(ms - p.start_ms), abs(ms - p.end_ms)))]
    if f.get("type") == "glitch" and t is not None and t < 1.0:
        before = [p for p in ps if p.page < f["page"]]
        if before:
            hits = [before[-1]] + [p for p in hits if p is not before[-1]] or [before[-1]]
    if not hits and f.get("type", "").startswith("narrator"):
        hits = [p for p in page if p.role == "narrator"]
    return hits


def text_as_written(f: dict) -> bool:
    """Gemini heard exactly what is written and objects to the written tashkeel itself."""
    w, h = (f.get("words") or "").strip(), (f.get("heard") or "").strip()
    return bool(w) and h == w


def blocking(f: dict, role: str | None) -> str | None:
    """Why a finding blocks approval and is re-recorded ("fix"), is reported to the user ("cast", "sync"), or
    None (minor)."""
    t, sev = f.get("type"), f.get("severity")
    if t in NOT_BY_RERECORD:
        return "sync" if sev in ("high", "medium") else None
    if t in SPEECH and text_as_written(f):
        return "text"  # the reader read the text as written (the user: «القارئ يقرا المكتوب»): for the teachers
    if t in SPEECH:
        return "fix"
    if t in NARRATOR_VOICE:
        if role == "narrator" or t.startswith("narrator"):
            return "fix"
        w, h = (f.get("words") or "").strip(), (f.get("heard") or "").strip()
        if h and w and h != w:
            return "fix"  # the words themselves were read differently from the text
        if (role or "").startswith("boy"):
            return "cast"  # 2026-12-20, the user: the boy voices stay as they are («أسيب الصوت زي ما هو»)
        return "fix"  # another character (the mother...) read in a wrong voice
    # 2026-12-20, the user: «محتاج التقيم 5/5 لان فيه ناس لغة عربية هتسمع»: every finding is re-recorded,
    # whatever its severity
    return "fix"


def hint(findings: list[dict]) -> str:
    """One sentence for the reader, from what was heard wrong in this line (the text itself is not changed)."""
    out = []
    for f in findings:
        t, w = f.get("type"), (f.get("words") or "").strip()
        if t in SPEECH and w:
            out.append(f"انطق «{w}» كما هي مكتوبة بتشكيلها وإعرابها تماماً.")
        elif t in ("skipped_words", "added_words", "repeated_words", "cut_off", "glitch"):
            out.append("اقرأ النص كاملاً كلمة كلمة كما هو، دون حذف أو زيادة أو تكرار، وأتمّ نطق كل كلمة حتى آخرها.")
        elif t in ("too_fast", "uneven"):
            out.append("اقرأ بتمهّل ووضوح مناسبين لطفل، بإيقاع ثابت.")
        elif t == "too_slow":
            out.append("اقرأ بإيقاع طبيعي غير متباطئ.")
        elif t == "out_of_sync":
            out.append("ابدأ القراءة فوراً دون صمت أو صوت قبلها، واقرأ بإيقاع متصل.")
        elif t in ("bad_pause", "long_silence"):
            out.append("قف عند علامات الترقيم فقط، دون سكتات طويلة داخل الجملة.")
        elif t == "not_fusha":
            out.append("اقرأ بالعربية الفصحى.")
        elif t == "unnatural_emotion":
            out.append("اقرأ بانفعال يناسب معنى الجملة دون مبالغة.")
    return " ".join(dict.fromkeys(out))


def plan(ps: list, verdict: dict) -> tuple[dict, list[dict]]:
    """({(page, first): {"part": Part, "findings": [...]}} to re-record, [findings reported, not re-recorded])."""
    todo, report = {}, []
    for n, e in verdict["pages"].items():
        for f in e["findings"]:
            f = {**f, "page": int(n)}
            lines = locate(ps, f)
            why = blocking(f, lines[0].role if lines else None)
            if why == "fix" and lines:
                for p in lines:
                    todo.setdefault((p.page, p.first), {"part": p, "findings": []})["findings"].append(f)
            elif why:
                report.append({**f, "why": why})
    return todo, report


def blocking_left(ps: list, verdict: dict) -> list[dict]:
    todo, report = plan(ps, verdict)
    return [f for v in todo.values() for f in v["findings"]] + [f for f in report if f["why"] == "sync"]


def save(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
