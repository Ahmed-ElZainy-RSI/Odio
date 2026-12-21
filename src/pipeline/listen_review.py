"""Listening review of a finished audiobook by Gemini (2026-12-20, the user: «layer لسماع الصوت تقيم تسمع الكتاب
بعد التنفيذ لو فيه سرعة فى القارى لو صوت اتلغبط»; «جزء مدفوع مش عايزك تستخدم اى حاجة فرى»: Gemini only, no local
Whisper / voice-print measures in this layer).

The finished book (voice/<book>/book: p*.json + audio/p*.wav) is never changed. Each page's audio and its script
(each line with its speaker and the speaker's voice description) go to a Gemini model that listens and answers,
per page, in a fixed JSON form: speed, whether the narrator's voice stayed the same, lines read by the wrong
voice, mispronounced words and wrong tashkeel, skipped / added / repeated words, glitches, noise, cut-offs, long
silences, a reading that is not Fusha, and a 1-5 score. Paid: user approval for each run. Answers are cached by
audio + script + prompt (an unchanged page is not sent again); every request is logged in the book's
usage.jsonl (operation "listen") so it counts in the project spend ledger, and a budget guard is asked before
each request. A page is "fail" on any high-severity finding, "check" on any other, else "ok".
"""
from __future__ import annotations

import hashlib
import json
import wave
from dataclasses import dataclass
from pathlib import Path


NARRATOR = "narrator"

PROMPT_VERSION = "listen-2"
PAGES_PER_REQUEST = 4  # fewer pages a request: every word is listened to (2026-12-20, «افحص كل صفحة وكل كلمة»)
REF_SECONDS = (3.0, 8.0)  # a voice reference clip: the longest part of the role, cut to at most 8 s
AUDIO_TOKENS_PER_S = 25    # Gemini bills audio input at 25 tokens per second (ai.google.dev, read 2026-12-20)
OUTPUT_TOKENS_GUESS = 15000  # per request, for the budget guard: the model's thinking bills as output; measured
                             # 2,200-14,300 on the first 4 books (2026-12-20), so the guard prices the worst seen


# ---------------------------------------------------------------- the book's script, line by line

@dataclass
class Part:
    page: int
    first: int
    last: int
    role: str
    take: str
    text: str
    start_ms: int = 0
    end_ms: int = 0


def parts(book_dir: Path) -> list[Part]:
    """Every recorded line (one speaker) of the finished book, in reading order, from its page records."""
    out = []
    for f in sorted(Path(book_dir).glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(f.read_text(encoding="utf-8"))
        if not rec.get("voice_check") or not (Path(book_dir) / "audio" / f"{f.stem}.wav").exists():
            continue
        toks = rec.get("tokens", [])
        for vc in rec["voice_check"]:
            span = toks[vc["first"]:vc["last"]]
            text = " ".join(t.get("txt") or t.get("raw") or "" for t in span).strip()
            ts = [t["t"] for t in span if t.get("t")]
            if text:
                out.append(Part(rec["page"], vc["first"], vc["last"], vc.get("role") or NARRATOR, vc.get("take", ""),
                                text, min(t[0] for t in ts) if ts else 0, max(t[1] for t in ts) if ts else 0))
    return out


def page_audio(book_dir: Path, n: int) -> tuple[bytes, float]:
    """The page's own wav, sent as it is, and its length in seconds."""
    f = Path(book_dir) / "audio" / f"p{n:03d}.wav"
    with wave.open(str(f)) as w:
        secs = w.getnframes() / w.getframerate()
    return f.read_bytes(), secs


# ---------------------------------------------------------------- listen (Gemini, paid)

ISSUE_TYPES = ["too_fast", "too_slow", "voice_changed", "wrong_voice", "narrator_sounds_female",
               "narrator_sounds_child", "mispronounced", "wrong_tashkeel", "skipped_words", "added_words",
               "repeated_words", "glitch", "noise", "cut_off", "long_silence", "not_fusha", "unnatural_emotion",
               "wrong_irab", "bad_pause", "volume_jump", "out_of_sync", "inconsistent_voice"]

SCHEMA = {
    "type": "object",
    "properties": {"pages": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "page": {"type": "integer"},
            "score": {"type": "integer", "description": "1 (unusable) .. 5 (ready to publish)"},
            "speed": {"type": "string", "enum": ["ok", "too_fast", "too_slow", "uneven"]},
            "narrator_voice": {"type": "string", "enum": ["ok", "changed", "sounds_female", "sounds_child",
                                                          "no_narrator"]},
            "issues": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ISSUE_TYPES},
                    "time": {"type": "string", "description": "MM:SS in this page's audio"},
                    "words": {"type": "string", "description": "the words of the script concerned, as written"},
                    "heard": {"type": "string", "description": "what was actually heard, if different"},
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "note_ar": {"type": "string", "description": "one short sentence in Arabic for the editor"},
                },
                "required": ["type", "severity", "note_ar"]}},
        },
        "required": ["page", "score", "speed", "narrator_voice", "issues"]}}},
    "required": ["pages"],
}

