"""Voice whole books with a cast, the way الأمانة was voiced (2026-12-07), start to finish:

    python work/audio/run_books.py "result/دار الريادة/كتاب" [...]      (paid: Gemini TTS)
    python work/audio/run_books.py --list books.txt

For each book:
  1. cast.json: written by auto_cast.py (roles copied from the template) unless the book has one;
     an existing cast.json gets the chosen voices of apply_voices.py (mother, boy, boy2).
  2. the table of contents is put in reading order, title -> pages (pipeline/toc.py, free, local).
  3. misprinted words get a spoken form (tools/speech_forms.py, free, local); the page shows the print.
  4. every character is recorded in ONE take for the whole book (src/pipeline/speak_by_role.py),
     so a character has the same voice on every page; the narrator gets as many takes as it needs.
  5. the reader is rebuilt with the same builder, page images and audio embedded (in result/ only).

A book in result/ is voiced in place (its records are backed up first, once); any other source is
copied to work/audio/books/<name>/. Resumable: takes are kept in <book>/takes/, so a run that stops
pays only for the takes it does not have yet, and a book already voiced by takes is skipped.
"""
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(HERE))

import auto_cast  # noqa: E402
import json  # noqa: E402
from apply_voices import update_roles  # noqa: E402
from embed_audio import embed as embed_audio  # noqa: E402
from pipeline import build_reader, failures, run_speak_cast, speak_by_role, usage  # noqa: E402
from pipeline.toc import reading_order  # noqa: E402
from pipeline.records import write_record  # noqa: E402
from pipeline.tts_gemini import SAMPLE_RATE  # noqa: E402

sys.path.insert(0, str(REPO / "tools" / "qiyami"))
from build_readers import embed_images  # noqa: E402

sys.path.insert(0, str(REPO / "tools"))
from speech_forms import annotate_book, speech_form  # noqa: E402

RESULT = REPO / "result"
SILENCE_MS = 1500



def copy_book(src: Path) -> Path:
    dst = HERE / "books" / src.name
    dst.mkdir(parents=True, exist_ok=True)
    for f in list(src.glob("p[0-9]*.json")) + [src / "book.json"]:
        if f.exists() and not (dst / f.name).exists():
            shutil.copy2(f, dst / f.name)
    if (src / "pages").is_dir() and not (dst / "pages").exists():
        shutil.copytree(src / "pages", dst / "pages")
    return dst


def backup_json(book: Path) -> None:
    """Keep the cleaned page records as they were before any voicing (first run only)."""
    dst = HERE / "result_json_backup" / book.parent.name / book.name
    if dst.exists():
        return
    dst.mkdir(parents=True)
    for f in list(book.glob("p[0-9]*.json")) + list(book.glob("*.html")):
        shutil.copy2(f, dst / f.name)


def toc_in_reading_order(book: Path) -> int:
    """Contents pages read title -> pages. A page cast.json gives lines to is left alone (token positions)."""
    cast = json.loads((book / "cast.json").read_text(encoding="utf-8"))
    changed = 0
    for p in sorted(book.glob("p[0-9]*.json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not rec.get("tokens") or cast["lines"].get(str(rec["page"])):
            continue
        rec["tokens"], order = reading_order(rec["tokens"])
        if order["changed"]:  # its old audio (if any) no longer matches: spoken_sha makes the run redo it
            write_record(p, rec)
            changed += 1
    return changed


def is_network_down(e: BaseException) -> bool:
    text = f"{type(e).__name__} {e}"
    return any(k in text for k in ("ConnectError", "ConnectTimeout", "getaddrinfo", "NameResolution"))


def voice(book: Path, client, force: bool = False) -> str:
    """'done' | 'skipped' | 'stop' (quota or no network: every next book would fail too) | 'failed'

    force: voice even if the pages look done (a role's voice or style changed). Takes whose voice,
    style and text did not change come from <book>/takes/ and are not paid again."""
    if not force and speak_by_role.is_voiced(book):
        return "skipped"
    try:
        with usage.recording(book, "tts-gemini-takes"):
            summary = speak_by_role.voice_book(client, book)
    except Exception as e:  # nothing is written to the pages until every take is in
        kind = failures.classify_failure(e)
        print(f"  !! {type(e).__name__}: {e}", flush=True)
        if kind == "bug":
            raise
        if kind == "quota" or is_network_down(e):
            return "stop"
        return "failed"
    if summary["check"]:
        print(f"  listen to: {[t['take'] for t in summary['check']]}", flush=True)
    return "done"


def finish(book: Path, client, force: bool = False) -> str:
    """Voice the book by takes and rebuild its reader (same builder; images and audio embedded in result/)."""
    result = voice(book, client, force)
    if result == "skipped":
        print("  already voiced by takes, nothing to pay for", flush=True)
    elif result == "done":
        silent_empty_pages(book)
        html = build_reader.build(book)
        if RESULT in book.parents:
            embed_images(html, "pages", 1400)  # same as tools/qiyami/build_readers.py
            embed_audio(book)
    elif result == "stop":
        print("quota reached or no network, stopping. Run the same command again later:"
              " the takes recorded so far are kept and not paid again.", flush=True)
    return result


def silent_empty_pages(book: Path) -> None:
    """A page with no text (a cleaned cover) gets a short silence, so the reader still shows its image.

    The reader only lists spoken pages; without this the cover would drop out of the book.
    """
    for p in sorted(book.glob("p[0-9]*.json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        if rec["tokens"] or rec.get("status") == "spoken":
            continue
        rel = f"audio/p{rec['page']:03d}.wav"
        (book / "audio").mkdir(exist_ok=True)
        run_speak_cast._write_wav(book / rel, b"\0\0" * (SAMPLE_RATE * SILENCE_MS // 1000))
        rec.update({"status": "spoken", "voice": "silence", "audio": rel, "duration_ms": SILENCE_MS})
        write_record(p, rec)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    bad = 0
    diacritize = speech_form.load_diacritizer()
    if not diacritize:
        print("arabic-diacritizer not installed: misprints are found by the spelling rules only", flush=True)
    client = speak_by_role.make_client()
    args = sys.argv[1:]
    if args[:1] == ["--list"]:
        args = Path(args[1]).read_text(encoding="utf-8").splitlines()
    for arg in filter(None, (a.strip() for a in args)):
        src = Path(arg)
        if not any(src.glob("p[0-9]*.json")):
            print(f"\n!!!!! no pages in {src}, skipped", flush=True)
            continue
        in_place = RESULT in src.resolve().parents
        if in_place:
            book = src.resolve()
            backup_json(book)
        else:
            book = src if src.parent == HERE / "books" else copy_book(src)
        print(f"\n##### {book.name}", flush=True)
        new_cast = not (book / "cast.json").exists()
        if new_cast:
            cast = auto_cast.build_cast(book, auto_cast.client_v1beta())
            (book / "cast.json").write_text(
                auto_cast.json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"  cast: {cast['auto']['found']} lines, roles {sorted(cast['roles'])}", flush=True)
        changed = set() if new_cast else update_roles(book / "cast.json")
        if changed:
            print(f"  cast: chosen voices applied to {sorted(changed)}", flush=True)
        print(f"  contents in reading order: {toc_in_reading_order(book)} page(s) changed", flush=True)
        forms = annotate_book(book, diacritize)
        print(f"  spoken forms: {forms['spoken_differently']} misprinted words spoken right", flush=True)
        result = finish(book, client, force=bool(changed))
        if result == "stop":
            return 2
        bad += result == "failed"
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
