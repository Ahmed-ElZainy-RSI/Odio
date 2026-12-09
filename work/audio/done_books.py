"""Print the books in the given list files that are completely done: every page spoken, no old
mother/boy voice left, and reader.html newer than every page record."""
import json
import sys
from pathlib import Path

OLD = {("mother", "Sulafat"), ("boy", "Zephyr"), ("boy2", "Leda")}
sys.stdout.reconfigure(encoding="utf-8")
for lst in sys.argv[1:]:
    for line in Path(lst).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        book = Path(line.strip())
        recs = [(p, json.loads(p.read_text(encoding="utf-8"))) for p in book.glob("p[0-9]*.json")]
        reader = book / "reader.html"
        done = (recs and reader.exists()
                and all(r.get("status") == "spoken" for _, r in recs)
                and not any((c[2], c[3]) in OLD for _, r in recs for c in r.get("cast", []))
                and reader.stat().st_mtime >= max(p.stat().st_mtime for p, _ in recs))
        if done:
            print(book.name)
