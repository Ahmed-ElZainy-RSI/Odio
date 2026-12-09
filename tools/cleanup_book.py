"""Clean a finished book folder (result/<dar>/<book>/) for reading/audio. Local only: no API calls.

    python tools/cleanup_book.py "result/دار الريادة/الاجتهاد"            # apply + rebuild HTML
    python tools/cleanup_book.py "result/دار الريادة/الاجتهاد" --dry-run  # report only, change nothing

Three steps, every removal logged in <book>/cleanup_report.json:
  1. The cover (every page before the table of contents, or one with ISBN / barcode / "all titles in this
     series") keeps its page image but
     its OCR text is emptied (tokens = [], "cover": true): no text, no audio. The removed words are logged.
     The table-of-contents page keeps only the book title and the contents list: the series name above it and
     the colophon below it (translation credit, publisher, legal deposit, ISBN, rights, edition) are removed,
     and the list is put in reading order: each title, then its pages, lowest first (pipeline/toc.py).
  2. Content pages lose their running headers/footers: the series name, a story title repeated as a
     footer at the end of a page (titles are read from the table of contents), page numbers and «|».
  3. Out-of-context tokens anywhere on a content page: Latin-script words, a standalone «|», and
     any short phrase repeated at the start or end of 3+ pages (an unknown running header/footer).
Then ocr_check.html and reader.html are rebuilt from what is left (same builders as the pipeline).
Re-running is safe: a cleaned page has nothing left to remove.
"""
import argparse
import json
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(HERE / "qiyami"))

DIAC = re.compile(r"[ً-ٰٟـ]")
NONWORD = re.compile(r"[^\w]|_")
LATIN = re.compile(r"[A-Za-z]")
ARABIC = re.compile(r"[ء-ي]")


def norm(s: str) -> str:
    s = DIAC.sub("", s)
    s = NONWORD.sub("", s)
    s = re.sub("[أإآٱ]", "ا", s).replace("ى", "ي").replace("ة", "ه")
    return s


def nwords(tokens: list[dict]) -> list[str]:
    return [norm(t["txt"]) for t in tokens]


# ---------- step 1: whole pages that are not content ----------
COVER_MARKERS = [  # normalized phrases; any one marks a cover / front-matter page
    "isbn", "كلالعناوينفيهذهالسلسله", "رقمالايداع", "جميعالحقوقمحفوظه", "الترقيمالدولي",
    "بتصريحمنشركه", "ترجمهكتاب", "thiseditionhasbeenproduced", "تدمك",
]
TOC_MARKER = "المحتوي"
PLACEHOLDER = "thereisnoarabictextonthispage"
NUM_RANGE = re.compile(r"^\d+$")


def page_kind(rec: dict) -> tuple[str, str]:
    """('toc'|'cover'|'content', reason). A TOC page is checked first: it also carries ISBN/colophon text."""
    toks = rec["tokens"]
    words = nwords(toks)
    if TOC_MARKER in words[:12] and sum(bool(NUM_RANGE.match(w)) for w in words) >= 4:
        return "toc", "table of contents"
    flat = "".join(w.lower() for w in words)
    for m in COVER_MARKERS:
        if m in flat:
            return "cover", f"marker «{m}»"
    if re.search(r"97[89]\d{10}", flat):
        return "cover", "barcode number"
    return "content", ""


COLOPHON_START = [  # normalized word runs that open the colophon under a table of contents
    ["ترجمه", "كتاب"], ["بتصريح", "من"], ["الناشر"], ["رقم", "الايداع"], ["جميع", "الحقوق"],
    ["الترقيم", "الدولي"], ["طبعه"],
]


def colophon_start(rec: dict) -> int:
    """Index of the first colophon token after the TOC marker (len(tokens) if none)."""
    toks = rec["tokens"]
    words = nwords(toks)
    for k in range(words.index(TOC_MARKER) + 1, len(words)):
        if LATIN.search(toks[k]["txt"]) or any(words[k:k + len(c)] == c for c in COLOPHON_START):
            return k
    return len(toks)


