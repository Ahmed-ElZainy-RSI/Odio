"""Load a book's page records into one token stream, find its stories and its quoted spans.

Read-only: page records are loaded, never written. Every token keeps its page, its index in the page and
its id, so a segment found here maps straight back to cast.json's [first, after_last] and to the ids the
word highlighting and audio alignment already use.
"""
from __future__ import annotations

import hashlib
from collections import Counter
import json
from dataclasses import dataclass, field
from pathlib import Path

from .lexicon import CLAUSE_END, DIGITS, SENTENCE_END, fold, strip
from .models import Story


@dataclass
class Tok:
    g: int  # index in the book
    page: int
    i: int  # index in the page's tokens (cast.json's unit)
    id: str
    txt: str
    s: str  # strip()
    k: str  # fold()

    @property
    def ends_sentence(self) -> bool:
        return bool(SENTENCE_END.search(self.txt.strip()))

    @property
    def ends_clause(self) -> bool:
        return bool(CLAUSE_END.search(self.txt.strip()))

    @property
    def colon(self) -> bool:
        return self.txt.rstrip().rstrip("»\"'").endswith(":") or self.txt.strip() == ":"


@dataclass
class Book:
    path: Path
    title: str
    pages: dict[int, list[Tok]]
    toks: list[Tok]
    stories: list[Story] = field(default_factory=list)
    source_hash: str = ""

    def story_of(self, page: int) -> int:
        for s in self.stories:
            if page in s.pages:
                return s.index
        return 0


