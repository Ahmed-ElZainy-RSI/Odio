"""Write a book's cast.json automatically: find who speaks each line, give them the voices of «الأمانة».

    python work/audio/auto_cast.py "work/audio/books/<book>"

One text request per book (the whole book at once, so a speaker named on the previous page is
still known). The model returns each spoken line as *text*, not as token numbers; the span is
found here by matching the text against the page's tokens. A line that can't be found exactly
is dropped, so the narrator reads it: a wrong voice confuses a child more than the narrator does.
"""
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TEMPLATE = HERE / "books" / "الأمانة" / "cast.json"
TEXT_MODEL = os.environ.get("CAST_TEXT_MODEL", "gemini-3.5-flash")

ROLE_HINTS = {
    "boy": "a boy child (the main boy, or male young animal)",
    "boy2": "a second, different boy child",
    "girl": "an older girl, about 10-14 (big sister)",
    "little_girl": "a small girl, about 4-8 (or female young animal)",
    "mother": "a mother / grandmother / adult woman (or female adult animal)",
    "teacher": "a female teacher, or a second adult woman",
    "man": "a kind older man, father or grandfather (or male adult animal)",
    "man2": "a second adult man, firm (male teacher, judge, king)",
    "man3": "a third adult man (shopkeeper, neighbour, other)",
}

_DIAC = re.compile(r"[ً-ٰٟـ]")
_NONWORD = re.compile(r"[^\w]", re.UNICODE)


def fold(s: str) -> str:
    s = _DIAC.sub("", s)
    s = s.translate(str.maketrans("أإآٱ", "اااا")).replace("ة", "ه").replace("ى", "ي")
    return _NONWORD.sub("", s)


def find_span(keys: list[str], words: list[str], start: int) -> tuple[int, int] | None:
    """First place at or after `start` where `words` appear in `keys` in a row.

    Tokens that are only punctuation (a lone «؟» or «») fold to "" and are stepped over, on the
    page and in the model's text alike, so they can't break a match.
    """
    words = [w for w in words if w]
    if not words:
        return None
    for i in range(start, len(keys)):
        if keys[i] != words[0]:
            continue
        j, k = i, 0
        while j < len(keys) and k < len(words):
            if keys[j] == "":
                j += 1
            elif keys[j] == words[k]:
                j += 1; k += 1
            else:
                break
        if k == len(words):
            return i, j
    return None


def prompt_for(pages: list[tuple[int, list[str]]]) -> str:
    book = "\n".join(f"[page {n}] " + " ".join(toks) for n, toks in pages)
    roles = "\n".join(f"- {k}: {v}" for k, v in ROLE_HINTS.items())
    return f"""You are preparing an Arabic children's book to be read aloud by a cast: a narrator
reads everything, and each character who SPEAKS gets their own voice for the words they say.

Find every line of direct speech in the book and who says it.

Rules:
- "text" must be copied EXACTLY from the page, word for word, with the same diacritics,
  and must contain ONLY the spoken words. Leave out the speech verb and the speaker's name
  ("قَالَ أَرْنُوبُ", "رَدَّتِ الْأُمُّ:", "سَأَلَ عَاصِمٌ وَالِدَتَهُ:") -- the narrator reads those.
- If narration resumes in the middle ("... وَتَرَكَهُ وَذَهَبَ"), stop the line before it.
- A character talking to themselves counts as speech. A sentence the narrator says to the reader does not.
- Speech is often NOT in quote marks. Use the meaning. If a page starts with speech, the
  speaker may be known from the previous page.
- Skip title pages, author names, ISBN and publisher text.
- Do not list a line if you are unsure who says it.
- Put the lines of each page in the order they appear.
- Give each character one role from this list. Different characters get different roles while
  roles are left; animals get the role that fits their gender and age:
{roles}

Answer only JSON:
{{"characters": [{{"name": "...", "role": "boy"}}],
  "lines": [{{"page": 4, "role": "boy", "text": "..."}}]}}

The book:
{book}
"""


def ask(client, text: str) -> dict:
    from google.genai import types
    resp = client.models.generate_content(
        model=TEXT_MODEL, contents=text,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0))
    return json.loads(resp.text)


def build_cast(book: Path, client) -> dict:
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    recs = {}
    for p in sorted(book.glob("p[0-9]*.json")):
        r = json.loads(p.read_text(encoding="utf-8"))
        recs[r["page"]] = r
    pages = [(n, [t["txt"] for t in r["tokens"]]) for n, r in recs.items() if r.get("tokens")]
    answer = ask(client, prompt_for(pages))

    lines, dropped, at = {}, [], {}
    for ln in answer.get("lines", []):
        n, role, text = ln.get("page"), ln.get("role"), ln.get("text", "")
        if n not in recs or role not in ROLE_HINTS:
            dropped.append(ln); continue
        keys = [fold(t["txt"]) for t in recs[n]["tokens"]]
        span = find_span(keys, [fold(w) for w in text.split()], at.get(n, 0))
        if not span:
            dropped.append(ln); continue
        lines.setdefault(str(n), []).append([span[0], span[1], role])
        at[n] = span[1]

    used = {"narrator"} | {role for ls in lines.values() for _, _, role in ls}
    who = {}
    for c in answer.get("characters", []):
        if c.get("role") in used:
            who[c["role"]] = "، ".join(filter(None, [who.get(c["role"]), c.get("name", "")]))
    cast = {"who": who,
            "roles": {k: v for k, v in template["roles"].items() if k in used},
            "lines": dict(sorted(lines.items(), key=lambda kv: int(kv[0]))),
            "auto": {"model": TEXT_MODEL, "found": sum(map(len, lines.values())),
                     "dropped": [f"p{d.get('page')} {d.get('role')}: {d.get('text', '')[:60]}" for d in dropped]}}
    return cast


def client_v1beta():
    from dotenv import load_dotenv
    from google import genai
    from google.genai import types
    load_dotenv(REPO / ".env")
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                        http_options=types.HttpOptions(api_version="v1beta"))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    book = Path(sys.argv[1])
    cast = build_cast(book, client_v1beta())
    (book / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{book.name}: {cast['auto']['found']} lines, roles {sorted(cast['roles'])}, "
          f"dropped {len(cast['auto']['dropped'])}")
