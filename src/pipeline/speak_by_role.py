"""A cast book where every character keeps one voice: all of a character's lines in ONE take.

    python src/pipeline/speak_by_role.py "result/دار الريادة/الأمانة"            # the whole book (paid)
    python src/pipeline/speak_by_role.py "result/دار الريادة/الأمانة" --pages 7 8 # a test on a few pages

run_speak_cast.py asks for every stretch on its own, and Gemini TTS builds the voice afresh for each
request: the mother of الأمانة came back at 205 Hz on page 8 and 364 Hz on page 10 with the same
voice name and style. A seed and a pitch check narrow that; they cannot remove it.

Here a character is recorded once. All its lines in the book, in reading order, go in one request
(a long role, in practice only the narrator, is split into takes of at most MAX_TAKE_CHARS). The take
is timed once by Whisper, cut between lines at the quietest point of the pause, and each line goes
back to its page. Every line of a character is then the same recording, so it is the same voice.

Cost is the same as before (Gemini bills audio seconds, not requests) with far fewer requests.
Takes are kept in <book>/takes/ under a hash of voice + prompt + text + seed, so a run that stops
half way, or is run again, pays only for takes it does not have.

The book is the unit: a character re-recorded for some pages only is not the same take as on the
other pages. --pages is for a test before paying for a book: the pages named share one take per
character among themselves, and the rest of the book keeps its old audio until the whole book is run.
"""
import hashlib
import json
import os
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline import page_boundary, timing_repair, usage, voice_check  # noqa: E402
from pipeline.records import write_record  # noqa: E402
from pipeline.run_speak_cast import (MAX_ATTEMPTS, NARRATOR, PAUSE_MS, STYLE_TAIL, _write_wav,  # noqa: E402
                                     role_prompt, role_seed, stretches)
from pipeline.speak import bind  # noqa: E402
from pipeline.speech_form import digest, spoken  # noqa: E402
from pipeline.tts_gemini import MODEL, NoAudioReturned, SAMPLE_RATE  # noqa: E402

MAX_TAKE_CHARS = 1500  # ~1.5-2 min of speech per request; every character of a children's book fits
CUT_SEARCH_MS = 300    # look this far around the estimated line boundary for the quietest point
EDGE_PAD_MS = 60       # silence kept at each end of a cut line
UNSCRIPTED_MIN_WORDS = 2  # words heard between two lines that are in neither: the model's own, left out (cut_take)
EDGE_UNHEARD_MAX = 2      # a line's last / first words that Whisper spelled otherwise, still found at its edge
FRAME_MS = 10
LINE_BREAK = "\n\n"
TAKE_ALIGN = "forced-whisper-small-take"
MATCH_ST = 1.5         # a take within this of the reference book's pitch for the role is the same voice
MATCH_TRIES = 5        # seeds tried at most to match the reference (each one a paid take)  # the record's align field: voiced by takes
TAKE_HINT = "The text is several separate lines of the same character. Pause for a moment after each line. "


class BudgetExceeded(RuntimeError):
    """The next paid request would cross the configured budget: stop before sending it (the takes already
    recorded stay in <book>/takes/, so the same command resumes later without paying for them again)."""


@dataclass
class Budget:
    """A hard spending limit for paid TTS requests, checked BEFORE each request is sent.

    usd_per_char is the measured cost of a recorded character (tools/audiobook/run_audiobook.py calibrates it
    from usage.jsonl); every request, including one that comes back empty, is counted."""
    limit_usd: float
    usd_per_char: float
    max_requests: int | None = None
    requests: int = 0
    estimated_usd: float = 0.0

    def before_request(self, chars: int) -> None:
        cost = chars * self.usd_per_char
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise BudgetExceeded(f"request limit {self.max_requests} reached")
        if self.estimated_usd + cost > self.limit_usd:
            raise BudgetExceeded(f"next request (~${cost:.4f}) would pass the budget ${self.limit_usd:.2f} "
                                 f"(spent ~${self.estimated_usd:.4f} in {self.requests} requests)")
        self.requests += 1
        self.estimated_usd += cost


BUDGET: Budget | None = None  # set by the caller for a paid run; None = no limit (old behaviour)
MAX_PAID: int | None = None   # cast.json "max_paid_tries": paid requests per take at most (cached tries are free)
REF_RANGE: dict | None = None  # cast.json "voice_reference_range": role -> [low_hz, high_hz] accepted as the same voice
# NARRATOR_CONSISTENCY_V2 (cast.json "narrator_profile" / "identity_check"); all None = APPROVED_BASELINE_V1 exactly
V2: dict | None = None         # {"model", "version", "roles"}: these roles use the profile's model and V2 cache keys
IDENTITY = None                # speaker_id.Reference: takes of IDENTITY_ROLES are judged by speaker identity
IDENTITY_ROLES: set = set()


def synthesize(*a, **kw):  # imported late: tests replace it without google-genai installed
    from pipeline.tts_gemini import synthesize as s
    return s(*a, **kw)


def align_words(wav):
    from pipeline.align_whisper import align_words as a
    return a(wav)


@dataclass
class Line:
    page: int
    first: int
    last: int
    role: str
    tokens: list  # the page record's own token dicts: timing them times the page
    pcm: bytes = b""
    words: list = field(default_factory=list)
    report: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        return spoken(self.tokens)


def take_prompt(role: dict) -> str:
    style = role_prompt(role)
    at = style.find(STYLE_TAIL)
    if at < 0:
        return style
    # a character of a new book carries the user's Arabic instructions (config/character_prompts, 2026-12-13:
    # every character in الفصحى, its own voice identity); the books made before have none, so their saved
    # takes (cached by prompt) stay valid
    rules = role.get("rules_ar", "")
    return rules + style[:at] + TAKE_HINT + style[at:]


