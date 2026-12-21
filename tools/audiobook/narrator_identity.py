"""Narrator identity: build the approved reference, calibrate the thresholds, measure books. Local and free.

    python tools/audiobook/narrator_identity.py reference         # from الأمانة (golden) + التسامح (approved)
    python tools/audiobook/narrator_identity.py report --book الثقة [--book الذكاء ...]

reference:
  - every narrator part of the approved books that is long enough becomes a reference segment
    (config/narrator_reference/segments/*.wav, kept: immutable reference recordings + their hashes);
  - genuine scores: each approved narrator segment against the centroid of the OTHER takes (leave-one-take-out,
    so a take never vouches for itself); impostor scores: every other approved voice of the same books
    (Charon, Alnilam, Algenib, the mothers, the children) against the narrator centroid;
  - the same for 4 s windows (drift inside a long take);
  - thresholds = calibrate(genuine, impostor), written with the score distributions they came from.
report: per narrator part score / drift window / pitch / rate / loudness, per take summary, failures listed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import wave
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from pipeline import speaker_id as sid  # noqa: E402

REF_DIR = ROOT / "config" / "narrator_reference"
GOLDEN = ROOT / "result" / "دار الريادة" / "الأمانة"
STAGED = ROOT / "result" / "audiobook_v1" / "دار الريادة"
APPROVED = [GOLDEN, STAGED / "التسامح" / "book"]


def _save_wav(path: Path, x: np.ndarray) -> str:
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(sid.RATE), w.writeframes(pcm)
    return hashlib.sha256(pcm).hexdigest()[:16]


def raw_take_measures(books: list[Path]) -> list[dict]:
    """Pace and pitch of each raw narrator take (takes/*.wav) exactly as record_take measures a new one."""
    out = []
    for d in books:
        for t in json.loads((d / "takes" / "takes.json").read_text(encoding="utf-8")):
            if t["role"] != "narrator" or not t.get("file"):
                continue
            with wave.open(str(d / "takes" / t["file"])) as w:
                pcm, rate = w.readframes(w.getnframes()), w.getframerate()
            words = json.loads((d / "takes" / t["file"]).with_suffix(".json").read_text(encoding="utf-8"))["words"]
            x = sid.resample(np.frombuffer(pcm, np.int16).astype(np.float32) / 32768, rate)
            out.append({"take": t["take"], "rate_wps": round(len(words) / (len(x) / sid.RATE), 2), "f0_hz": sid.f0_hz(x)})
    return out


IMPOSTOR_BOOKS = APPROVED + [STAGED / "الثقة" / "book", STAGED / "الذكاء" / "book"]


def build_reference(approved: list[Path] | None = None, ref_dir: Path | None = None,
                    min_take: float | None = None) -> dict:
    """Reference = centroid of the approved narrator takes; thresholds from WINDOW_S chunks:
    genuine = approved narrator chunks vs the centroid of the OTHER approved narrator takes (leave-one-take-out),
    impostor = chunks of every non-narrator take (approved character voices; never the narrator) in 4 books."""
    approved, ref_dir = approved or APPROVED, ref_dir or REF_DIR
    narr = {}   # (book, take) -> take
    for d in approved:
        for t, take in sid.takes(d, "narrator").items():
            narr[(d.parent.name if d.name == "book" else d.name, t)] = take
    imp = {}
    for d in IMPOSTOR_BOOKS:
        for t, take in sid.takes(d).items():
            if take["role"] != "narrator":
                imp[(d.parent.name if d.name == "book" else d.name, t)] = take
    print(f"approved narrator takes: {len(narr)} ({sum(len(t['x']) for t in narr.values()) / sid.RATE:.0f} s); "
          f"impostor takes: {len(imp)} ({sum(len(t['x']) for t in imp.values()) / sid.RATE:.0f} s)", flush=True)
    for take in list(narr.values()) + list(imp.values()):
        take["e"] = sid.embed(take["x"])
        take["chunks"] = [(a, sid.embed(c)) for a, c in sid.chunks(take["x"])]
    full = sid.centroid([t["e"] for t in narr.values()])
    genuine, genuine_take = [], []
    for key, take in narr.items():
        c = sid.centroid([t["e"] for k, t in narr.items() if k != key])
        genuine += [sid.cos(e, c) for _, e in take["chunks"]]
        genuine_take.append(sid.cos(take["e"], c))
    impostor = [sid.cos(e, full) for t in imp.values() for _, e in t["chunks"]]
    impostor_take = [sid.cos(t["e"], full) for t in imp.values() if t["e"] is not None]
    win = sid.calibrate(genuine, impostor)
    tk = sid.calibrate(genuine_take, impostor_take)
    by_voice = defaultdict(list)
    for (b, t), take in imp.items():
        if take["e"] is not None:
            by_voice[t.rsplit("-", 1)[0]].append(round(sid.cos(take["e"], full), 3))
    files = {}
    for (b, t), take in narr.items():
        for k, part in enumerate(take["parts"]):
            if part.seconds >= sid.MIN_SEGMENT_S:
                files[f"{b}_p{part.page:03d}_{t}_{k:02d}.wav"] = _save_wav(
                    ref_dir / "segments" / f"{b}_p{part.page:03d}_{t}_{k:02d}.wav", part.x)
    # the reference book's own pace and pitch (whole takes, the same measures judge_take reports): with
    # min_take set, a new take outside them fails like a low identity score (الأمانة-only reference, 2026-12-12)
    measured = raw_take_measures(approved) if min_take is not None else []
    accept = {"rate_wps": [min(m["rate_wps"] for m in measured), max(m["rate_wps"] for m in measured)],
              "f0_hz": [round(min(m["f0_hz"] for m in measured), 1), round(max(m["f0_hz"] for m in measured), 1)],
              "from": "min/max over the reference books' raw narrator takes, measured as a new take is "
                      "(speaker_id.judge_pcm: Whisper words / take seconds, median f0)"} if measured else {}
    meta = {"built_from": [str(d.relative_to(ROOT)) for d in approved],
            "impostors_from": [str(d.relative_to(ROOT)) for d in IMPOSTOR_BOOKS],
            "model": "speechbrain/spkrec-ecapa-voxceleb", "unit": f"{sid.WINDOW_S:.0f} s chunks / whole takes",
            "segments": files, "window_calibration": win, "take_calibration": tk,
            "genuine_take_scores": {f"{b}/{t}": round(sid.cos(take["e"], sid.centroid(
                [x["e"] for k, x in narr.items() if k != (b, t)])), 4) for (b, t), take in narr.items()},
            "impostor_take_scores_by_voice": dict(by_voice),
            "min_segment_s": sid.MIN_SEGMENT_S, "window_s": sid.WINDOW_S, "hop_s": sid.HOP_S}
    if min_take is not None:
        meta["accept"] = accept
        meta["take_threshold_rule"] = f"max(calibrated {tk['threshold']}, {min_take}): at least the weakest reference take"
    ref = sid.Reference(full, max(tk["threshold"], min_take or 0.0), win["threshold"], meta)
    ref.save(ref_dir / "reference.json")
    print(json.dumps({"window": win, "take": tk, "genuine_takes": meta["genuine_take_scores"],
                      "impostor_takes": meta["impostor_take_scores_by_voice"]}, ensure_ascii=False, indent=1))
    return meta


def report(book: str) -> dict:
    ref = sid.Reference.load(REF_DIR / "reference.json")
    d = STAGED / book / "book" if (STAGED / book / "book").exists() else ROOT / "result" / "دار الريادة" / book
    takes = {}
    for t, take in sorted(sid.takes(d, "narrator").items()):
        j = sid.judge_take(take, ref)
        takes[t] = j
    out = {"book": book, "take_threshold": ref.threshold, "window_threshold": ref.window_threshold, "takes": takes}
    (d / "narrator_identity.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"== {book}  (take threshold {ref.threshold}, window threshold {ref.window_threshold})")
    for t, j in takes.items():
        print(f"  {t:12s} pages {j['pages'][0]}-{j['pages'][-1]}  score {j['score']}  window min {j.get('window_min')}"
              f"  f0 {j['f0_hz']:.0f} Hz  {j['rate_wps']} w/s  {j['rms_db']} dB  {'ok' if j['ok'] else 'FAIL'}"
              + (f"  drift pages {j['drift_pages']}" if j.get("drift_pages") else ""))
    return out


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    rf = sub.add_parser("reference")
    rf.add_argument("--golden-only", action="store_true",
                    help="الأمانة alone, into config/narrator_reference_amana (the existing reference is not touched)")
    r = sub.add_parser("report")
    r.add_argument("--book", action="append", required=True)
    a = ap.parse_args()
    if a.cmd == "reference":
        if a.golden_only:
            build_reference([GOLDEN], ROOT / "config" / "narrator_reference_amana", min_take=0.82)
        else:
            build_reference()
    else:
        for b in a.book:
            report(b)
    return 0


if __name__ == "__main__":
    sys.exit(main())