def strip_series(words: list[str], series: list[list[str]]) -> int:
    """Number of leading words that are the series name (longest spelling that matches, once)."""
    for s_ in sorted(series, key=len, reverse=True):
        if s_ and words[:len(s_)] == s_:
            return len(s_)
    return 0


def clean_toc(rec: dict, series: list[list[str]]) -> list[dict]:
    """Keep title + contents list; drop the series header and the colophon under the list."""
    toks = rec["tokens"]
    words = nwords(toks)
    drop = {}
    for k in range(strip_series(words, series)):
        drop[k] = "header: series name"
    for k in range(colophon_start(rec), len(toks)):
        drop[k] = "colophon (publication info)"
    removed = [{"id": toks[k]["id"], "txt": toks[k]["txt"], "why": drop[k]} for k in sorted(drop)]
    rec["tokens"] = [t for k, t in enumerate(toks) if k not in drop]
    return removed


AUDIO_FIELDS = ("audio", "duration_ms", "whisper_words", "bind_report", "cast", "tts", "voice", "align")


def toc_reading_order(rec: dict, cast_lines: list) -> dict:
    """Reorder the contents list to title -> pages (pipeline/toc.py). A page that was already voiced
    loses its audio fields and timings and goes back to 'diacritised', so the next TTS run speaks it
    in the new order (its old wav would no longer match the words). A page a cast.json assigns lines
    to is left alone: those lines point at token positions."""
    from pipeline.toc import reading_order
    if cast_lines:
        return {"changed": False, "why": "cast.json has lines on this page (token positions)"}
    rec["tokens"], order = reading_order(rec["tokens"])
    if order["changed"] and rec.get("status") == "spoken":
        for t in rec["tokens"]:
            t.pop("t", None), t.pop("t_src", None)
        for k in AUDIO_FIELDS:
            rec.pop(k, None)
        rec["status"] = "diacritised"
        order["needs_tts"] = True
    return order


def toc_titles(records: list[dict]) -> list[list[str]]:
    """Story titles from a table of contents: the word runs between 'N - M' page ranges, in either order
    ("title 2 - 6" or "6 - 2 title"), up to the colophon."""
    titles = []
    for rec in records:
        words = nwords(rec["tokens"])
        if TOC_MARKER not in words:
            continue
        cur = []
        for w in words[words.index(TOC_MARKER) + 1:colophon_start(rec)] + ["0"]:
            if NUM_RANGE.match(w) or w == "":
                if cur:
                    titles.append(cur)
                cur = []
            else:
                cur.append(w)
    return [t for t in titles if 1 <= len(t) <= 8]


# ---------- steps 2 + 3: tokens on content pages ----------
LEADER = re.compile(r"[.…·_]{10,}")  # an index leader; «.....» inside a sentence is punctuation  # a dotted leader; «...» ending a sentence is punctuation


def is_latin(t: dict) -> bool:
    return bool(LATIN.search(t["txt"])) and not ARABIC.search(t["txt"])


def is_junk_token(t: dict) -> str:
    """Always-safe removals. Latin words are never removed here: inside Arabic text they can be content
    ("ADHD", a name); they are listed for the manual review instead."""
    txt = t["txt"].strip()
    if txt == "|":
        return "page-number bar"
    if LEADER.search(txt) and not ARABIC.search(txt) and not re.search(r"\d", txt):
        return "dotted line"
    return ""  # standalone punctuation (؟ ، ..) is part of the story text: kept


def match_at(words: list[str], i: int, phrase: list[str]) -> bool:
    return words[i:i + len(phrase)] == phrase