def split_into_takes(lines: list[Line], max_chars: int | None = None) -> list[list[Line]]:
    """As few takes as MAX_TAKE_CHARS (or max_chars) allows, of even size (no short last take: each take is its
    own rendition of the voice, so a take of one line would be the odd one out). Lines are never split."""
    MAX_TAKE_CHARS = max_chars or globals()["MAX_TAKE_CHARS"]  # noqa: N806
    sizes = [len(line.text) + len(LINE_BREAK) for line in lines]
    count = -(-sum(sizes) // MAX_TAKE_CHARS)
    while True:
        target = sum(sizes) / max(1, count)
        takes, cur, size = [], [], 0
        for line, n in zip(lines, sizes):
            if cur and (size + n > MAX_TAKE_CHARS or (size >= target and len(takes) < count - 1)):
                takes.append(cur)
                cur, size = [], 0
            cur.append(line)
            size += n
        takes += [cur] if cur else []
        if len(takes) <= max(1, count) or count >= len(lines):
            return takes
        count += 1


# ---------- one take: record (or reuse), time, cut ----------

def _rms_frames(x: np.ndarray) -> np.ndarray:
    n = SAMPLE_RATE * FRAME_MS // 1000
    k = len(x) // n
    return np.sqrt((x[:k * n].reshape(k, n).astype(np.float64) ** 2).mean(axis=1)) if k else np.zeros(0)


def _quietest(rms: np.ndarray, lo_ms: float, hi_ms: float) -> int:
    """The middle of the quietest stretch in [lo, hi]: the pause is cut in half, not at its edge."""
    lo, hi = max(0, int(lo_ms // FRAME_MS)), min(len(rms), int(hi_ms // FRAME_MS) + 1)
    if hi <= lo:
        return int(lo_ms)
    q = rms[lo:hi]
    quiet = np.nonzero(q <= q.min() * 1.5 + 1e-4)[0]
    return (lo + int(quiet[len(quiet) // 2])) * FRAME_MS + FRAME_MS // 2


def _trim(x: np.ndarray, start_ms: int, end_ms: int) -> tuple[int, int]:
    """Narrow [start, end) to the speech inside it, keeping EDGE_PAD_MS of silence at each end."""
    seg = x[start_ms * SAMPLE_RATE // 1000:end_ms * SAMPLE_RATE // 1000]
    rms = _rms_frames(seg)
    if not len(rms) or rms.max() == 0:
        return start_ms, end_ms
    loud = np.nonzero(rms > 0.05 * rms.max())[0]
    s = max(0, int(loud[0]) * FRAME_MS - EDGE_PAD_MS)
    e = min(end_ms - start_ms, (int(loud[-1]) + 1) * FRAME_MS + EDGE_PAD_MS)
    return start_ms + s, start_ms + e


def _anchored_edge(tokens: list, last: bool) -> tuple[dict | None, list]:
    """(the anchored word nearest the line's end (or start), the line's words beyond it that bind() did not anchor,
    in reading order). Whisper spells some words otherwise («اعتظرت» for «اعْتَذَرَتْ», «صفوة» for «صَفْوَتُ»), so up
    to EDGE_UNHEARD_MAX of them may lie beyond the anchor; (None, []) when no anchor is that close to the edge.
    Bare «..» or «،» tokens are never heard and are not counted."""
    said = [t for t in tokens if any(ch.isalnum() for ch in t.get("txt", ""))]
    seq = said[::-1] if last else said
    for i, t in enumerate(seq[:EDGE_UNHEARD_MAX + 1]):
        if t.get("t_src") == "anchor":
            return t, (seq[:i][::-1] if last else seq[:i])
    return None, []


def _own_words(gap: list, after: list, before: list) -> tuple[int, int]:
    """gap[i:j] once the words heard as the line's own unanchored edge words are taken off its ends: `after` (the
    end of the line before, matched from the start of the gap) and `before` (the start of the next line).
    (0, 0), nothing to leave out, unless every one of those edge words was found: a number («22 - 24») is said as
    several words that match none of its tokens, and those words are the text's own (التسامح p2, 2026-12-12)."""
    i, j = 0, len(gap)
    for t in after:
        if i < j and page_boundary.same(gap[i]["text"], t.get("say") or t["txt"]):
            i += 1
    for t in reversed(before):
        if j > i and page_boundary.same(gap[j - 1]["text"], t.get("say") or t["txt"]):
            j -= 1
    return (i, j) if i == len(after) and len(gap) - j == len(before) else (0, 0)


def _unscripted(words: list, after: float, before: float) -> list:
    """Words Whisper heard between two anchored words of the text (by their middle): words the text does not have."""
    return [w for w in words if after <= (w["b"] + w["e"]) / 2 < before]


def cut_take(pcm: bytes, words: list, lines: list[Line]) -> list[str]:
    """Time the take, cut it into its lines (filling line.pcm / tokens' t / words / report).
    Returns problems that make the take untrustworthy (a line nobody heard).

    Speech between two lines (or before the first, after the last) that is no word of the text is left out of
    both lines: with a style prompt that does not say "only the text", the model made up the quote after a line
    ending «وَقَالَتْ:» (التسامح 2026-12-12: «لقد أخطأت لكنها لا تريد أن تندم»). Only when the text words on
    both sides were heard (anchored), and at least UNSCRIPTED_MIN_WORDS were heard in between; the cuts go in the
    pauses around it. What was left out is in line.report["unscripted_before"] / ["unscripted_after"]."""
    x = np.frombuffer(pcm, np.int16)
    duration = len(x) * 1000 // SAMPLE_RATE
    tokens = [t for line in lines for t in line.tokens]
    for t in tokens:
        t.pop("t", None), t.pop("t_src", None)
    _, report = bind(tokens, words, duration)
    if any("t" not in t for t in tokens):  # nothing anchored at all: share the take out by letters
        return ["no word of the take was recognised"]
    rms = _rms_frames(x.astype(np.float32) / 32768)
    half = CUT_SEARCH_MS // 2

    def pause_before(b0: int, e0: int, lo: float) -> int:
        """The pause where the word heard at [b0, e0] begins: Whisper puts the silence before a word into that
        word, so the search runs from lo into the first half of the word."""
        return _quietest(rms, lo, max(lo, b0 + max(half, (e0 - b0) // 2)))

    def span(t: dict) -> dict:
        return {"b": t["t"][0], "e": t["t"][1]}

    starts, ends, before, after = [0], [], {}, {}
    first, unheard = _anchored_edge(lines[0].tokens, last=False)
    gap = _unscripted(words, 0, first["t"][0]) if first else []
    i, j = _own_words(gap, [], unheard)
    if j - i >= UNSCRIPTED_MIN_WORDS:
        nxt_word = gap[j] if j < len(gap) else span(first)
        starts[0] = pause_before(nxt_word["b"], nxt_word["e"], max(0, gap[j - 1]["e"] - half))
        before[0] = " ".join(w["text"] for w in gap[i:j])
    for k, (prev, nxt) in enumerate(zip(lines, lines[1:])):
        end_prev = max(t["t"][1] for t in prev.tokens)
        start_next = min(t["t"][0] for t in nxt.tokens)
        (a, a_unheard), (b, b_unheard) = _anchored_edge(prev.tokens, last=True), _anchored_edge(nxt.tokens, last=False)
        gap = _unscripted(words, a["t"][1], b["t"][0]) if a and b else []
        i, j = _own_words(gap, a_unheard, b_unheard)
        if j - i >= UNSCRIPTED_MIN_WORDS:
            prev_word = gap[i - 1] if i else span(a)
            nxt_word = gap[j] if j < len(gap) else span(b)
            end = pause_before(gap[i]["b"], gap[i]["e"], max(starts[-1], prev_word["e"] - half))
            start = pause_before(nxt_word["b"], nxt_word["e"], max(end, gap[j - 1]["e"] - half))
            ends.append(end)
            starts.append(max(end, start))
            before[k + 1] = " ".join(w["text"] for w in gap[i:j])  # reported once: on the line it came before
            continue
        # the pause between the lines; a pause between two words of a line is as quiet, so the
        # search only widens (by CUT_SEARCH_MS) when the timings leave no gap at all
        if start_next > end_prev:
            lo, hi = end_prev, start_next
        else:
            lo, hi = start_next - half, end_prev + half
        cut = max(starts[-1], _quietest(rms, max(lo, starts[-1]), hi))
        ends.append(cut)
        starts.append(cut)
    last, unheard = _anchored_edge(lines[-1].tokens, last=True)
    gap = _unscripted(words, last["t"][1], duration + 1) if last else []
    i, j = _own_words(gap, unheard, [])
    if j - i >= UNSCRIPTED_MIN_WORDS:
        prev_word = gap[i - 1] if i else span(last)
        ends.append(pause_before(gap[i]["b"], gap[i]["e"], max(starts[-1], prev_word["e"] - half)))
        after[len(lines) - 1] = " ".join(w["text"] for w in gap[i:j])
    else:
        ends.append(duration)

    problems = []
    for k, (line, a, b) in enumerate(zip(lines, starts, ends)):
        s, e = _trim(x.astype(np.float32) / 32768, a, b)
        line.pcm = x[s * SAMPLE_RATE // 1000:e * SAMPLE_RATE // 1000].tobytes()
        length = e - s
        for t in line.tokens:
            b0, e0 = (min(max(0, v - s), length) for v in t["t"])
            t["t"] = [int(b0), int(max(b0, e0))]
        # a word belongs to the line its END is in (the cuts are in the pauses): Whisper starts a word where the
        # pause before it starts, so by its start the first word of a line, or a word left out, went to the line before
        line.words = [{**w, "b": w["b"] - s, "e": w["e"] - s} for w in words if (a == 0 or a < w["e"]) and w["e"] <= b]
        anchored = sum(t.get("t_src") == "anchor" for t in line.tokens)
        line.report = {"tokens": len(line.tokens), "anchored": anchored,
                       "interpolated": len(line.tokens) - anchored, "heard_words": len(line.words),
                       **({"unscripted_before": before[k]} if k in before else {}),
                       **({"unscripted_after": after[k]} if k in after else {})}
        if len(line.tokens) >= 3 and anchored == 0:
            problems.append(f"p{line.page} [{line.first}, {line.last}] not heard in the take")
    return problems


GOOD_SEEDS = Path(__file__).resolve().parents[2] / "work" / "tts_good_seeds.json"


def _good_seeds() -> dict:
    """Seeds that gave audio for a voice + prompt whose first seed came back empty (any book).

    Gemini answered nothing for the narrator's first seed in every book tried (2026-12-08); the next
    seed always worked. Trying it first saves a wasted request per take. Same voice and style either way.
    """
    if GOOD_SEEDS and GOOD_SEEDS.exists():
        return json.loads(GOOD_SEEDS.read_text(encoding="utf-8"))
    return {}


def _remember_seed(voice_key: str, s: int) -> None:
    if GOOD_SEEDS:
        GOOD_SEEDS.write_text(json.dumps({**_good_seeds(), voice_key: s}, indent=1), encoding="utf-8")


def _complete_wav(path: Path) -> bool:
    """A take written to the end (its header and data agree); a half-written file is recorded again."""
    try:
        with wave.open(str(path)) as w:
            return w.getnframes() > 0 and path.stat().st_size >= 44 + 2 * w.getnframes()
    except (wave.Error, EOFError):
        return False


def record_take(client, name: str, role: dict, lines: list[Line], cache: Path, take_id: str,
                ref_f0: float | None = None, profile: bool | None = None) -> dict:
    """Record one take for these lines (or reuse a saved one) and cut it. Returns the take's report.

    ref_f0: the pitch this character has in the series' reference book. Gemini builds the voice anew
    for every request, so the same voice name and style come out higher or lower from book to book
    (the boy of التسامح at 222 Hz, of الأمانة at 245). A take further than MATCH_ST from it is
    recorded again with another seed (same voice, same style), at most MATCH_TRIES times in all,
    and the closest take is kept."""
    text = LINE_BREAK.join(line.text for line in lines)
    prompt = take_prompt(role)
    seed = role_seed(name, role)
    # retries keep the voice and the style; only the sampling seed moves. The last resort drops the
    # seed (the model's default sampling), still the same voice, and the take says so.
    seeds = [seed + 1000 * a for a in range(MATCH_TRIES if ref_f0 else MAX_ATTEMPTS)] + [None]
    if role.get("fixed_seed"):  # الأمانة's own seed and nothing else: a failed take is split, never re-seeded
        seeds = [seed]
    voice_key = hashlib.sha1(json.dumps([role["voice"], prompt, role.get("temperature")],
                                        ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    known = _good_seeds().get(voice_key)
    if known is not None and known in seeds:  # this voice came back empty on the first seed before: start where it worked
        seeds.remove(known)
        seeds.insert(0, known)
    if MAX_PAID is not None:  # a capped run: no seedless fallback beyond the cap
        seeds = [s for s in seeds if s is not None]
    rng = (REF_RANGE or {}).get(name)
    v2 = V2 is not None and name in V2["roles"] if profile is None else bool(profile and V2)
    by_identity = IDENTITY is not None and (name in IDENTITY_ROLES if profile is None else bool(profile))

    # attempts already made for this exact take (any earlier run) count toward the cap
    def _key(s):
        if v2:  # V2: model + profile version + normalised text in the key: an old configuration is never reused
            from pipeline import narrator_profile
            return narrator_profile.cache_key(V2["model"], role["voice"], prompt, text, s, role.get("temperature"),
                                              V2["version"])
        return hashlib.sha1(json.dumps([role["voice"], prompt, text, s, role.get("temperature")],
                                       ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    # a seed already recorded for this take goes first: a re-cut reuses it instead of paying for another seed
    # (الغيرة narrator-3, 2026-12-13: kept at the first seed while the remembered good seed was tried first)
    seeds.sort(key=lambda s: not (cache / f"{take_id}-{_key(s)}.wav").exists())
    paid = sum((cache / f"{take_id}-{_key(s)}.wav").exists() for s in seeds) if MAX_PAID is not None else 0
    problems: list[str] = []
    cut = None  # (pcm, wav, problems, fallback) of the last take that was cut into its lines
    found = []  # every take that could be cut: (problems, off_st, pcm, wav, words, fallback)
    for s in seeds:
        key = _key(s)
        wav, meta = cache / f"{take_id}-{key}.wav", cache / f"{take_id}-{key}.json"
        if wav.exists() and meta.exists():
            with wave.open(str(wav)) as w:
                pcm = w.readframes(w.getnframes())
            words = json.loads(meta.read_text(encoding="utf-8"))["words"]
        elif wav.exists() and _complete_wav(wav):  # paid for, stopped before timing: time it (free, local)
            with wave.open(str(wav)) as w:
                pcm = w.readframes(w.getnframes())
            words = align_words(wav)
            meta.write_text(json.dumps({"role": name, "voice": role["voice"], "seed": s,
                                        "lines": [[ln.page, ln.first, ln.last] for ln in lines], "words": words},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        else:
            if MAX_PAID is not None and paid >= MAX_PAID:
                continue  # cached tries are still looked at, but no more paid requests for this take
            if BUDGET is not None:
                BUDGET.before_request(len(text))
            paid += 1
            try:
                extra = {"model": V2["model"]} if v2 else {}
                pcm, _ = synthesize(client, text, role["voice"], prompt, seed=s, temperature=role.get("temperature"),
                                    **extra)
            except NoAudioReturned as e:
                # an empty answer is not a take (and costs next to nothing): it does not use up one of the
                # max_paid_tries, so a capped take still gets its real second try (الثقة / الذكاء narrator-1
                # 2026-12-12: the 2nd seed came back empty and the 3.0 st take was kept untried)
                paid -= 1
                problems = [f"no audio (seed {s}): {e}"]
                print(f"  WARNING take {take_id}: no audio with seed {s}; trying again, same voice", flush=True)
                continue
            cache.mkdir(parents=True, exist_ok=True)
            _write_wav(wav, pcm)
            words = align_words(wav)
            meta.write_text(json.dumps({"role": name, "voice": role["voice"], "seed": s,
                                        "lines": [[ln.page, ln.first, ln.last] for ln in lines], "words": words},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        n_tokens = sum(len(ln.tokens) for ln in lines)
        if len(words) > 2 * n_tokens + 4:
            problems = [f"heard {len(words)} words for {n_tokens}: the instructions were read aloud"]
            continue
        problems = cut_take(pcm, words, lines)
        if problems and problems[0].startswith("no word"):
            continue
        cut = (pcm, wav, problems, "no seed (model default sampling), same voice and style" if s is None else None)
        if s is not None and s != seed and not found:
            _remember_seed(voice_key, s)
        f0 = voice_check.median_f0(pcm, SAMPLE_RATE)
        ident = None
        if by_identity:  # V2: speaker identity decides; pitch is only reported
            from pipeline import speaker_id
            ident = speaker_id.judge_pcm(pcm, SAMPLE_RATE, IDENTITY, words=len(words))
            # a failing take is ranked by its worst margin (whole take or any drift window): a take with one
            # strongly drifted window is not kept over a steadier one (الذكاء narrator-v2-1, 2026-12-12)
            miss = [IDENTITY.threshold - ident["score"] if IDENTITY.threshold and ident["score"] is not None else 0.0,
                    IDENTITY.window_threshold - ident["window_min"]
                    if IDENTITY.window_threshold and ident.get("window_min") is not None else 0.0,
                    ident.get("accept_off", 0.0)]
            off = 0.0 if ident["ok"] else MATCH_ST + 1.0 + max(0.0, *miss)
            found.append((bool(problems), off, pcm, wav, words, cut[3], list(problems), ident))
            print(f"  take {take_id}: identity {ident['score']} (window min {ident.get('window_min')}), "
                  f"{f0 or 0:.0f} Hz, {ident.get('rate_wps')} w/s"
                  + ("" if ident["ok"] else f", FAILS ({ident.get('note') or 'below the calibrated threshold'})"),
                  flush=True)
            if not problems and ident["ok"]:
                break
            continue
        if rng and f0:  # inside the reference book's own range counts as the same voice
            # outside the range never passes (MATCH_ST + distance), the closest is kept if none is inside
            off = 0.0 if rng[0] <= f0 <= rng[1] else MATCH_ST + min(abs(voice_check.semitones(f0, b)) for b in rng)
        else:
            off = abs(voice_check.semitones(f0, ref_f0)) if ref_f0 and f0 else 0.0
        found.append((bool(problems), off, pcm, wav, words, cut[3], list(problems), None))
        if ref_f0 and f0:
            print(f"  take {take_id}: {f0:.0f} Hz, {voice_check.semitones(f0, ref_f0):+.1f} st from the reference"
                  f" {ref_f0:.0f} Hz" + ("" if off <= MATCH_ST else ", another seed"), flush=True)
        if not problems and off <= MATCH_ST:
            break
    if cut is None:
        raise NoAudioReturned(f"take {take_id} ({role['voice']}): {problems[0] if problems else 'no audio'}")
    best = min(found, key=lambda c: (c[0], c[1]))
    if best[3] != cut[1]:  # the closest take was not the last one tried: cut it into the lines again
        cut_take(best[2], best[4], lines)
    _, off, pcm, wav, _, fallback, problems, ident = best
    if ident is not None and not ident["ok"]:
        problems = problems + [f"identity: best of {len(found)} takes scores {ident['score']} "
                               f"(window min {ident.get('window_min')}) {ident.get('note') or 'below the calibrated threshold'}"
                               f": FLAGGED"]
    elif ref_f0 and off > MATCH_ST and ident is None:
        problems = problems + [f"closest of {len(found)} takes is {off:.1f} st from the reference voice"]
    if fallback:
        print(f"  WARNING take {take_id}: recorded with the fallback ({fallback}); listen to it", flush=True)
    return {"take": take_id, "file": wav.name, "role": name, "voice": role["voice"], "lines": len(lines),
            "seconds": round(len(pcm) / 2 / SAMPLE_RATE, 1), "f0_hz": voice_check.median_f0(pcm, SAMPLE_RATE),
            "fallback": fallback, "problems": problems + ([f"fallback: {fallback}"] if fallback else []),
            **({"identity": {k: v for k, v in ident.items() if k != "windows"}} if ident else {})}


# ---------- the book ----------

def plan(work_dir: Path, cast: dict, pages: set[int] | None = None) -> tuple[dict, dict[str, list[Line]]]:
    records, by_role = {}, {}
    for path in sorted(work_dir.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        if not rec.get("tokens") or (pages and rec["page"] not in pages):
            continue
        records[path] = rec
        for first, last, role in stretches(len(rec["tokens"]), cast["lines"].get(str(rec["page"]), [])):
            if role not in cast["roles"]:
                raise ValueError(f"page {rec['page']}: role {role!r} is not in cast.json roles")
            by_role.setdefault(role, []).append(Line(rec["page"], first, last, role, rec["tokens"][first:last]))
    return records, by_role


def reference_pitch(work_dir: Path, cast: dict) -> dict[str, float]:
    """role -> pitch (Hz) in the series' reference book, named by cast.json "voice_reference" (a path
    relative to the book, e.g. "../الأمانة"). The median over a role's takes there. {} when unset."""
    # the narrator's own pitch (cast.json "narrator_pitch_hz"): one narrator take of a book came out ~4 st
    # higher than the others (الشجاعة p5-7, الأمانة p19-23, 2026-12-13: the user heard the voice change). A
    # narrator take further than MATCH_ST from it is recorded again with another seed, like a character's
    out = {NARRATOR: float(cast["narrator_pitch_hz"])} if cast.get("narrator_pitch_hz") else {}
    ref = cast.get("voice_reference")
    if not ref:
        return out
    takes = json.loads((work_dir / ref / "takes" / "takes.json").read_text(encoding="utf-8"))
    only = cast.get("voice_reference_roles")  # optional: match only these roles (others keep their takes)
    by_role: dict[str, list[float]] = {}
    for t in takes:
        if t.get("f0_hz") and (not only or t["role"] in only):
            by_role.setdefault(t["role"], []).append(t["f0_hz"])
    return {**{r: float(np.median(v)) for r, v in by_role.items() if r != NARRATOR}, **out}


def _worst_margin(info: dict) -> float:
    """How far a V2 take is from passing (0 = passes): the identity, drift-window and pace/pitch margins."""
    ident = info.get("identity")
    if not ident or ident.get("ok"):
        return 0.0
    return max(0.0, IDENTITY.threshold - ident["score"] if IDENTITY.threshold and ident.get("score") is not None
               else 0.0,
               IDENTITY.window_threshold - ident["window_min"]
               if IDENTITY.window_threshold and ident.get("window_min") is not None else 0.0,
               ident.get("accept_off", 0.0)) or 1e-6


SENTENCE_END = (".", "!", "?", "؟", "…")


def _sentence_halves(line: Line) -> tuple[Line, Line] | None:
    """The line cut in two at the sentence end nearest its middle, or None (one sentence only)."""
    ends = [k + 1 for k, t in enumerate(line.tokens[:-1]) if t["txt"].rstrip("»\"')").endswith(SENTENCE_END)]
    if not ends:
        return None
    size = np.cumsum([len(t["txt"]) + 1 for t in line.tokens])
    at = min(ends, key=lambda k: abs(size[k - 1] - size[-1] / 2))
    return (Line(line.page, line.first, line.first + at, line.role, line.tokens[:at]),
            Line(line.page, line.first + at, line.last, line.role, line.tokens[at:]))


def _join_into(line: Line, subs: list[Line]) -> None:
    """The line's audio, words, times and report from its parts, recorded apart, with a pause between them.
    The parts' tokens are the line's own token dicts: their times are moved on to where the part now starts."""
    pause = b"\0\0" * (SAMPLE_RATE * PAUSE_MS // 1000)
    pcm, words, offset = [], [], 0
    report = {"tokens": 0, "anchored": 0, "interpolated": 0, "heard_words": 0}
    for k, sub in enumerate(subs):
        if k:
            pcm.append(pause)
            offset += PAUSE_MS
        for t in sub.tokens:
            t["t"] = [t["t"][0] + offset, t["t"][1] + offset]
        words += [{**w, "b": w["b"] + offset, "e": w["e"] + offset} for w in sub.words]
        for f in report:
            report[f] += sub.report[f]
        pcm.append(sub.pcm)
        offset += len(sub.pcm) * 1000 // (2 * SAMPLE_RATE)
    for where, sub in (("before", subs[0]), ("after", subs[-1])):
        if sub.report.get(f"unscripted_{where}"):
            report[f"unscripted_{where}"] = sub.report[f"unscripted_{where}"]
    line.pcm, line.words, line.report = b"".join(pcm), words, report


def _take_or_halves(client, name: str, role: dict, lines: list[Line], cache: Path, tid: str,
                    ref_f0: float | None, depth: int = 0) -> list[tuple]:
    """One take, or, when Gemini gives no audio for its text (every seed empty: الغيرة narrator-3, 2026-12-13) or
    refuses it (400 INVALID_ARGUMENT: الشجاعة narrator-5), its lines in two shorter takes (same voice, prompt,
    seeds), down to one line. Returns (info, lines, take id) in reading order. Each part is cached as any take."""
    # a take already found unrecordable is split straight away on a later run (a free re-cut asks nothing)
    mark = cache / f"{tid}.split.json"
    text_key = hashlib.sha1(json.dumps([role["voice"], take_prompt(role), LINE_BREAK.join(ln.text for ln in lines)],
                                       ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    known = mark.exists() and json.loads(mark.read_text(encoding="utf-8")).get("text") == text_key
    if not known:
        try:
            return [(record_take(client, name, role, lines, cache, tid, ref_f0), lines, tid)]
        except Exception as e:  # noqa: BLE001
            refused = type(e).__module__.startswith("google") and "INVALID_ARGUMENT" in str(e)
            one = len(lines) == 1 and _sentence_halves(lines[0]) is not None
            if not (isinstance(e, NoAudioReturned) or refused) or not (one or (len(lines) >= 2 and depth < 4)):
                raise
            why = "no audio" if isinstance(e, NoAudioReturned) else "refused (400)"
            cache.mkdir(parents=True, exist_ok=True)
            mark.write_text(json.dumps({"text": text_key, "why": why}), encoding="utf-8")
            what = "line in two takes at a sentence end" if len(lines) == 1 else f"{len(lines)} lines as two shorter takes"
            print(f"  take {tid}: {why}; recording its {what} (same voice)", flush=True)
    if len(lines) == 1:  # one line, refused whole (الشجاعة p25, 2026-12-13): its sentences in two takes, joined again
        line, parts = lines[0], []
        for k, sub in enumerate(_sentence_halves(line)):
            parts += _take_or_halves(client, name, role, [sub], cache, f"{tid}{'ab'[k]}", ref_f0, depth + 1)
        _join_into(line, [ln for _, part, _ in parts for ln in part])
        return [(info, [line] if k == 0 else [], t) for k, (info, _, t) in enumerate(parts)]
    sizes = np.cumsum([len(ln.text) + len(LINE_BREAK) for ln in lines])
    at = int(np.argmin(np.abs(sizes[:-1] - sizes[-1] / 2))) + 1
    return [part for k, half in enumerate((lines[:at], lines[at:]))
            for part in _take_or_halves(client, name, role, half, cache, f"{tid}{'ab'[k]}", ref_f0, depth + 1)]


def _v2_take_or_halves(client, role: dict, lines: list[Line], cache: Path, tid: str) -> list[tuple]:
    """One V2 narrator take at the profile's fixed seed. If it fails the check, its lines are recorded again as
    two shorter takes (same seed, same prompt: a different text is a different rendition), and each half keeps
    whichever is closer to passing: the half take or its part of the first take. Returns (info, lines, take id)
    in the order to lay them over the book. Every recording is cached, so re-cutting one costs nothing."""
    try:
        info = record_take(client, NARRATOR, role, lines, cache, tid, profile=True)
    except NoAudioReturned:
        # the fixed seed came back empty for this text (الذكاء narrator-v2-1, 2026-12-12): with one seed only,
        # the halves are the way to a recording; lines no half covers keep the approved V1 narrator
        if len(lines) < 2:
            raise
        print(f"  take {tid}: no audio at the fixed seed; splitting it in two (same seed)", flush=True)
        info = None
    if info is not None and (not _worst_margin(info) or len(lines) < 2):
        return [(info, lines, tid)]
    sizes = [len(ln.text) + len(LINE_BREAK) for ln in lines]
    cum = np.cumsum(sizes)
    at = int(np.argmin(np.abs(cum[:-1] - cum[-1] / 2))) + 1  # the line boundary nearest the middle; lines stay whole
    halves = [lines[:at], lines[at:]]
    tried = []
    for k, half in enumerate(halves):
        try:
            h = record_take(client, NARRATOR, role, half, cache, f"{tid}{'abcdefgh'[k]}", profile=True)
        except Exception as e:  # noqa: BLE001  budget / API refusal / no audio: this half keeps the first take
            if not (isinstance(e, (BudgetExceeded, NoAudioReturned)) or type(e).__module__.startswith("google")):
                raise
            print(f"  take {tid}{'abcdefgh'[k]}: not recorded ({type(e).__name__}); keeps {tid}", flush=True)
            h = None
        tried.append((half, h))
    if info is None:  # nothing to fall back on but V1: keep every half that was recorded
        good = [(h, half, h["take"]) for half, h in tried if h is not None]
        if not good:
            raise NoAudioReturned(f"take {tid}: no audio at the fixed seed, nor for either half")
        out = []
        for h, half, t in good:
            h = record_take(client, NARRATOR, role, half, cache, t, profile=True)  # cached: re-cut in order
            out.append((h, half, t))
        missing = [ln for half, h in tried if h is None for ln in half]
        if missing:
            print(f"  take {tid}: {len(missing)} lines keep the V1 narrator (their half came back empty)", flush=True)
        return out
    better = [(half, h) for half, h in tried if h is not None and _worst_margin(h) < _worst_margin(info)]
    out = []
    if len(better) < len(tried):  # some lines stay on the first take: cut it again (cached), then the halves
        info = record_take(client, NARRATOR, role, lines, cache, tid, profile=True)
        kept = [ln for half, h in tried if (half, h) not in better for ln in half]
        info = {**info, "lines": len(kept), "problems": info["problems"] + [
            f"split in two at the same seed; {len(better)} of {len(tried)} halves did better"]}
        out.append((info, kept, tid))
    for half, h in better:
        h = record_take(client, NARRATOR, role, half, cache, h["take"], profile=True)  # cached: re-cut last
        out.append((h, half, h["take"]))
    return out


def voice_book(client, work_dir: Path, pages: set[int] | None = None) -> dict:
    cast = json.loads((work_dir / "cast.json").read_text(encoding="utf-8"))
    global MAX_PAID, REF_RANGE, V2, IDENTITY, IDENTITY_ROLES
    MAX_PAID, REF_RANGE = cast.get("max_paid_tries"), cast.get("voice_reference_range")
    prof, idc = cast.get("narrator_profile"), cast.get("identity_check")
    V2 = {"model": prof["model"], "version": prof["version"], "roles": {NARRATOR}} if prof else None
    # selective regeneration (narrator_profile "pages"): the V1 narrator takes stay as they were (same split,
    # same cache keys: reused, free); the narrator lines on these pages get V2 takes of their own, laid over them
    v2_pages = set(prof.get("pages") or []) if prof else set()
    if v2_pages:
        V2["roles"] = set()
    if idc:
        from pipeline import speaker_id
        IDENTITY = speaker_id.Reference.load(Path(__file__).resolve().parents[2] / idc["reference"])
        IDENTITY_ROLES = set() if v2_pages else set(idc.get("roles", [NARRATOR]))
    else:
        IDENTITY, IDENTITY_ROLES = None, set()
    take_chars = {NARRATOR: None if v2_pages else cast.get("narrator_take_max_chars")}
    records, by_role = plan(work_dir, cast, pages)
    ref_f0 = reference_pitch(work_dir, cast)
    takes, split_ids = [], {}
    for name in sorted(by_role, key=lambda r: (r == NARRATOR, r)):  # characters first: they matter most
        role = cast["roles"][name]
        for i, lines in enumerate(split_into_takes(by_role[name], take_chars.get(name)), 1):
            for info, part, tid in _take_or_halves(client, name, role, lines, work_dir / "takes", f"{name}-{i}",
                                                   ref_f0.get(name)):
                takes.append(info)
                split_ids.update({(ln.page, ln.first): tid for ln in part})
                print(f"  take {info['take']:14} {info['voice']:12} {info['lines']:>3} lines  {info['seconds']:>6.1f}s"
                      + (f"  CHECK: {'; '.join(info['problems'])}" if info["problems"] else ""), flush=True)

    line_at = {(ln.page, ln.first): (ln, f"{ln.role}-{i}") for name in by_role
               for i, take in enumerate(split_into_takes(by_role[name], take_chars.get(name)), 1) for ln in take}
    line_at = {k: (ln, split_ids.get(k, t)) for k, (ln, t) in line_at.items()}
    if v2_pages:  # after the V1 narrator takes: the V2 cut is the last to time these lines' tokens
        redo = [Line(ln.page, ln.first, ln.last, ln.role, ln.tokens) for ln in by_role.get(NARRATOR, [])
                if ln.page in v2_pages]
        for i, lines in enumerate(split_into_takes(redo, cast.get("narrator_take_max_chars")), 1):
            try:
                if prof["role"].get("fixed_seed"):  # a failed take is split in two, never re-seeded
                    for info, part, tid in _v2_take_or_halves(client, prof["role"], lines, work_dir / "takes",
                                                              f"narrator-v2-{i}"):
                        takes.append(info)
                        print(f"  take {info['take']:14} {info['voice']:12} {info['lines']:>3} lines  "
                              f"{info['seconds']:>6.1f}s" + (f"  CHECK: {'; '.join(info['problems'])}"
                                                             if info["problems"] else ""), flush=True)
                        line_at.update({(ln.page, ln.first): (ln, tid) for ln in part})
                    continue
                info = record_take(client, NARRATOR, prof["role"], lines, work_dir / "takes", f"narrator-v2-{i}",
                                   profile=True)
            except Exception as e:  # noqa: BLE001
                # budget / request limit, an API refusal, no audio: these lines keep their approved V1 narrator
                # take (already cut above, from the cache) and the take is flagged; the book is still complete
                if not (isinstance(e, (BudgetExceeded, NoAudioReturned)) or type(e).__module__.startswith("google")):
                    raise
                why = f"not recorded ({type(e).__name__}: {str(e)[:120]}); pages " \
                      f"{sorted({ln.page for ln in lines})} keep the V1 narrator: FLAGGED"
                takes.append({"take": f"narrator-v2-{i}", "file": None, "role": NARRATOR, "voice": prof["role"]["voice"],
                              "lines": len(lines), "seconds": 0.0, "f0_hz": None, "fallback": None,
                              "problems": [why]})
                print(f"  take narrator-v2-{i:<4} CHECK: {why}", flush=True)
                continue
            takes.append(info)
            print(f"  take {info['take']:14} {info['voice']:12} {info['lines']:>3} lines  {info['seconds']:>6.1f}s"
                  + (f"  CHECK: {'; '.join(info['problems'])}" if info["problems"] else ""), flush=True)
            line_at.update({(ln.page, ln.first): (ln, f"narrator-v2-{i}") for ln in lines})
    # a line re-recorded on its own (approved by the user, e.g. a word clipped in the character's take):
    # cast.json "line_overrides" {"<page>:<first>": {"file": "<take>.wav"}}. The character's take is unchanged
    # (and stays cached); only this line's audio and times come from the override recording.
    for key, ov in (cast.get("line_overrides") or {}).items():
        pg, first = (int(v) for v in key.split(":"))
        line, _ = line_at[(pg, first)]
        wav = work_dir / "takes" / ov["file"]
        with wave.open(str(wav)) as w:
            pcm = w.readframes(w.getnframes())
        words = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))["words"]
        problems = cut_take(pcm, words, [line])
        if problems:
            raise RuntimeError(f"line override {key}: {problems}")
        line_at[(pg, first)] = (line, ov["file"].rsplit("-", 1)[0])
    pause = b"\0\0" * (SAMPLE_RATE * PAUSE_MS // 1000)
    audio_dir = work_dir / "audio"
    audio_dir.mkdir(exist_ok=True)
    for path, rec in records.items():
        parts = stretches(len(rec["tokens"]), cast["lines"].get(str(rec["page"]), []))
        audio, heard, offset, checks, dropped = [], [], 0, [], []
        total = {"hume_timestamps": 0, "hume_dropped_invalid": 0, "tokens": 0, "anchored": 0,
                 "interpolated": 0, "untimed": 0}
        for k, (first, last, role) in enumerate(parts):
            line, take_id = line_at[(rec["page"], first)]
            for where in ("before", "after"):  # speech the take had around this line that is not in the text
                if line.report.get(f"unscripted_{where}"):
                    dropped.append({"take": take_id, "line": [first, last], "where": where,
                                    "heard": line.report[f"unscripted_{where}"]})
            for t in line.tokens:
                t["t"] = [t["t"][0] + offset, t["t"][1] + offset]
            heard += [{**w, "b": w["b"] + offset, "e": w["e"] + offset} for w in line.words]
            total["hume_timestamps"] += line.report["heard_words"]
            for f in ("tokens", "anchored", "interpolated"):
                total[f] += line.report[f]
            f0 = voice_check.median_f0(line.pcm, SAMPLE_RATE)
            checks.append({"first": first, "last": last, "role": role, "take": take_id,
                           "f0_hz": None if f0 is None else round(f0, 1), "tries": 1, "ok": line.report["anchored"] > 0 or line.report["tokens"] < 3})
            audio.append(line.pcm)
            offset += len(line.pcm) * 1000 // (2 * SAMPLE_RATE)
            if k < len(parts) - 1:
                audio.append(pause)
                offset += PAUSE_MS
        total["timing_repaired"] = timing_repair.repair(rec["tokens"], offset)["repaired"]
        times = [t["t"] for t in rec["tokens"]]
        total["monotonic"] = all(a[0] <= b[0] for a, b in zip(times, times[1:]))
        wav = audio_dir / f"p{rec['page']:03d}.wav"
        rec.update({"tts": f"gemini:{MODEL}", "voice": "cast", "status": "spoken",
                    "cast": [[a, b, r, cast["roles"][r]["voice"]] for a, b, r in parts],
                    "whisper_words": heard, "align": TAKE_ALIGN, "duration_ms": offset,
                    "audio": f"audio/p{rec['page']:03d}.wav", "bind_report": total,
                    "voice_check": checks, "spoken_sha": digest(rec["tokens"]), "unscripted_left_out": dropped})
        # silence before the first and after the last word of the page (times shift with the lead): a
        # page that ends on its last syllable loses it at the page turn («التسامح» p23, 2026-12-11)
        data = page_boundary.ensure_margins(rec, b"".join(audio), SAMPLE_RATE)
        offset = rec["duration_ms"]
        _write_wav(wav, data)
        write_record(path, rec)
        print(f"  p{rec['page']:03d}  {offset / 1000:>6.2f}s  {len(parts)} parts  "
              f"{total['anchored']:>3} anchored + {total['interpolated']:>3} interp = {total['tokens']:>3}  "
              f"{'mono' if total['monotonic'] else 'NON-MONOTONIC'}", flush=True)
        for d in dropped:  # not in the book, so not on the page (cut_take)
            print(f"  p{rec['page']:03d}  left out, not in the text ({d['where']} words {d['line']}, {d['take']}): "
                  f"«{d['heard']}»", flush=True)
    (work_dir / "takes" / "takes.json").write_text(json.dumps(takes, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"pages": len(records), "takes": len(takes), "check": [t for t in takes if t["problems"]]}


def is_voiced(work_dir: Path) -> bool:
    """Every page with words was voiced by takes, with the words it has now (spoken_sha) and the
    speakers and voices cast.json gives it now. Anything else means the book needs a run."""
    cast = json.loads((work_dir / "cast.json").read_text(encoding="utf-8"))
    pages = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(work_dir.glob("p[0-9][0-9][0-9].json"))]
    pages = [r for r in pages if r.get("tokens")]

    def cast_now(r):
        return [[a, b, role, cast["roles"].get(role, {}).get("voice")]
                for a, b, role in stretches(len(r["tokens"]), cast["lines"].get(str(r["page"]), []))]
    return bool(pages) and all(r.get("status") == "spoken" and r.get("align") == TAKE_ALIGN
                               and r.get("spoken_sha") == digest(r["tokens"]) and r.get("cast") == cast_now(r)
                               for r in pages)


def make_client():
    """Gemini client on v1beta: the TTS model's speech_config is only accepted there."""
    from dotenv import load_dotenv
    from google import genai
    load_dotenv()
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                        http_options=genai.types.HttpOptions(api_version="v1beta"))


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    work_dir = Path(sys.argv[1])
    args = sys.argv[2:]
    pages = {int(a) for a in args[args.index("--pages") + 1:]} if "--pages" in args else None
    client = make_client()
    with usage.recording(work_dir, "tts-gemini-takes"):
        summary = voice_book(client, work_dir, pages)
    print(f"\n{summary['pages']} pages from {summary['takes']} takes"
          + (f"; listen to: {[t['take'] for t in summary['check']]}" if summary["check"] else ""))
    # the reader, as work/audio/run_books.py builds it (same builder, same images)
    from pipeline import build_reader
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "qiyami"))
    from build_readers import embed_images
    embed_images(build_reader.build(work_dir), "pages", 1400)
    return 1 if summary["check"] else 0


if __name__ == "__main__":
    sys.exit(main())
