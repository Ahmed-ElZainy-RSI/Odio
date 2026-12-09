"""Who is in the book: mentions -> coreference -> one Character per person, with a stable id.

How a person is recognised (all from the book's own text, no model):
  names     a short «quoted» word that is not speech («عَاصِمُ»), a word after a title (السيد مينا),
            or, in books without quote marks, a recurring word that is the subject of a speech verb
            (دَبْدُوبٌ). Spelling variants and attached prepositions are folded (لنادر = نادر = نَادَر).
  nouns     kinship / school / community / animal nouns, with their possessor: «وَالِدَتُهُ» is the
            mother of the child the story is about at that point, «وَالِدَةُ شَادِي» the mother of شادي,
            «الأُمُّ» the story's mother.
  apposition «مُعَلِّمُهُم السَّيِّدُ «مَجْدِي»» is one person: a teacher called مجدي.

Ids are a hash of what identifies the person (a name, or a role + its owner + story), so a rerun on the
same text gives the same id, and the voice mapping keyed on it stays valid.
"""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import re

from .lexicon import (ADDRESSEE, FUNCTION_WORDS, NOUN_PAIRS, SELF_TALK, bases, case_of, fold, name_gender_guess,
                      noun_of, strip, title_of, verb_of)
from .models import AgeGroup, Appearance, Character, Evidence, Gender, Importance
from .text import Book, Quote, Tok

SPEECH_PUNCT = ("!", "؟", "?")


# ── quotes: speech or a name? ───────────────────────────────────────────────────────────────
def classify_quote(q: Quote, book: Book) -> str:
    """'speech' or 'name'. A nested quote is always a name inside speech («هَيَّا «مُحَمَّد» تَأَسَّفْ»)."""
    if q.depth > 0:
        return "name"
    toks = q.tokens(book)
    words = [t for t in toks if t.k]
    prev = book.toks[q.start - 1] if q.start > 0 else None
    after_colon = prev is not None and prev.colon
    punct = any(p in t.txt for t in toks for p in SPEECH_PUNCT)
    if len(words) >= 4 or after_colon or punct or q.broken:
        return "speech"
    return "name"


# ── mentions ────────────────────────────────────────────────────────────────────────────────
@dataclass
class Mention:
    g: int
    n: int  # tokens covered
    page: int
    story: int
    token_id: str
    surface: str
    kind: str  # "name", "noun"
    key: str = ""  # character key once resolved
    case: str | None = None
    in_speech: bool = False
    prep: bool = False  # «لِوَالِدَتِهِ»، «إلى ...»: indirect object, not the doer
    gender: str | None = None  # from the noun / title
    age: str | None = None
    role: str | None = None
    possessor: str | None = None
    owner: str | None = None  # key of the owner for a kinship noun
    titled: bool = False


@dataclass
class Registry:
    names: dict[str, str]  # canonical folded name -> display form
    name_evidence: dict[str, list[Evidence]]
    mentions: list[Mention]
    speech_ranges: list[tuple[int, int]]
    characters: dict[str, Character] = field(default_factory=dict)  # by key
    key_to_id: dict[str, str] = field(default_factory=dict)
    merged: dict[str, str] = field(default_factory=dict)  # alias key -> canonical key
    possible_duplicates: list[tuple[str, str]] = field(default_factory=list)  # one letter apart: review

    def char_by_id(self, cid: str) -> Character | None:
        for c in self.characters.values():
            if c.id == cid:
                return c
        return None

    def canonical(self, key: str) -> str:
        seen = set()
        while key in self.merged and key not in seen:
            seen.add(key)
            key = self.merged[key]
        return key


def _in_ranges(g: int, ranges: list[tuple[int, int]]) -> bool:
    return any(a <= g <= b for a, b in ranges)


