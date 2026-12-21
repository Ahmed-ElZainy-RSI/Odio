"""Narrator audition: several male Gemini voices read the SAME narrator passage of الأمانة (page 4) with the SAME
prompt and seed, next to الأمانة's own recording of that passage, for the user to choose by ear.

    python tools/audiobook/narrator_audition.py record --approve --budget-usd 0.25   (paid, Gemini TTS only)
    python tools/audiobook/narrator_audition.py record --voice Puck --prompt ar_user --approve --budget-usd 0.02
    python tools/audiobook/narrator_audition.py page                                   (local, free)

Writes result/audiobook_v1/narrator_audition/: one wav per voice (cached: a voice already recorded is not paid
again), audition.json, and index.html (players embedded, opens by double click). Nothing in any book changes.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import wave
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(Path(__file__).resolve().parent)]

OUT = REPO / "result" / "audiobook_v1" / "narrator_audition"
GOLDEN = REPO / "result" / "دار الريادة" / "الأمانة"
PAGE, LAST = 4, 25  # الأمانة p004 tokens [0, 25): the narrator's part of the page
SEED = 576983389    # the seed of every الأمانة narrator take: the same for every voice, so only the voice differs

# male prebuilt Gemini voices; Charon, Alnilam, Algenib are left out: they already voice men in the books
VOICES = ["Puck", "Orus", "Iapetus", "Enceladus", "Algieba", "Rasalgethi", "Sadaltager", "Schedar", "Umbriel",
          "Achird"]

PROMPT = ("You are a professional adult male narrator of Arabic children's books. Read in clear, correct Modern "
          "Standard Arabic (الفصحى) only, never a dialect. Pronounce every diacritic exactly as written, including "
          "the case endings in connected speech, and stop on a sukun at the end of a sentence. Articulate every "
          "letter clearly. Be calm, warm and friendly, at a steady, moderate pace, like a teacher reading a story "
          "to children. Speak only the text after the word Text, word for word, and do not speak these "
          "instructions.\n\nText:\n")


PROMPT_DIR = REPO / "config" / "narrator_prompts"  # more prompts to try: <key>.txt, exactly the text sent
PROMPT_LABEL = {"fusha_en": "التعليمات اللي اخترتها (إنجليزي)", "ar_user": "تعليماتك الجديدة (عربي)"}


def prompts() -> dict[str, str]:
    return {"fusha_en": PROMPT, **{f.stem: f.read_text(encoding="utf-8") for f in sorted(PROMPT_DIR.glob("*.txt"))}}


def wav_of(voice: str, key: str) -> Path:
    return OUT / (f"{voice}.wav" if key == "fusha_en" else f"{voice}__{key}.wav")


def passage() -> tuple[str, list]:
    from pipeline.speech_form import spoken
    rec = json.loads((GOLDEN / f"p{PAGE:03d}.json").read_text(encoding="utf-8"))
    toks = rec["tokens"][:LAST]
    return spoken(toks), toks


def golden_clip() -> bytes:
    """الأمانة's own recording of the passage, cut from its page audio by the tokens' times (unchanged)."""
    _, toks = passage()
    with wave.open(str(GOLDEN / "audio" / f"p{PAGE:03d}.wav")) as w:
        sr, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), np.int16)
    a, b = max(0, toks[0]["t"][0] - 150), toks[-1]["t"][1] + 300
    return x[a * sr // 1000: b * sr // 1000].tobytes(), sr


def record(args) -> int:
    import run_audiobook as ra
    from pipeline import speak_by_role, usage
    from pipeline.run_speak_cast import _write_wav
    from pipeline.tts_gemini import NoAudioReturned
    if not args.approve or args.budget_usd is None:
        raise SystemExit("paid: needs --approve and --budget-usd")
    text, toks = passage()
    key = args.prompt
    prompt = prompts()[key]
    OUT.mkdir(parents=True, exist_ok=True)
    budget = ra.ledger_budget(args.budget_usd, ra.measured_cost()["usd_per_char"], None, run_cap_usd=args.budget_usd)
    client = speak_by_role.make_client()
    before = ra.ledger_spent()
    for v in args.voice or VOICES:
        wav = wav_of(v, key)
        if wav.exists():
            print(f"{v}: cached")
            continue
        try:
            budget.before_request(len(text))
            with usage.recording(OUT, "tts-narrator-audition"):
                pcm, _ = speak_by_role.synthesize(client, text, v, prompt, seed=SEED)
        except speak_by_role.BudgetExceeded as e:
            print(f"STOPPED: {e}")
            break
        except NoAudioReturned as e:
            print(f"{v}: no audio ({e})")
            continue
        _write_wav(wav, pcm)
        # were the instructions read aloud? (local Whisper, free): far more words heard than the passage has
        heard = len(speak_by_role.align_words(wav))
        aloud = heard > 2 * len(toks) + 4
        wav.with_suffix(".json").write_text(json.dumps(
            {"voice": v, "prompt": key, "seed": SEED, "text": text, "heard_words": heard, "passage_words": len(toks),
             "instructions_read_aloud": aloud}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{v} [{key}]: {len(pcm) / 2 / 24000:.1f} s, heard {heard} words for {len(toks)}"
              + ("  -> THE INSTRUCTIONS WERE READ ALOUD" if aloud else ""), flush=True)
    total = ra.ledger_note("narrator audition", ",".join(args.voice or VOICES), before)
    print(f"ledger ${total['usd']} spent, ${total['left_usd']} left")
    return page(args)


def _uri(pcm: bytes, sr: int) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(sr), w.writeframes(pcm)
    return "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode()


def page(args=None) -> int:
    from pipeline import voice_check
    text, _ = passage()
    rows = []
    g, sr = golden_clip()
    rows.append(("الأمانة — التسجيل الأصلي (المرجع)", "Puck · الأمانة", g, sr))
    keys = list(prompts())
    for i, v in enumerate(VOICES, 1):
        for key in keys:  # every prompt tried with this voice, side by side
            f = wav_of(v, key)
            if not f.exists():
                continue
            meta = json.loads(f.with_suffix(".json").read_text(encoding="utf-8")) if f.with_suffix(".json").exists() else {}
            title = f"صوت {i}" + (f" · {PROMPT_LABEL.get(key, key)}" if key != "fusha_en" or any(
                wav_of(v, k).exists() for k in keys if k != "fusha_en") else "")
            if meta.get("instructions_read_aloud"):
                title += " ⚠ قرأ التعليمات بصوت عالٍ"
            with wave.open(str(f)) as w:
                rows.append((title, v, w.readframes(w.getnframes()), w.getframerate()))
    meta = []
    cards = []
    for title, voice, pcm, rate in rows:
        f0 = voice_check.median_f0(pcm, rate)
        sec = len(pcm) / 2 / rate
        meta.append({"title": title, "voice": voice, "seconds": round(sec, 1), "f0_hz": f0 and round(f0)})
        cards.append(f'<div class="c"><h2>{title} <small>{voice}</small></h2>'
                     f'<audio controls preload="none" src="{_uri(pcm, rate)}"></audio>'
                     f'<p class="m">{sec:.1f} ث · طبقة {f0 or 0:.0f} Hz</p></div>')
    (OUT / "audition.json").write_text(json.dumps({"text": text, "prompt": PROMPT, "seed": SEED, "rows": meta},
                                                  ensure_ascii=False, indent=1), encoding="utf-8")
    html = f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>اختبار صوت الراوي</title>
<style>body{{font-family:Tahoma,Arial,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;background:#faf8f5;color:#222}}
h1{{font-size:22px}}.t{{background:#fff;border:1px solid #ddd;padding:12px;border-radius:8px;line-height:2;font-size:18px}}
.c{{background:#fff;border:1px solid #ddd;border-radius:8px;padding:10px 14px;margin:10px 0}}
.c:first-of-type{{border:2px solid #BF0031}}h2{{font-size:17px;margin:4px 0}}small{{color:#777;font-weight:normal}}
audio{{width:100%}}.m{{color:#666;font-size:13px;margin:4px 0}}</style></head><body>
<h1>اختبار صوت الراوي — اختر الصوت</h1>
<p>كل الأصوات بتقرا نفس الفقرة من «الأمانة» صفحة 4، بنفس التعليمات ونفس الـ seed. الأول هو التسجيل الأصلي للأمانة للمقارنة.</p>
<div class="t">{text}</div>
{''.join(cards)}
</body></html>"""
    (OUT / "index.html").write_text(html, encoding="utf-8")
    print(OUT / "index.html")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--approve", action="store_true")
    r.add_argument("--budget-usd", type=float)
    r.add_argument("--voice", action="append")
    r.add_argument("--prompt", default="fusha_en", help="fusha_en (chosen) or a config/narrator_prompts/<key>.txt")
    sub.add_parser("page")
    a = ap.parse_args()
    return record(a) if a.cmd == "record" else page(a)


if __name__ == "__main__":
    sys.exit(main())
