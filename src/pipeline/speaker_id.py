"""Local speaker-identity check for the narrator (and any voice): SpeechBrain ECAPA-TDNN embeddings + cosine
similarity against approved reference recordings. Free (runs on the CPU, no API).

Why: the same Gemini voice name ("Puck") and the same prompt do not give the same perceived speaker from one
request to the next (pitch moved 139-178 Hz between narrator takes, 2026-12-12). Pitch alone does not say
whether it is still "the same man"; a speaker embedding does, and pitch / rate / loudness stay as secondary
measures.

  segments(book_dir, role)   -> the audio of every part a role reads, cut from the page audio with the page's own
                               token times (voice_check says which take read which part)
  embed(x)                   -> unit vector (192) for 16 kHz float audio; None below MIN_SEGMENT_S
  windows(x)                 -> embeddings of WINDOW_S windows (drift inside one long take)
  Reference                  -> centroid of approved narrator segments + the calibrated threshold
  judge(x, ref)              -> {"score", "window_min", "ok", "reliable", "f0_hz", "rate_wps", "rms_db"}

The threshold is never a guess: calibrate() sets it from genuine pairs (approved narrator vs the approved
narrator, leave-one-take-out) and impostor pairs (the other approved voices of the same books, the adult men
first, as the closest confusions).
"""
from __future__ import annotations

import json
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

RATE = 16000
MIN_SEGMENT_S = 4.0      # below this an ECAPA embedding is unreliable (approved narrator parts of 2-3 s scored as
                         # low as 0.48, of 4 s+ never below 0.69): short parts are judged inside their take
WINDOW_S = 12.0          # drift windows inside a take (also the calibration unit)
HOP_S = 6.0
MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "spkrec-ecapa-voxceleb"

_model = None


def model():
    global _model
    if _model is None:
        from speechbrain.inference.speaker import EncoderClassifier
        from speechbrain.utils.fetching import LocalStrategy
        _model = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb", savedir=str(MODEL_DIR),
                                                run_opts={"device": "cpu"}, local_strategy=LocalStrategy.COPY)
    return _model


def read_wav(path: Path) -> np.ndarray:
    """16 kHz mono float32 of a wav file (any rate; linear resampling is enough for speaker embeddings)."""
    with wave.open(str(path)) as w:
        r, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        x = np.frombuffer(w.readframes(n), np.int16).astype(np.float32) / 32768
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return resample(x, r)


def resample(x: np.ndarray, rate: int) -> np.ndarray:
    if rate == RATE:
        return x.astype(np.float32)
    t = np.arange(0, len(x), rate / RATE)
    return np.interp(t, np.arange(len(x)), x).astype(np.float32)


def embed(x: np.ndarray) -> np.ndarray | None:
    if len(x) < MIN_SEGMENT_S * RATE:
        return None
    import torch
    with torch.no_grad():
        e = model().encode_batch(torch.from_numpy(np.ascontiguousarray(x))[None]).reshape(-1).numpy()
    return e / (np.linalg.norm(e) + 1e-9)


def windows(x: np.ndarray) -> list[tuple[float, np.ndarray]]:
    """(start s, embedding) of every WINDOW_S window, HOP_S apart; one window for shorter audio."""
    w, h = int(WINDOW_S * RATE), int(HOP_S * RATE)
    if len(x) <= w:
        e = embed(x)
        return [(0.0, e)] if e is not None else []
    out = []
    for a in range(0, len(x) - w + 1, h):
        e = embed(x[a:a + w])
        if e is not None:
            out.append((a / RATE, e))
    return out


