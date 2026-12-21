"""Finish a voiced book the way the approved pilot «التسامح» was finished (APPROVED_BASELINE_V1). Local, free.

    python tools/audiobook/finish_book.py --book الثقة            (after run_audiobook.py voice)

1. covers: a text-less page whose silence file is missing gets it back (the reader keeps the page).
2. loudness: ONE constant gain per take, so every take's median speech loudness equals the narrator's
   median (each voice keeps its own dynamics; no pitch / speed / timing change; peaks stay below 0.95,
   20 ms ramps at the joins, which lie in the pauses). The un-levelled audio is kept in audio_before_level/.
3. word timing: words Whisper heard but spelled differently («سريقة», «أتبيس») or as number words
   («إثنان إلى ستة» for «2 - 6») are matched from the stored whisper_words; the rest is re-spread by
   pipeline.timing_repair. No new transcription, no audio change.
4. page boundaries: pipeline.page_boundary re-listens to every page's REAL audio (local Whisper): first and
   last words, the neighbours' words, and the silence at both ends. Any problem stops the delivery.
5. the reader: same builder, images + audio embedded, saved as <book>.html next to reader.html.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import statistics
import sys
import wave
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(REPO / "work" / "audio"), str(REPO / "tools" / "qiyami")]
from pipeline import audio_qa, page_boundary, production_profile, timing_repair  # noqa: E402
from pipeline.records import write_record  # noqa: E402

OUT = REPO / "result" / "audiobook_v1" / "دار الريادة"

_DIAC = re.compile(r"[ً-ْٰـ]")
_PUNCT = re.compile(r"[«»:.,،!?؛\-\"'()]")
_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})


def norm(s: str) -> str:
    return _PUNCT.sub("", _DIAC.sub("", s)).translate(_NORM).strip()


def pages(book: Path) -> list[tuple[Path, dict]]:
    return [(p, json.loads(p.read_text(encoding="utf-8"))) for p in sorted(book.glob("p[0-9][0-9][0-9].json"))]


def read(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float64), w.getframerate()


def write(path: Path, x: np.ndarray, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.clip(np.round(x), -32768, 32767).astype(np.int16).tobytes())


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


# ---------- 1. covers ----------

def covers(book: Path) -> int:
    n = 0
    for _, r in pages(book):
        if not r.get("tokens") and r.get("audio") and not (book / r["audio"]).exists():
            (book / "audio").mkdir(exist_ok=True)
            write(book / r["audio"], np.zeros(24000 * (r.get("duration_ms") or 1500) // 1000), 24000)
            n += 1
    return n


# ---------- 2. loudness ----------

def part_bounds(rec: dict, n: int, rate: int) -> list[tuple[int, int, str]]:
    """(start, end, take) samples of each line of the page; joins in the middle of the pause between lines."""
    toks, out = rec["tokens"], []
    parts = rec["voice_check"]
    for k, p in enumerate(parts):
        a = 0 if k == 0 else (toks[parts[k - 1]["last"] - 1]["t"][1] + toks[p["first"]]["t"][0]) // 2
        b = n * 1000 // rate if k == len(parts) - 1 else (toks[p["last"] - 1]["t"][1] + toks[parts[k + 1]["first"]]["t"][0]) // 2
        out.append((a * rate // 1000, min(n, b * rate // 1000), p["take"]))
    return out


def level(book: Path, prof: dict) -> dict:
    orig = book / "audio_before_level"
    report = book / "finish_report.json"
    rep = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    done = rep.get("levelled_sha") or rep.get("loudness", {}).get("levelled_sha", {})
    orig.mkdir(exist_ok=True)
    recs = [(p, r) for p, r in pages(book) if r.get("tokens")]
    for _, r in recs:  # fresh audio from a voicing run becomes the new original; levelled audio is not
        cur, name = book / r["audio"], Path(r["audio"]).name
        if done.get(name) != sha(cur) or not (orig / name).exists():
            shutil.copy2(cur, orig / name)
    loud: dict[str, list[float]] = {}
    peak: dict[str, float] = {}
    for _, r in recs:
        x, rate = read(orig / Path(r["audio"]).name)
        for a, b, take in part_bounds(r, len(x), rate):
            db = audio_qa.active_db(x[a:b].astype(np.int16), rate)
            if db is not None:
                loud.setdefault(take, []).append(db)
            peak[take] = max(peak.get(take, 0), float(np.abs(x[a:b]).max()) if b > a else 0)
    med = {t: statistics.median(v) for t, v in loud.items()}
    target = statistics.median([d for t, v in loud.items() if t.startswith("narrator") for d in v])
    cap = prof["loudness"]["peak_max"] * 32767
    gain = {t: round(float(min(target - m, 20 * np.log10(cap / peak[t]) if peak[t] else 99)), 2) for t, m in med.items()}
    levelled = {}
    for _, r in recs:
        name = Path(r["audio"]).name
        x, rate = read(orig / name)
        g = np.ones(len(x))
        for a, b, take in part_bounds(r, len(x), rate):
            g[a:b] = 10 ** (gain.get(take, 0) / 20)
        ramp = int(rate * prof["loudness"]["ramp_ms"] / 1000)
        if ramp > 1:
            g = np.convolve(np.pad(g, (ramp // 2, ramp - 1 - ramp // 2), mode="edge"), np.ones(ramp) / ramp, mode="valid")
        write(book / r["audio"], x * g, rate)
        levelled[name] = sha(book / r["audio"])
    return {"target_dbfs": round(target, 1), "take_median_dbfs": {t: round(m, 1) for t, m in med.items()},
            "gain_db": gain, "levelled_sha": levelled}


# ---------- 3. word timing ----------

def fuzzy_anchor(rec: dict, ratio: float) -> int:
    toks, heard = rec["tokens"], rec["whisper_words"]
    used = {tuple(t["t"]) for t in toks if t.get("t_src") == "anchor"}
    free = [j for j, w in enumerate(heard) if (w["b"], w["e"]) not in used]
    added, i = 0, 0
    while i < len(toks):
        if toks[i].get("t_src") == "anchor":
            i += 1
            continue
        j = i
        while j < len(toks) and toks[j].get("t_src") != "anchor":
            j += 1
        lo = toks[i - 1]["t"][1] if i else 0
        hi = toks[j]["t"][0] if j < len(toks) else 10 ** 9
        cand = [k for k in free if heard[k]["b"] >= lo - 30 and heard[k]["e"] <= hi + 30]
        pos = 0
        for t in toks[i:j]:
            word = norm(t.get("say") or t["txt"])
            if not word or word.isdigit():
                continue
            best, score = None, 0.0
            for q in range(pos, len(cand)):
                s = SequenceMatcher(None, word, norm(heard[cand[q]]["text"])).ratio()
                if s > score:
                    best, score = q, s
            if best is not None and score >= ratio:
                w = heard[cand[best]]
                t["t"], t["t_src"] = [w["b"], w["e"]], "anchor"
                pos = best + 1
                added += 1
        i = j
    return added


def number_ranges(rec: dict) -> int:
    """«2 - 6» read as «إثنان إلى ستة»: number = words before «إلى», dash = «إلى», number = words after."""
    toks, heard = rec["tokens"], rec["whisper_words"]
    added = 0
    for i in range(1, len(toks) - 2):
        a, d, b = toks[i], toks[i + 1], toks[i + 2]
        if not (a["txt"].isdigit() and d["txt"] == "-" and b["txt"].isdigit()):
            continue
        last = i + 3 >= len(toks)
        lo, hi = toks[i - 1]["t"][1], (rec["duration_ms"] if last else toks[i + 3]["t"][0])
        if not last and toks[i + 3].get("t_src") != "anchor":
            continue
        span = [w for w in heard if w["b"] >= lo - 30 and w["e"] <= hi + 30]
        mid = [k for k, w in enumerate(span) if norm(w["text"]) in ("الي", "لي")]
        if not mid or mid[0] == 0 or mid[0] == len(span) - 1:
            continue
        m = mid[0]
        a["t"], a["t_src"] = [span[0]["b"], span[m - 1]["e"]], "anchor"
        d["t"], d["t_src"] = [span[m]["b"], span[m]["e"]], "anchor"
        b["t"], b["t_src"] = [span[m + 1]["b"], span[-1]["e"]], "anchor"
        added += 3
    return added


def sync(book: Path, prof: dict, only: set[int] | None = None) -> dict:
    out = {}
    for path, rec in pages(book):
        if not rec.get("tokens") or (only and rec["page"] not in only):
            continue
        before = sum(t.get("t_src") == "anchor" for t in rec["tokens"])
        fuzzy_anchor(rec, prof["sync"]["fuzzy_reanchor_ratio"])
        number_ranges(rec)
        after = sum(t.get("t_src") == "anchor" for t in rec["tokens"])
        if after == before:
            continue
        for t in rec["tokens"]:  # stale interpolations: let repair() re-spread them between the anchors
            if t.get("t_src") != "anchor":
                t["t"] = [0, 0]
        timing_repair.repair(rec["tokens"], rec["duration_ms"])
        times = [t["t"] for t in rec["tokens"]]
        assert all(x[0] <= y[0] for x, y in zip(times, times[1:])), f"p{rec['page']} not in order"
        rec["bind_report"]["anchored"] = after
        rec["bind_report"]["interpolated"] = len(rec["tokens"]) - after
        write_record(path, rec)
        out[rec["page"]] = {"measured_before": before, "measured_after": after, "words": len(rec["tokens"])}
    return out


# ---------- 5. reader ----------

def rebuild(book: Path, title: str) -> Path:
    from build_readers import embed_images
    from embed_audio import embed as embed_audio
    from pipeline import build_reader
    html = build_reader.build(book)
    embed_images(html, "pages", 1400)
    embed_audio(book)
    s = (book / "reader.html").read_text(encoding="utf-8")
    s = s.replace(f"<title>{book.name} — ", f"<title>{title} — ").replace(f"<h1>{book.name}</h1>", f"<h1>{title}</h1>")
    (book / "reader.html").write_text(s, encoding="utf-8")
    out = book / f"{title}.html"
    shutil.copy2(book / "reader.html", out)
    return out


def finish(name: str, sync_pages: set[int] | None = None, check: bool = True) -> Path:
    prof = production_profile.load()
    book = OUT / name / "book"
    print(f"{name}: covers restored {covers(book)}", flush=True)
    lv = level(book, prof)
    print(f"  loudness: target {lv['target_dbfs']} dBFS, gains {lv['gain_db']}", flush=True)
    sy = sync(book, prof, sync_pages)
    print(f"  word timing re-anchored: {sy}", flush=True)
    report = {"profile": prof["profile"], "loudness": lv, "sync": sy}
    if check:
        problems = {p: v for p, v in page_boundary.check_book(book).items() if v}
        report["page_boundaries"] = problems or "all pages OK"
        print(f"  page boundaries (real audio): {problems or 'all pages OK'}", flush=True)
        if problems:
            (book / "finish_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
            raise SystemExit(f"{name}: page-boundary problems, not delivered: {problems}")
    (book / "finish_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    out = rebuild(book, name)
    print(f"  {out}  {out.stat().st_size / 1e6:.1f} MB", flush=True)
    return out


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", required=True)
    ap.add_argument("--sync-pages", type=int, nargs="*", help="only these pages (default: all)")
    ap.add_argument("--no-check", action="store_true", help="skip the real-audio page-boundary check")
    a = ap.parse_args()
    for name in a.book:
        finish(name, set(a.sync_pages) if a.sync_pages else None, not a.no_check)
    return 0


if __name__ == "__main__":
    sys.exit(main())
