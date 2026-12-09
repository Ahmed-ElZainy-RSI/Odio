"""Decide what the TTS says for every word of a book (pipeline/speech_form.py). Local and free: no API.

    python tools/speech_forms.py "result/دار الريادة/الأمانة"             # annotate + report
    python tools/speech_forms.py "result/دار الريادة/الأمانة" --dry-run   # report only
    python tools/speech_forms.py "result/دار الريادة/الأمانة" --rules-only

Writes `say` / `say_why` on the tokens whose printed marks are a typo (the reader still shows `txt`)
and <book>/speech_report.json. With the local diacritizer installed (arabic-diacritizer, the model
tashkel.py uses) most misprints are found; without it only the ones that break a spelling rule.

A page that is already voiced keeps its audio. Pages where a printed mark was replaced (the TTS said
something else: «سَاعِدْتِنِي» -> «سَاعَدْتِنِي») are listed with the command that voices them again;
pages where marks were only added to bare letters («في» -> «فِي») are not, the TTS most likely said
them right already. Nothing is re-voiced here (that step is paid).
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from pipeline import speech_form  # noqa: E402
from pipeline.records import write_record  # noqa: E402


def annotate_book(book_dir: Path, diacritize=None, dry_run: bool = False) -> dict:
    report = {"book": book_dir.name, "at": str(date.today()), "diacritizer": bool(diacritize),
              "pages": {}, "revoice": [], "marks_added_only": []}
    for f in sorted(book_dir.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(f.read_text(encoding="utf-8"))
        if not rec.get("tokens"):
            continue
        before = speech_form.spoken(rec["tokens"])
        page = speech_form.annotate(rec["tokens"], diacritize)
        if page["spoken_differently"] or page["kept_as_printed"]:
            report["pages"][rec["page"]] = page
        # the audio no longer says what the page says (spoken_sha is stamped by the TTS since 2026-12-07;
        # audio made before has none)
        stale = (rec.get("status") == "spoken" and rec.get("voice") not in ("silence", None)
                 and rec.get("spoken_sha") != speech_form.digest(rec["tokens"]))
        if stale and page["spoken_differently"]:
            misprint = any(x["misprint"] for x in page["spoken_differently"])
            report["revoice" if misprint else "marks_added_only"].append(rec["page"])
        if speech_form.spoken(rec["tokens"]) != before and not dry_run:
            write_record(f, rec)
    report["spoken_differently"] = sum(len(p["spoken_differently"]) for p in report["pages"].values())
    report["misprints"] = sum(x["misprint"] for p in report["pages"].values() for x in p["spoken_differently"])
    report["kept_as_printed"] = sum(len(p["kept_as_printed"]) for p in report["pages"].values())
    if not dry_run:
        (book_dir / "speech_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                                    encoding="utf-8")
    return report


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("book_dir", nargs="+")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rules-only", action="store_true", help="don't load the diacritizer")
    a = ap.parse_args()
    diacritize = None if a.rules_only else speech_form.load_diacritizer()
    if not diacritize and not a.rules_only:
        print("arabic-diacritizer is not installed: spelling rules only (pip install arabic-diacritizer)")
    for d in a.book_dir:
        book = Path(d) if Path(d).is_absolute() else REPO / d
        r = annotate_book(book, diacritize, a.dry_run)
        print(f"{book.name}: {r['misprints']} misprinted marks corrected for speech, "
              f"{r['spoken_differently'] - r['misprints']} words given marks the print left out, "
              f"{r['kept_as_printed']} disputed words kept as printed (see speech_report.json)")
        for n, p in r["pages"].items():
            for x in p["spoken_differently"]:
                if x["misprint"]:
                    print(f"  p{n:03d}  {x['printed']}  ->  {x['say']}   ({x['why']})")
        if r["revoice"]:
            print(f"  already voiced, spoken text changed: pages {r['revoice']} (paid to redo):\n"
                  f"  python work/audio/run_books.py \"{book}\"   (by takes: only the roles whose text changed are paid)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