def edge_phrases(pages: list[list[str]], share: float = 0.3) -> set[tuple[str, ...]]:
    """Phrases of 2-6 words that open or close at least 3 pages and 30% of the pages: unknown running
    headers/footers (a sentence opener like «ومع ذلك» on a few pages of a long book is not one).
    A single word only counts when it is the whole edge (not the first word of a sentence)."""
    seen = Counter()
    for words in pages:
        ws = [w for w in words if w]
        found = set()
        for n in range(2, 7):
            if len(ws) > n:
                found.add(tuple(ws[:n]))
                found.add(tuple(ws[-n:]))
        for p in found:
            seen[p] += 1
    need = max(3, share * len(pages))
    return {p for p, c in seen.items() if c >= need}


RULE_LINE = re.compile(r"^[~\-_=—]{5,}$")  # a decorative separator line


def clean_academic(rec: dict) -> tuple[list[dict], list[dict]]:
    """A non-story book (tables, classification numbers, exam blanks are content): only remove decorative
    separator lines and fix OCR formatting artefacts in place: a bullet read as «o»/«O» -> «○», LaTeX maths
    «$$10 \times 9 = 90$$» -> «10 × 9 = 90». The original stays in the token's raw. Returns (removed, fixed)."""
    removed, fixed, keep = [], [], []
    for k, t in enumerate(rec["tokens"]):
        x = t["txt"]
        prev_latin = k > 0 and is_latin(rec["tokens"][k - 1])  # «F H O»: a classification code, not a bullet
        if RULE_LINE.match(x.strip()):
            removed.append({"id": t["id"], "txt": x, "why": "decorative separator line"})
            continue
        new = "○" if x in ("o", "O") and not prev_latin else x.replace("$$", "").replace(r"\times", "×")
        if new != x:
            if not new.strip():
                removed.append({"id": t["id"], "txt": x, "why": "LaTeX markup"})
                continue
            fixed.append({"id": t["id"], "from": x, "to": new,
                          "why": "bullet read as a letter" if new == "○" else "LaTeX maths markup"})
            t = dict(t, txt=new, fixes=t.get("fixes", []) + ["cleanup: OCR formatting"])
        keep.append(t)
    rec["tokens"] = keep
    return removed, fixed


def clean_page(rec: dict, series: list[list[str]], titles: list[list[str]], edges: set) -> list[dict]:
    """Returns the removed tokens (with reasons); rec['tokens'] is updated in place."""
    toks = rec["tokens"]
    words = nwords(toks)
    drop: dict[int, str] = {}

    def mark(i, n, why):
        for k in range(i, i + n):
            drop.setdefault(k, why)

    # header at the start: series name, then optionally the book title
    n = strip_series(words, series)
    mark(0, n, "header: series name")
    # leading page number / «|» before a footer-style title ("2 | مروان يفوز بالسباق")
    # footer at the end: [number] [|] story title [number]
    j = len(words)
    def page_numbers(j):  # ONE trailing page number (1-3 digits), with its «|»; punctuation and years are kept
        # a page with several standalone numbers is a numbered list / activity: its last number is content
        num = sum(bool(re.fullmatch(r"\d{1,3}", w)) for w in words) >= 3
        while j > 0:
            if toks[j - 1]["txt"].strip() == "|":
                pass
            elif re.fullmatch(r"\d{1,3}", toks[j - 1]["txt"].strip()) and not num:  # «[الحجر: 85].» is a citation
                num = True
            else:
                break
            j -= 1
            mark(j, 1, "footer: page number")
        return j
    j = page_numbers(j)
    for t in sorted(titles, key=len, reverse=True):
        st = j - len(t)
        # a printed footer: no sentence punctuation after it, and not fully vocalised like the story text
        # («... هِوَايَةَ جَمْعِ الطَّوَابِعِ.» ends a sentence; «الصَّلاة من أجل المطر» is a footer)
        if (st > 0 and words[st:j] == t and not re.search(r"[.»!؟،:\"]$", toks[j - 1]["txt"])
                and any(not DIAC.search(x["txt"]) for x in toks[st:j])):
            mark(st, len(t), "footer: story title")
            j = st
            j = page_numbers(j)
            break
    # repeated edge phrases (unknown running header/footer)
    ws_idx = [k for k, w in enumerate(words) if w]
    for p in edges:
        n = len(p)
        head = [words[k] for k in ws_idx[:n]]
        tail = [words[k] for k in ws_idx[-n:]]
        if tuple(head) == p and not any(match_at(words, 0, t) for t in titles):
            for k in ws_idx[:n]:
                drop.setdefault(k, "repeated page-edge phrase")
        if tuple(tail) == p:
            for k in ws_idx[-n:]:
                drop.setdefault(k, "repeated page-edge phrase")
    # out-of-context tokens anywhere
    for k, t in enumerate(toks):
        why = is_junk_token(t)
        if why and k not in drop:
            # keep punctuation glued in the text itself; a standalone «:» etc. carries no speech anyway
            drop[k] = why

    removed = [{"id": toks[k]["id"], "txt": toks[k]["txt"], "why": drop[k]} for k in sorted(drop)]
    rec["tokens"] = [t for k, t in enumerate(toks) if k not in drop]
    return removed


