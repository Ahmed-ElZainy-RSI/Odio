"""Put the new work of a book in the book's own folder (2026-12-21, the user: «اضع الشغل الجديد هنا ... متعملش
ملف جديد», pointing at result/دار الريادة/<book>).

    python tools/audiobook/export_pages.py --book الشجاعة
    python tools/audiobook/export_pages.py --all-approved

Into result/دار الريادة/<book>/ it copies from the work folder (result/audiobook_v1/voice/<book>/book/):
    audio/pNNN.wav    each page's new audio (the one the reader plays)
    pNNN.json         each page with its new word timing and cast
    cast.json, book.json
    <book>.html       the new reader
The old files are kept first, once, in Odio/backups/<date>_source_before_new/<book>/ (outside result).
Free (no request).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VOICE = REPO / "result" / "audiobook_v1" / "voice"
SOURCE = REPO / "result" / "دار الريادة"
BACKUP = REPO / "backups"


def _files(book: Path) -> list[Path]:
    out = sorted(book.glob("p[0-9][0-9][0-9].json")) + sorted((book / "audio").glob("p[0-9][0-9][0-9].wav"))
    return out + [f for f in (book / "cast.json", book / "book.json", book / "reader.html") if f.exists()]


def backup_once(name: str) -> Path | None:
    """The book's files before the new work: kept once (the first time), never overwritten."""
    src = SOURCE / name
    for old in BACKUP.glob("*_source_before_new"):
        if (old / name).exists():
            return old / name
    dest = BACKUP / f"{datetime.now():%Y-%m-%d}_source_before_new" / name
    for f in _files(src):
        t = dest / f.relative_to(src)
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, t)
    return dest


def export(name: str) -> Path:
    work, dest = VOICE / name / "book", SOURCE / name
    if not dest.is_dir():
        raise SystemExit(f"{name}: no folder {dest}")
    kept = backup_once(name)
    (dest / "audio").mkdir(exist_ok=True)
    n = 0
    for f in _files(work):
        t = dest / f.relative_to(work)
        shutil.copy2(f, t)
        n += f.suffix == ".wav"
    html = work / f"{name}.html"
    if html.exists():
        shutil.copy2(html, dest / html.name)
    print(f"{name}: {n} pages of new audio -> {dest} (old files kept in {kept})")
    return dest


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", default=[])
    ap.add_argument("--all-approved", action="store_true", help="every book approved 5/5")
    a = ap.parse_args()
    books = list(a.book)
    if a.all_approved:
        for d in sorted(VOICE.iterdir()):
            f = d / "book" / "review" / "approval.json"
            if f.exists() and json.loads(f.read_text(encoding="utf-8")).get("approved"):
                books.append(d.name)
    if not books:
        raise SystemExit("--book <book> or --all-approved")
    for b in books:
        export(b)
    return 0


if __name__ == "__main__":
    sys.exit(main())
