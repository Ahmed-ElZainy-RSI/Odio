"""Verify a finished book HTML the way it plays: decode every page's EMBEDDED mp3 (ffmpeg), re-listen to it
with local Whisper and compare with the page's text and highlight timestamps. Free (no API).

    python tools/audiobook/verify_html.py --book الثقة

Per page:
  - the embedded audio decodes and its length matches the page "dur" (the reader's page-turn clock);
  - silence before the first word >= 80 ms and after the last word >= 400 ms (the page turn never clips);
  - the last word of the page is heard in the last seconds of the page's own audio, and it is not cut off
    abruptly (energy at the very end of the word must decay, the p23 clipped-«اليوم» case);
  - word coverage: page words found in the transcript, in order; runs of 2+ missing words are listed
    (missing / skipped words), and transcript words with no page word are counted (duplicates / extras);
  - highlight: token times increase, lie inside the audio, and follow Whisper's word times (median gap).
"""
from __future__ import annotations

import argparse
import base64
import json
import io
import sys
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from pipeline.page_boundary import _DIAC, _EFFECT, MIN_LEAD_MS, MIN_TAIL_MS, edges_ms, norm, same  # noqa: E402

RATE = 16000
BOOKS = ROOT / "result" / "audiobook_v1" / "دار الريادة"


def load_pages(html: Path) -> list[dict]:
    s = html.read_text(encoding="utf-8")
    i = s.index("const P=") + len("const P=")
    pages, _ = json.JSONDecoder().raw_decode(s[i:])
    return pages


def decode(data_uri: str) -> np.ndarray:
    """The embedded mp3 decoded with FFmpeg (PyAV, as embed_audio encodes it) to 16 kHz mono int16."""
    import av
    raw = base64.b64decode(data_uri.split(",", 1)[1])
    res = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    chunks = []
    with av.open(io.BytesIO(raw)) as src:
        for frame in src.decode(audio=0):
            for f in res.resample(frame):
                chunks.append(f.to_ndarray().reshape(-1))
        for f in res.resample(None):
            chunks.append(f.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, np.int16)