def load_book(book_dir: Path) -> Book:
    book_dir = Path(book_dir)
    meta = book_dir / "book.json"
    title = json.loads(meta.read_text(encoding="utf-8")).get("title", book_dir.name) if meta.exists() else book_dir.name
    pages: dict[int, list[Tok]] = {}
    toks: list[Tok] = []
    h = hashlib.sha256()
    for p in sorted(book_dir.glob("p[0-9][0-9][0-9].json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        n = int(rec["page"])
        row = []
        for i, t in enumerate(rec.get("tokens") or []):
            tok = Tok(len(toks), n, i, t["id"], t["txt"], strip(t["txt"]), fold(t["txt"]))
            toks.append(tok)
            row.append(tok)
            h.update(f"{t['id']}\t{t['txt']}\n".encode())
        pages[n] = row
    book = Book(book_dir, title, pages, toks, source_hash=h.hexdigest()[:16])
    book.stories = find_stories(book)
    return book


# ── stories ─────────────────────────────────────────────────────────────────────────────────
TOC_MARKERS = {"المحتوى", "المحتويات", "الفهرس", "فهرس", "المحتوي"}
MORAL = {"العبرة", "العبره"}


def _toc_titles(book: Book) -> list[list[str]]:
    """Story titles listed on a contents page, each as its folded words."""
    for n, row in book.pages.items():
        if not any(t.s in TOC_MARKERS for t in row[:12]):
            continue
        titles, cur = [], []
        for t in row:
            plain = t.s.translate(DIGITS)
            if t.s in TOC_MARKERS:
                cur = []
                continue
            if plain.isdigit() or not t.k:
                if cur:
                    titles.append(cur)
                cur = []
            else:
                cur.append(t.k)
        if cur:
            titles.append(cur)
        return [x for x in titles if x]
    return []


def _toc_first_pages(book: Book) -> list[int | None]:
    """The printed start page of each contents title, in title order. The range sits after the title
    («نَقْضُ العَهْدِ 2 - 6») or, read right to left by the OCR, before it («6 - 2 القَلْعَةُ ...»); a
    story starts at the smaller number."""
    for n, row in book.pages.items():
        if not any(t.s in TOC_MARKERS for t in row[:12]):
            continue
        groups: list[tuple[str, list[int]]] = []  # ("t", []) title, ("n", [6, 2]) a page range
        seen = False
        for t in row:
            plain = t.s.translate(DIGITS)
            if t.s in TOC_MARKERS:
                seen = True  # the book's own title comes before «المحتوى»
                continue
            if not seen:
                continue
            kind = "n" if plain.isdigit() else "t" if t.k else None
            if kind is None:
                continue
            if groups and groups[-1][0] == kind:
                if kind == "n":
                    groups[-1][1].append(int(plain))
            else:
                groups.append((kind, [int(plain)] if kind == "n" else []))
        titles = [i for i, g in enumerate(groups) if g[0] == "t"]
        before = bool(groups) and groups[0][0] == "n"
        out = []
        for i in titles:
            j = i - 1 if before else i + 1
            nums = groups[j][1] if 0 <= j < len(groups) and groups[j][0] == "n" else []
            out.append(min(nums) if nums else None)
        return out
    return []


def find_stories(book: Book) -> list[Story]:
    """Split a collection into its stories. A story starts on the page that opens with a contents
    title; without a contents page, after a page carrying «العبرة:»; else the book is one story."""
    content = [n for n, row in sorted(book.pages.items()) if row]
    if not content:
        return []
    titles = _toc_titles(book)
    starts: dict[int, str] = {}
    for title in titles:
        for n in content:
            head = [t.k for t in book.pages[n][: len(title)]]
            if head == title and n not in starts:
                starts[n] = " ".join(t.txt for t in book.pages[n][: len(title)])
                break
    printed = _toc_first_pages(book)
    if starts and len(printed) == len(titles):
        # a title printed differently on its page («أُتُوبِيسُ» in the contents, «حَافِلَةُ» on the page):
        # place it by its printed page number, shifted like the titles that did match
        found = {i: n for i, title in enumerate(titles) for n, h in starts.items()
                 if h and [fold(w) for w in h.split()] == title}
        shifts = Counter(n - printed[i] for i, n in found.items() if printed[i] is not None)
        if shifts:
            shift = shifts.most_common(1)[0][0]
            for i, title in enumerate(titles):
                n = printed[i] + shift if printed[i] is not None and i not in found else None
                if n in book.pages and book.pages[n] and n not in starts:
                    starts[n] = " ".join(t.txt for t in book.pages[n][: len(title)])
    if len(starts) < 2:
        starts = {}
        nxt = True
        for n in content:
            if nxt and not any(t.s in TOC_MARKERS for t in book.pages[n][:12]):
                starts[n] = " ".join(t.txt for t in book.pages[n][:4])
                nxt = False
            if any(t.s in MORAL or t.k in MORAL for t in book.pages[n]):
                nxt = True
    stories: list[Story] = []
    first_start = min(starts) if starts else content[0]
    front = [n for n in content if n < first_start]
    if front:
        stories.append(Story(index=0, title="front matter", pages=front))
    keys = sorted(starts) or [content[0]]
    for j, s in enumerate(keys):
        end = keys[j + 1] if j + 1 < len(keys) else 10**9
        pages = [n for n in content if s <= n < end]
        stories.append(Story(index=len(stories), title=starts.get(s, book.title), pages=pages))
    return stories


# ── quotes ──────────────────────────────────────────────────────────────────────────────────
@dataclass
class Quote:
    start: int  # g of the token holding «
    end: int  # g of the token holding » (inclusive)
    depth: int  # 0 = outermost
    broken: bool = False

    def tokens(self, book: Book) -> list[Tok]:
        return book.toks[self.start: self.end + 1]


@dataclass
class QuoteScan:
    quotes: list[Quote]
    stray_close: list[int]  # tokens with a » that closes nothing (OCR noise, e.g. «عَاصِمٌ»»)
    unclosed: list[int]


def scan_quotes(book: Book) -> QuoteScan:
    """Match « » page by page. Measured on the 25 Dar Al-Riyada books: every unbalanced mark is an OCR
    loss inside one page, never speech running on to the next page, so a page starts at depth 0. A quote
    still open at its page end is closed there and marked broken: its end is unknown, so it is never
    trusted for a character's voice (the narrator reads it and it goes to review)."""
    quotes: list[Quote] = []
    stray: list[int] = []
    unclosed: list[int] = []
    for n in sorted(book.pages):
        row = book.pages[n]
        stack: list[int] = []
        for t in row:
            for ch in t.txt:
                if ch == "«":
                    stack.append(t.g)
                elif ch == "»":
                    if not stack:
                        stray.append(t.g)
                        continue
                    s = stack.pop()
                    quotes.append(Quote(s, t.g, len(stack)))
        if stack:
            end = row[-1].g
            outer = stack[0]
            unclosed.extend(stack)
            quotes.append(Quote(outer, end, 0, broken=True))
            # quotes opened inside the broken one were names or nested speech: keep them nested
            quotes.extend(Quote(s, end, i, broken=True) for i, s in enumerate(stack[1:], 1))
    quotes.sort(key=lambda q: (q.start, -q.end))
    return QuoteScan(quotes, stray, unclosed)


def quote_words(q: Quote, book: Book) -> list[str]:
    return [t.k for t in q.tokens(book) if t.k]
