"""Split the small story books of result_backup_2026-11-26 into N balanced lists for run_books.py --list."""
import glob
import json
import os
import sys
from pathlib import Path

ODIO = Path(__file__).resolve().parents[2]
R = ODIO / "result_backup_2026-11-26"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 3
MAX_TOKENS = 1100

rows = []
for pub in ["دار الريادة", "دار المستقبل", "مؤسسة حورس"]:
    for d in sorted((R / pub).iterdir()):
        if not d.is_dir():
            continue
        tok = sum(len(json.loads(Path(p).read_text(encoding="utf-8")).get("tokens", []))
                  for p in glob.glob(str(d / "p[0-9]*.json")))
        if tok > MAX_TOKENS or d.name == "أرنوب المهمل":
            continue
        if pub == "دار الريادة" and d.name == "دبدوب الطماع":  # same book as دار المستقبل's
            continue
        path = ODIO / "work/audio/books/الأمانة" if d.name == "الأمانة" else d
        rows.append((tok, str(path)))
rows.sort(reverse=True)
lists, load = [[] for _ in range(N)], [0] * N
for tok, path in rows:
    i = load.index(min(load))
    lists[i].append(path)
    load[i] += tok
for i, lst in enumerate(lists):
    (ODIO / f"work/audio/batch{i}.txt").write_text("\n".join(lst) + "\n", encoding="utf-8")
print(len(rows), load)
