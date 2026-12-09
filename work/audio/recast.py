"""Redo a voiced book's cast with the current auto_cast.py, and re-voice only the pages whose lines changed.

    python work/audio/recast.py "result/دار الريادة/الغضب والجدال" [...]

For books cast before a matching fix: lines that used to be dropped (read by the narrator) are found
now. One text request per book, plus TTS for the takes of the roles whose lines changed. Then the reader is rebuilt.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_cast  # noqa: E402
from run_books import finish, speak_by_role  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
for arg in sys.argv[1:]:
    book = Path(arg).resolve()
    old = json.loads((book / "cast.json").read_text(encoding="utf-8"))
    if not old.get("auto", {}).get("dropped"):
        print(f"{book.name}: nothing dropped, unchanged")
        continue
    new = auto_cast.build_cast(book, auto_cast.client_v1beta())
    changed = sorted(int(n) for n in set(old["lines"]) | set(new["lines"])
                     if old["lines"].get(n) != new["lines"].get(n))
    # keep every voice already used, so unchanged pages stay valid
    new["roles"] = {**old["roles"], **new["roles"]}
    (book / "cast.json").write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{book.name}: found {new['auto']['found']} (was {old['auto']['found']}), "
          f"dropped {len(new['auto']['dropped'])}, re-voicing pages {changed}", flush=True)
    if changed:  # by takes: only the roles whose lines changed are recorded again (speak_by_role.py)
        if finish(book, speak_by_role.make_client(), force=True) == "stop":
            break
    for d in new["auto"]["dropped"]:
        print("   still dropped:", d)