SUGGEST = [  # page-level hints for the manual review (never removed automatically)
    (["المراجع"], "references"), (["سطور", "عن", "المؤلف"], "about the author"), (["سطور", "عن", "المؤلفة"], "about the author"), (["فهرس"], "index"),
    (["أكتب"], "activity / worksheet"), (["تأليف:"], "credits"), (["رسوم:"], "credits"),
    (["الناشر"], "publisher info"), (["للنشر", "والتوزيع"], "publisher info"), (["جلستك"], "advertisement"),
    (["إهداء"], "dedication"),
]


def suggestions(rec: dict) -> list[str]:
    words = nwords(rec["tokens"])
    colon = [":" in t["txt"] for t in rec["tokens"]]

    def hit(k, phrase):  # a phrase word ending in ":" must carry a colon on the page («رسوم:», not «رسوم المدرسة»)
        return all(k + i < len(words) and words[k + i] == norm(w.rstrip(":")) and (not w.endswith(":") or colon[k + i])
                   for i, w in enumerate(phrase))
    out = []
    for phrase, why in SUGGEST:
        if any(hit(k, phrase) for k in range(min(len(words), 40))):
            out.append(why)
    if re.search(r"01[0125]\d{8}|02\d{7,8}", " ".join(t["txt"] for t in rec["tokens"])):
        out.append("phone numbers (advertisement / publisher)")
    lat = [t["txt"] for t in rec["tokens"] if is_latin(t)]
    if lat and len(lat) >= 0.5 * len(rec["tokens"]):
        out.append(f"mostly non-Arabic ({len(lat)}/{len(rec['tokens'])} Latin words)")
    elif lat:
        out.append("Latin words kept: " + " ".join(lat[:12]) + (" …" if len(lat) > 12 else ""))
    return out


def build_check(book_dir: Path, pdf: Path) -> Path:
    """tools/build_ocr_check.build(), unchanged (same template, same page data), except that a cover emptied
    here stays in the page list: its image is shown with no text. build_ocr_check.py itself drops every page
    with no words, so it is not modified; this file is all the cleanup needs."""
    import build_ocr_check as B
    records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(book_dir.glob("p*.json"))]
    records = [r for r in records if r.get("tokens") or r.get("cover")]
    if not records:
        sys.exit(f"{book_dir}: no OCR pages with words")
    B.render_pages(pdf, book_dir / "check_pages", [r["page"] for r in records])
    book = records[0].get("book", book_dir.name)
    engine = records[0].get("ocr_engine", "?")
    data = {"book": book, "engine": engine, "key": f"ocrcheck:{records[0].get('pdf_sha256_16', book)}:{engine}",
            "pages": [B.page_data(r) for r in records]}
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    out = book_dir / "ocr_check.html"
    out.write_text(B.TEMPLATE.replace("__BOOK__", book).replace("__DATA__", payload), encoding="utf-8")
    n_words = sum(len(p["tokens"]) for p in data["pages"])
    print(f"wrote {out}  ({len(records)} pages, {n_words} words, OCR by {engine})")
    return out


