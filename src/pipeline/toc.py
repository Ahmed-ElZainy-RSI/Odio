"""Put a table of contents into Arabic reading order: each title, then its pages, lowest page first.

A contents row is printed in two columns, the title on the right and the page range on the left.
The OCR does not always read the row right to left. Three layouts come out of the same kind of page
(measured on the 16 قيمي books, 2026-12-07):

    title 2 - 6        right                                    (5 books)
    title 6 - 2        title first, range read left to right    (4 books)
    6 - 2 title        the whole row read left to right         (7 books)

The reader and the TTS both take the tokens in order, so the last two were spoken
"six, two, <title>" or "<title>, six, two". This module reorders the tokens; it never changes a
token's text, id or box, so the page still matches the print and the highlighting follows the audio.

Nothing is guessed: the rows must alternate title / numbers with the same number of each, and the
first page of every entry must not go down once reordered. Anything else is left as it is and
reported, so an unusual page goes to review instead of being scrambled.
"""
import re

_DIAC = re.compile(r"[ً-ْٰـ]")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_NUM = re.compile(r"^[(\[]?(\d{1,4})[)\]]?[.،,]?$")
_RANGE = re.compile(r"^(\d{1,4})\s*[-–—]\s*(\d{1,4})$")  # "2-6" read as one token
_DASH = re.compile(r"^[-–—ـ]$")
_LEADER = re.compile(r"^[.…·_]{2,}$")

MARKERS = {"المحتوى", "المحتويات", "الفهرس", "فهرس", "المحتوي"}


def _plain(txt: str) -> str:
    return _DIAC.sub("", txt).translate(_DIGITS).strip(":،.")


def marker_index(tokens: list[dict], within: int = 12) -> int | None:
    """Index of the «المحتوى» / «الفهرس» heading among the first `within` tokens, or None."""
    for i, t in enumerate(tokens[:within]):
        if _plain(t["txt"]) in MARKERS:
            return i
    return None


def _kind(txt: str) -> str:
    s = _plain(txt)
    if _NUM.match(s) or _RANGE.match(s):
        return "num"
    if _DASH.match(s) or _LEADER.match(s):
        return "sep"
    return "word"


def _runs(tokens: list[dict]) -> list[tuple[str, list[dict]]]:
    """Consecutive tokens grouped as ('pages', [...]) or ('title', [...])."""
    runs: list[tuple[str, list[dict]]] = []
    for t in tokens:
        kind = "title" if _kind(t["txt"]) == "word" else "pages"
        if runs and runs[-1][0] == kind:
            runs[-1][1].append(t)
        else:
            runs.append((kind, [t]))
    return runs


def _numbers(run: list[dict]) -> list[int]:
    out = []
    for t in run:
        s = _plain(t["txt"])
        m = _RANGE.match(s) or _NUM.match(s)
        if m:
            out += [int(g) for g in m.groups()]
    return out


def _ascending(run: list[dict]) -> tuple[list[dict], bool]:
    """«6 - 2» -> «2 - 6» by swapping the two number tokens (ids and boxes travel with them)."""
    nums = [i for i, t in enumerate(run) if _kind(t["txt"]) == "num"]
    if len(nums) != 2:
        return run, False
    a, b = (_numbers([run[i]]) for i in nums)
    if len(a) != 1 or len(b) != 1 or a[0] <= b[0]:
        return run, False
    out = list(run)
    out[nums[0]], out[nums[1]] = run[nums[1]], run[nums[0]]
    return out, True


def reading_order(tokens: list[dict], start: int | None = None) -> tuple[list[dict], dict]:
    """Return (tokens in reading order, report). `start` is the first token of the contents list
    (default: just after the «المحتوى» heading). Tokens before it (book title, heading) stay put."""
    if start is None:
        m = marker_index(tokens)
        if m is None:
            return tokens, {"changed": False, "why": "no contents heading"}
        start = m + 1
    head, body = tokens[:start], tokens[start:]
    runs = _runs(body)
    kinds = [k for k, _ in runs]
    n_titles, n_pages = kinds.count("title"), kinds.count("pages")
    if n_titles < 2 or n_titles != n_pages or any(a == b for a, b in zip(kinds, kinds[1:])):
        return tokens, {"changed": False, "why": f"not a title/pages list ({n_titles} titles, {n_pages} page groups)"}

    layout = "title-first" if kinds[0] == "title" else "numbers-first"
    pairs = ([(runs[i][1], runs[i + 1][1]) for i in range(0, len(runs), 2)] if layout == "title-first"
             else [(runs[i + 1][1], runs[i][1]) for i in range(0, len(runs), 2)])

    entries, swapped = [], 0
    for title, pages in pairs:
        pages, did = _ascending(pages)
        swapped += did
        entries.append((title, pages))
    firsts = [(_numbers(p) or [0])[0] for _, p in entries]
    if any(b < a for a, b in zip(firsts, firsts[1:])):
        return tokens, {"changed": False, "layout": layout,
                        "why": f"entry pages do not go up once reordered: {firsts}"}

    out = head + [t for title, pages in entries for t in title + pages]
    changed = [t["id"] for t in out] != [t["id"] for t in tokens]
    return out, {"changed": changed, "layout": layout, "entries": len(entries), "ranges_flipped": swapped}