def discover_names(book: Book, quotes: list[Quote], kinds: dict[int, str]) -> tuple[dict[str, str], dict]:
    raw: Counter = Counter()
    front = front_pages(book)
    display: dict[str, str] = {}
    evidence: dict[str, list[Evidence]] = defaultdict(list)

    def add(key: str, shown: str, ev: Evidence) -> None:
        if len(key.replace(" ", "")) < 2 or key in FUNCTION_WORDS:
            return
        raw[key] += 1
        display.setdefault(key, shown)
        if len(evidence[key]) < 3:
            evidence[key].append(ev)

    for q in quotes:
        if kinds[id(q)] != "name":
            continue
        toks = [t for t in q.tokens(book) if t.k]
        if not toks or book.toks[q.start].page in front:
            continue
        first = toks[0].txt.split("«")[-1] if q.start == toks[0].g else toks[0].txt
        words = [fold(first)] + [t.k for t in toks[1:]]
        if not words[0] or noun_of(first) or verb_of(first) or not _name_like(first):
            continue
        key = " ".join(words)
        shown = " ".join([first.strip("«»،,.:؛!؟ ")] + [t.txt.strip("«»،,.:؛!؟ ") for t in toks[1:]])
        add(key, shown, Evidence(kind="quoted-name", detail=f"«{shown}»", page=toks[0].page, token_id=toks[0].id))
    # titles: «السَّيِّدُ مِينَا» even without quote marks
    for t in book.toks:
        if title_of(t.txt) and t.g + 1 < len(book.toks) and t.page not in front:
            nxt = book.toks[t.g + 1]
            if (nxt.page == t.page and nxt.k and not noun_of(nxt.txt) and nxt.k not in FUNCTION_WORDS
                    and not nxt.s.startswith("ال") and _name_like(nxt.txt)):
                add(nxt.k, nxt.txt.strip("«»،,.:؛!؟ "),
                    Evidence(kind="title", detail=f"{t.txt} {nxt.txt}", page=t.page, token_id=nxt.id))
    # books without quote marks: a recurring word right after a speech verb is a name (دَبْدُوبٌ)
    counts = Counter(b for t in book.toks for b in bases(t.k)[:1])
    for t in book.toks:
        v = verb_of(t.txt)
        if not v or v.participle or t.g + 1 >= len(book.toks) or t.page in front:
            continue
        nxt = book.toks[t.g + 1]
        k = nxt.k
        if ("«" not in nxt.txt and _name_like(nxt.txt) and len(k) >= 3 and k not in FUNCTION_WORDS and not k.startswith("ال") and not noun_of(nxt.txt)
                and not verb_of(nxt.txt) and k not in SELF_TALK and strip(nxt.txt) not in ADDRESSEE
                and counts[k] >= 3):
            add(k, nxt.txt.strip("«»،,.:؛!؟() "),
                Evidence(kind="speech-subject", detail=f"{t.txt} {nxt.txt} ({counts[k]} mentions)",
                         page=t.page, token_id=nxt.id))
    # fold variants: «لنَادِر» is نادر when نادر is also a name
    canon: dict[str, str] = {}
    for key in raw:
        target = key
        for b in bases(key)[1:]:
            if b in raw:
                target = b
                break
        canon[key] = target
    names: dict[str, str] = {}
    ev: dict[str, list[Evidence]] = defaultdict(list)
    for key, target in canon.items():
        names.setdefault(target, display.get(target, display[key]))
        ev[target].extend(evidence[key])
    return names, {k: v[:4] for k, v in ev.items()}


INTERJECTIONS = {"اوه", "اه", "واو", "هيا", "نعم", "لا", "حسنا", "ابدا", "شكرا", "مرحبا", "اهلا", "يا", "عفوا",
                 "حقا", "طبعا", "اسف", "اسفه", "ربما", "الله", "يالله"}


def _name_like(word: str) -> bool:
    """A name is not an interjection and not an indefinite accusative adverb («أَبَدًا»، «شُكْرًا»)."""
    core = re.sub(r"[^\u0621-\u064A\u064B-\u0652]", "", word)
    k = re.sub(r"(.)\1+", r"\1", fold(word))  # «أوووه» -> «اوه»
    return (k not in INTERJECTIONS and fold(word) not in FUNCTION_WORDS
            and not core.endswith(("ًا", "اً", "ً")))


def front_pages(book: Book) -> set[int]:
    return {n for s in book.stories if s.title == "front matter" for n in s.pages}


def _name_at(book: Book, t: Tok, names: dict[str, str]) -> tuple[str, int] | None:
    if t.g + 1 < len(book.toks):
        two = t.k + " " + book.toks[t.g + 1].k
        if two in names:
            return two, 2
    for b in bases(t.k):
        if b in names:
            return b, 1
    return None


