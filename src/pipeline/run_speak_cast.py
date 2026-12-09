"""Layers 05-06 for a book read by a cast: a narrator, and a voice for each character.

`cast.json` in the book's directory says who reads what:

    {"roles": {"narrator": {"voice": "Puck", "style": "..."}, "mother": {...}},
     "lines": {"5": [[5, 20, "boy"]]}}

`lines` maps a page to [first token, token after the last, role]; everything else on the page
is the narrator's. Each stretch is one request. Its words are timed on its own audio and then
moved along by where it lands on the page, so a misheard word can't disturb the next speaker.

Resumable the same way as run_speak_gemini.py: a spoken page with audio is skipped. `--force`
voices the pages named on the command line again (after a fix to their text, or a voice check).

The TTS is given each word's spoken form (pipeline/speech_form.py: `say`, else the printed `txt`).

One character, one voice, on every page (2026-12-07). Each stretch is a request of its own, and the
model picks the register afresh each time, so the same voice name drifted by up to 7 semitones from
page to page. Three things hold it:
  - each role is sampled with a fixed seed (cast.json may set `seed` / `temperature` per role);
  - the role's style gets a sentence asking for the same voice in every line, whatever the feeling;
  - the pitch of every stretch is measured (voice_check.py) against the role's reference for the
    book; a stretch more than VOICE_DRIFT_ST semitones off is asked for again, up to VOICE_RETRIES
    times, and the closest take is kept. Every page records what was measured in `voice_check`.
"""
import json
import os
import sys
import tempfile
import wave
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv
load_dotenv()
from google import genai

from pipeline import failures, usage, voice_check
from pipeline.align_whisper import align_words
from pipeline.records import write_record
from pipeline.speak import bind, key
from pipeline.speech_form import digest, spoken
from pipeline.tts_gemini import MODEL, NoAudioReturned, SAMPLE_RATE, synthesize

NARRATOR = "narrator"
PAUSE_MS = 250  # between speakers
MAX_ATTEMPTS = 2
VOICE_DRIFT_ST = 3.0  # semitones from the role's reference before a stretch is asked for again
VOICE_RETRIES = 1     # extra requests per drifting stretch (each one is paid)

STYLE_TAIL = "Speak only the text after the word Text"
SAME_VOICE = ("This is one character in a whole audiobook: keep exactly the same voice in every line, "
              "the same pitch, age, accent, pace and loudness. Let the words carry the feeling; do not "
              "raise or lower your pitch, whisper or shout. ")


def role_prompt(role: dict) -> str:
    """The role's style with the same-voice sentence put before its closing instruction. A style
    without that closing instruction (it is not a cast.json style) is sent as it is."""
    style = role.get("style", "")
    at = style.find(STYLE_TAIL)
    if at < 0 or role.get("same_voice") is False or SAME_VOICE in style:
        return style
    return style[:at] + SAME_VOICE + style[at:]


def role_seed(name: str, role: dict) -> int:
    """A fixed seed per role and voice, so a character is sampled the same way on every page."""
    if "seed" in role:
        return int(role["seed"])
    return zlib.crc32(f"{name}:{role['voice']}".encode("utf-8")) & 0x7FFFFFFF


def stretches(n_tokens: int, lines: list) -> list[tuple[int, int, str]]:
    """The whole page as (first, after last, role): the given lines, with the narrator between."""
    out, at = [], 0
    for first, last, role in sorted(lines):
        if first < at or last > n_tokens or first >= last:
            raise ValueError(f"line [{first}, {last}] of {role!r} doesn't fit {n_tokens} tokens")
        if first > at:
            out.append((at, first, NARRATOR))
        out.append((first, last, role))
        at = last
    if at < n_tokens:
        out.append((at, n_tokens, NARRATOR))
    return out


def _read_instructions_aloud(words: list, tokens: list) -> bool:
    """Far more words than the line has: the model spoke its style instructions too."""
    return len(words) > 2 * len(tokens) + 4


