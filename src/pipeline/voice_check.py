"""Is a character still the same voice? A local, free pitch check on each stretch of cast audio.

Gemini TTS answers every request from scratch. The voice name is fixed, but the register it picks is
not: in الأمانة (2026-12-03) the mother, Achernar with one style for the whole book, came back at a
median pitch of 250 Hz on page 7, 203 Hz on page 8 and 356 Hz on page 10, the same voice name sounding
like different women. Nothing measured it, so every rendition was kept.

This module measures the median fundamental frequency (F0) of a stretch and compares it with the
role's reference for the book, in semitones. The reference is the role's `f0_hz` in cast.json when
given (measure it on a sample you chose by ear), else the median of the stretches of that role
already kept in this book (voice_profile.json next to cast.json), so a book stays consistent with
its own first lines. Pitch is not the whole of a voice, so a pass here is necessary, not sufficient:
the listening check stays.
"""
import json
import math
from pathlib import Path

import numpy as np

FMIN, FMAX = 70.0, 600.0
MIN_VOICED_FRAMES = 60  # 0.6 s of voiced speech: less than that gives no stable median


def _frames(x: np.ndarray, n: int, hop: int) -> np.ndarray:
    if len(x) < n:
        return np.empty((0, n), dtype=np.float32)
    count = 1 + (len(x) - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(count)[:, None]
    return x[idx]


def f0_track(pcm: bytes | np.ndarray, sample_rate: int, frame_s: float = 0.04, hop_s: float = 0.01) -> np.ndarray:
    """F0 in Hz of each voiced frame (autocorrelation peak). Unvoiced and silent frames are dropped."""
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768 if isinstance(pcm, bytes) else pcm.astype(np.float32)
    n, hop = int(sample_rate * frame_s), int(sample_rate * hop_s)
    fr = _frames(x, n, hop)
    if not len(fr):
        return np.empty(0)
    fr = fr - fr.mean(axis=1, keepdims=True)
    energy = (fr * fr).sum(axis=1)
    # speech, not room tone: an rms above ~0.03 of full scale (the level the first audit was run at)
    loud = energy > max(1e-3 * n, 0.02 * energy.max())
    fr, energy = fr[loud], energy[loud]
    if not len(fr):
        return np.empty(0)
    size = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(fr, size, axis=1)
    ac = np.fft.irfft(spec * np.conj(spec), size, axis=1)[:, :n]
    ac = ac / np.maximum(ac[:, :1], 1e-12)
    lo, hi = int(sample_rate / FMAX), int(sample_rate / FMIN)
    lag = lo + np.argmax(ac[:, lo:hi], axis=1)
    peak = ac[np.arange(len(ac)), lag]
    return sample_rate / lag[peak > 0.5]


def median_f0(pcm: bytes | np.ndarray, sample_rate: int) -> float | None:
    f = f0_track(pcm, sample_rate)
    return float(np.median(f)) if len(f) >= MIN_VOICED_FRAMES else None


def semitones(f: float, ref: float) -> float:
    return 12 * math.log2(f / ref)


class VoiceProfile:
    """Per book: the median F0 of every kept stretch, per role (voice_profile.json)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def reference(self, name: str, role: dict) -> float | None:
        if role.get("f0_hz"):
            return float(role["f0_hz"])
        seen = self.data.get(name, {}).get("f0", [])
        return float(np.median(seen)) if seen else None

    def add(self, name: str, voice: str, f0: float | None) -> None:
        if f0 is None:
            return
        entry = self.data.setdefault(name, {"voice": voice, "f0": []})
        if entry.get("voice") != voice:  # the role was given another voice: its old pitch means nothing
            entry.update(voice=voice, f0=[])
        entry["f0"].append(round(f0, 1))

    def seed_from_book(self, book: Path, skip: set[int] = frozenset()) -> int:
        """Start the profile from the audio a book already has (pages in `skip` are about to be redone),
        so re-voicing a few pages is held to the voice the rest of the book has. Returns stretches added."""
        added = 0
        for f in sorted(Path(book).glob("p[0-9][0-9][0-9].json")):
            rec = json.loads(f.read_text(encoding="utf-8"))
            wav = Path(book) / (rec.get("audio") or "")
            if rec.get("voice") != "cast" or rec["page"] in skip or not wav.is_file():
                continue
            for s in audit_page(rec, wav):
                if s["f0_hz"]:
                    self.add(s["role"], s["voice"], s["f0_hz"])
                    added += 1
        return added

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")


def audit_page(rec: dict, wav_path: Path) -> list[dict]:
    """Median F0 of each cast stretch of an already voiced page (for tools/voice_drift.py)."""
    import wave
    with wave.open(str(wav_path)) as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    out = []
    for first, last, role, voice in rec.get("cast", []):
        timed = [t["t"] for t in rec["tokens"][first:last] if "t" in t]
        if not timed:
            continue
        b, e = timed[0][0], timed[-1][1]
        out.append({"page": rec["page"], "first": first, "last": last, "role": role, "voice": voice,
                    "seconds": round((e - b) / 1000, 2),
                    "f0_hz": median_f0(x[int(b * sr / 1000):int(e * sr / 1000)], sr)})
    return out
