"""Change the voices of some roles everywhere, and record again only those roles (one take each).

    python work/audio/apply_voices.py --template            # update the template that new books copy
    python work/audio/apply_voices.py "result/دار الريادة/الأمانة" [...]

Chosen by ear on 2026-12-03 (work/audio/samples): mother = Achernar, boy = Leda; boy2 moves to
Zephyr so the two boys still sound different. Both boys use the "real child" style.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from voice_samples_styles import BOY_STYLE, MOTHER_STYLE  # noqa: E402

NEW = {
    "mother": {"voice": "Achernar", "style": MOTHER_STYLE},
    "boy": {"voice": "Leda", "style": BOY_STYLE},
    "boy2": {"voice": "Zephyr", "style": BOY_STYLE.replace("eight-year-old", "ten-year-old")},
}
TEMPLATE = HERE / "books" / "الأمانة" / "cast.json"


def update_roles(cast_path: Path) -> set[str]:
    cast = json.loads(cast_path.read_text(encoding="utf-8"))
    changed = {r for r, spec in NEW.items() if r in cast["roles"] and cast["roles"][r] != spec}
    for r in changed:
        cast["roles"][r] = NEW[r]
    cast_path.write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    return changed


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--template"]:
        print("template:", sorted(update_roles(TEMPLATE)))
        return
    from run_books import finish, speak_by_role
    client = speak_by_role.make_client()
    for arg in sys.argv[1:]:
        book = Path(arg).resolve()
        changed = update_roles(book / "cast.json")
        print(f"\n##### {book.name}: new voice for {sorted(changed) or 'no role'}", flush=True)
        # by takes: only the changed roles are recorded again; the other takes are reused for free
        if finish(book, client, force=bool(changed)) == "stop":
            return

if __name__ == "__main__":
    main()