def _time_stretch(tokens: list, words: list, duration_ms: float, offset_ms: int) -> dict:
    """Time one stretch's tokens, in page time. Nothing recognised still shares out its duration."""
    tokens, report = bind(tokens, words, int(duration_ms))
    untimed = [t for t in tokens if "t" not in t]
    if untimed:
        share = duration_ms / sum(max(1, len(key(t["txt"]))) for t in untimed)
        at = 0.0
        for t in untimed:
            step = share * max(1, len(key(t["txt"])))
            t["t"], t["t_src"] = [int(at), int(at + step)], "interpolated"
            at += step
        report["interpolated"] += len(untimed)
    for t in tokens:
        t["t"] = [t["t"][0] + offset_ms, t["t"][1] + offset_ms]
    return report


def _speak(client, tokens: list, role: dict, seed: int | None = None) -> tuple[bytes, float, list]:
    text = spoken(tokens)
    for attempt in range(MAX_ATTEMPTS):
        pcm, duration_ms = synthesize(client, text, role["voice"], role_prompt(role),
                                      seed=None if seed is None else seed + attempt,
                                      temperature=role.get("temperature"))
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stretch.wav"
            _write_wav(wav, pcm)
            words = align_words(wav)
        if not _read_instructions_aloud(words, tokens):
            return pcm, duration_ms, words
    raise NoAudioReturned(f"heard {len(words)} words for a {len(tokens)}-word line")


def _speak_in_voice(client, tokens: list, name: str, role: dict, profile) -> tuple[bytes, float, list, dict]:
    """_speak, then the pitch check: a take too far from the role's reference is asked for again
    (another seed) and the closest one is kept. Returns the take and what was measured."""
    seed = role_seed(name, role)
    ref = profile.reference(name, role) if profile else None
    take = _speak(client, tokens, role, seed)
    f0 = voice_check.median_f0(take[0], SAMPLE_RATE)
    drift = None if f0 is None or ref is None else voice_check.semitones(f0, ref)
    tries = 1
    # a storyteller's pitch moves with the story: only characters are asked again (cast.json may
    # set "check_voice" on a role to change that)
    retries = VOICE_RETRIES if role.get("check_voice", name != NARRATOR) else 0
    while drift is not None and abs(drift) > VOICE_DRIFT_ST and tries <= retries:
        again = _speak(client, tokens, role, seed + 1000 * tries)
        tries += 1
        f0_again = voice_check.median_f0(again[0], SAMPLE_RATE)
        if f0_again is not None and abs(voice_check.semitones(f0_again, ref)) < abs(drift):
            take, f0, drift = again, f0_again, voice_check.semitones(f0_again, ref)
    if profile:
        profile.add(name, role["voice"], f0)
    check = {"role": name, "f0_hz": None if f0 is None else round(f0, 1),
             "ref_hz": None if ref is None else round(ref, 1),
             "drift_st": None if drift is None else round(drift, 2), "tries": tries,
             "ok": drift is None or abs(drift) <= VOICE_DRIFT_ST or not retries}
    return (*take, check)


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)