def cos(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


# ---------- secondary measures ----------

def f0_hz(x: np.ndarray) -> float | None:
    from . import voice_check
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    return voice_check.median_f0(pcm, RATE)


def rms_db(x: np.ndarray) -> float:
    n = RATE // 50
    k = len(x) // n
    if not k:
        return -120.0
    r = np.sqrt((x[:k * n].reshape(k, n) ** 2).mean(axis=1))
    r = r[r > 0.01 * r.max()] if r.max() > 0 else r
    return float(20 * np.log10(np.median(r) + 1e-9))


# ---------- segments of a role in a finished book ----------

@dataclass
class Segment:
    book: str
    page: int
    role: str
    take: str
    start_ms: int
    end_ms: int
    words: int
    x: np.ndarray = field(repr=False)

    @property
    def seconds(self) -> float:
        return len(self.x) / RATE


def segments(book_dir: Path, role: str | None = None, audio_dir: str = "audio") -> list[Segment]:
    """Every recorded part of `role` (all roles when None) in a voiced book directory, cut from the page audio
    with the tokens' own times. Uses voice_check (written when the page was assembled), not the stale cast."""
    out = []
    for p in sorted(book_dir.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        wav = book_dir / audio_dir / f"{p.stem}.wav"
        if not rec.get("voice_check") or not wav.exists():
            continue
        x = None
        toks = rec.get("tokens", [])
        for part in rec["voice_check"]:
            if role and part.get("role") != role:
                continue
            ts = [t["t"] for t in toks[part["first"]:part["last"]] if t.get("t")]
            if not ts:
                continue
            if x is None:
                x = read_wav(wav)
            a, b = min(t[0] for t in ts), max(t[1] for t in ts)
            out.append(Segment(book_dir.parent.name if book_dir.name == "book" else book_dir.name, rec["page"],
                               part.get("role"), part.get("take", ""), a, b, len(ts),
                               x[a * RATE // 1000:b * RATE // 1000]))
    return out


def takes(book_dir: Path, role: str | None = None, audio_dir: str = "audio") -> dict[str, dict]:
    """Each take's parts joined in page order: {take: {"x": audio, "spans": [(start s, end s, page)], "words"}}.
    A take is one TTS request, the unit that is judged and, if it fails, regenerated."""
    out: dict[str, dict] = {}
    for s in segments(book_dir, role, audio_dir):
        t = out.setdefault(s.take, {"role": s.role, "parts": [], "spans": [], "words": 0, "pages": set()})
        a = sum(len(v.x) for v in t["parts"]) / RATE
        t["parts"].append(s)
        t["spans"].append((a, a + s.seconds, s.page))
        t["words"] += s.words
        t["pages"].add(s.page)
    for t in out.values():
        t["x"] = np.concatenate([v.x for v in t["parts"]]) if t["parts"] else np.zeros(0, np.float32)
    return out


def pages_at(spans: list[tuple[float, float, int]], a: float, b: float) -> list[int]:
    return sorted({p for s, e, p in spans if s < b and e > a})


def chunks(x: np.ndarray) -> list[tuple[float, np.ndarray]]:
    """Non-overlapping WINDOW_S pieces (the last kept if at least MIN_SEGMENT_S): calibration units."""
    w = int(WINDOW_S * RATE)
    out = []
    for a in range(0, len(x), w):
        piece = x[a:a + w]
        if len(piece) >= MIN_SEGMENT_S * RATE:
            out.append((a / RATE, piece))
    return out


# ---------- reference + calibration ----------

@dataclass
class Reference:
    centroid: np.ndarray
    threshold: float | None = None       # segment score below it fails
    window_threshold: float | None = None  # any drift window below it is flagged
    meta: dict = field(default_factory=dict)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(path.with_suffix(".npy"), self.centroid)
        path.write_text(json.dumps({"threshold": self.threshold, "window_threshold": self.window_threshold,
                                    **self.meta}, ensure_ascii=False, indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Reference":
        m = json.loads(path.read_text(encoding="utf-8"))
        return cls(np.load(path.with_suffix(".npy")), m.pop("threshold"), m.pop("window_threshold"), m)


def centroid(embs: list[np.ndarray]) -> np.ndarray:
    c = np.mean(np.stack(embs), axis=0)
    return c / (np.linalg.norm(c) + 1e-9)


def calibrate(genuine: list[float], impostor: list[float]) -> dict:
    """Threshold from measured scores: the point of equal error between genuine and impostor scores, then moved
    toward the impostors only if every genuine score already clears it (no approved recording is rejected).
    Returns the threshold and the error rates it gives on the calibration data."""
    g, i = np.sort(np.asarray(genuine)), np.sort(np.asarray(impostor))
    if not len(g) or not len(i):
        raise ValueError("calibration needs genuine and impostor scores")
    cands = np.unique(np.concatenate([g, i]))
    best, thr = 2.0, float(cands[0])
    for t in cands:
        frr = float((g < t).mean())
        far = float((i >= t).mean())
        if abs(frr - far) < best or (abs(frr - far) == best and t > thr):
            best, thr = abs(frr - far), float(t)
    # midpoint of the gap when the classes separate cleanly (a margin on both sides)
    if g.min() > i.max():
        thr = float((g.min() + i.max()) / 2)
    return {"threshold": round(thr, 4), "frr": float((g < thr).mean()), "far": float((i >= thr).mean()),
            "genuine": {"n": len(g), "min": float(g.min()), "p05": float(np.percentile(g, 5)),
                        "median": float(np.median(g))},
            "impostor": {"n": len(i), "max": float(i.max()), "p95": float(np.percentile(i, 95)),
                         "median": float(np.median(i))},
            "separated": bool(g.min() > i.max())}


def judge(x: np.ndarray, ref: Reference, words: int | None = None) -> dict:
    """Identity of one recording against the reference: whole-segment score, drift windows, secondary measures.
    Short audio is reported as unreliable and never fails on its embedding alone."""
    sec = len(x) / RATE
    e = embed(x)
    out = {"seconds": round(sec, 2), "f0_hz": f0_hz(x), "rms_db": round(rms_db(x), 1),
           "rate_wps": round(words / sec, 2) if words and sec else None}
    if e is None:
        return {**out, "score": None, "window_min": None, "reliable": False, "ok": True,
                "note": f"shorter than {MIN_SEGMENT_S}s: speaker embedding unreliable, not judged"}
    ws = windows(x)
    wmin = min(cos(w, ref.centroid) for _, w in ws) if ws else None
    score = cos(e, ref.centroid)
    ok = ref.threshold is None or score >= ref.threshold
    if ok and ref.window_threshold is not None and wmin is not None and wmin < ref.window_threshold:
        ok = False
        out["note"] = "drift: a window inside the recording falls below the window threshold"
    return {**out, "score": round(score, 4), "window_min": None if wmin is None else round(wmin, 4),
            "reliable": True, "ok": ok}


def judge_take(take: dict, ref: Reference) -> dict:
    """A whole take: its full embedding against the reference, every WINDOW_S window for drift (with the pages
    the window covers), and the secondary measures. ok is False when the take or any window fails."""
    x = take["x"]
    sec = len(x) / RATE
    e = embed(x)
    res = {"seconds": round(sec, 1), "pages": sorted(take["pages"]), "f0_hz": f0_hz(x), "rms_db": round(rms_db(x), 1),
           "rate_wps": round(take["words"] / sec, 2) if sec else None}
    if e is None:
        return {**res, "score": None, "reliable": False, "ok": True, "windows": [],
                "note": f"under {MIN_SEGMENT_S}s in all: not judged"}
    score = cos(e, ref.centroid)
    wins = []
    for a, w in windows(x):
        s = cos(w, ref.centroid)
        wins.append({"from_s": round(a, 1), "score": round(s, 4),
                     "pages": pages_at(take["spans"], a, a + WINDOW_S),
                     "ok": ref.window_threshold is None or s >= ref.window_threshold})
    ok = (ref.threshold is None or score >= ref.threshold) and all(w["ok"] for w in wins)
    drift = [w for w in wins if not w["ok"]]
    out = {**res, "score": round(score, 4), "window_min": min((w["score"] for w in wins), default=None),
           "reliable": True, "ok": ok, "drift_pages": sorted({p for w in drift for p in w["pages"]}),
           "windows": wins}
    # a reference that names the reference book's own pace and pitch (meta "accept") holds a take to them too:
    # identity alone passed takes that read faster and higher than الأمانة (2026-12-12)
    acc = ref.meta.get("accept") or {}
    off = [f"{k} {res[k]:.2f} outside {acc[k]}" for k in ("rate_wps", "f0_hz")
           if acc.get(k) and res.get(k) is not None and not acc[k][0] <= res[k] <= acc[k][1]]
    if off:  # accept_off: how far outside, as a fraction of the bound (ranks failing takes)
        far = max(max(acc[k][0] - res[k], res[k] - acc[k][1]) / acc[k][1] for k in ("rate_wps", "f0_hz")
                  if acc.get(k) and res.get(k) is not None and not acc[k][0] <= res[k] <= acc[k][1])
        out.update(ok=False, note="; ".join(off), accept_off=round(far, 4))
    return out


def judge_pcm(pcm: bytes, rate: int, ref: Reference, words: int | None = None) -> dict:
    """judge_take for one raw int16 recording (a fresh TTS take, before it is cut into lines)."""
    x = resample(np.frombuffer(pcm, np.int16).astype(np.float32) / 32768, rate)
    sec = len(x) / RATE
    return judge_take({"x": x, "spans": [(0.0, sec, 0)], "words": words or 0, "pages": {0}}, ref)
