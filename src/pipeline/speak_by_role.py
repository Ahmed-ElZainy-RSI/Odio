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

from pipeline import usage, voice_check  # noqa: E402
from pipeline.records import write_record  # noqa: E402
from pipeline.run_speak_cast import (MAX_ATTEMPTS, NARRATOR, PAUSE_MS, STYLE_TAIL, _write_wav,  # noqa: E402
                                     role_prompt, role_seed, stretches)
from pipeline.speak import bind  # noqa: E402
from pipeline.speech_form import digest, spoken  # noqa: E402
from pipeline.tts_gemini import MODEL, NoAudioReturned, SAMPLE_RATE  # noqa: E402

MAX_TAKE_CHARS = 1500  # ~1.5-2 min of speech per request; every character of a children's book fits
CUT_SEARCH_MS = 300    # look this far around the estimated line boundary for the quietest point
EDGE_PAD_MS = 60       # silence kept at each end of a cut line
FRAME_MS = 10
LINE_BREAK = "\n\n"
TAKE_ALIGN = "forced-whisper-small-take"
MATCH_ST = 1.5         # a take within this of the reference book's pitch for the role is the same voice
MATCH_TRIES = 5        # seeds tried at most to match the reference (each one a paid take)  # the record's align field: voiced by takes
TAKE_HINT = "The text is several separate lines of the same character. Pause for a moment after each line. "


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
    return style if at < 0 else style[:at] + TAKE_HINT + style[at:]


def split_into_takes(lines: list[Line]) -> list[list[Line]]:
    """As few takes as MAX_TAKE_CHARS allows, of even size (no short last take: each take is its own
    rendition of the voice, so a take of one line would be the odd one out)."""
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