def rebuild(book_dir: Path) -> None:
    from pipeline import build_reader
    from build_readers import embed_images
    rec = json.loads(next(book_dir.glob("p[0-9][0-9][0-9].json")).read_text(encoding="utf-8"))
    pdf = next((p for p in sorted((REPO / "books").rglob("*.pdf"), key=lambda p: len(p.parts))
                if p.name == rec["source_pdf"]), None)
    if pdf:
        embed_images(build_check(book_dir, pdf), "check_pages", 2000)
    else:
        print(f"source PDF {rec['source_pdf']!r} not under books/: ocr_check.html not rebuilt")
    # a voiced book keeps its audio: the preview build (no audio) is only for books not voiced yet
    voiced = any(json.loads(f.read_text(encoding="utf-8")).get("status") == "spoken"
                 and json.loads(f.read_text(encoding="utf-8")).get("voice") not in (None, "silence")
                 for f in book_dir.glob("p[0-9][0-9][0-9].json"))
    embed_images(build_reader.build(book_dir, preview=not voiced), "pages", 1400)
    if voiced:
        print("  voiced book: to put the audio inside reader.html again, run "
              f"python work/audio/embed_audio.py \"{book_dir}\"")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("book_dir")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--academic", action="store_true",
                    help="non-story book: covers + decorative lines + OCR formatting fixes (bullets, LaTeX) only")
    ap.add_argument("--covers-only", action="store_true",
                    help="only empty the cover pages; leave every other page as it is (non-story books: "
                         "tables, classification numbers and English terms are content there)")
    ap.add_argument("--series", action="append", default=["سلسلة قيمي التربوية", "قيمي"],
                    help="series name printed as a running header (repeatable)")
    a = ap.parse_args()
    book_dir = Path(a.book_dir)
    if not book_dir.is_absolute():
        book_dir = REPO / book_dir
    files = sorted(book_dir.glob("p[0-9][0-9][0-9].json"))
    recs = {f: json.loads(f.read_text(encoding="utf-8")) for f in files}
    title = norm(json.loads((book_dir / "book.json").read_text(encoding="utf-8"))["title"])

    titles = toc_titles(list(recs.values()))
    series = [[norm(w) for w in s.split()] for s in a.series]
    report = {"book": book_dir.name, "at": str(date.today()), "dry_run": a.dry_run,
              "toc_titles": [" ".join(t) for t in titles], "removed_tokens": {}, "review": {}}

    content, tocs, covers = {}, {}, {}
    kinds = {f: page_kind(rec) for f, rec in recs.items()}
    # page 1 is the cover; so is every page before a table of contents in the first pages
    toc_pages = [recs[f]["page"] for f, (k, _) in kinds.items() if k == "toc" and recs[f]["page"] <= 5]
    last = max((r["page"] for r in recs.values()), default=0)
    for f, rec in recs.items():
        # cover markers (ISBN, legal deposit…) count only at the ends of the book: a book about libraries
        # mentions «الترقيم الدولي» in its lessons
        if kinds[f][0] == "cover" and 3 < rec["page"] < last - 1:
            kinds[f] = ("content", "")
        if rec["page"] == 1 and kinds[f][0] != "toc":
            kinds[f] = ("cover", "page 1")
        elif toc_pages and rec["page"] < min(toc_pages):
            kinds[f] = ("cover", "before the table of contents")
        elif PLACEHOLDER in "".join(nwords(rec["tokens"])).lower():
            kinds[f] = ("cover", "OCR placeholder, no text on the page")
    # a later page that repeats a front cover page word for word is the cover of a second copy of the book
    front = {"".join(nwords(recs[f]["tokens"])) for f, (k, _) in kinds.items()
             if k == "cover" and recs[f]["page"] <= 3 and recs[f]["tokens"]}
    for f, rec in recs.items():
        if rec["page"] > 3 and kinds[f][0] == "content" and "".join(nwords(rec["tokens"])) in front:
            kinds[f] = ("cover", "repeats a front cover page (second copy)")
    for f, rec in recs.items():
        kind, why = kinds[f]
        if kind == "cover":
            if rec["tokens"]:  # an already emptied cover has nothing left to remove
                report["removed_tokens"][rec["page"]] = [
                    {"id": t["id"], "txt": t["txt"], "why": f"cover ({why})"} for t in rec["tokens"]]
                rec.update(tokens=[], cover=True, box_level="none")
                covers[f] = rec
        elif kind == "toc":
            tocs[f] = rec
        else:
            content[f] = rec
    report["fixed_tokens"] = {}
    academic_pages = {}
    if a.academic:
        for f, rec in content.items():
            removed, fixed = clean_academic(rec)
            if removed:
                report["removed_tokens"][rec["page"]] = removed
            if fixed:
                report["fixed_tokens"][rec["page"]] = fixed
        academic_pages = content
    if a.covers_only or a.academic:
        tocs, content = {}, {}
    cast_file = book_dir / "cast.json"
    cast_lines = json.loads(cast_file.read_text(encoding="utf-8")).get("lines", {}) if cast_file.exists() else {}
    report["reordered"] = {}
    for f, rec in tocs.items():
        removed = clean_toc(rec, series)
        if removed:
            report["removed_tokens"][rec["page"]] = removed
        order = toc_reading_order(rec, cast_lines.get(str(rec["page"]), []))
        if order["changed"] or order.get("why", "").startswith("cast.json"):
            report["reordered"][rec["page"]] = order
    edges = edge_phrases([nwords(r["tokens"]) for r in content.values()])
    edges = {p for p in edges if list(p) not in titles}
    report["edge_phrases"] = [" ".join(p) for p in edges]

    for f, rec in content.items():
        removed = clean_page(rec, series, titles, edges)
        if removed:
            report["removed_tokens"][rec["page"]] = removed

    for f, rec in {**content, **academic_pages}.items():
        hints = suggestions(rec)
        if hints:
            report["review"][rec["page"]] = hints
    print(f"{book_dir.name}: TOC titles: {report['toc_titles']}")
    for n, fx in report["fixed_tokens"].items():
        print(f"  page {n:>3} FIXED {len(fx)}: " + " | ".join(f"{x['from']} -> {x['to']}" for x in fx[:6]))
    for n, rm in report["removed_tokens"].items():
        if rm and rm[0]["why"].startswith("cover"):
            print(f"  page {n:>3} COVER: image kept, all {len(rm)} OCR words removed")
            continue
        print(f"  page {n:>3} -{len(rm)} words: " + " | ".join(f"{r['txt']} ({r['why']})" for r in rm))

    for n, h in report["review"].items():
        print(f"  page {n:>3} REVIEW (kept): " + "; ".join(h))
    for n, o in report["reordered"].items():
        print(f"  page {n:>3} CONTENTS -> title, then pages: {o}")
    if a.dry_run:
        print("dry run: nothing changed")
        return
    from pipeline.records import write_record
    changed = (set(map(str, report["removed_tokens"])) | set(map(str, report["fixed_tokens"]))
               | {str(n) for n, o in report["reordered"].items() if o["changed"]})
    for f, rec in {**content, **tocs, **covers, **academic_pages}.items():
        if str(rec["page"]) in changed:
            rec["box_fit"] = {"fitted": sum("box" in t for t in rec["tokens"]), "total": len(rec["tokens"])}
            write_record(f, rec)
    revoice = [n for n, o in report["reordered"].items() if o.get("needs_tts")]
    if revoice:
        print(f"  pages {revoice} need TTS again (paid): "
              f"python work/audio/run_books.py \"{book_dir}\"")
    rpt = book_dir / "cleanup_report.json"
    old = json.loads(rpt.read_text(encoding="utf-8")) if rpt.exists() else []
    old = old if isinstance(old, list) else [old]
    rpt.write_text(json.dumps(old + [report], ensure_ascii=False, indent=1), encoding="utf-8")
    rebuild(book_dir)


if __name__ == "__main__":
    main()
