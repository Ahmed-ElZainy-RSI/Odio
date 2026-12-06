"""Check a book's cast.json before paying for any audio. No API calls, nothing is changed.

    python work/audio/check_cast.py "work/audio/books/الأمانة"
    python work/audio/check_cast.py "work/audio/books/الأمانة" --pages 20 23 24 26

It checks that every line fits its page and names a role that exists, then prints each page
split into speakers exactly as run_speak_cast.py will send it, so you can read who says what.
At the end: pages still without audio, and how many TTS requests they will take.
"""
import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from pipeline.run_speak_cast import NARRATOR, stretches  # noqa: E402  (pure functions, no API)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("book", type=Path)
    ap.add_argument("--pages", nargs="+", type=int)
    a = ap.parse_args()

    cast = json.loads((a.book / "cast.json").read_text(encoding="utf-8"))
    roles = cast.get("roles", {})
    errors = []
    if NARRATOR not in roles:
        errors.append(f"no '{NARRATOR}' role")
    for role, spec in roles.items():
        if not spec.get("voice"):
            errors.append(f"role {role!r} has no voice")

    todo, requests = [], 0
    for path in sorted(a.book.glob("p[0-9]*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        n = rec["page"]
        if a.pages and n not in a.pages:
            continue
        tokens = rec.get("tokens", [])
        lines = cast.get("lines", {}).get(str(n), [])
        for _, _, role in lines:
            if role not in roles:
                errors.append(f"p{n:03d}: role {role!r} is not in roles")
        try:
            parts = stretches(len(tokens), lines) if tokens else []
        except ValueError as e:
            errors.append(f"p{n:03d}: {e}")
            continue
        done = rec.get("status") == "spoken" and (a.book / "audio" / f"p{n:03d}.wav").exists()
        if not done and tokens:
            todo.append(n)
            requests += len(parts)
        print(f"\n=== p{n:03d}  {'✓ has audio' if done else '✗ no audio yet'}")
        for first, last, role in parts:
            text = " ".join(t["txt"] for t in tokens[first:last])
            print(f"  [{role:>11} · {roles.get(role, {}).get('voice', '?'):>12}]  {text}")

    print("\n" + "-" * 60)
    print("errors:", *(errors or ["none"]), sep="\n  ")
    print(f"pages without audio: {todo or 'none'}  ->  {requests} TTS requests")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