def find_mentions(book: Book, names: dict[str, str], speech: list[tuple[int, int]]) -> list[Mention]:
    out: list[Mention] = []
    skip_until = -1
    genitive: set[int] = set()
    front = front_pages(book)
    for t in book.toks:
        if t.g <= skip_until or not t.k or t.page in front:
            continue
        story = book.story_of(t.page)
        in_sp = _in_ranges(t.g, speech)
        prep = t.g > 0 and book.toks[t.g - 1].s in {"إلى", "الى", "على", "عن", "من", "مع"}
        ttl = title_of(t.txt)
        if ttl and t.g + 1 < len(book.toks):
            hit = _name_at(book, book.toks[t.g + 1], names)
            if hit:
                key, n = hit
                out.append(Mention(t.g, 1 + n, t.page, story, t.id, f"{t.txt} {book.toks[t.g + 1].txt}", "name",
                                   key=f"name:{key}", case=case_of(t.txt), in_speech=in_sp, prep=prep,
                                   gender=ttl, age="adult", titled=True))
                skip_until = t.g + n
                continue
        hit = _name_at(book, t, names)
        if hit:
            key, n = hit
            attached = t.k[: len(t.k) - len(key)] if n == 1 and t.k.endswith(key) else ""
            out.append(Mention(t.g, n, t.page, story, t.id, t.txt, "name", key=f"name:{key}",
                               case=case_of(t.txt), in_speech=in_sp, prep=prep or "ل" in attached))
            skip_until = t.g + n - 1
            continue
        if t.g + 1 < len(book.toks):
            nxt = book.toks[t.g + 1]
            a = t.s[2:] if t.s.startswith("ال") else t.s
            b = nxt.s[2:] if nxt.s.startswith("ال") else nxt.s
            pair = NOUN_PAIRS.get((a, b))
            if pair:
                out.append(Mention(t.g, 2, t.page, story, t.id, f"{t.txt} {nxt.txt}", "noun", case=case_of(t.txt),
                                   in_speech=in_sp, prep=prep, gender=pair.gender, age=pair.age, role=pair.role))
                skip_until = t.g + 1
                continue
        nh = noun_of(t.txt)
        if not nh:
            continue
        owner = None
        if nh.bare:
            nxt = book.toks[t.g + 1] if t.g + 1 < len(book.toks) else None
            hit = _name_at(book, nxt, names) if nxt is not None and nxt.page == t.page else None
            if hit:
                owner = f"name:{hit[0]}"
                genitive.add(nxt.g)  # «وَالِدَةَ شَادِي»: شادي is the owner, never the doer
            elif nh.noun.role in KIN or nh.noun.kind == "animal":
                continue  # «أم» alone is "or"; a bare kin noun needs its owner named
            # «مُعَلِّمَةُ الصَّفِّ»: a role noun in a construct with a common noun is a person
        lprep = any(t.s.startswith(p) and noun_of(t.s[len(p):]) for p in ("ل", "ول", "فل"))
        out.append(Mention(t.g, 1, t.page, story, t.id, t.txt, "noun", case=case_of(t.txt), in_speech=in_sp,
                           prep=prep or lprep, gender=nh.noun.gender, age=nh.noun.age, role=nh.noun.role,
                           possessor=nh.possessor, owner=owner))
    for m in out:
        if m.g in genitive:
            m.case = "gen"
        elif m.case == "acc" and m.g > 0 and strip(book.toks[m.g - 1].txt) in INNA:
            m.case = "nom"  # «لَكِنَّ أَمِيرَ أَمْسَكَ»: the doer, accusative only because of لكنّ
    return out


# ── salience: who the story is about at a given point ─────────────────────────────────────────
CASE_RANK = {"nom": 0, None: 1, "acc": 2, "gen": 3}
KIN = {"mother", "father", "grandmother", "grandfather", "brother", "sister"}  # «العم» is also a title
INNA = {"إن", "ان", "أن", "لكن", "ولكن", "كأن", "ليت", "لعل", "إنّ"}  # their subject is accusative


def salient(mentions: list[Mention], before_g: int, story: int, gender: str | None,
            exclude: set[str] = frozenset(), genders: dict[str, str] | None = None,
            window: int = 60, roles: set[str] | None = None, scores: list | None = None) -> list[str]:
    """Character keys, most salient first: recent narration mentions of the story, doers before others."""
    seen: dict[str, int] = {}
    for m in reversed(mentions):
        if m.g >= before_g or m.in_speech or not m.key:
            continue
        if m.story != story or before_g - m.g > window * 6:
            break
        if m.key in exclude:
            continue
        g = (genders or {}).get(m.key) or m.gender
        if gender and g in ("male", "female") and g[0] != gender[0]:
            continue
        if roles is not None and (m.role or "child") not in roles:
            continue
        score = (before_g - m.g) + 12 * CASE_RANK.get(m.case, 1) + (25 if m.prep else 0)
        if m.key not in seen or score < seen[m.key]:
            seen[m.key] = score
    ranked = sorted(seen.items(), key=lambda kv: kv[1])
    if scores is not None:
        scores.extend(ranked)
    return [k for k, _ in ranked]


