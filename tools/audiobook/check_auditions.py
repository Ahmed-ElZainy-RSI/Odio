"""Free, local checks of the voice auditions (no paid call, no new provider).

    python tools/audiobook/check_auditions.py [--whisper large-v3-turbo]

For each new-voice audition result/audiobook_v1/auditions/V0xx_*.wav (made by run_audiobook.py
audition, Gemini TTS) and, for the signal checks only, each APPROVED reference clip of الأمانة:

  words        local Whisper against the book line it was asked to read, both normalised (no
               diacritics, one alef, ة->ه, ى->ي, no punctuation): WER and CER, and from the alignment
               the missing, repeated and hallucinated (inserted) words
  instructions a spoken prompt: Latin text or a non-Arabic language in a second, language-free
               Whisper pass; inserted words that translate the prompt (نص، انطق، التشكيل ...); a run
               of 3+ inserted words; speech outside the matched line
  pronunciation where possible: substituted words with their character error, and words Whisper
               heard with low confidence. Whisper writes no case endings, so the printed tashkeel
               itself CANNOT be verified here: that is part of the listening test
  signal       24 kHz / mono / 16-bit, clipping, peak, speech loudness (dBFS), leading / trailing /
               long inner silence, pacing (words per minute against the approved voices)
  identity     NO local speaker-embedding model is installed (no speechbrain / resemblyzer /
               wespeaker / pyannote), so identity uses what exists: median F0 (semitones) and MFCC
               statistics (calibrated on الأمانة: nearest-reference accuracy 34%, EER 30%, i.e. WEAK).
               It can raise a warning; it can never pass a voice
  age          a child voice (age_group child) against the F0 range of the approved child voices

Each new voice gets PASS / WARNING / FAIL with the measured evidence. PASS means only "no automated
problem found": a voice is approved ONLY by a person listening (run_audiobook.py approve), never by
these numbers. Writes auditions/check.json.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from pipeline import audio_qa, voice_check, voice_registry  # noqa: E402

AUD = REPO / "result" / "audiobook_v1" / "auditions"

# Which voices each new voice must stay clearly apart from (the user's direction, 2026-12-11).
MUST_DIFFER = {
    "V007": ["V001", "V008", "V012"],          # father vs narrator, male teacher, adult man
    "V013": ["V002", "V009"],                  # adult woman vs THE MOTHER and the female teacher
    "V014": ["V015", "V001", "V012"],          # king vs minister
    "V015": ["V014", "V001", "V012"],
    "V016": ["V004", "V006"],                  # bird vs the girls
    "V017": ["V001", "V012"],
    "V018": ["V019", "V020", "V002"],          # the three trees apart
    "V019": ["V018", "V020", "V009"],
    "V020": ["V018", "V019", "V006"],
    "V021": ["V001", "V018"],
    "V022": ["V012", "V001", "V007"],
}
SLOW_BY_DESIGN = {"V017": "turtle: slightly slow", "V018": "kind tree: slow, gentle", "V014": "king: measured"}

# thresholds (documented in the report)
WER_FAIL, WER_WARN = 0.30, 0.10
CER_FAIL, CER_WARN = 0.20, 0.08
LOW_CONF = 0.40                 # a word Whisper heard with less probability than this
EDGE_MS, INNER_MS = 1200, 1500
LOUD_LO, LOUD_HI = -30.0, -10.0  # speech dBFS
CLOSE_ST, CLOSE_TIMBRE = 1.0, 0.60
PROMPT_WORDS = {audio_qa.norm_word(w) for w in (
    "النص", "نص", "انطق", "انطقي", "التشكيل", "الحركات", "التعليمات", "تعليمات", "اقرأ", "اقرئي", "تكلم",
    "تحدث", "تحدثي", "صوت", "بصوت", "الراوي", "كلمة", "تكست", "سبيك", "فويس", "ستايل")}

_models: dict = {}


def whisper(size: str):
    if size not in _models:
        from faster_whisper import WhisperModel
        _models[size] = WhisperModel(size, device="cpu", compute_type="int8")
    return _models[size]


def transcribe(wav: Path, size: str, language: str | None = "ar") -> tuple[list[dict], dict]:
    segs, info = whisper(size).transcribe(str(wav), language=language, word_timestamps=True, beam_size=5,
                                          vad_filter=False, condition_on_previous_text=False)
    words = [{"text": w.word.strip(), "b": w.start, "e": w.end, "p": w.probability}
             for s in segs for w in (s.words or [])]
    return words, {"language": info.language, "language_probability": round(info.language_probability, 3)}


def norm_words(text: str) -> list[str]:
    return [w for w in (audio_qa.norm_word(t) for t in text.replace("«", " ").replace("»", " ").split()) if w]


def align(ref: list[str], hyp: list[str]) -> list[tuple[str, str | None, str | None]]:
    """Levenshtein alignment: [(op, ref word, hyp word)], op in ok / sub / del / ins."""
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), int)
    d[:, 0], d[0, :] = range(n + 1), range(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    ops, i, j = [], n, m
    while i or j:
        if i and j and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            ops.append(("ok" if ref[i - 1] == hyp[j - 1] else "sub", ref[i - 1], hyp[j - 1]))
            i, j = i - 1, j - 1
        elif i and d[i, j] == d[i - 1, j] + 1:
            ops.append(("del", ref[i - 1], None))
            i -= 1
        else:
            ops.append(("ins", None, hyp[j - 1]))
            j -= 1
    return ops[::-1]


def edit(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def words_report(text: str, heard: list[dict], free: tuple[list[dict], dict]) -> dict:
    ref = norm_words(text)
    hyp_words = [(audio_qa.norm_word(w["text"]), w) for w in heard]
    hyp_words = [(n, w) for n, w in hyp_words if n]
    hyp = [n for n, _ in hyp_words]
    ops = align(ref, hyp)
    subs = [(r, h) for o, r, h in ops if o == "sub"]
    dels = [r for o, r, _ in ops if o == "del"]
    ins_idx, k = [], 0
    for o, r, h in ops:
        if o in ("ok", "sub", "ins"):
            if o == "ins":
                ins_idx.append(k)
            k += 1
    repeated, hallucinated = [], []
    for j in ins_idx:
        w = hyp[j]
        if (j > 0 and hyp[j - 1] == w) or (j + 1 < len(hyp) and hyp[j + 1] == w):
            repeated.append(w)
        else:
            hallucinated.append(w)
    runs, run = 0, 0
    for o, _, _ in ops:
        run = run + 1 if o == "ins" else 0
        runs = max(runs, run)
    ref_c, hyp_c = "".join(ref), "".join(hyp)
    cer = edit(ref_c, hyp_c) / max(1, len(ref_c))
    wer = (len(subs) + len(dels) + len(ins_idx)) / max(1, len(ref))
    # speech outside the matched line (an instruction read before or after it)
    matched_t = [w for (n, w), o in zip(hyp_words, [o for o in ops if o[0] != "del"]) if o[0] in ("ok", "sub")]
    outside_s = 0.0
    if matched_t and heard:
        outside_s = max(0.0, matched_t[0]["b"] - heard[0]["b"]) + max(0.0, heard[-1]["e"] - matched_t[-1]["e"])
    free_words, free_info = free
    free_text = " ".join(w["text"] for w in free_words)
    latin = re.findall(r"[A-Za-z]{2,}", free_text)
    leak = {"latin_words": latin[:12], "free_pass_language": free_info,
            "prompt_words_inserted": sorted({w for w in hallucinated if w in PROMPT_WORDS}),
            "longest_inserted_run": runs, "speech_outside_line_s": round(outside_s, 2)}
    leak["suspected"] = bool(latin or leak["prompt_words_inserted"] or runs >= 3 or outside_s > 1.5
                             or (free_info["language"] != "ar" and free_info["language_probability"] > 0.5))
    low = [{"word": w["text"], "p": round(w["p"], 2)} for _, w in hyp_words if w["p"] < LOW_CONF]
    return {"book_words": len(ref), "heard_words": len(hyp), "wer": round(wer, 3), "cer": round(cer, 3),
            "missing": dels, "repeated": repeated, "hallucinated": hallucinated,
            "substituted": [{"book": r, "heard": h, "char_errors": edit(r, h)} for r, h in subs],
            "low_confidence": low, "instructions": leak, "heard": " ".join(w["text"] for w in heard),
            "free_pass_heard": free_text}


def signal_report(x: np.ndarray, rate: int, info: dict) -> dict:
    lead, trail, inner = audio_qa.silences(x, rate)
    clip = float(np.mean(np.abs(x.astype(np.int32)) >= audio_qa.CLIP_LEVEL))
    peak = float(np.abs(x.astype(np.int32)).max()) if len(x) else 0.0
    return {"format_ok": (info["rate"], info["channels"], info["width"]) == (24000, 1, 2),
            "rate": info["rate"], "seconds": round(len(x) / rate, 2),
            "clipped_fraction": round(clip, 6), "clipping": clip > audio_qa.CLIP_FRACTION,
            "peak_dbfs": round(20 * math.log10(max(peak, 1) / 32768), 1),
            "speech_dbfs": None if audio_qa.active_db(x, rate) is None else round(audio_qa.active_db(x, rate), 1),
            "leading_silence_ms": lead, "trailing_silence_ms": trail,
            "long_inner_silences": [{"at_ms": a, "ms": b} for a, b in inner]}


def pacing(words: list[dict]) -> float | None:
    if len(words) < 3:
        return None
    span = words[-1]["e"] - words[0]["b"]
    return round(len(words) / span * 60, 1) if span > 0 else None


def st(a, b):
    return None if not a or not b else round(12 * math.log2(a / b), 1)


def verdict(r: dict, ref_wpm: tuple[float, float], child_f0: tuple[float, float] | None) -> tuple[str, list, list]:
    fail, warn = [], []
    s, w = r["signal"], r["words"]
    if not s["format_ok"]:
        fail.append(f"format {s['rate']} Hz (need 24 kHz mono 16-bit)")
    if s["clipping"]:
        fail.append(f"clipping: {s['clipped_fraction']:.4%} of samples")
    if w["book_words"] and w["heard_words"] == 0:
        fail.append("no speech recognised")
    if w["wer"] > WER_FAIL or w["cer"] > CER_FAIL:
        fail.append(f"WER {w['wer']}, CER {w['cer']} (fail above {WER_FAIL} / {CER_FAIL})")
    elif w["wer"] > WER_WARN or w["cer"] > CER_WARN:
        warn.append(f"WER {w['wer']}, CER {w['cer']} (warn above {WER_WARN} / {CER_WARN})")
    if w["instructions"]["suspected"]:
        fail.append(f"spoken instructions suspected: {json.dumps(w['instructions'], ensure_ascii=False)}")
    if w["missing"]:
        warn.append(f"missing words: {' '.join(w['missing'])}")
    if w["repeated"]:
        warn.append(f"repeated words: {' '.join(w['repeated'])}")
    if w["hallucinated"]:
        warn.append(f"added words: {' '.join(w['hallucinated'])}")
    if w["substituted"]:
        warn.append("check pronunciation of: " + "، ".join(f"{x['book']}→{x['heard']}" for x in w["substituted"]))
    if s["speech_dbfs"] is not None and not LOUD_LO <= s["speech_dbfs"] <= LOUD_HI:
        warn.append(f"speech loudness {s['speech_dbfs']} dBFS (expected {LOUD_LO}..{LOUD_HI})")
    if s["leading_silence_ms"] > EDGE_MS or s["trailing_silence_ms"] > EDGE_MS:
        warn.append(f"edge silence {s['leading_silence_ms']} / {s['trailing_silence_ms']} ms")
    if s["long_inner_silences"]:
        warn.append(f"long pause(s): {s['long_inner_silences']}")
    wpm = r["pacing_wpm"]
    lo, hi = ref_wpm
    if wpm is not None:
        if wpm > hi * 1.25:
            warn.append(f"fast: {wpm} words/min (approved voices {lo}..{hi})")
        elif wpm < lo * 0.75 and r["voice_id"] not in SLOW_BY_DESIGN:
            warn.append(f"slow: {wpm} words/min (approved voices {lo}..{hi})")
        elif r["voice_id"] == "V017" and wpm >= lo:
            warn.append(f"turtle should be slightly slow; {wpm} words/min is not below the approved range {lo}..{hi}")
    for k, d in r["must_differ_from"].items():
        if d["pitch_semitones"] is not None and abs(d["pitch_semitones"]) < CLOSE_ST and \
                (d["timbre_similarity"] or 0) > CLOSE_TIMBRE:
            warn.append(f"may sound like {k}: pitch {d['pitch_semitones']} st, timbre {d['timbre_similarity']} "
                        f"(weak measure; listen side by side)")
    if child_f0 and r["age_group"] == "child" and r["f0_hz"]:
        if r["f0_hz"] < child_f0[0] / 2 ** (2 / 12):
            warn.append(f"age: F0 {r['f0_hz']} Hz is below the approved child voices ({child_f0[0]}..{child_f0[1]} Hz)")
    if r["f0_hz"] is None:
        warn.append("no pitch measured")
    status = "FAIL" if fail else "WARNING" if warn else "PASS"
    return status, fail, warn


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--whisper", default="large-v3-turbo", help="a faster-whisper model already in the local cache")
    args = ap.parse_args()
    reg = voice_registry.load()
    prof = voice_registry.profiles(reg)

    approved = {}
    for vid, p in prof.items():
        if p["approval_status"] != voice_registry.APPROVED:
            continue
        wav = REPO / p["reference_audio_path"]
        x, rate, info = audio_qa.read_wav(wav)
        heard, _ = transcribe(wav, args.whisper)
        approved[vid] = {"voice_id": vid, "role": p["role"], "provider_voice": p["provider_voice_name"],
                         "age_group": p["age_group"], "gender": p["gender"], "status": "APPROVED",
                         "file": p["reference_audio_path"], "approved_by": p.get("approved_by"),
                         "f0_hz": voice_check.median_f0(x.tobytes(), rate), "pacing_wpm": pacing(heard),
                         "signal": signal_report(x, rate, info), "heard": " ".join(w["text"] for w in heard),
                         "_emb": audio_qa.embedding(x, rate)}
        print(f"{vid} {p['role']:<15} approved reference  f0 {approved[vid]['f0_hz'] and round(approved[vid]['f0_hz'])} "
              f"wpm {approved[vid]['pacing_wpm']}", flush=True)
    wpms = sorted(a["pacing_wpm"] for a in approved.values() if a["pacing_wpm"])
    ref_wpm = (wpms[0], wpms[-1]) if wpms else (90.0, 170.0)
    kids = [a["f0_hz"] for a in approved.values() if a["age_group"] == "child" and a["f0_hz"]]
    child_f0 = (round(min(kids)), round(max(kids))) if kids else None

    new = {}
    for wav in sorted(AUD.glob("V0*_*.wav")):
        meta = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
        vid = meta["voice_id"]
        p = prof[vid]
        x, rate, info = audio_qa.read_wav(wav)
        heard = transcribe(wav, args.whisper)[0]
        free = transcribe(wav, args.whisper, language=None)
        new[vid] = {"voice_id": vid, "role": p["role"], "provider_voice": meta["provider_voice"],
                    "age_group": p["age_group"], "gender": p["gender"], "status": p["approval_status"],
                    "file": wav.relative_to(REPO).as_posix(), "text": meta["text"], "model": meta["model"],
                    "seed": meta["seed"], "f0_hz": voice_check.median_f0(x.tobytes(), rate),
                    "pacing_wpm": pacing(heard), "signal": signal_report(x, rate, info),
                    "words": words_report(meta["text"], heard, free), "_emb": audio_qa.embedding(x, rate)}

    allv = {**approved, **new}
    sim = audio_qa.Similarity([v["_emb"] for v in allv.values() if v["_emb"] is not None])
    for vid, r in new.items():
        e = r["_emb"]
        sims = sorted(((round(sim.cos(e, o["_emb"]), 2), k) for k, o in allv.items()
                       if k != vid and o["_emb"] is not None), reverse=True) if e is not None else []
        r["nearest_timbre"] = [{"voice_id": k, "similarity": s} for s, k in sims[:3]]
        r["must_differ_from"] = {k: {"pitch_semitones": st(r["f0_hz"], allv[k]["f0_hz"]),
                                     "timbre_similarity": next((s for s, kk in sims if kk == k), None)}
                                 for k in MUST_DIFFER.get(vid, [])}
        r["automated"], r["fail"], r["warn"] = verdict(r, ref_wpm, child_f0)
        print(f"{vid} {r['role']:<15} {r['provider_voice']:<13} {r['automated']:<7} WER {r['words']['wer']} "
              f"CER {r['words']['cer']} f0 {r['f0_hz'] and round(r['f0_hz'])} wpm {r['pacing_wpm']} "
              f"| {'; '.join(r['fail'] + r['warn']) or '-'}", flush=True)
    for v in allv.values():
        v.pop("_emb", None)
        if v.get("f0_hz"):
            v["f0_hz"] = round(v["f0_hz"], 1)
    report = {
        "note": ("Automated, local checks only (faster-whisper " + args.whisper + ", numpy). PASS = no automated "
                 "problem found; it does NOT approve a voice. Every new voice stays PENDING_AUDITION until a person "
                 "listens and approves it (run_audiobook.py approve). No paid call was made by this check."),
        "speaker_model": ("none installed locally (no speechbrain / resemblyzer / wespeaker / pyannote): identity "
                          "uses median F0 and MFCC statistics, calibrated on الأمانة at 34% nearest-reference "
                          "accuracy, EER 30%: weak, warning-only"),
        "pronunciation_limit": "Whisper writes no case endings: printed tashkeel is checked by ear, not here",
        "thresholds": {"wer_fail": WER_FAIL, "wer_warn": WER_WARN, "cer_fail": CER_FAIL, "cer_warn": CER_WARN,
                       "low_confidence": LOW_CONF, "loudness_dbfs": [LOUD_LO, LOUD_HI], "edge_silence_ms": EDGE_MS,
                       "inner_pause_ms": INNER_MS, "close_pitch_st": CLOSE_ST, "close_timbre": CLOSE_TIMBRE,
                       "approved_wpm_range": ref_wpm, "approved_child_f0_hz": child_f0},
        "approved": approved, "new": new,
        "summary": {s: sorted(k for k, v in new.items() if v["automated"] == s) for s in ("PASS", "WARNING", "FAIL")},
    }
    (AUD / "check.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {(AUD / 'check.json').relative_to(REPO)}: {report['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
