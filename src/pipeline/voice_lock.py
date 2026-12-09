"""Every book sounds like «الأمانة»: each take is brought to the reference pitch and loudness of its role.

Gemini TTS builds the voice anew for every request. With the same voice name and the same style, the
boy came back at 245 Hz in الأمانة and 222 Hz in التسامح, the small girl at 436 and 286 Hz, the mother
at 209 and 180 Hz. Seeds only narrow that, so a request can't promise the same voice twice.

So the voice is fixed after recording, locally and for free:
  - pitch: the take's median F0 is moved to the role's reference with TD-PSOLA. The grains are the
    voice's own periods, so the formants (who is speaking: child, woman, man) stay and only the pitch
    moves. The length does not change, so Whisper's word times still fit.
  - loudness: the active speech level (voiced frames only) is set to the role's reference, so a
    character is as loud in every book, and no book is quieter than another.

The reference is measured once on الأمانة's takes (work/audio/voice_reference.json, made by
`python src/pipeline/voice_lock.py --reference "result/دار الريادة/الأمانة"`). الأمانة itself is the
reference and is never changed.

A move of more than MAX_NATURAL_ST semitones still gets locked, but the take is reported so someone
listens to it: PSOLA is clean for small moves and starts to sound processed on large ones.
"""
import json
import math
import sys
import wave
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
REFERENCE = REPO / "work" / "audio" / "voice_reference.json"
LOCK_VERSION = 1      # written into every locked page; a change re-locks books from their saved takes
TOLERANCE_ST = 0.25   # closer than this to the reference: the pitch is left alone
MAX_NATURAL_ST = 4.0  # further than this: still locked, but the take is listed for listening
FMIN, FMAX = 70.0, 600.0
PEAK = 0.97


# ---------- measuring ----------

def _frames(x: np.ndarray, n: int, hop: int) -> np.ndarray:
    if len(x) < n:
        return np.empty((0, n), dtype=np.float32)
    count = 1 + (len(x) - n) // hop
    return x[np.arange(n)[None, :] + hop * np.arange(count)[:, None]]


def f0_frames(x: np.ndarray, sr: int, frame_s: float = 0.04, hop_s: float = 0.01) -> np.ndarray:
    """F0 in Hz per hop (0 where unvoiced or silent); frame i is centred at i*hop + frame/2."""
    n, hop = int(sr * frame_s), int(sr * hop_s)
    fr = _frames(x, n, hop)
    if not len(fr):
        return np.zeros(0)
    fr = fr - fr.mean(axis=1, keepdims=True)
    energy = (fr * fr).sum(axis=1)
    loud = energy > max(1e-3 * n, 0.02 * energy.max())
    size = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(fr, size, axis=1)
    ac = np.fft.irfft(spec * np.conj(spec), size, axis=1)[:, :n]
    ac = ac / np.maximum(ac[:, :1], 1e-12)
    lo, hi = int(sr / FMAX), int(sr / FMIN)
    lag = lo + np.argmax(ac[:, lo:hi], axis=1)
    peak = ac[np.arange(len(ac)), lag]
    f0 = np.where(loud & (peak > 0.5), sr / lag, 0.0)
    # a lone voiced or unvoiced frame is noise in the tracker: a 5-frame median over voiced runs
    out = f0.copy()
    for i in range(len(f0)):
        w = f0[max(0, i - 2):i + 3]
        v = w[w > 0]
        out[i] = np.median(v) if f0[i] > 0 and len(v) >= 3 else 0.0
    return out


def median_f0(x: np.ndarray, sr: int) -> float | None:
    f = f0_frames(x, sr)
    f = f[f > 0]
    return float(np.median(f)) if len(f) >= 60 else None


def speech_level_db(x: np.ndarray, sr: int) -> float | None:
    """Active speech level: mean power of the 10 ms frames within 35 dB of the loudest, in dBFS."""
    n = sr // 100
    k = len(x) // n
    if not k:
        return None
    p = (x[:k * n].reshape(k, n).astype(np.float64) ** 2).mean(axis=1)
    if p.max() <= 0:
        return None
    active = p[p > p.max() * 10 ** (-35 / 10)]
    return float(10 * math.log10(active.mean()))


# ---------- TD-PSOLA ----------

