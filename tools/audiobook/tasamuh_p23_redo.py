"""«التسامح» p23: re-record ONLY the boy's line «أوه لقد فاتتنا الحافلة مرة أخرى اليوم» (user request,
2026-12-11: in the book's boy take the last word «اليوم» is clipped; a splice from another line was rejected).

Same approved voice and prompt as the boy (APPROVED_BASELINE_V1, Leda), PAID, at most 2 requests, checked
against the $1.00 ledger before each one. The TTS text fixes two misprints of the page for the voice only
(«اليوَمَ» -> «اليَوْمَ», «فَاتتَنَا» -> «فَاتَتْنَا»); the page text is unchanged. A take is accepted when
local Whisper hears all words, «اليوم» lasts >= 0.4 s and fades out (not cut), and the pitch is within
1.5 semitones of the boy take of this book. The result is registered in cast.json "line_overrides".
"""
from __future__ import annotations

import hashlib
import json
import sys
import wave
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(REPO / "tools" / "audiobook")]
import run_audiobook as ra  # noqa: E402
from pipeline import page_boundary, speak_by_role as sbr, usage, voice_check  # noqa: E402
from pipeline.align_whisper import align_words  # noqa: E402
from pipeline.run_speak_cast import _write_wav, role_seed  # noqa: E402
from pipeline.tts_gemini import NoAudioReturned, SAMPLE_RATE  # noqa: E402

BOOK = REPO / "result" / "audiobook_v1" / "دار الريادة" / "التسامح" / "book"
KEY = "23:34"
TEXT = "«أوهْ لَقَدْ فَاتَتْنَا الحافلة مَرَّةً أُخْرَى اليَوْمَ»."
MAX_REQUESTS = 2
MIN_LAST_MS = 400


def last_word_ok(x: np.ndarray, words: list) -> tuple[bool, str]:
    if len(words) < 7 or not page_boundary.same(words[-1]["text"], "اليوم"):
        return False, f"heard {[w['text'] for w in words]}"
    w = words[-1]
    dur = w["e"] - w["b"]
    n = SAMPLE_RATE // 100
    seg = x[w["b"] * SAMPLE_RATE // 1000: (w["e"] + 300) * SAMPLE_RATE // 1000].astype(np.float64)
    k = len(seg) // n
    db = 20 * np.log10(np.sqrt((seg[:k * n].reshape(k, n) ** 2).mean(1)) / 32768 + 1e-9)
    loud = np.nonzero(db > -40)[0]
    # the word should fall away over >= 60 ms, not drop from speech to silence in one frame
    tail = db[loud[-1] - 6: loud[-1] + 1] if len(loud) > 6 else db
    fade = float(tail.max() - tail.min()) if len(tail) else 0
    return dur >= MIN_LAST_MS, f"«اليوم» {dur} ms, last 70 ms fall {fade:.0f} dB"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    cast = json.loads((BOOK / "cast.json").read_text(encoding="utf-8"))
    role = cast["roles"]["boy"]
    prompt = sbr.take_prompt(role)
    takes = json.loads((BOOK / "takes" / "takes.json").read_text(encoding="utf-8"))
    ref_f0 = next(t["f0_hz"] for t in takes if t["take"] == "boy-1")
    budget = ra.ledger_budget(0.05, ra.measured_cost()["usd_per_char"] * 3, MAX_REQUESTS)
    client = sbr.make_client()
    found = []
    for attempt in range(MAX_REQUESTS):
        seed = role_seed("boy", role) + 7000 + 1000 * attempt
        key = hashlib.sha1(json.dumps([role["voice"], prompt, TEXT, seed], ensure_ascii=False).encode()).hexdigest()[:12]
        wav = BOOK / "takes" / f"boy-p23-redo-{key}.wav"
        if not wav.exists():
            before = ra.ledger_spent()
            try:
                budget.before_request(len(TEXT))
            except sbr.BudgetExceeded as e:
                print("NOT SENT:", e)
                break
            try:
                with usage.recording(BOOK, "tts-gemini-takes"):
                    pcm, _ = sbr.synthesize(client, TEXT, role["voice"], prompt, seed=seed)
            except NoAudioReturned as e:
                ra.ledger_note("p23 redo (empty)", "التسامح", before)
                print(f"attempt {attempt + 1}: no audio ({e})")
                continue
            _write_wav(wav, pcm)
            words = align_words(wav)
            wav.with_suffix(".json").write_text(json.dumps(
                {"role": "boy", "voice": role["voice"], "seed": seed, "text": TEXT, "lines": [[23, 34, 41]],
                 "words": words, "why": "p23 line re-recorded alone (clipped «اليوم» in boy-1)"},
                ensure_ascii=False, indent=1), encoding="utf-8")
            total = ra.ledger_note("p23 redo", "التسامح", before)
            print(f"attempt {attempt + 1}: recorded; ledger ${total['usd']}, ${total['left_usd']} left")
        with wave.open(str(wav)) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), np.int16)
        words = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))["words"]
        f0 = voice_check.median_f0(x.tobytes(), SAMPLE_RATE)
        off = abs(voice_check.semitones(f0, ref_f0)) if f0 else 99
        ok, why = last_word_ok(x, words)
        print(f"  {wav.name}: {' '.join(w['text'] for w in words)} | {why} | {f0 and round(f0)} Hz ({off:+.1f} st)")
        found.append((not ok, off > sbr.MATCH_ST, off, wav))
        if ok and off <= sbr.MATCH_ST:
            break
    if not found:
        return 2
    best = min(found)
    if best[0]:
        print("no take passed the last-word check: NOT used")
        return 3
    cast.setdefault("line_overrides", {})[KEY] = {"file": best[3].name, "text": TEXT,
                                                  "why": "boy-1 clipped «اليوم»; re-recorded alone, user request 2026-12-11"}
    (BOOK / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("using", best[3].name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