INSTRUCTIONS = """You are the final listening check of a children's audiobook in Modern Standard Arabic (Fusha), \
read by one adult male narrator and several character voices. Arabic language teachers will review it after you: \
every word must be read exactly as written, with its tashkeel and its grammatical case endings (i'rab).

First you get REFERENCE clips: the approved voice of the narrator, and each character's voice as this book has \
it. Every line of every page must be read by the voice of its speaker, and every voice must sound like its own \
reference on every page (the same timbre, age, gender and register).

Then, for EACH page, its script and its audio. Each script line is «@MM:SS.s [speaker - voice description] text»: \
the time where the on-screen highlight starts that line. Listen to the whole page, WORD BY WORD against the \
script, and report for that page only:
- every word read differently from the script: a different word or letter (mispronounced), different tashkeel \
  inside the word (wrong_tashkeel), or a different case ending (wrong_irab); write the word as in the script in \
  "words" and exactly what you heard, with its harakat, in "heard";
- every skipped, added or repeated word or syllable, and any leftover piece of a word (glitch) or word cut off \
  (cut_off);
- a line read by the wrong voice (wrong_voice), or a voice that does not match its own reference on this page \
  (inconsistent_voice; for the narrator also narrator_voice);
- speed: too fast for a child of 6-10 to follow, too slow, or uneven; a pause in the wrong place, a missing \
  pause at a full stop, or a silence over ~1.5 s inside a sentence (bad_pause / long_silence); a sudden change \
  of loudness (volume_jump); noise or clicks;
- out_of_sync: a line whose speech starts more than ~0.7 s away from its @time;
- a line read in dialect, not Fusha (not_fusha), or with emotion that does not fit the text.
A child voice performed by an adult voice actor is expected: judge it against its own reference, not against a \
real child. Report only what you actually hear; an empty issue list is the right answer for a clean page. \
Severity: high = a listener notices at once or the meaning changes; medium = a teacher would mark it; low = \
minor. Give the time of each issue as MM:SS in that page's audio. Write note_ar in short, clear Arabic. Answer \
in the JSON form given, one entry per page, in page order."""


def _mmss(ms: int) -> str:
    return f"{ms // 60000:02d}:{ms % 60000 / 1000:04.1f}"


def page_scripts(ps: list[Part], voices: dict[str, str]) -> dict[int, str]:
    """Each page's script: one line per part, «@MM:SS.s [speaker - voice description] text». The time is where the
    reader's highlight starts that line (checked against the audio: sync)."""
    out: dict[int, list[str]] = {}
    for p in ps:
        out.setdefault(p.page, []).append(f"@{_mmss(p.start_ms)} [{p.role} - {voices.get(p.role, p.role)}] {p.text}")
    return {k: "\n".join(v) for k, v in out.items()}