def _marks(x: np.ndarray, sr: int, f0: np.ndarray, hop: int, centre: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Analysis marks: one per period on voiced speech (on the period's peak), every hop elsewhere.
    Returns (positions, half-window in samples, voiced?)."""
    def f_at(t: int) -> float:
        i = int(round((t - centre) / hop))
        return float(f0[i]) if 0 <= i < len(f0) else 0.0

    pos, half, voiced = [], [], []
    t = 0
    while t < len(x):
        f = f_at(t)
        if f > 0:
            T = int(round(sr / f))
            lo, hi = max(0, t - T // 3), min(len(x), t + T // 3 + 1)
            if hi > lo and pos and pos[-1] < lo:  # snap to the period's peak, never back past the last mark
                t = lo + int(np.argmax(x[lo:hi]))
            pos.append(t); half.append(T); voiced.append(True)
            t += T
        else:
            pos.append(t); half.append(hop); voiced.append(False)
            t += hop
    return np.array(pos), np.array(half), np.array(voiced)


def shift_pitch(x: np.ndarray, sr: int, ratio: float) -> np.ndarray:
    """x with its voiced pitch times `ratio`, same length, same formants (TD-PSOLA)."""
    if abs(ratio - 1) < 1e-3 or not len(x):
        return x.copy()
    hop = sr // 100
    f0 = f0_frames(x, sr)
    pos, half, voiced = _marks(x, sr, f0, hop, int(sr * 0.04) // 2)
    pad = int(sr / FMIN) + 2
    xp = np.concatenate([np.zeros(pad, np.float32), x.astype(np.float32), np.zeros(pad, np.float32)])
    y = np.zeros(len(xp), np.float64)
    wsum = np.zeros(len(xp), np.float64)
    ts = float(pos[0])
    k = 0
    while ts < len(x):
        while k + 1 < len(pos) and abs(pos[k + 1] - ts) <= abs(pos[k] - ts):
            k += 1
        h = int(half[k])
        win = np.hanning(2 * h + 1)
        a, s = int(pos[k]) + pad, int(round(ts)) + pad
        y[s - h:s + h + 1] += xp[a - h:a + h + 1] * win
        wsum[s - h:s + h + 1] += win
        ts += h / ratio if voiced[k] else h
    out = y / np.maximum(wsum, 0.25)
    return out[pad:pad + len(x)].astype(np.float32)


# ---------- the lock ----------

def limit(x: np.ndarray, sr: int) -> tuple[np.ndarray, int]:
    """Bring only the peaks above PEAK down (5 ms look-ahead gain, 50 ms release), so the level of
    the speech stays where it was set. Returns (audio, number of 5 ms blocks turned down)."""
    n = sr // 200
    k = -(-len(x) // n)
    xp = np.concatenate([x, np.zeros(k * n - len(x), np.float32)])
    peaks = np.abs(xp).reshape(k, n).max(axis=1)
    need = np.minimum(1.0, PEAK / np.maximum(peaks, 1e-9))
    need = np.minimum(need, np.concatenate([need[1:], [1.0]]))  # look ahead one block
    g = np.empty(k)
    cur = 1.0
    rel = math.exp(-1 / 10)  # 10 blocks = 50 ms
    for i in range(k):
        cur = need[i] if need[i] < cur else 1 - (1 - cur) * rel
        cur = min(cur, need[i]) if need[i] < 1 else cur
        g[i] = cur
    ramp = np.interp(np.arange(k * n), np.arange(k) * n + n / 2, g)
    return (xp * ramp)[:len(x)].astype(np.float32), int((g < 0.999).sum())


def load_reference(path: Path = REFERENCE) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else {}


def lock(pcm: bytes, sr: int, ref: dict | None) -> tuple[bytes, dict]:
    """(pcm at the role's reference pitch and loudness, report). ref: {"f0_hz", "level_db"} or None."""
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
    report = {"locked": False}
    if not ref:
        return pcm, report
    f0 = median_f0(x, sr)
    report.update(f0_before=None if f0 is None else round(f0, 1), f0_ref=ref.get("f0_hz"))
    if f0 and ref.get("f0_hz"):
        st = 12 * math.log2(ref["f0_hz"] / f0)
        report["shift_st"] = round(st, 2)
        if abs(st) > TOLERANCE_ST:
            x = shift_pitch(x, sr, ref["f0_hz"] / f0)
            # PSOLA lands a little short on big moves (the tracker follows the new pitch): one more pass
            now = median_f0(x, sr)
            if now and abs(12 * math.log2(ref["f0_hz"] / now)) > TOLERANCE_ST:
                x = shift_pitch(x, sr, ref["f0_hz"] / now)
        if abs(st) > MAX_NATURAL_ST:
            report["listen"] = f"pitch moved {st:+.1f} st to match الأمانة"
    level = speech_level_db(x, sr)
    if level is not None and ref.get("level_db") is not None:
        gain = 10 ** ((ref["level_db"] - level) / 20)
        x = x * gain
        report["gain_db"] = round(ref["level_db"] - level, 2)
    x, limited = limit(x, sr)
    if limited:
        report["peaks_limited"] = limited
    after = median_f0(x, sr)
    report.update(locked=True, f0_after=None if after is None else round(after, 1),
                  level_after_db=None if speech_level_db(x, sr) is None else round(speech_level_db(x, sr), 2))
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes(), report


def _read(wav: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(wav)) as w:
        sr = w.getframerate()
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768, sr


def build_reference(book: Path) -> dict:
    """Per role of the reference book: voice, style, median pitch and speech level of its kept takes."""
    book = Path(book)
    cast = json.loads((book / "cast.json").read_text(encoding="utf-8"))
    takes = json.loads((book / "takes" / "takes.json").read_text(encoding="utf-8"))
    by_role: dict[str, list[tuple[np.ndarray, int]]] = {}
    for t in takes:
        by_role.setdefault(t["role"], []).append(_read(book / "takes" / t["file"]))
    roles = {}
    for name, audio in by_role.items():
        x = np.concatenate([a for a, _ in audio])
        sr = audio[0][1]
        roles[name] = {"voice": cast["roles"][name]["voice"], "style": cast["roles"][name]["style"],
                       "f0_hz": round(median_f0(x, sr), 1), "level_db": round(speech_level_db(x, sr), 2),
                       "takes": [t["file"] for t in takes if t["role"] == name]}
    return {"book": book.name, "version": LOCK_VERSION, "roles": roles}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["--reference"]:
        ref = build_reference(Path(sys.argv[2]))
        REFERENCE.write_text(json.dumps(ref, ensure_ascii=False, indent=1), encoding="utf-8")
        for name, r in ref["roles"].items():
            print(f"{name:12} {r['voice']:13} {r['f0_hz']:>6} Hz  {r['level_db']:>6} dBFS")
