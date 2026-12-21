"""Automated audio QA for a voiced book. Local and free: reads the WAVs and page records, calls nothing.

Per page: file integrity, duration vs the record, clipping, loudness, long silences, word-timestamp
integrity (ordered, start < end, no overlap, inside the audio), measured vs interpolated timings, and
text-to-audio correspondence (the words the local Whisper heard when the page was aligned, compared with the
words of the page: skipped, added or repeated runs).
Per segment: the voice used vs the voice the registry wants (dialogue_manifest.json), its loudness against
the same voice in the book, and acoustic similarity to the voice's approved reference clip.

Speaker similarity uses MFCC statistics (mean and spread of 19 cepstral coefficients over voiced frames),
not a trained speaker-embedding network (none is installed here). calibrate() measures how well it separates
the approved voices on recordings whose voice is known, and the report gives that accuracy with every
result: a similarity score is a quality indicator, never a proof of identity. Pitch is reported too, but is
not used on its own as evidence.
"""
from __future__ import annotations

import difflib
import json
import re
import wave
from pathlib import Path

import numpy as np

SR = 24000
SILENT_DB = -45.0          # a 10 ms frame below this (dBFS) is silence
LONG_PAUSE_MS = 1500       # inside a page, a silence this long is reported
EDGE_SILENCE_MS = 1200     # leading / trailing silence reported above this
CLIP_LEVEL = 32700
CLIP_FRACTION = 1e-4
LOUDNESS_DEV_DB = 6.0      # a segment this far from its voice's book median is reported
RUN = 3                    # this many consecutive words missing / extra is reported
_DIAC = re.compile(r"[ً-ٰٟـ]")
_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})


def norm_word(w: str) -> str:
    w = _DIAC.sub("", w or "").translate(_NORM)
    return re.sub(r"[^\w]|_|\d", "", w)


def read_wav(path: Path) -> tuple[np.ndarray, int, dict]:
    with wave.open(str(path)) as w:
        info = {"channels": w.getnchannels(), "width": w.getsampwidth(), "rate": w.getframerate(),
                "frames": w.getnframes()}
        pcm = w.readframes(w.getnframes())
    x = np.frombuffer(pcm, np.int16)
    if info["channels"] > 1:
        x = x.reshape(-1, info["channels"])[:, 0]
    return x, info["rate"], info


def frame_db(x: np.ndarray, rate: int, ms: int = 10) -> np.ndarray:
    n = rate * ms // 1000
    k = len(x) // n
    if not k:
        return np.zeros(0)
    f = x[:k * n].reshape(k, n).astype(np.float64) / 32768
    return 10 * np.log10((f ** 2).mean(axis=1) + 1e-12)


def active_db(x: np.ndarray, rate: int) -> float | None:
    """Mean power of the speech frames (above SILENT_DB), in dBFS: a simple speech loudness."""
    db = frame_db(x, rate)
    on = db[db > SILENT_DB]
    return None if not len(on) else float(10 * np.log10(np.mean(10 ** (on / 10))))


def silences(x: np.ndarray, rate: int) -> tuple[int, int, list[tuple[int, int]]]:
    """(leading ms, trailing ms, inner silences [(start_ms, length_ms)] longer than LONG_PAUSE_MS)."""
    db = frame_db(x, rate)
    if not len(db):
        return 0, 0, []
    loud = np.nonzero(db > SILENT_DB)[0]
    if not len(loud):
        return len(db) * 10, 0, []
    lead, trail = int(loud[0]) * 10, int(len(db) - 1 - loud[-1]) * 10
    inner, start = [], None
    for i in range(int(loud[0]), int(loud[-1]) + 1):
        if db[i] <= SILENT_DB:
            start = i if start is None else start
        elif start is not None:
            if (i - start) * 10 >= LONG_PAUSE_MS:
                inner.append((start * 10, (i - start) * 10))
            start = None
    return lead, trail, inner


# ---------- speaker similarity (MFCC statistics) ----------