def resolve_nouns(book: Book, mentions: list[Mention], names: dict[str, str]) -> None:
    """Give each noun mention a key: role + owner (+ story when the owner is unknown)."""
    for m in mentions:
        if m.kind == "name":
            continue
        owner = m.owner
        if owner is None and m.possessor in {"m", "f"}:
            cands = salient(mentions, m.g, m.story, m.possessor,
                            exclude=set(), roles={"child", "brother", "sister"})
            cands = [c for c in cands if c.startswith("name:")] or cands
            owner = cands[0] if cands else None
        if m.possessor in {"me", "you", "us"} or (m.in_speech and owner is None):
            m.key = ""  # «أُمِّي» inside speech refers to someone; it does not introduce anyone
            continue
        m.owner = owner
        m.key = f"noun:{m.role}:{owner or f'story{m.story}'}"


def build_registry(book: Book, quotes: list[Quote]) -> Registry:
    kinds = {id(q): classify_quote(q, book) for q in quotes}
    speech = [(q.start, q.end) for q in quotes if kinds[id(q)] == "speech" and q.depth == 0]
    names, name_ev = discover_names(book, quotes, kinds)
    mentions = find_mentions(book, names, speech)
    resolve_nouns(book, mentions, names)
    reg = Registry(names, name_ev, mentions, speech)
    _merge_aliases(book, reg)
    _make_characters(book, reg)
    return reg


def _merge_aliases(book: Book, reg: Registry) -> None:
    ms = reg.mentions
    # apposition: «مُعَلِّمُهُم السَّيِّدُ «مَجْدِي»» / «كَبِيرُ القُرُودِ» + name -> one person
    for a, b in zip(ms, ms[1:]):
        if (a.kind == "noun" and b.kind == "noun" and b.g == a.g + a.n and a.key and b.key and not a.in_speech
                and a.role not in KIN and b.role not in KIN and a.owner is None and b.owner is None):
            reg.merged.setdefault(a.key, b.key)  # «جَارُهُمَا العَجُوزُ العَمُّ «رَاضِي»»: one person
        if (a.kind == "noun" and b.kind == "name" and b.g == a.g + a.n and a.key and not a.in_speech
                and a.role not in KIN):
            reg.merged.setdefault(a.key, b.key)
        comma = book.toks[a.g + a.n - 1].txt.rstrip("»").endswith("،")
        same_case = a.case is None or b.case is None or a.case == b.case
        if (a.kind == "name" and b.kind == "noun" and b.g == a.g + a.n and b.key and not b.in_speech
                and b.owner is None and b.possessor is None and not a.prep and same_case
                and (comma or strip(b.surface).lstrip("وف").startswith("ال"))):
            reg.merged.setdefault(b.key, a.key)
    # «الأم» (owner unknown) is the story's only mother when there is exactly one
    by_story: dict[tuple[int, str], set[str]] = defaultdict(set)
    for m in ms:
        if m.kind == "noun" and m.key and not m.key.endswith(f"story{m.story}"):
            by_story[(m.story, m.role)].add(reg.canonical(m.key))
    for m in ms:
        if m.kind == "noun" and m.key.endswith(f"story{m.story}"):
            owned = by_story.get((m.story, m.role), set())
            if len(owned) == 1:
                reg.merged.setdefault(m.key, next(iter(owned)))
    # names one letter apart in the same story are an OCR variant of one name (نَادِر / نَادَر fold the same;
    # this catches مَروان / مَرْوَان-like slips that change a letter)
    keys = sorted({m.key for m in ms if m.kind == "name"})
    stories: dict[str, set[int]] = defaultdict(set)
    for m in ms:
        stories[m.key].add(m.story)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            x, y = a[5:], b[5:]
            if min(len(x), len(y)) >= 4 and _edit1(x, y) and stories[a] & stories[b]:
                reg.possible_duplicates.append((a, b))
    for m in ms:
        if m.key:
            m.key = reg.canonical(m.key)


