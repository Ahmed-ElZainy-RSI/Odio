"""Listen to a voiced book again, locally and for free, and say which words the audio does not match.

    python tools/verify_audio.py "result/دار الريادة/الأمانة" [...]  [--model large-v3-turbo] [--pages 5 7]

Every spoken page's wav is transcribed again by a larger Whisper than the one that timed it (small),
with no prompt (a prompt with the page text would make Whisper hear the text, not the audio). The
words heard are aligned with the words the page should say (`say` when set, else `txt`), letters only:

  missing    a word of the page not heard at all          -> dropped by the TTS (or cut off)
  extra      a word heard that the page does not have     -> a repeat, an added word, the prompt read aloud
  different  a word heard in place of the page's word     -> mispronounced, or Whisper misheard
  late       a word whose highlight starts > LATE_MS from where it is heard

and, for each line, the voice pitch against the take the line was cut from (one take = one voice).

What it cannot hear: Whisper writes Arabic without short vowels, so a wrong fatha/kasra/damma on a
word heard with the right letters is not caught here. Those words are covered by the spelling rules
and the diacritizer (tools/speech_forms.py) and are listed as "marks not checked by ear".

Writes <book>/verify_report.json; prints one line per page with findings.
"""
import argparse
import difflib
import json
import math
import sys
import wave
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from pipeline import voice_check  # noqa: E402
from pipeline.speak import key  # noqa: E402
from pipeline.speech_form import spoken  # noqa: E402

LATE_MS = 600        # a highlight this far from the heard word is visibly wrong
CLOSE = 0.6          # letters this alike: the same word heard a little differently
PITCH_OFF_ST = 4.0   # a line this far from its take's pitch is not the take's voice
_model = {}


def transcribe(wav: Path, size: str) -> list[dict]:
    from faster_whisper import WhisperModel
    if size not in _model:
        _model[size] = WhisperModel(size, device="cpu", compute_type="int8")
    segments, _ = _model[size].transcribe(str(wav), language="ar", word_timestamps=True,
                                          condition_on_previous_text=False, vad_filter=False)
    return [{"text": w.word.strip(), "b": int(w.start * 1000), "e": int(w.end * 1000)}
            for s in segments for w in s.words if key(w.word.strip())]


def compare(words: list[str], times: list, heard: list[dict]) -> dict:
    """Align the page's words with the heard ones (letters only)."""
    a = [key(w) for w in words]
    b = [key(h["text"]) for h in heard]
    out = {"missing": [], "extra": [], "different": [], "late": [], "matched": 0}
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out["matched"] += i2 - i1
            for i, j in zip(range(i1, i2), range(j1, j2)):
                if times[i] and abs(times[i][0] - heard[j]["b"]) > LATE_MS:
                    out["late"].append({"i": i, "word": words[i], "shown_ms": times[i][0], "heard_ms": heard[j]["b"]})
            continue
        if op in ("replace",):
            # pair them up in order; a pair with alike letters is the same word heard differently
            pairs = list(zip(range(i1, i2), range(j1, j2)))
            for i, j in pairs:
                ratio = difflib.SequenceMatcher(None, a[i], b[j]).ratio()
                out["different"].append({"i": i, "word": words[i], "heard": heard[j]["text"],
                                         "alike": round(ratio, 2), "at_ms": heard[j]["b"]})
            for i in range(i1 + len(pairs), i2):
                out["missing"].append({"i": i, "word": words[i]})
            for j in range(j1 + len(pairs), j2):
                out["extra"].append({"heard": heard[j]["text"], "at_ms": heard[j]["b"]})
        elif op == "delete":
            out["missing"] += [{"i": i, "word": words[i]} for i in range(i1, i2)]
        elif op == "insert":
            out["extra"] += [{"heard": heard[j]["text"], "at_ms": heard[j]["b"]} for j in range(j1, j2)]
    return out


def serious(c: dict) -> list[str]:
    """What needs a fix, as opposed to Whisper hearing a word a little differently."""
    why = []
    if c["missing"]:
        why.append(f"{len(c['missing'])} missing: {' '.join(m['word'] for m in c['missing'])}")
    repeats = [e for e in c["extra"] if len(key(e["heard"])) > 1]
    if repeats:
        why.append(f"{len(repeats)} extra: {' '.join(e['heard'] for e in repeats)}")
    far = [d for d in c["different"] if d["alike"] < CLOSE]
    if far:
        why.append("heard differently: " + ", ".join(f"{d['word']}→{d['heard']}" for d in far))
    if c["late"]:
        why.append(f"{len(c['late'])} highlight(s) off by > {LATE_MS} ms")
    return why


def pitch_lines(rec: dict, pcm: bytes, take_f0: dict) -> list[dict]:
    out = []
    for chk in rec.get("voice_check") or []:
        f0, ref = chk.get("f0_hz"), take_f0.get(chk.get("take"))
        if f0 and ref:
            st = 12 * math.log2(f0 / ref)
            out.append({"first": chk["first"], "role": chk["role"], "take": chk["take"], "f0_hz": f0,
                        "take_f0_hz": round(ref, 1), "off_st": round(st, 1), "ok": abs(st) <= PITCH_OFF_ST})
    return out


def verify_book(book: Path, size: str, pages: set[int] | None = None) -> dict:
    takes_file = book / "takes" / "takes.json"
    takes = json.loads(takes_file.read_text(encoding="utf-8")) if takes_file.exists() else []
    take_f0 = {t["take"]: t["f0_hz"] for t in takes if t.get("f0_hz")}
    report = {"book": book.name, "at": str(date.today()), "model": size, "pages": {}, "summary": {}}
    words_total = matched_total = 0
    for p in sorted(book.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not rec.get("tokens") or rec.get("status") != "spoken" or (pages and rec["page"] not in pages):
            continue
        wav = book / rec["audio"]
        heard = transcribe(wav, size)
        words = spoken(rec["tokens"])
        c = compare(words, [t.get("t") for t in rec["tokens"]], heard)
        with wave.open(str(wav)) as w:
            pcm = w.readframes(w.getnframes())
        pitch = pitch_lines(rec, pcm, take_f0)
        fix = serious(c) + [f"{x['role']} line at word {x['first']}: {x['off_st']:+.1f} st from its take"
                            for x in pitch if not x["ok"]]
        report["pages"][rec["page"]] = {"words": len(words), **c, "pitch": pitch, "check": fix,
                                        "marks_not_checked_by_ear": [t["say"] for t in rec["tokens"] if t.get("say")]}
        words_total += len(words)
        matched_total += c["matched"]
        print(f"  p{rec['page']:03d}  {c['matched']:>3}/{len(words):<3} heard as written"
              + (f"   CHECK: {' | '.join(fix)}" if fix else ""), flush=True)
    report["summary"] = {"pages": len(report["pages"]), "words": words_total, "heard_as_written": matched_total,
                         "pages_to_check": [n for n, r in report["pages"].items() if r["check"]]}
    (book / "verify_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("books", nargs="+")
    ap.add_argument("--model", default="large-v3-turbo")
    ap.add_argument("--pages", nargs="*", type=int)
    a = ap.parse_args()
    for b in a.books:
        book = Path(b)
        print(f"\n##### {book.name}", flush=True)
        s = verify_book(book, a.model, set(a.pages) if a.pages else None)["summary"]
        print(f"  {s['heard_as_written']}/{s['words']} words heard as written; check pages {s['pages_to_check']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
