"""Find every book's characters, who says each line, and give each character one fixed voice (spec 038).

    python src/pipeline/run_characters.py "result/دار الريادة/الأمانة"          # one book
    python src/pipeline/run_characters.py --publisher "دار الريادة"             # every book of a publisher
    python src/pipeline/run_characters.py --publisher "دار الريادة" --workers 4
    python src/pipeline/run_characters.py "result/دار الريادة/الأمانة" --llm dry-run   # price the LLM pass
    python src/pipeline/run_characters.py "result/دار الريادة/الأمانة" --llm on --budget-usd 0.10  (PAID)

Free by default: local analysis only, no network. Writes <book>/characters/*.json and never touches the
page records, cast.json or audio. A book already done with the same inputs is skipped (--force redoes it).
Exit code 1 when any book fails a quality check marked error.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.characters.models import RunConfig  # noqa: E402
from pipeline.characters.pipeline import process_book  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
_STD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
               "logger": record.name, "msg": record.getMessage()}
        out.update({k: v for k, v in record.__dict__.items() if k not in _STD})
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def setup_logging(level: str, log_file: Path | None) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(JsonFormatter())
    root.addHandler(h)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(JsonFormatter())
        root.addHandler(fh)


def is_book(p: Path) -> bool:
    return p.is_dir() and any(p.glob("p[0-9][0-9][0-9].json"))


def find_books(paths: list[str], publishers: list[str]) -> list[Path]:
    roots = [Path(p) for p in paths] + [REPO / "result" / pub for pub in publishers]
    books: list[Path] = []
    for r in roots:
        if is_book(r):
            books.append(r)
        elif r.is_dir():
            books += sorted(p for p in r.iterdir() if is_book(p))
        else:
            raise SystemExit(f"not a book or a folder of books: {r}")
    return list(dict.fromkeys(b.resolve() for b in books))


def _one(book: str, cfg: dict, force: bool, reassign: bool, level: str) -> dict:
    setup_logging(level, None)
    try:
        return process_book(Path(book), RunConfig(**cfg), force=force, reassign=reassign)
    except Exception as e:  # noqa: BLE001 - one book's failure never stops the others (constitution V)
        logging.getLogger("characters").exception("book failed", extra={"book": Path(book).name})
        return {"book": Path(book).name, "error": f"{type(e).__name__}: {e}"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("books", nargs="*", help="book folders, or folders of books")
    ap.add_argument("--publisher", action="append", default=[], help="a publisher folder under result/")
    ap.add_argument("--threshold", type=float, default=0.7, help="confidence a line needs for a character's voice")
    ap.add_argument("--llm", choices=["off", "dry-run", "on"], default="off")
    ap.add_argument("--llm-model", default="gemini-3.8-flash")
    ap.add_argument("--budget-usd", type=float, default=0.25, help="hard cap per book for --llm on")
    ap.add_argument("--no-prior", action="store_true", help="ignore the existing cast.json")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--force", action="store_true", help="redo books whose inputs did not change")
    ap.add_argument("--reassign-voices", action="store_true", help="drop locked voices (approval needed)")
    ap.add_argument("--log-level", default="WARNING")
    ap.add_argument("--log-file", type=Path)
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    setup_logging(a.log_level, a.log_file)
    books = find_books(a.books, a.publisher)
    if not books:
        print("no books found")
        return 2
    cfg = RunConfig(threshold=a.threshold, llm=a.llm, llm_model=a.llm_model, budget_usd=a.budget_usd,
                    use_prior_cast=not a.no_prior).model_dump()
    results = []
    if a.workers > 1 and len(books) > 1:
        with ProcessPoolExecutor(a.workers) as ex:
            futs = [ex.submit(_one, str(b), cfg, a.force, a.reassign_voices, a.log_level) for b in books]
            results = [f.result() for f in as_completed(futs)]
    else:
        results = [_one(str(b), cfg, a.force, a.reassign_voices, a.log_level) for b in books]
    results.sort(key=lambda r: r["book"])
    print_table(results)
    return 1 if any(r.get("error") or r.get("checks_failed") for r in results) else 0


def print_table(results: list[dict]) -> None:
    head = f"{'book':38} {'chars':>5} {'speak':>5} {'lines':>5} {'ok':>4} {'rev':>4} {'agree':>7} {'$llm est':>9}  checks"
    print(head)
    print("-" * len(head))
    for r in results:
        if r.get("error"):
            print(f"{r['book'][:38]:38} ERROR {r['error'][:80]}")
            continue
        ag = r.get("agree_with_existing_cast") or {}
        agree = f"{ag.get('agree')}/{ag.get('of')}" if ag.get("of") else "-"
        est = r.get("llm_estimate_usd")
        print(f"{r['book'][:38]:38} {r.get('characters', 0):>5} {r.get('speaking', 0):>5} {r.get('speech_lines', 0):>5}"
              f" {r.get('accepted', 0):>4} {r.get('review', 0):>4} {agree:>7} {('%.4f' % est) if est is not None else '-':>9}"
              f"  {'FAIL ' + ','.join(r['checks_failed']) if r.get('checks_failed') else 'pass'}"
              f"{'  (unchanged, skipped)' if r.get('skipped') else ''}")
    tot = [r for r in results if not r.get("error")]
    print("-" * len(head))
    print(f"{len(tot)} book(s); paid calls {sum(r.get('paid_calls', 0) for r in tot)}, "
          f"actual ${sum(r.get('actual_usd', 0.0) for r in tot):.4f}; LLM pass if enabled ~"
          f"${sum(r.get('llm_estimate_usd') or 0 for r in tot):.4f}")


if __name__ == "__main__":
    raise SystemExit(main())
