"""Page boundaries: every page must start with its own first word and end with its own last word, in its
OWN audio, with enough silence around the speech that nothing is lost at the page turn. Local and free.

Found on «التسامح» p23 (2026-12-11): the page's last word «اليوم» ended 60 ms before the end of its
audio (each cut line keeps only EDGE_PAD_MS of silence, and the page ended on a character line), so at the
automatic page turn the word was clipped / ran into the next page. The JSON timestamps were all in order:
only the audio itself shows it. Two parts:

  ensure_margins(rec, pcm)  — in assembly (speak_by_role.voice_book): every page gets at least LEAD_MS of
                              silence before its first word and TAIL_MS after its last word; the timestamps
                              move with the audio (lead added = every time shifted by the same amount).
  check_page / check_book   — validation of the REAL page audio: local Whisper re-listens to the start and
                              end of each page; the first/last heard words must be the page's own first/last
                              words (not the previous / next page's), the edge silences must be long enough,
                              and the last word's timestamp must lie inside the audio.
"""
from __future__ import annotations

import re
import wave
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

LEAD_MS = 150          # silence kept before the first word of a page
TAIL_MS = 700          # silence kept after the last word: the page turn never clips the last syllable
MIN_LEAD_MS = 80       # a check fails below these
MIN_TAIL_MS = 400
EDGE_WINDOW_MS = 4000  # how much of each end Whisper re-listens to
MATCH = 0.6            # fuzzy word match (Whisper spells «أتبيس» for «أتوبيس»)
JOINED_MATCH = 0.65    # the first / last three words compared as one string
FRAME_MS = 10

_DIAC = re.compile(r"[ً-ْٰـ]")
_PUNCT = re.compile(r"[^\w]")
_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})


_EFFECT = re.compile(r"\w\.{2,}\w")  # a sound spelled with dots between its letters


def norm(s: str) -> str:
    return _PUNCT.sub("", _DIAC.sub("", s)).translate(_NORM)


def same(a: str, b: str) -> bool:
    a, b = norm(a), norm(b)
    return bool(a and b) and (a == b or SequenceMatcher(None, a, b).ratio() >= MATCH)


def spoken_words(tokens: list[dict]) -> list[str]:
    """The page's words as spoken, punctuation-only tokens left out (digits are read as words, kept apart)."""
    return [w for t in tokens for w in (t.get("say") or t["txt"]).split() if norm(w)]


# ---------- silence at the edges ----------

def edges_ms(x: np.ndarray, rate: int) -> tuple[int, int]:
    """(silence before the first speech frame, silence after the last one) in ms. x: int16 samples."""
    n = rate * FRAME_MS // 1000
    k = len(x) // n
    if not k:
        return 0, 0
    rms = np.sqrt((x[:k * n].reshape(k, n).astype(np.float64) ** 2).mean(axis=1)) / 32768
    thr = max(1e-4, 0.03 * float(np.percentile(rms, 99)))
    loud = np.nonzero(rms > thr)[0]
    if not len(loud):
        return k * FRAME_MS, 0
    return int(loud[0]) * FRAME_MS, (k - 1 - int(loud[-1])) * FRAME_MS + (len(x) - k * n) * 1000 // rate


def ensure_margins(rec: dict, pcm: bytes, rate: int) -> bytes:
    """Pad the page audio so it has LEAD_MS / TAIL_MS of silence around the speech. Times shift with the
    lead. Returns the new pcm and updates rec (tokens t, whisper_words, duration_ms)."""
    x = np.frombuffer(pcm, np.int16)
    lead, tail = edges_ms(x, rate)
    add_lead, add_tail = max(0, LEAD_MS - lead), max(0, TAIL_MS - tail)
    if not add_lead and not add_tail:
        return pcm
    z = lambda ms: b"\0\0" * (rate * ms // 1000)  # noqa: E731
    if add_lead:
        for t in rec.get("tokens", []):
            if t.get("t"):
                t["t"] = [t["t"][0] + add_lead, t["t"][1] + add_lead]
        for w in rec.get("whisper_words", []):
            w["b"], w["e"] = w["b"] + add_lead, w["e"] + add_lead
    out = z(add_lead) + pcm + z(add_tail)
    rec["duration_ms"] = len(out) * 1000 // (2 * rate)
    return out


# ---------- validation of the real page audio ----------

_model = None


def _transcribe(x: np.ndarray, rate: int) -> list[tuple[str, int, int]]:
    """Local faster-whisper (the project's align model) on int16 samples; [(word, b_ms, e_ms)]."""
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel("small", device="cpu", compute_type="int8")
    f = x.astype(np.float32) / 32768
    if rate != 16000:
        n = int(len(f) * 16000 / rate)
        f = np.interp(np.linspace(0, len(f) - 1, n), np.arange(len(f)), f).astype(np.float32)
    segs, _ = _model.transcribe(f, language="ar", word_timestamps=True)
    return [(w.word.strip(), int(w.start * 1000), int(w.end * 1000)) for s in segs for w in s.words if norm(w.word)]


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16), w.getframerate()


