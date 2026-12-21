"""THE PIPELINE for a book, end to end (2026-12-20, the user: «احفظ الأكواد علشان لما ننفذ باقي الكتب أشغّل pipeline»).

    python tools/audiobook/book_pipeline.py --book التسامح --book الغيرة --voice-usd 0.45 --review-usd 0.45 --approve
    python tools/audiobook/book_pipeline.py --book التسامح                        (no request: expected cost only)
or  run_pipeline.bat التسامح الغيرة "حسن الخلق" الذكاء

For each book, in order (every step skips what is already done; every paid recording and every Gemini answer
is cached, so a stopped run that is started again pays only for what it does not have yet):
  1. voice    voice_books.run: prepare/revoice to the active narrator (2.5.0) and the user's character
              instructions, record with Gemini TTS (narrator pitch guard 140 Hz), finish (loudness, word timing,
              page-boundary check, HTML, HTML check), every narrator line off pitch recorded again;
  2. review   review_book.approve: Gemini listens to the whole book word by word against the script (with the
              approved narrator and each character as reference clips): pronunciation, tashkeel, i'rab, skipped /
              added / repeated words, cut-offs, speed, pauses, loudness, voice consistency, highlight sync;
              every line with a finding is recorded again alone (new seeds each round, the text never changed),
              the book cut again and finished, the changed pages listened to again, up to 3 rounds; a book not
              approved is run again (--tries, default 3, each with its own --review-usd), the seeds going on
              from review/line_rounds.json so no take is tried twice;
              rules of the user (2026-12-20): the reader reads the text exactly as written (a finding that
              objects to the written tashkeel goes to approval.json "for_the_teachers"); the boy voices stay as
              they are (reported only); any other wrong voice, a word read differently and a highlight out of
              sync are recorded again;
  3. approve  only a book with 5/5 on every page, no finding left and a clean HTML check is approved and
              copied to Desktop/RSI Audiobooks/الجديد; else review/approval.json and the report
              (Desktop/RSI Audiobooks/مراجعة السمع/<book>_مراجعة.html) say what is left.
Paid: Gemini TTS (--voice-usd a book) and Gemini listening + line fixes (--review-usd a book), both stopping
before they pass their budget or the project ledger's cap (result/audiobook_v1/spend_ledger.json).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src"), str(Path(__file__).resolve().parent)]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", required=True)
    ap.add_argument("--voice-usd", type=float, default=0.45)
    ap.add_argument("--review-usd", type=float, default=0.45)
    ap.add_argument("--review-only", action="store_true", help="the book is already voiced: review and fix only")
    ap.add_argument("--tries", type=int, default=3, help="approve runs a book at most, until it is approved")
    ap.add_argument("--approve", action="store_true", help="paid: without it only the expected cost is printed")
    a = ap.parse_args()
    import review_book as rb
    import voice_books as vb
    if not a.approve:
        for b in a.book:
            vb.estimate(b)
            if (vb.VOICE / b / "book" / "p001.json").exists():
                rb.estimate(b)
        print(f"budget asked: voice ${a.voice_usd} + review ${a.review_usd} x {a.tries} runs a book, "
              f"${(a.voice_usd + a.review_usd * a.tries) * len(a.book):.2f} at most for {len(a.book)} book(s)")
        return 0
    results = {}
    for b in a.book:
        rc = 0
        if not a.review_only:
            print(f"########## {b}: voice", flush=True)
            rc = vb.run(b, a.voice_usd, copy=False)
        if rc == 2:  # stopped before its budget: not reviewed (a later run resumes from the cache)
            results[b] = "voice stopped (budget)"
            continue
        for t in range(1, a.tries + 1):
            print(f"########## {b}: review and fix, run {t} of {a.tries}", flush=True)
            try:
                rb.approve(b, a.review_usd)
            except SystemExit as e:  # the ledger's cap: nothing more can be spent
                print(f"  stopped: {e}", flush=True)
                break
            ok = json.loads((vb.VOICE / b / "book" / "review" / "approval.json").read_text(encoding="utf-8"))
            if ok["approved"] or not ok.get("spent_usd"):  # approved, or nothing could be spent (budget)
                break
        ok = json.loads((vb.VOICE / b / "book" / "review" / "approval.json").read_text(encoding="utf-8"))
        results[b] = "APPROVED" if ok["approved"] else f"not approved: pages below 5/5 {ok.get('pages_below_5')}"
    print("########## summary")
    for b, r in results.items():
        print(f"  {b}: {r}")
    return 0 if all(r == "APPROVED" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
