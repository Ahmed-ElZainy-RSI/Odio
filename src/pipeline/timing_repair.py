"""Make a page's word timings valid for the reader without touching any good measurement.

A valid page: every timed word has 0 <= start < end <= audio length, and each word starts at or after the
previous word's end. speak.bind can leave three defects (measured on the قيمي books, 2026-12-11):
zero-length words (start == end) where interpolation had no room, words placed after the end of the audio,
and a word starting before the previous one.

repair() keeps a chain of trusted measured words (t_src "anchor", in order, inside the audio) exactly as they
are, and re-spreads every other word between its trusted neighbours by letter count (t_src "interpolated").
When a gap is too short for its words (less than MIN_MS each) the neighbouring anchor joins the run. A page
that is already valid is returned unchanged.
"""
from __future__ import annotations

import re

MIN_MS = 30
_DIAC = re.compile(r"[ً-ٰٟـ]")


def _weight(t: dict) -> int:
    return max(1, len(re.sub(r"\W", "", _DIAC.sub("", t.get("txt", "")))))


def problems(tokens: list[dict], duration_ms: int) -> int:
    n, prev_end = 0, 0
    for t in tokens:
        if not t.get("t"):
            continue
        a, b = t["t"]
        if a < 0 or b <= a or b > duration_ms or a < prev_end:
            n += 1
        prev_end = max(prev_end, b)
    return n


def repair(tokens: list[dict], duration_ms: int) -> dict:
    if not tokens or duration_ms <= 0 or not any(t.get("t") for t in tokens) or not problems(tokens, duration_ms):
        return {"repaired": 0}
    before = [list(t["t"]) if t.get("t") else None for t in tokens]
    trusted, last_end = [], 0
    for i, t in enumerate(tokens):
        if t.get("t_src") == "anchor" and t.get("t"):
            a, b = t["t"]
            if 0 <= a < b <= duration_ms and a >= last_end:
                trusted.append(i)
                last_end = b
    trusted = set(trusted)

    i = 0
    n = len(tokens)
    while i < n:
        if i in trusted:
            i += 1
            continue
        j = i
        while j < n and j not in trusted:
            j += 1
        lo_idx, hi_idx = i, j  # run [lo_idx, hi_idx) of untrusted tokens
        while True:
            lo = tokens[lo_idx - 1]["t"][1] if lo_idx > 0 else 0
            hi = tokens[hi_idx]["t"][0] if hi_idx < n else duration_ms
            count = hi_idx - lo_idx
            if hi - lo >= MIN_MS * count or (lo_idx == 0 and hi_idx == n):
                break
            if lo_idx > 0:          # borrow the left anchor's time
                lo_idx -= 1
                trusted.discard(lo_idx)
            elif hi_idx < n:        # or the right one's
                trusted.discard(hi_idx)
                hi_idx += 1
                while hi_idx < n and hi_idx not in trusted:
                    hi_idx += 1
            else:
                break
        weights = [_weight(tokens[k]) for k in range(lo_idx, hi_idx)]
        total, at = sum(weights), float(lo)
        span = max(0, hi - lo)
        for k, w in zip(range(lo_idx, hi_idx), weights):
            b = at + span * w / total
            tokens[k]["t"] = [int(round(at)), int(round(b))]
            tokens[k]["t_src"] = "interpolated"
            at = b
        for k in range(lo_idx, hi_idx):  # rounding can leave an empty word: give it 1 ms from its neighbour
            a, b = tokens[k]["t"]
            if b <= a:
                tokens[k]["t"] = [a, a + 1]
        i = hi_idx
    changed = sum(1 for t, old in zip(tokens, before) if t.get("t") != old)
    return {"repaired": changed, "left": problems(tokens, duration_ms)}
