"""Re-voice a book after its cast.json or the text of some pages changed, then rebuild its reader (same UI).

    python work/audio/fix_page.py "result/دار الريادة/الأمانة"

A cast book is voiced by takes (one recording per character for the whole book), so a page is not
re-voiced on its own: the run records again only the takes whose voice, style or text changed (paid)
and reuses the others from <book>/takes/ (free). Page numbers after the book are accepted and ignored.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_books import finish, speak_by_role  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
sys.exit(0 if finish(Path(sys.argv[1]).resolve(), speak_by_role.make_client(), force=True) == "done" else 1)
