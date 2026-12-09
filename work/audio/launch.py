"""Start detached jobs (Windows), one per batch list, logs next to the list.

    python work/audio/launch.py                       # run_books.py --list for every batchN.txt
    python work/audio/launch.py fixjob.txt apply      # one job: recast + apply_voices for the books listed
"""
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ODIO = HERE.parents[1]
env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP


def start(cmd: str, lst: Path) -> None:
    log = open(lst.with_suffix(".log"), "w", encoding="utf-8")
    p = subprocess.Popen(cmd, cwd=ODIO, env=env, stdout=log, stderr=subprocess.STDOUT,
                         creationflags=flags, shell=True)
    print(lst.name, p.pid)


py = f'"{sys.executable}" -u'
if len(sys.argv) == 3 and sys.argv[2] == "apply":
    lst = HERE / sys.argv[1]
    books = " ".join(f'"{b}"' for b in lst.read_text(encoding="utf-8").splitlines() if b.strip())
    start(f'{py} "{HERE / "recast.py"}" {books} & {py} "{HERE / "apply_voices.py"}" {books}', lst)
else:
    for lst in sorted(HERE.glob("batch[0-9].txt")):
        start(f'{py} "{HERE / "run_books.py"}" --list "{lst}"', lst)