def _mel_bank(n_fft: int, rate: int, n_mels: int = 40) -> np.ndarray:
    def hz2mel(h):
        return 2595 * np.log10(1 + h / 700)

    def mel2hz(m):
        return 700 * (10 ** (m / 2595) - 1)
    pts = mel2hz(np.linspace(hz2mel(60), hz2mel(rate / 2 * 0.95), n_mels + 2))
    bins = np.floor((n_fft + 1) * pts / rate).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1))
    for m in range(1, n_mels + 1):
        a, b, c = bins[m - 1], bins[m], bins[m + 1]
        for k in range(a, b):
            fb[m - 1, k] = (k - a) / max(1, b - a)
        for k in range(b, c):
            fb[m - 1, k] = (c - k) / max(1, c - b)
    return fb


_FB = {}


def embedding(x: np.ndarray, rate: int = SR) -> np.ndarray | None:
    """38 numbers: mean and std of MFCC 1-19 over the voiced frames. None when under ~0.5 s of speech."""
    n_fft, win, hop = 512, rate * 25 // 1000, rate * 10 // 1000
    if len(x) < win * 4:
        return None
    y = x.astype(np.float64) / 32768
    y = np.append(y[0], y[1:] - 0.97 * y[:-1])
    k = 1 + (len(y) - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(k)[:, None]
    frames = y[idx] * np.hamming(win)
    power = (np.abs(np.fft.rfft(frames, n_fft)) ** 2) / n_fft
    energy = 10 * np.log10(power.sum(axis=1) + 1e-12)
    keep = energy > energy.max() - 35
    if keep.sum() < 50:
        return None
    if rate not in _FB:
        _FB[rate] = _mel_bank(n_fft, rate)
    logmel = np.log(power[keep] @ _FB[rate].T + 1e-10)
    n = logmel.shape[1]
    dct = np.cos(np.pi / n * (np.arange(n)[None, :] + 0.5) * np.arange(20)[:, None])
    mfcc = logmel @ dct.T
    mfcc = mfcc[:, 1:]  # c0 is loudness, not voice
    return np.concatenate([mfcc.mean(axis=0), mfcc.std(axis=0)])


class Similarity:
    """Cosine similarity of standardized embeddings, with the scale fitted on calibration data."""

    def __init__(self, embs: list[np.ndarray]):
        m = np.stack(embs)
        self.mu, self.sd = m.mean(axis=0), m.std(axis=0) + 1e-9

    def z(self, e):
        return (e - self.mu) / self.sd

    def cos(self, a, b) -> float:
        a, b = self.z(a), self.z(b)
        return float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))


def calibrate(labelled: list[tuple[str, np.ndarray]], refs: dict[str, np.ndarray]) -> dict:
    """labelled = [(voice, embedding of a segment known to be that voice)]. Measures (1) how often the
    nearest reference is the right voice and (2) the same/different-voice score distributions, and picks
    the threshold with equal error rates."""
    sim = Similarity([e for _, e in labelled] + list(refs.values()))
    right, same, diff = 0, [], []
    for v, e in labelled:
        scores = {r: sim.cos(e, re_) for r, re_ in refs.items()}
        right += max(scores, key=scores.get) == v
        for r, s in scores.items():
            (same if r == v else diff).append(s)
    same, diff = np.array(same), np.array(diff)
    best = (1.0, 0.0)
    for t in np.linspace(-1, 1, 401):
        frr, far = float((same < t).mean()), float((diff >= t).mean())
        if abs(frr - far) < best[0]:
            best = (abs(frr - far), float(t), frr, far)
    _, thr, frr, far = best
    auc = float((same[:, None] > diff[None, :]).mean()) if len(same) and len(diff) else None
    return {"sim": sim, "threshold": round(thr, 3), "eer": round((frr + far) / 2, 3),
            "nearest_reference_accuracy": round(right / max(1, len(labelled)), 3), "auc": None if auc is None else round(auc, 3),
            "segments": len(labelled), "voices": sorted(refs), "same_median": round(float(np.median(same)), 3),
            "different_median": round(float(np.median(diff)), 3)}