def clip(book_dir: Path, page: int, start_ms: int, end_ms: int) -> bytes:
    """A piece of a page's wav, as a wav."""
    import io
    with wave.open(str(Path(book_dir) / "audio" / f"p{page:03d}.wav")) as w:
        r, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        w.setpos(min(w.getnframes(), start_ms * r // 1000))
        frames = w.readframes(max(0, (end_ms - start_ms) * r // 1000))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as o:
        o.setnchannels(ch)
        o.setsampwidth(sw)
        o.setframerate(r)
        o.writeframes(frames)
    return buf.getvalue()


def references(book_dir: Path, ps: list[Part], narrator_ref: tuple[Path, int, int, int] | None = None) -> dict:
    """{role: wav bytes}: each role's own voice as the book has it (its longest part, <= 8 s), and the narrator's
    approved voice from the reference book when given (book_dir, page, start_ms, end_ms): the same narrator in
    every book."""
    out = {}
    for role in dict.fromkeys(p.role for p in ps):
        best = max((p for p in ps if p.role == role), key=lambda p: p.end_ms - p.start_ms)
        if (best.end_ms - best.start_ms) / 1000 >= REF_SECONDS[0]:
            out[role] = clip(book_dir, best.page, best.start_ms, min(best.end_ms, best.start_ms + int(REF_SECONDS[1] * 1000)))
    if narrator_ref:
        out[NARRATOR] = clip(*narrator_ref)
    return out


def request_key(model: str, pages: list[tuple[int, bytes, str]]) -> str:
    h = hashlib.sha256(f"{PROMPT_VERSION}|{model}|{INSTRUCTIONS}".encode())
    for n, audio, script in pages:
        h.update(f"|{n}|".encode())
        h.update(hashlib.sha256(audio).digest())
        h.update(script.encode("utf-8"))
    return h.hexdigest()[:20]


def estimate_usd(seconds: float, script_chars: int, in_per_1m: float, out_per_1m: float, requests: int) -> float:
    tokens_in = seconds * AUDIO_TOKENS_PER_S + script_chars / 2 + requests * 900  # ~2 chars a token; instructions
    return (tokens_in * in_per_1m + requests * OUTPUT_TOKENS_GUESS * out_per_1m) / 1e6


class BudgetStop(Exception):
    """The next request would pass the budget the user approved (nothing was sent)."""


def listen(book_dir: Path, client, model: str, voices: dict[str, str], pages: set[int] | None = None,
           before_request=None, cache_dir: Path | None = None, ps: list[Part] | None = None,
           narrator_ref: tuple | None = None) -> dict:
    """Gemini listens to the book's pages, PAGES_PER_REQUEST per request. before_request(est_usd) may raise
    BudgetStop. Returns {"pages": {n: answer}, "requests": k, "cached": c, "stopped": reason|None}."""
    from google.genai import types
    from pipeline import usage
    book_dir = Path(book_dir)
    cache_dir = cache_dir or book_dir / "review" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    ps = parts(book_dir) if ps is None else ps
    scripts = page_scripts(ps, voices)
    refs = references(book_dir, ps, narrator_ref)
    ref_key = hashlib.sha256(b"".join(hashlib.sha256(v).digest() for v in refs.values())).hexdigest()
    numbers = sorted(n for n in scripts if pages is None or n in pages)
    out, sent, cached, stopped = {}, 0, 0, None
    for i in range(0, len(numbers), PAGES_PER_REQUEST):
        group = []
        for n in numbers[i:i + PAGES_PER_REQUEST]:
            audio, secs = page_audio(book_dir, n)
            group.append((n, audio, scripts[n], secs))
        key = request_key(model, [(0, ref_key.encode(), "refs")] + [(n, a, s) for n, a, s, _ in group])
        hit = cache_dir / f"{key}.json"
        if hit.exists():
            answer = json.loads(hit.read_text(encoding="utf-8"))
            cached += 1
        else:
            if before_request is not None:
                try:
                    before_request(sum(g[3] for g in group) + len(refs) * REF_SECONDS[1], sum(len(g[2]) for g in group))
                except BudgetStop as e:
                    stopped = str(e)
                    break
            contents = [INSTRUCTIONS]
            for role, audio in refs.items():
                contents += [f"\n=== REFERENCE: {role} - {voices.get(role, role)} ===",
                             types.Part.from_bytes(data=audio, mime_type="audio/wav")]
            for n, audio, script, secs in group:
                contents += [f"\n=== PAGE {n} ({secs:.0f} s) - script ===\n{script}\n=== PAGE {n} - audio ===",
                             types.Part.from_bytes(data=audio, mime_type="audio/wav")]
            resp = client.models.generate_content(
                model=model, contents=contents,
                config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=SCHEMA,
                                                   temperature=0.0))
            with usage.page(group[0][0]):
                usage.record("gemini", model, "listen", **usage.gemini_units(resp))  # billed even if it fails to parse
            sent += 1
            answer = json.loads(resp.text)
            hit.write_text(json.dumps(answer, ensure_ascii=False, indent=1), encoding="utf-8")
        for pg in answer.get("pages", []):
            if pg.get("page") in {g[0] for g in group}:
                out[pg["page"]] = pg
    return {"layer": "listen", "model": model, "pages": out, "requests": sent, "cached": cached, "stopped": stopped}


# ---------------------------------------------------------------- verdict and report

def verdict(heard: dict) -> dict:
    """Per page: ok | check | fail, with every finding Gemini reported."""
    pages: dict[int, dict] = {}
    for n, pg in (heard.get("pages") or {}).items():
        n = int(n)
        e = pages.setdefault(n, {"findings": []})
        e.update(score=pg.get("score"), speed=pg.get("speed"), narrator_voice=pg.get("narrator_voice"))
        e["findings"] += [{**it, "page": n} for it in pg.get("issues", [])]
        if pg.get("narrator_voice") not in (None, "ok", "no_narrator"):
            e["findings"].append({"page": n, "type": "narrator_" + pg["narrator_voice"], "severity": "high",
                                  "note_ar": "صوت الراوي في هذه الصفحة مختلف عن باقي الكتاب"})
        if pg.get("speed") not in (None, "ok") and not any(f.get("type") == pg["speed"] for f in e["findings"]):
            e["findings"].append({"page": n, "type": pg["speed"], "severity": "medium",
                                  "note_ar": "سرعة القراءة في هذه الصفحة غير مناسبة"})
    for e in pages.values():
        sev = {f.get("severity") for f in e["findings"]}
        e["verdict"] = "fail" if "high" in sev else ("check" if e["findings"] else "ok")
    scores = [e["score"] for e in pages.values() if e.get("score")]
    return {"pages": {k: pages[k] for k in sorted(pages)},
            "fail": sum(e["verdict"] == "fail" for e in pages.values()),
            "check": sum(e["verdict"] == "check" for e in pages.values()),
            "ok": sum(e["verdict"] == "ok" for e in pages.values()),
            "score": round(sum(scores) / len(scores), 2) if scores else None}


TYPE_AR = {
    "too_fast": "قراءة سريعة", "too_slow": "قراءة بطيئة", "uneven": "سرعة غير منتظمة",
    "narrator_pitch": "طبقة صوت الراوي", "character_pitch": "طبقة صوت الشخصية", "voice_mixup": "صوت متلخبط",
    "voice_changed": "الصوت اتغير", "wrong_voice": "سطر بصوت غلط", "narrator_changed": "صوت الراوي اتغير",
    "narrator_sounds_female": "الراوي بيبان صوت ست", "narrator_sounds_child": "الراوي بيبان صوت طفل",
    "mispronounced": "نطق غلط", "wrong_tashkeel": "تشكيل غلط", "skipped_words": "كلام متنطّ",
    "added_words": "كلام زيادة", "repeated_words": "كلام متكرر", "glitch": "عيب في الصوت", "noise": "دوشة",
    "cut_off": "كلمة مقطوعة", "long_silence": "سكتة طويلة", "not_fusha": "مش فصحى",
    "unnatural_emotion": "انفعال مش مناسب",
}


def report_html(book: str, heard: dict, v: dict, audio_rel: str = "../audio") -> str:
    """One page to read and listen: every flagged page with its audio player and findings (Arabic, RTL)."""
    from html import escape
    rows = []
    for n, e in v["pages"].items():
        items = "".join(
            f"<li class='{escape(str(f.get('severity')))}'><b>{escape(TYPE_AR.get(f.get('type'), str(f.get('type'))))}</b>"
            + (f" <span class='t'>{escape(f['time'])}</span>" if f.get("time") else "")
            + (f" «{escape(f['words'])}»" if f.get("words") else "")
            + (f" ← سُمعت «{escape(f['heard'])}»" if f.get("heard") else "")
            + f" — {escape(f.get('note_ar') or '')}"
            + "</li>"
            for f in e["findings"])
        rows.append(f"<section class='{e['verdict']}'><h2>صفحة {n} <span class='v'>{e['verdict']}</span>"
                    + (f" <span class='s'>تقييم {e['score']}/5</span>" if e.get("score") else "")
                    + f"</h2><audio controls preload='none' src='{audio_rel}/p{n:03d}.wav'></audio><ul>{items}</ul></section>")
    listened = (f"سمعه {escape(heard['model'])}: {len(heard['pages'])} صفحة"
                + (f"، متوسط التقييم {v['score']}/5" if v.get("score") else "")
                + (f" — توقف: {escape(heard['stopped'])}" if heard.get("stopped") else ""))
    return f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>مراجعة السمع — {escape(book)}</title>
<style>body{{font-family:system-ui,'Segoe UI',Tahoma;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
section{{border:1px solid #ddd;border-radius:8px;padding:8px 14px;margin:12px 0}} section.fail{{border-color:#c62828}}
section.check{{border-color:#ef8f00}} .v{{font-size:.8em;padding:2px 8px;border-radius:10px;background:#eee}}
.fail .v{{background:#fde0e0}} .check .v{{background:#fff1d6}} li.high b{{color:#c62828}} li.medium b{{color:#b26a00}}
.t{{color:#555;font-family:monospace}} table{{border-collapse:collapse}}
td,th{{border:1px solid #ddd;padding:4px 10px}} audio{{width:100%}}</style></head><body>
<h1>مراجعة السمع — {escape(book)}</h1>
<p><b>{v['fail']}</b> صفحة فيها مشكلة واضحة، <b>{v['check']}</b> محتاجة تتسمع، <b>{v['ok']}</b> سليمة. {listened}.</p>
{''.join(rows) or '<p>ولا صفحة عليها ملاحظة.</p>'}
</body></html>"""