def do_page(client, path: Path, audio_dir: Path, cast: dict, profile=None, force: bool = False) -> None:
    rec = json.loads(path.read_text(encoding="utf-8"))
    wav = audio_dir / f"p{rec['page']:03d}.wav"

    if not rec["tokens"]:
        rec["status"] = "skipped-empty"
        write_record(path, rec)
        return
    if wav.exists() and rec.get("status") == "spoken" and not force:
        print(f"  p{rec['page']:03d}  already done, skipping")
        return

    # timings from earlier audio (a page voiced again) describe a wav that is about to be replaced: a
    # word the aligner misses would keep its old time instead of being interpolated in the new audio
    for t in rec["tokens"]:
        t.pop("t", None), t.pop("t_src", None)
    pause = b"\0\0" * (SAMPLE_RATE * PAUSE_MS // 1000)
    parts = stretches(len(rec["tokens"]), cast["lines"].get(str(rec["page"]), []))
    audio, heard, offset_ms = [], [], 0
    total = {"hume_timestamps": 0, "hume_dropped_invalid": 0, "tokens": 0,
             "anchored": 0, "interpolated": 0, "untimed": 0}
    checks = []
    for i, (first, last, role) in enumerate(parts):
        tokens = rec["tokens"][first:last]
        pcm, duration_ms, words, check = _speak_in_voice(client, tokens, role, cast["roles"][role], profile)
        checks.append({"first": first, "last": last, **check})
        report = _time_stretch(tokens, words, duration_ms, offset_ms)
        for name in total:
            total[name] += report[name]
        heard += [{**w, "b": w["b"] + offset_ms, "e": w["e"] + offset_ms} for w in words]
        audio.append(pcm)
        offset_ms += int(duration_ms)
        if i < len(parts) - 1:
            audio.append(pause)
            offset_ms += PAUSE_MS

    times = [t["t"] for t in rec["tokens"]]
    total["monotonic"] = all(a[0] <= b[0] for a, b in zip(times, times[1:]))
    audio_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(wav, b"".join(audio))
    rec.update({"tts": f"gemini:{MODEL}", "voice": "cast",
                "cast": [[first, last, role, cast["roles"][role]["voice"]] for first, last, role in parts],
                "whisper_words": heard, "align": "forced-whisper-small", "duration_ms": offset_ms,
                "audio": f"audio/p{rec['page']:03d}.wav", "bind_report": total, "status": "spoken",
                "voice_check": checks, "spoken_sha": digest(rec["tokens"])})
    write_record(path, rec)
    if profile:
        profile.save()
    off = [f"{c['role']} {c['drift_st']:+.1f}st" for c in checks if not c["ok"]]
    print(f"  p{rec['page']:03d}  {offset_ms / 1000:>6.2f}s  {len(parts)} parts  "
          f"{total['anchored']:>3} anchored + {total['interpolated']:>3} interp = {total['tokens']:>3}  "
          f"{'mono' if total['monotonic'] else 'NON-MONOTONIC'}"
          + (f"  VOICE OFF (listen): {', '.join(off)}" if off else ""))


def _run(work_dir: Path, pages: set[int] | None = None, force: bool = False) -> dict:
    cast = json.loads((work_dir / "cast.json").read_text(encoding="utf-8"))
    # the TTS model's speech_config is only accepted on v1beta (work/audio/run_books.py did this by patching)
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                          http_options=genai.types.HttpOptions(api_version="v1beta"))
    profile = voice_check.VoiceProfile(work_dir / "voice_profile.json")
    if not profile.data:  # a book voiced before the check: hold new takes to the voice it already has
        profile.seed_from_book(work_dir, skip=pages if force and pages else set())
    summary = {"done": 0, "failed": 0, "stopped_on_quota": False}
    for p in sorted(work_dir.glob("p*.json")):
        page = int(p.stem[1:])
        if pages and page not in pages:
            continue
        try:
            with usage.page(page):
                do_page(client, p, work_dir / "audio", cast, profile, force=force and bool(pages))
        except Exception as e:
            if failures.handle(work_dir, page, "tts", e, f"  {p.name}") == "quota":
                summary["stopped_on_quota"] = True
                break
            summary["failed"] += 1
            continue
        failures.clear(work_dir, page, "tts")
        summary["done"] += 1
    print(f"\n{summary}")
    return summary


def run(work_dir: Path, pages: set[int] | None = None, force: bool = False) -> dict:
    with usage.recording(work_dir, "tts-gemini"):
        return _run(work_dir, pages, force)


if __name__ == "__main__":
    args = sys.argv[2:]
    force = "--force" in args  # only together with page numbers: never re-voices a whole book
    wanted = {int(a) for a in args if a != "--force"} or None
    if force and not wanted:
        sys.exit("--force needs the page numbers to voice again")
    sys.exit(1 if (lambda s: s["failed"] or s["stopped_on_quota"])(run(Path(sys.argv[1]), wanted, force)) else 0)