def _edit1(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1 or a == b:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    s, t = (a, b) if len(a) < len(b) else (b, a)
    return any(t[:i] + t[i + 1:] == s for i in range(len(t)))


def char_id(key: str, role: str) -> str:
    return f"{role}_{hashlib.sha1(key.encode()).hexdigest()[:6]}"


def _make_characters(book: Book, reg: Registry) -> None:
    by_key: dict[str, list[Mention]] = defaultdict(list)
    for m in reg.mentions:
        if m.key:
            by_key[m.key].append(m)
    for key, ms in by_key.items():
        gvotes: Counter = Counter()
        avotes: Counter = Counter()
        ev: list[Evidence] = []
        role = None
        for m in ms:
            if m.gender in ("male", "female"):
                gvotes[m.gender] += 3 if m.kind == "noun" or m.titled else 1
            if m.age and m.age != "unknown":
                avotes[m.age] += 3 if m.kind == "noun" or m.titled else 1
            if m.role and (role is None or m.role not in {"child"}):
                role = m.role
            prev = book.toks[m.g - 1] if m.g > 0 else None
            if prev is not None and not m.in_speech and not m.prep and m.case not in {"acc", "gen"}:
                v = verb_of(prev.txt)
                if v and v.gender and v.number == "sg":
                    gvotes["female" if v.gender == "f" else "male"] += 2
                    if len(ev) < 6:
                        ev.append(Evidence(kind="verb-agreement", detail=f"{prev.txt} {m.surface}",
                                           page=m.page, token_id=m.token_id, weight=0.2))
                elif prev.txt.endswith("َتْ") and not noun_of(prev.txt) and not title_of(prev.txt):
                    gvotes["female"] += 1  # «أَتَتْ وَالِدَتُهُ»: a feminine past verb before its subject
        # a child is someone else's possessor: «وَالِدَةُ شَادِي» says شادي is a child
        for other in reg.mentions:
            if other.owner == key and other.role in {"mother", "father", "grandmother", "grandfather", "teacher"}:
                avotes["child"] += 2
                break
        if key.startswith("name:"):
            name = reg.names.get(key[5:], key[5:])
            guess = name_gender_guess(name)
            if guess != "unknown":
                gvotes[guess] += 1
                ev.append(Evidence(kind="name-form", detail=f"{name}: {guess}", weight=0.1))
            if not avotes:
                avotes["child"] += 1
                ev.append(Evidence(kind="default-age", detail="named, no adult title or role: a child", weight=0.05))
            ev = reg.name_evidence.get(key[5:], [])[:3] + ev
            role = role or ("adult" if avotes and avotes.most_common(1)[0][0] == "adult" else "child")
        else:
            parts = key.split(":", 2)
            owner = parts[2] if len(parts) > 2 else ""
            owner_name = reg.names.get(owner[5:], "") if owner.startswith("name:") else ""
            name = _noun_display(ms[0], owner_name)
            ev.insert(0, Evidence(kind="kinship" if role in {"mother", "father", "grandmother", "grandfather"}
                                  else "role-noun", detail=ms[0].surface + (f" -> {owner_name}" if owner_name else ""),
                                  page=ms[0].page, token_id=ms[0].token_id, weight=0.3))
        gender = gvotes.most_common(1)[0][0] if gvotes else "unknown"
        age = avotes.most_common(1)[0][0] if avotes else "unknown"
        aliases = sorted({m.surface.strip("«»،,.:؛!؟() ") for m in ms} - {name})[:8]
        narr = [m for m in ms if not m.in_speech]
        first = min(ms, key=lambda m: m.g)
        conf = min(0.99, 0.5 + 0.1 * len(narr) + (0.2 if gvotes else 0) + (0.1 if key.startswith("name:") else 0.15))
        reg.characters[key] = Character(
            id=char_id(key, role or "character"), name=name, aliases=aliases,
            gender=Gender(gender if gender in {"male", "female"} else "unknown"),
            age_group=AgeGroup(age if age in {"child", "adult", "elderly"} else "unknown"),
            role=role or "character", importance=Importance.minor,
            first_appearance=Appearance(page=first.page, token_id=first.token_id),
            pages=sorted({m.page for m in ms}), stories=sorted({m.story for m in ms}),
            mentions=len(ms), confidence=conf, evidence=ev[:8])
        reg.key_to_id[key] = reg.characters[key].id


ROLE_AR = {"mother": "الأم", "father": "الأب", "grandmother": "الجدة", "grandfather": "الجد", "teacher": "المعلم",
           "brother": "الأخ", "sister": "الأخت", "shopkeeper": "صاحب المتجر", "principal": "المدير"}


def _noun_display(m: Mention, owner_name: str) -> str:
    base = m.surface.strip("«»،,.:؛!؟() ")
    if owner_name and m.role in ROLE_AR:
        return f"{ROLE_AR[m.role]}{'ة' if m.role == 'teacher' and m.gender == 'female' else ''} ({owner_name})"
    return base