# ---------- a page ----------

def timestamp_issues(tokens: list[dict], duration_ms: int) -> tuple[dict, list[str]]:
    counts = {"tokens": len(tokens), "measured": 0, "interpolated": 0, "untimed": 0}
    issues, prev = [], None
    for t in tokens:
        if not t.get("t"):
            counts["untimed"] += 1
            continue
        counts["measured" if t.get("t_src") == "anchor" else "interpolated"] += 1
        a, b = t["t"]
        if a < 0 or b < 0:
            issues.append(f"{t['id']}: negative time {t['t']}")
        if b <= a:
            issues.append(f"{t['id']}: start {a} not before end {b}")
        if duration_ms and b > duration_ms + 50:
            issues.append(f"{t['id']}: ends at {b} ms, after the audio ({duration_ms} ms)")
        if prev is not None:
            if a < prev[0]:
                issues.append(f"{t['id']}: starts before the previous word")
            elif a < prev[1]:
                issues.append(f"{t['id']}: overlaps the previous word by {prev[1] - a} ms")
        prev = (a, b)
    return counts, issues


NUMBER_WORDS = {norm_word(w) for w in (
    "صفر واحد واحدة اثنان اثنين اثنتان اثن ثلاثة ثلاث أربعة أربع خمسة خمس ستة ست سبعة سبع ثمانية ثمان ثماني "
    "تسعة تسع عشرة عشر عشرون عشرين ثلاثون ثلاثين أربعون أربعين خمسون خمسين مائة مئة إلى الى و احدى إحدى أحد "
    "احد حادي ثاني").split()}


def correspondence(tokens: list[dict], heard: list[dict]) -> dict:
    """Text words vs heard words, letters only. Runs of RUN+ missing/extra words are listed.
    Digits are printed as digits and heard as words, so a printed number and the number words Whisper
    wrote for it are both left out of the comparison."""
    has_digits = any(re.search(r"\d", t.get("say") or t["txt"]) for t in tokens)
    said = [norm_word(t.get("say") or t["txt"]) for t in tokens]
    said = [w for w in said if w]
    got = [norm_word(w.get("text", "")) for w in heard or []]
    got = [w for w in got if w and not (has_digits and w in NUMBER_WORDS)]
    if not said:
        return {"words": 0, "heard": len(got), "match": None, "missing_runs": [], "extra_runs": [], "repeats": []}
    sm = difflib.SequenceMatcher(a=said, b=got, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks())
    missing, extra = [], []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("delete", "replace") and i2 - i1 >= RUN and (op == "delete" or (i2 - i1) - (j2 - j1) >= RUN):
            missing.append(" ".join(said[i1:i2]))
        if op in ("insert", "replace") and j2 - j1 >= RUN and (op == "insert" or (j2 - j1) - (i2 - i1) >= RUN):
            extra.append(" ".join(got[j1:j2]))
    repeats = []
    for n in (3, 2, 1):
        for i in range(len(got) - 2 * n + 1):
            if n == 1 and len(got[i]) < 3:
                continue
            if got[i:i + n] == got[i + n:i + 2 * n]:
                gram = got[i:i + n]
                text_has = any(said[k:k + n] == gram and said[k + n:k + 2 * n] == gram for k in range(len(said)))
                if not text_has:
                    repeats.append(" ".join(gram))
    mismatched = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "replace" and i2 - i1 == j2 - j1:
            mismatched += [(said[i], got[j]) for i, j in zip(range(i1, i2), range(j1, j2))]
    return {"words": len(said), "heard": len(got), "match": round(matched / len(said), 3),
            "missing_runs": missing, "extra_runs": extra, "repeats": sorted(set(repeats)),
            "heard_differently": mismatched}