def _joined(heard: list[str], expected: list[str]) -> bool:
    """Whisper may merge or split words («أتلولدان» for «أتى الولدان»): compare the edge as one string."""
    a, b = "".join(map(norm, heard)), "".join(map(norm, expected))
    return bool(a and b) and SequenceMatcher(None, a, b).ratio() >= JOINED_MATCH


def _hit(heard: list[str], expected: list[str]) -> bool:
    """A number is printed as digits and spoken as words («22» = «إثنان وعشرين»): a digit matches any word."""
    return bool(heard) and any(e.isdigit() or same(h, e) for h in heard for e in expected)


def check_page(x: np.ndarray, rate: int, rec: dict, prev_words: list[str], next_words: list[str],
               transcribe=_transcribe) -> list[str]:
    """Problems with one page's real audio (empty list = good). prev/next_words: neighbours' spoken words."""
    words = spoken_words(rec.get("tokens", []))
    if not words:
        return []
    problems = []
    dur = len(x) * 1000 // rate
    lead, tail = edges_ms(x, rate)
    if lead < MIN_LEAD_MS:
        problems.append(f"only {lead} ms of silence before the first word (min {MIN_LEAD_MS})")
    if tail < MIN_TAIL_MS:
        problems.append(f"only {tail} ms of silence after the last word (min {MIN_TAIL_MS}): "
                        f"the last word can be clipped at the page turn")
    last_t = max((t["t"][1] for t in rec["tokens"] if t.get("t")), default=0)
    if last_t > dur:
        problems.append(f"last word timed at {last_t} ms, after the end of the audio ({dur} ms)")
    w = EDGE_WINDOW_MS * rate // 1000
    head = [h for h, _, _ in transcribe(x[:w], rate)]
    end = [h for h, _, _ in transcribe(x[-w:], rate)] if len(x) > w else head
    if not head:
        problems.append("nothing heard at the start of the page")
        return problems
    first, last = words[:3], words[-3:]
    if not _hit(head[:2], first[:1]) and not _joined(head[:3], first):
        problems.append(f"starts with «{' '.join(head[:3])}», expected «{' '.join(first)}»")
    # not when the start, read as one string, is the page's own first words: Whisper heard «انْحَنَىَ» as «إن حن»
    # and «إن» is near «أَنَا», the previous page's last word but one (الغيرة p6, 2026-12-13)
    if prev_words and not _hit(head[:1], first[:2]) and _hit(head[:1], prev_words[-2:]) \
            and not _joined(head[:3], first):
        problems.append(f"starts with the previous page's last word «{head[0]}»")
    # a page that ends on a sound written out with dots («طِشْشْ....ش...بَبْ..حْ», الشجاعة p5, 2026-12-13):
    # Whisper writes no word for it, so the end is good when nothing, or the words before the sound, is heard
    # (the token as printed: its spoken form may space the dots out, «طِشْشْ... ش... بَبْ... حْ!»)
    toks = [t for t in rec["tokens"] if spoken_words([t])]
    sound = len(toks) > 1 and _EFFECT.search(_DIAC.sub("", toks[-1]["txt"]))
    before = words[:len(words) - len(spoken_words(toks[-1:]))] if sound else []
    # or Whisper wrote the sound itself as bits of letters («تش..ش..بم..», the same page re-voiced, 2026-12-13)
    heard_sound = bool(end) and all(_EFFECT.search(w) or len(norm(w)) <= 3 for w in end[-2:])
    ends_on_sound = bool(before) and (not end or heard_sound or _hit(end[-2:], before[-1:])
                                      or _joined(end[-3:], before[-3:]))
    if not ends_on_sound and not _hit(end[-2:], last[-1:]) and not _joined(end[-3:], last):
        problems.append(f"ends with «{' '.join(end[-3:])}», expected «{' '.join(last)}»")
    if next_words and not _hit(end[-1:], last[-2:]) and _hit(end[-1:], next_words[:2]):
        problems.append(f"ends with the next page's first word «{end[-1]}»")
    return problems


def check_book(book: Path, transcribe=_transcribe) -> dict[int, list[str]]:
    """{page: problems} for every page with text, from the page audio files (what the reader embeds)."""
    import json
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(book.glob("p[0-9][0-9][0-9].json"))]
    recs = [r for r in recs if r.get("tokens") and r.get("audio")]
    out = {}
    for i, r in enumerate(recs):
        x, rate = read_wav(book / r["audio"])
        prev = spoken_words(recs[i - 1]["tokens"]) if i else []
        nxt = spoken_words(recs[i + 1]["tokens"]) if i + 1 < len(recs) else []
        out[r["page"]] = check_page(x, rate, r, prev, nxt, transcribe)
    return out