def abrupt_end(x: np.ndarray, end_ms: float) -> float:
    """Ratio of loudness in the last 30 ms of the speech to the loudest 30 ms of the final 400 ms.
    A naturally ending word decays (< ~0.35); a clipped one stops at full level."""
    e = int(end_ms * RATE / 1000)
    seg = x[max(0, e - RATE * 400 // 1000):e].astype(np.float64)
    n = RATE * 30 // 1000
    if len(seg) < 2 * n:
        return 0.0
    k = len(seg) // n
    rms = np.sqrt((seg[len(seg) - k * n:].reshape(k, n) ** 2).mean(axis=1))
    return float(rms[-1] / max(rms.max(), 1e-9))


def speech_end_ms(x: np.ndarray) -> float:
    lead, tail = edges_ms(x, RATE)
    return len(x) * 1000 / RATE - tail


def transcribe(model, x: np.ndarray, chunked: bool = False) -> list[tuple[str, float, float]]:
    """(word, start ms, end ms) heard in x. chunked: cut at silences into pieces of <= ~10 s first."""
    pieces = [(0, len(x))]
    if chunked:
        n = RATE * 20 // 1000
        k = len(x) // n
        rms = np.sqrt((x[:k * n].reshape(k, n).astype(np.float64) ** 2).mean(axis=1))
        quiet = rms < 0.05 * np.percentile(rms, 99)
        pieces, start = [], 0
        while start < len(x):
            if len(x) - start <= RATE * 10:
                pieces.append((start, len(x)))
                break
            lo, hi = (start + RATE * 5) // n, min(k, (start + RATE * 10) // n)
            cut = next((f - 3 for f in range(hi - 1, lo + 6, -1) if quiet[f - 6:f].all()), hi)
            pieces.append((start, cut * n))
            start = cut * n
    out = []
    for a, b in pieces:
        segs, _ = model.transcribe(x[a:b].astype(np.float32) / 32768, language="ar", word_timestamps=True,
                                   beam_size=5, vad_filter=False, condition_on_previous_text=False)
        off = a * 1000 / RATE
        out += [(w.word.strip(), off + w.start * 1000, off + w.end * 1000) for s in segs for w in (s.words or [])
                if norm(w.word)]
    return out


def align(page_words: list[str], heard: list[tuple[str, float, float]]) -> list[int | None]:
    """For each page word the index of the heard word it matches (or None), in order."""
    a = [norm(w) for w in page_words]
    b = [norm(h[0]) for h in heard]
    matched: list[int | None] = [None] * len(a)
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                matched[i1 + k] = j1 + k
        elif op == "replace":
            jj = j1
            for i in range(i1, i2):
                for j in range(jj, j2):
                    if same(page_words[i], heard[j][0]) or (len(a[i]) > 3 and b[j].startswith(a[i][:3])):
                        matched[i] = j
                        jj = j + 1
                        break
    for i, m in enumerate(matched):     # merged words: «علاكة» holds «على كتف»
        if m is None:
            for j in (matched[i - 1] if i else None, matched[i + 1] if i + 1 < len(a) else None):
                if j is not None and a[i] and (a[i][-3:] in b[j] or a[i][:3] in b[j]):
                    matched[i] = j
                    break
    return matched


RECHECK_MODEL = "medium"  # a page the small model flags is listened to again with this one (2026-12-13: الثقة p3
                         # «مَا عَدَا» and p12 «عَلَىَ كَتِفِ» were said, the small model did not hear them)
# what a page's own speech can give that is not a word: «وَ«آدَمُ»» heard as «و» + «آدم» (الغضب والجدال p18)
_LETTER = 1


def verify(book: str, model_size: str = "small", only: set[int] | None = None, recheck: str | None = RECHECK_MODEL,
           write: bool = True) -> dict:
    from faster_whisper import WhisperModel
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    html = BOOKS / book / "book" / f"{book}.html"
    report, problems = {}, []
    for p in load_pages(html):
        n = p["page"]
        if only and n not in only:
            continue
        x = decode(p["audio"])
        dur = len(x) * 1000 / RATE
        lead, tail = edges_ms(x, RATE)
        toks = [t for t in p.get("tokens", []) if norm(t.get("t") or t.get("r") or "")]
        r = {"dur_ms": round(dur), "page_dur_ms": p.get("dur"), "lead_ms": lead, "tail_ms": tail}
        issues = []
        if p.get("dur") and abs(dur - p["dur"]) > 150:
            issues.append(f"audio {dur:.0f} ms vs page dur {p['dur']} ms")
        if not toks:                                   # cover / silent page
            report[n] = {**r, "ok": not issues, "issues": issues}
            problems += [f"p{n:03d}: {i}" for i in issues]
            continue
        if lead < MIN_LEAD_MS:
            issues.append(f"lead silence {lead} ms")
        if tail < MIN_TAIL_MS:
            issues.append(f"tail silence {tail} ms")
        all_words = [w for t in toks for w in (t.get("t") or t["r"]).split() if norm(w)]
        word_tok = [t for t in toks for w in (t.get("t") or t["r"]).split() if norm(w) and not norm(w).isdigit()]
        page_words = [w for w in all_words if not norm(w).isdigit()]  # digits are read as words: not compared
        has_digits = len(page_words) < len(all_words)
        heard = transcribe(model, x)
        matched = align(page_words, heard)
        if sum(m is not None for m in matched) / max(1, len(page_words)) < 0.95:
            # Whisper sometimes drops a stretch when it decodes a whole page at once: re-listen in chunks
            heard2 = transcribe(model, x, chunked=True)
            matched2 = align(page_words, heard2)
            if sum(m is not None for m in matched2) > sum(m is not None for m in matched):
                heard, matched = heard2, matched2
        a = [norm(w) for w in page_words]
        if not page_words:
            page_words, a, matched = all_words[-1:], [norm(all_words[-1])], [0]
        cover = sum(m is not None for m in matched) / len(a)
        runs, cur = [], []
        for i, m in enumerate(matched):
            if m is None:
                cur.append(page_words[i])
            else:
                if len(cur) >= 2:
                    runs.append(" ".join(cur))
                cur = []
        if len(cur) >= 2:
            runs.append(" ".join(cur))
        used = {m for m in matched if m is not None}
        extras = [heard[j][0] for j in range(len(heard)) if j not in used and len(norm(heard[j][0])) > _LETTER]
        # last word heard at the end of the page's own audio
        end = speech_end_ms(x)
        tail_heard = [h for h in heard if h[1] > end - 3000]
        last_ok = any(same(page_words[-1], h[0]) or norm(page_words[-1]) in norm(h[0]) for h in tail_heard[-3:])
        if norm(all_words[-1]).isdigit():   # a number ends the page (contents): checked by page_boundary
            last_ok = True
        if not last_ok and len(page_words) > 1:          # Whisper often merges the last two words
            joined = norm("".join(page_words[-2:]))
            last_ok = SequenceMatcher(None, joined, norm("".join(h[0] for h in tail_heard[-2:]))).ratio() >= 0.65
        # a page that ends on a sound spelled with dots (الشجاعة p5 «طِشْشْ....ش...بَبْ..حْ»): Whisper writes it as
        # bits of letters («طش ش بب»), as page_boundary accepts it
        if not last_ok and _EFFECT.search(_DIAC.sub("", page_words[-1])) and tail_heard:
            last_ok = all(_EFFECT.search(h[0]) or len(norm(h[0])) <= 3 for h in tail_heard[-2:])
        decay = abrupt_end(x, end)
        # highlight timing
        ms = [t["m"] for t in toks if t.get("m")]
        mono = all(ms[i][0] <= ms[i + 1][0] for i in range(len(ms) - 1)) and all(m[0] <= m[1] for m in ms)
        inside = all(0 <= m[0] and m[1] <= dur + 1 for m in ms)
        gaps = [abs(word_tok[i]["m"][0] - heard[m][1]) for i, m in enumerate(matched[:len(word_tok)])
                if m is not None and word_tok[i].get("m") and (i == 0 or word_tok[i - 1] is not word_tok[i])]
        med_gap = float(np.median(gaps)) if gaps else None
        r.update(coverage=round(cover, 3), missing_runs=runs, extra_words=len(extras), last_word=page_words[-1],
                 last_word_heard=last_ok, end_decay=round(decay, 2), highlight_monotonic=mono,
                 highlight_inside=inside, highlight_median_gap_ms=None if med_gap is None else round(med_gap))
        if not last_ok:
            issues.append(f"last word «{page_words[-1]}» not heard at the end (heard: "
                          f"{' '.join(h[0] for h in tail_heard[-3:])})")
        if decay > 0.6:
            issues.append(f"speech stops abruptly at the end (decay {decay:.2f})")
        if cover < 0.8:
            issues.append(f"word coverage {cover:.0%}")
        if runs:
            issues.append(f"words not heard: {' | '.join(runs)}")
        if not has_digits and len(extras) > max(3, len(a) // 6):
            issues.append(f"{len(extras)} extra heard words: {' '.join(extras)}")
        if not mono or not inside:
            issues.append("highlight timestamps out of order / outside the audio")
        if med_gap is not None and med_gap > 350:
            issues.append(f"highlight off by {med_gap:.0f} ms (median)")
        r["ok"] = not issues
        r["issues"] = issues
        report[n] = r
        problems += [f"p{n:03d}: {i}" for i in issues]
        print(f"  p{n:03d} {'ok ' if not issues else 'CHECK'} cover {cover:.0%} lead {lead} tail {tail} "
              f"decay {decay:.2f} gap {med_gap if med_gap is None else round(med_gap)}"
              + ("" if not issues else "  " + "; ".join(issues)), flush=True)
    flagged = {n for n, r in report.items() if r["issues"]}
    if recheck and recheck != model_size and flagged:
        print(f"{book}: pages {sorted(flagged)} listened to again with Whisper {recheck}", flush=True)
        again = verify(book, recheck, flagged, recheck=None, write=False)
        for n in flagged:
            if not again["report"][n]["issues"]:
                report[n] = {**again["report"][n], "rechecked_with": recheck, "small_model_issues": report[n]["issues"]}
        problems = [f"p{n:03d}: {i}" for n, r in sorted(report.items()) for i in r["issues"]]
    if not write:
        return {"pages": len(report), "problems": problems, "report": report}
    out = BOOKS / book / "book" / ("html_verify.json" if not only else "html_verify_partial.json")
    out.write_text(json.dumps({"book": book, "pages": report, "problems": problems}, ensure_ascii=False,
                              indent=1), encoding="utf-8")
    print(f"{book}: {len(report)} pages verified from the HTML, {len(problems)} problem(s) -> {out}")
    return {"pages": len(report), "problems": problems, "report": report}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--model", default="small")
    ap.add_argument("--pages", default="", help="only these pages, e.g. 2,12,21 (the report file is not written)")
    a = ap.parse_args()
    only = {int(v) for v in a.pages.split(",") if v.strip()} or None
    sys.exit(1 if verify(a.book, a.model, only)["problems"] else 0)