def check_page(rec: dict, book: Path) -> dict:
    out = {"page": rec["page"], "issues": [], "warnings": []}
    if not rec.get("tokens"):
        out["empty"] = True
    if not rec.get("audio"):
        if rec.get("tokens"):
            out["issues"].append("no audio for a page with words")
        return out
    path = book / rec["audio"]
    try:
        x, rate, info = read_wav(path)
    except Exception as e:  # noqa: BLE001  any unreadable file is a finding, not a crash
        out["issues"].append(f"audio unreadable: {type(e).__name__}: {e}")
        return out
    dur = len(x) * 1000 // rate
    out.update({"duration_ms": dur, "rate": rate, "format": info})
    if rate != SR or info["width"] != 2 or info["channels"] != 1:
        out["warnings"].append(f"format {info}")
    if not len(x):
        out["issues"].append("empty audio file")
        return out
    if rec.get("duration_ms") is not None and abs(rec["duration_ms"] - dur) > 60:
        out["warnings"].append(f"record says {rec['duration_ms']} ms, file is {dur} ms")
    clipped = float((np.abs(x.astype(np.int32)) >= CLIP_LEVEL).mean())
    peak = float(20 * np.log10(max(1, int(np.abs(x.astype(np.int32)).max())) / 32768))
    out.update({"clipped_fraction": clipped, "peak_dbfs": round(peak, 2), "speech_dbfs": active_db(x, rate)})
    if clipped > CLIP_FRACTION:
        out["issues"].append(f"clipping: {clipped:.2%} of samples at full scale")
    if rec.get("voice") == "silence" or not rec.get("tokens"):
        return out
    lead, trail, inner = silences(x, rate)
    out.update({"leading_silence_ms": lead, "trailing_silence_ms": trail, "long_pauses": inner})
    if lead > EDGE_SILENCE_MS or trail > EDGE_SILENCE_MS:
        out["warnings"].append(f"edge silence {lead} ms / {trail} ms")
    for s, n in inner:
        out["warnings"].append(f"silence of {n} ms at {s / 1000:.1f} s")
    counts, ts = timestamp_issues(rec["tokens"], dur)
    out["timing"] = counts
    out["timestamp_issues"] = ts
    if ts:  # what the free repair (timing_repair.py, applied by every new recording) would fix
        import copy
        from pipeline import timing_repair
        trial = copy.deepcopy(rec["tokens"])
        rep = timing_repair.repair(trial, dur)
        out["timing_repairable"] = {"tokens_changed": rep["repaired"], "problems_left": rep.get("left", 0)}
    from pipeline import toc
    if toc.marker_index(rec["tokens"]) is not None:
        _, order = toc.reading_order(rec["tokens"])
        out["contents_page"] = order
        if order.get("changed"):
            out["issues"].append("contents page: page numbers are read before their title (not in reading order)")
    if ts:
        out["issues"].append(f"{len(ts)} timestamp problem(s)")
    corr = correspondence(rec["tokens"], rec.get("whisper_words"))
    out["correspondence"] = corr
    if corr["match"] is not None and corr["match"] < 0.6:
        out["warnings"].append(f"only {corr['match']:.0%} of the words were heard in order")
    for r in corr["missing_runs"]:
        out["warnings"].append(f"not heard: «{r}»")
    for r in corr["extra_runs"]:
        out["warnings"].append(f"heard but not in the text: «{r}»")
    for r in corr["repeats"]:
        out["warnings"].append(f"heard repeated: «{r}»")
    out["_pcm"] = x
    return out


def segment_audio(rec: dict, x: np.ndarray, first: int, after: int) -> np.ndarray | None:
    times = [t["t"] for t in rec["tokens"][first:after] if t.get("t")]
    if not times:
        return None
    a, b = times[0][0], times[-1][1]
    return x[a * SR // 1000:b * SR // 1000]


def references(reg: dict, repo: Path) -> dict[str, np.ndarray]:
    out = {}
    for p in reg["voices"]:
        if p.get("reference_audio_path") and (repo / p["reference_audio_path"]).exists():
            x, rate, _ = read_wav(repo / p["reference_audio_path"])
            e = embedding(x, rate)
            if e is not None:
                out[p["voice_id"]] = e
    return out