def cut_take(pcm: bytes, words: list, lines: list[Line]) -> list[str]:
    """Time the take, cut it into its lines (filling line.pcm / tokens' t / words / report).
    Returns problems that make the take untrustworthy (a line nobody heard)."""
    x = np.frombuffer(pcm, np.int16)
    duration = len(x) * 1000 // SAMPLE_RATE
    tokens = [t for line in lines for t in line.tokens]
    for t in tokens:
        t.pop("t", None), t.pop("t_src", None)
    _, report = bind(tokens, words, duration)
    if any("t" not in t for t in tokens):  # nothing anchored at all: share the take out by letters
        return ["no word of the take was recognised"]
    rms = _rms_frames(x.astype(np.float32) / 32768)
    cuts = [0]
    for prev, nxt in zip(lines, lines[1:]):
        end_prev = max(t["t"][1] for t in prev.tokens)
        start_next = min(t["t"][0] for t in nxt.tokens)
        # the pause between the lines; a pause between two words of a line is as quiet, so the
        # search only widens (by CUT_SEARCH_MS) when the timings leave no gap at all
        if start_next > end_prev:
            lo, hi = end_prev, start_next
        else:
            lo, hi = start_next - CUT_SEARCH_MS // 2, end_prev + CUT_SEARCH_MS // 2
        cuts.append(max(cuts[-1], _quietest(rms, max(lo, cuts[-1]), hi)))
    cuts.append(duration)

    problems = []
    for line, a, b in zip(lines, cuts, cuts[1:]):
        s, e = _trim(x.astype(np.float32) / 32768, a, b)
        line.pcm = x[s * SAMPLE_RATE // 1000:e * SAMPLE_RATE // 1000].tobytes()
        length = e - s
        for t in line.tokens:
            b0, e0 = (min(max(0, v - s), length) for v in t["t"])
            t["t"] = [int(b0), int(max(b0, e0))]
        line.words = [{**w, "b": w["b"] - s, "e": w["e"] - s} for w in words if s <= w["b"] < e]
        anchored = sum(t.get("t_src") == "anchor" for t in line.tokens)
        line.report = {"tokens": len(line.tokens), "anchored": anchored,
                       "interpolated": len(line.tokens) - anchored, "heard_words": len(line.words)}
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
                ref_f0: float | None = None) -> dict:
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
    voice_key = hashlib.sha1(json.dumps([role["voice"], prompt, role.get("temperature")],
                                        ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    known = _good_seeds().get(voice_key)
    if known is not None and known in seeds:  # this voice came back empty on the first seed before: start where it worked
        seeds.remove(known)
        seeds.insert(0, known)
    problems: list[str] = []
    cut = None  # (pcm, wav, problems, fallback) of the last take that was cut into its lines
    found = []  # every take that could be cut: (problems, off_st, pcm, wav, words, fallback)
    for s in seeds:
        key = hashlib.sha1(json.dumps([role["voice"], prompt, text, s, role.get("temperature")],
                                      ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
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
            try:
                pcm, _ = synthesize(client, text, role["voice"], prompt, seed=s, temperature=role.get("temperature"))
            except NoAudioReturned as e:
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
        off = abs(voice_check.semitones(f0, ref_f0)) if ref_f0 and f0 else 0.0
        found.append((bool(problems), off, pcm, wav, words, cut[3], list(problems)))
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
    _, off, pcm, wav, _, fallback, problems = best
    if ref_f0 and off > MATCH_ST:
        problems = problems + [f"closest of {len(found)} takes is {off:.1f} st from the reference voice"]
    if fallback:
        print(f"  WARNING take {take_id}: recorded with the fallback ({fallback}); listen to it", flush=True)
    return {"take": take_id, "file": wav.name, "role": name, "voice": role["voice"], "lines": len(lines),
            "seconds": round(len(pcm) / 2 / SAMPLE_RATE, 1), "f0_hz": voice_check.median_f0(pcm, SAMPLE_RATE),
            "fallback": fallback, "problems": problems + ([f"fallback: {fallback}"] if fallback else [])}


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
    ref = cast.get("voice_reference")
    if not ref:
        return {}
    takes = json.loads((work_dir / ref / "takes" / "takes.json").read_text(encoding="utf-8"))
    by_role: dict[str, list[float]] = {}
    for t in takes:
        if t.get("f0_hz"):
            by_role.setdefault(t["role"], []).append(t["f0_hz"])
    return {r: float(np.median(v)) for r, v in by_role.items()}


def voice_book(client, work_dir: Path, pages: set[int] | None = None) -> dict:
    cast = json.loads((work_dir / "cast.json").read_text(encoding="utf-8"))
    records, by_role = plan(work_dir, cast, pages)
    ref_f0 = reference_pitch(work_dir, cast)
    takes = []
    for name in sorted(by_role, key=lambda r: (r == NARRATOR, r)):  # characters first: they matter most
        role = cast["roles"][name]
        for i, lines in enumerate(split_into_takes(by_role[name]), 1):
            info = record_take(client, name, role, lines, work_dir / "takes", f"{name}-{i}", ref_f0.get(name))
            takes.append(info)
            print(f"  take {info['take']:14} {info['voice']:12} {info['lines']:>3} lines  {info['seconds']:>6.1f}s"
                  + (f"  CHECK: {'; '.join(info['problems'])}" if info["problems"] else ""), flush=True)

    line_at = {(ln.page, ln.first): (ln, f"{ln.role}-{i}") for name in by_role
               for i, take in enumerate(split_into_takes(by_role[name]), 1) for ln in take}
    pause = b"\0\0" * (SAMPLE_RATE * PAUSE_MS // 1000)
    audio_dir = work_dir / "audio"
    audio_dir.mkdir(exist_ok=True)
    for path, rec in records.items():
        parts = stretches(len(rec["tokens"]), cast["lines"].get(str(rec["page"]), []))
        audio, heard, offset, checks = [], [], 0, []
        total = {"hume_timestamps": 0, "hume_dropped_invalid": 0, "tokens": 0, "anchored": 0,
                 "interpolated": 0, "untimed": 0}
        for k, (first, last, role) in enumerate(parts):
            line, take_id = line_at[(rec["page"], first)]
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
        times = [t["t"] for t in rec["tokens"]]
        total["monotonic"] = all(a[0] <= b[0] for a, b in zip(times, times[1:]))
        wav = audio_dir / f"p{rec['page']:03d}.wav"
        _write_wav(wav, b"".join(audio))
        rec.update({"tts": f"gemini:{MODEL}", "voice": "cast", "status": "spoken",
                    "cast": [[a, b, r, cast["roles"][r]["voice"]] for a, b, r in parts],
                    "whisper_words": heard, "align": TAKE_ALIGN, "duration_ms": offset,
                    "audio": f"audio/p{rec['page']:03d}.wav", "bind_report": total,
                    "voice_check": checks, "spoken_sha": digest(rec["tokens"])})
        write_record(path, rec)
        print(f"  p{rec['page']:03d}  {offset / 1000:>6.2f}s  {len(parts)} parts  "
              f"{total['anchored']:>3} anchored + {total['interpolated']:>3} interp = {total['tokens']:>3}  "
              f"{'mono' if total['monotonic'] else 'NON-MONOTONIC'}", flush=True)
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
