"""Layers 05-06 for one book via Gemini TTS + forced alignment.

Gemini has no native word timestamps (see tts_gemini.py), so this binds
timings from align_whisper.py instead of from the engine response -- the
only difference from run_speak_hume.py's Hume path. bind() itself is
unchanged and engine-agnostic.

Resumable: a page whose audio already exists is skipped, so a rate limit or
quota ceiling costs at most one page on retry. Pages with zero tokens (e.g. a
genuinely image-only page) are skipped rather than sent to the API.
"""
import json
import os
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv
load_dotenv()
from google import genai

from pipeline import failures, timing, usage
from pipeline.records import write_record
from pipeline.speak import bind
from pipeline.speech_form import digest, spoken
from pipeline.tts_gemini import synthesize, VOICE, MODEL, SAMPLE_RATE
from pipeline.align_whisper import align_words


def do_page(client, path, audio_dir, voice):
    rec = json.loads(path.read_text(encoding="utf-8"))
    wav = audio_dir / f"p{rec['page']:03d}.wav"

    if not rec["tokens"]:
        rec["status"] = "skipped-empty"
        write_record(path, rec)
        print(f"  p{rec['page']:03d}  0 tokens, skipped")
        return
    if wav.exists() and rec.get("status") == "spoken":
        print(f"  p{rec['page']:03d}  already done, skipping")
        return

    text = spoken(rec["tokens"])  # `say` where the printed marks are a typo (speech_form.py)
    with timing.step("tts") as tts_t:
        pcm, duration_ms = synthesize(client, text, voice)

    audio_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)

    with timing.step("align") as align_t:
        words = align_words(wav)
    for t in rec["tokens"]:  # timings of earlier audio would survive wherever the aligner hears nothing
        t.pop("t", None), t.pop("t_src", None)
    tokens, report = bind(rec["tokens"], words, int(duration_ms))

    rec.update({"tokens": tokens, "tts": f"gemini:{MODEL}", "voice": voice,
                "whisper_words": words,   # persisted so re-binding needs no re-transcription
                "align": "forced-whisper-small",
                "duration_ms": int(duration_ms),
                "audio": f"audio/p{rec['page']:03d}.wav",
                "bind_report": report, "status": "spoken", "spoken_sha": digest(tokens)})
    write_record(path, rec)
    print(f"  p{rec['page']:03d}  audio {duration_ms/1000:>6.2f}s  "
          f"whisper {report['hume_timestamps']:>3} words -> {report['anchored']:>3} anchored + "
          f"{report['interpolated']:>3} interp = {report['tokens']:>3}  "
          f"{'mono' if report['monotonic'] else 'NON-MONOTONIC'}  "
          f"tts {timing.fmt(tts_t.seconds):>6}  align {timing.fmt(align_t.seconds):>6}")


def _run(work_dir: Path, voice: str = VOICE):
    """Synthesise every page in work_dir that isn't already spoken.

    No page-range option here on purpose: --pages/PAGES only controls which
    pages get fetched during extraction/OCR. Once pages exist on disk, this
    processes everything not yet spoken, so it also catches up any earlier
    pages left unsynthesised instead of hiding that backlog behind a filter.

    A page that fails is recorded in failures.json and skipped; a quota
    error stops the run (spec 008, see failures.py).
    """
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    audio_dir = work_dir / "audio"
    all_pages = sorted(work_dir.glob("p*.json"))
    print(f"{work_dir.name} — {len(all_pages)} pages, "
          f"{MODEL} voice={voice!r} + faster-whisper alignment\n")
    summary = {"done": 0, "failed": 0, "stopped_on_quota": False}
    for p in all_pages:
        page = int(p.stem[1:])
        try:
            with usage.page(page), timing.page(page):
                do_page(client, p, audio_dir, voice)
        except Exception as e:
            if failures.handle(work_dir, page, "tts", e, f"  {p.name}") == "quota":
                summary["stopped_on_quota"] = True
                break
            summary["failed"] += 1
            continue
        failures.clear(work_dir, page, "tts")
        summary["done"] += 1
    print(f"\n{summary['failed']} failed" if summary["failed"] else "\ndone")
    return summary


def run(work_dir: Path, voice: str = VOICE):
    """Synthesise every unspoken page, recording every paid call to usage.jsonl (spec 025)."""
    with usage.recording(work_dir, "tts-gemini"), timing.stage("tts-gemini"):
        return _run(work_dir, voice)


def main():
    book = os.environ.get("BOOK", "المومياوات ناشيونال جيوجرافيك-lighton")
    voice = os.environ.get("VOICE", VOICE)
    run(Path(f"work/{book}"), voice)


if __name__ == "__main__":
    main()
