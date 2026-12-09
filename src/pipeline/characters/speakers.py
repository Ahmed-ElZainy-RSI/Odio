"""Dialogue segments and who says each one.

Segments: every quoted speech «...» (outermost quote, not a name), and, in books without quote marks,
the words after «قَالَ ...:» up to where the narration resumes (its end is a guess, so it is never trusted
without review). Everything else is narration. Together they cover every token exactly once, in order.

Speaker, in decreasing order of evidence (each gives a confidence, and the reasons are kept):
  explicit-subject      a speech verb and its subject right after it: «سَأَلَ عَاصِمٌ وَالِدَتَهُ:»     0.92
  clause-subject        the verb has no subject after it; the doer named earlier in the same clause:
                        «كَانَتْ وَالِدَةُ شَادِي سَعِيدَةً، وَفَكَّرَتْ:»                                 0.82
  previous-sentence     no speech verb; the subject of the sentence before: «غَضِبَ مَرْوَانُ. «...»»   0.62
  salience              a pronoun verb «قَالَتْ لَهُ:»: the character the story is about at that point,
                        of the verb's gender, minus the addressee(s)                0.72 if one fits, 0.55 if several
Then the checks that can lower it: the verb's gender against the character's, «أُمِّي» in the speech
(the speaker is a child), «يَا بُنَيَّ» (an adult), a vocative naming the candidate (they are the one
spoken to), a dual/plural verb (several speakers: narrator), a broken quote or an unquoted span.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .lexicon import (ADDRESSEE, NARRATION_RESUMES, NOT_SPEECH_INTRO, SELF_TALK, TRANSITIVE, Verb,
                      has_object_suffix, strip, verb_of)
from .models import Evidence, PageRange, Segment, SegmentKind, SegmentStatus
from .registry import Mention, Registry, classify_quote, salient
from .text import Book, Quote, Tok

NARRATOR = "narrator"
INTRO_MAX = 16
CHILD_CUES = {"أمي", "ماما", "أبي", "بابا", "جدتي", "جدي", "ياأمي", "ياأبي", "معلمتي"}
ADULT_CUES = {"طفلي", "بني", "ابني", "يابني", "أولادي", "ياأولاد", "ياأطفال", "أطفالي", "ابنتي", "بنتي",
              "صغيري", "ياصغيري", "حبيبي"}


@dataclass
class Draft:
    start: int
    end: int
    kind: SegmentKind
    broken: bool = False
    speaker: str | None = None  # character key
    confidence: float = 0.0
    method: str = ""
    addressee: str | None = None
    verb: Verb | None = None
    evidence: list[Evidence] = field(default_factory=list)
    decided: bool = False  # settled by hand (characters_decisions.json): final


# ── segmentation ─────────────────────────────────────────────────────────────────────────────
def speech_drafts(book: Book, reg: Registry, quotes: list[Quote]) -> list[Draft]:
    out: list[Draft] = []
    for q in quotes:
        if q.depth == 0 and classify_quote(q, book) == "speech":
            out.append(Draft(q.start, q.end, SegmentKind.direct, broken=q.broken))
    covered = [(d.start, d.end) for d in out]
    for t in book.toks:
        if not t.colon or any(a <= t.g <= b for a, b in covered) or t.g + 1 >= len(book.toks):
            continue
        nxt = book.toks[t.g + 1]
        if "«" in nxt.txt or any(a <= nxt.g <= b for a, b in covered):
            continue
        intro = (_intro(book, t.g, max(0, t.g - 6)) + [t])[-7:]
        if t.k in NOT_SPEECH_INTRO or not any(verb_of(x.txt) and "«" not in x.txt for x in intro):
            continue
        end = _unquoted_end(book, t.g + 1)
        if end >= t.g + 1:
            out.append(Draft(t.g + 1, end, SegmentKind.unquoted))
            covered.append((t.g + 1, end))
    out.sort(key=lambda d: d.start)
    kept: list[Draft] = []
    for d in out:  # guard: segments never overlap (coverage is checked again in validate)
        if kept and d.start <= kept[-1].end:
            if kept[-1].kind == SegmentKind.unquoted and d.start > kept[-1].start:
                kept[-1].end = d.start - 1
            else:
                continue
        kept.append(d)
    return kept


def _unquoted_end(book: Book, start: int) -> int:
    """Where speech after «قال:» with no quote marks ends: the sentence end, the next speech verb, or a word
    that resumes the narration after a comma. At most 60 tokens; may run on to the next page."""
    j = start
    while j < len(book.toks) and j - start < 60:
        t = book.toks[j]
        if j > start:
            prev = book.toks[j - 1]
            if "«" in t.txt:  # a quotation starts: the unquoted speech ended before it
                return j - 1
            if prev.page != t.page and prev.ends_sentence:
                return j - 1
            if verb_of(t.txt) and "«" not in t.txt and any(x.colon for x in book.toks[j: j + 4]):
                return j - 1
            if prev.ends_clause and (t.k in NARRATION_RESUMES or t.k.startswith(("ثم", "وعند"))):
                return j - 1
        if t.ends_sentence:
            return j
        j += 1
    return j - 1


# ── attribution ──────────────────────────────────────────────────────────────────────────────
def _intro(book: Book, start: int, floor: int) -> list[Tok]:
    out: list[Tok] = []
    j = start - 1
    while j >= floor and len(out) < INTRO_MAX:
        t = book.toks[j]
        if t.ends_sentence:
            break
        out.append(t)
        j -= 1
    return list(reversed(out))


def _prev_sentence(book: Book, before: int, floor: int) -> list[Tok]:
    j = before - 1
    while j >= floor and not book.toks[j].ends_sentence:
        j -= 1
    end = j
    out: list[Tok] = []
    j = end
    while j >= floor and len(out) < 20:
        t = book.toks[j]
        if t.ends_sentence and j != end:
            break
        out.append(t)
        j -= 1
    return list(reversed(out))


class Attributor:
    def __init__(self, book: Book, reg: Registry) -> None:
        self.book, self.reg = book, reg
        self.narr = [m for m in reg.mentions if m.key and not m.in_speech]
        self.by_g = {m.g: m for m in reg.mentions if m.key}
        self.gender = {k: c.gender for k, c in reg.characters.items()}
        self.age = {k: c.age_group for k, c in reg.characters.items()}

    def mentions_in(self, toks: list[Tok]) -> list[Mention]:
        return [self.by_g[t.g] for t in toks if t.g in self.by_g and not self.by_g[t.g].in_speech]

    def gender_ok(self, key: str, v: Verb | None) -> bool:
        g = self.gender.get(key, "unknown")
        return v is None or v.gender is None or g == "unknown" or g[0] == v.gender

    def run(self, drafts: list[Draft]) -> None:
        prev_end = -1
        prev: Draft | None = None
        for d in drafts:
            self.attribute(d, max(prev_end + 1, 0), prev)
            prev_end, prev = d.end, d

    def attribute(self, d: Draft, floor: int, prev: Draft | None) -> None:
        book = self.book
        story = book.story_of(book.toks[d.start].page)
        intro = _intro(book, d.start, floor)
        inside = book.toks[d.start: d.end + 1]
        ev = d.evidence
        # a quoted or registered name is never the verb: «نَادِيَة» is not «نادى»
        verbs = [(t, verb_of(t.txt)) for t in intro if verb_of(t.txt) and not self._is_name(t)]
        # post-posed attribution: «...» قالَ عَاصِمٌ
        after = book.toks[d.end + 1: d.end + 4]
        if not verbs and after and verb_of(after[0].txt) and "«" not in after[0].txt and not after[0].colon:
            verbs = [(after[0], verb_of(after[0].txt))]
            intro = intro + after
        last_v = verbs[-1][0].g if verbs else -1
        addressee_kw = next((ADDRESSEE[x.s] for x in intro if x.s in ADDRESSEE and x.g > last_v), None)
        self_talk = any(x.s in SELF_TALK or x.k in {"نفسه", "نفسها"} for x in intro)
        if verbs:
            d.verb = verbs[-1][1]
            ev.append(Evidence(kind="speech-verb", detail=" ".join(x.txt for x in intro[-6:]),
                               page=verbs[-1][0].page, token_id=verbs[-1][0].id, weight=0.3))
        if (d.verb and d.verb.kind == "thought") or self_talk:
            d.kind = SegmentKind.thought if d.kind == SegmentKind.direct else d.kind
        vocatives = self._vocatives(inside)
        # whoever the line names is talked to or about: «...السَّيِّدُ «حَاتِمُ» لَنْ يَمْتَدِحَنِي»
        named_inside = {self.by_g[t.g].key for t in inside if t.g in self.by_g and self.by_g[t.g].key}
        excluded = set(vocatives) | named_inside
        for m in self.mentions_in(intro):
            if m.prep:
                excluded.add(m.key)
                d.addressee = d.addressee or m.key

        # 1. explicit subject after the speech verb. Only the last verb counts, or the main verb before a
        # participle («أَضَافَ السَّيِّدُ سَعِيدٌ قَائِلًا»): in «سَأَلَهُ أَمْجَدُ... فَأَجَابَهُ:» أمجد asked, he
        # did not answer.
        subjects_of: dict[int, Mention] = {}
        for vt, v in verbs:
            nxt_verb = min([t.g for t, _ in verbs if t.g > vt.g] + [d.start])
            for m in [m for m in self.mentions_in(intro) if vt.g < m.g < nxt_verb]:
                if m.prep or m.case in {"acc", "gen"} or not self.gender_ok(m.key, v):
                    continue
                if (v.lemma in TRANSITIVE and not has_object_suffix(vt.txt) and m.case != "nom"
                        and self._earlier_doer(intro, vt.g, v)):
                    excluded.add(m.key)  # «وَأَخْبَرَ «أَمْجَد»»: the one told; the doer was named before
                    d.addressee = d.addressee or m.key
                    break
                subjects_of[vt.g] = m
                break
        for vt, v in reversed(verbs):
            m = subjects_of.get(vt.g)
            if m is not None and v.number == "sg":
                self._set(d, m.key, 0.92, "explicit-subject", f"{vt.txt} {m.surface}", m)
                break
            if not v.participle:
                break
        if d.verb and d.verb.kind == "reply" and not d.speaker:
            # the one who answers is not the one who asked
            excluded |= {m.key for g, m in subjects_of.items() if g < verbs[-1][0].g
                         and dict((t.g, vb) for t, vb in verbs)[g].kind in {"say", "reply", "thought"}}
        if not d.speaker and self._coordinated_doers([t for t in intro if t.g > last_v]):
            d.kind = SegmentKind.group  # «كَذِبَ «عُمَرُ» وَ«مُهَنَّدُ»: «...»»: two speak at once -> narrator
            d.method, d.confidence = "coordinated-subjects", 0.0
            ev.append(Evidence(kind="group", detail="two doers joined by «و» say the line together -> narrator"))
            return
        if d.verb and d.verb.number != "sg" and not d.speaker:
            d.kind = SegmentKind.group
            d.method, d.confidence = "group-verb", 0.0
            ev.append(Evidence(kind="group", detail=f"{d.verb.lemma}: {d.verb.number} speakers -> narrator"))
            return
        # 2. the doer named earlier in the clause
        if not d.speaker and verbs:
            v = d.verb
            first_v = verbs[-1][0].g
            before = [m for m in self.mentions_in(intro) if m.g < first_v and not m.prep and m.case not in {"acc", "gen"}
                      and m.key not in excluded]
            objects = [m for m in self.mentions_in(intro) if m.case == "acc" and m.g < first_v]
            if addressee_kw and not objects:
                _, num = addressee_kw
                if (num == "du" and len({m.key for m in before}) >= 2) or (num == "sg" and len(before) == 1
                                                                           and not self.gender_ok(before[0].key, v)):
                    excluded |= {m.key for m in before}
                    ev.append(Evidence(kind="addressee", detail="the clause's doers are the ones spoken to",
                                       weight=0.1))
            cands = [m for m in before if m.key not in excluded and self.gender_ok(m.key, v)]
            cands.sort(key=lambda m: (m.case != "nom", m.g))
            if cands:
                self._set(d, cands[0].key, 0.82, "clause-subject", cands[0].surface, cands[0])
        # 3. no speech verb at all. «...«لِمَحْمُودٍ» الَّذِي اسْتَغْرَبَ، «...»»: the relative clause names the
        # speaker; otherwise the doer nearest to the line («لِتَبْدَأَ أُمُّهَا بِتَوْبِيخِهَا، «...»»)
        if not d.speaker and not verbs:
            rel = [m for m in self.mentions_in(intro) if m.g + m.n < len(book.toks)
                   and book.toks[m.g + m.n].k in {"الذي", "التي"} and m.key not in (set(vocatives) | named_inside)]
            if rel:
                self._set(d, rel[-1].key, 0.75, "relative-clause", f"{rel[-1].surface} {book.toks[rel[-1].g + rel[-1].n].txt}",
                          rel[-1])
        if not d.speaker and not verbs:
            sent = _prev_sentence(book, d.start, max(floor - 40, 0)) if not intro else intro
            cands = [m for m in self.mentions_in(sent) if not m.prep and m.case not in {"acc", "gen"}
                     and m.key not in excluded]
            nom = [m for m in cands if m.case == "nom"]
            pick = nom[-1] if nom else (cands[0] if cands else None)
            if pick:
                self._set(d, pick.key, 0.62, "previous-sentence", pick.surface, pick)
        # 4. pronoun: the most salient character that fits
        if not d.speaker:
            g = d.verb.gender if d.verb else None
            if d.verb and d.verb.kind == "reply" and prev is not None and prev.speaker:
                excluded.add(prev.speaker)  # a reply comes from the other side of the conversation
            scores: list = []
            salient(self.reg.mentions, d.start, story, g, exclude=excluded,
                    genders={k: v for k, v in self.gender.items() if v != "unknown"}, scores=scores)
            scores = [(k, sc) for k, sc in scores if self.gender_ok(k, d.verb)]
            if d.verb and d.verb.gender:  # a candidate whose gender is unknown fits less well
                scores = sorted(((k, sc + (20 if self.gender.get(k, "unknown") == "unknown" else 0))
                                 for k, sc in scores), key=lambda x: x[1])
            cands = [k for k, _ in scores]
            if cands:
                # one candidate, or a clear leader (just mentioned as the doer, the next one far behind)
                clear = len(cands) == 1 or (scores[0][1] <= 30 and scores[1][1] - scores[0][1] >= 25)
                conf = 0.72 if clear else 0.55
                if d.verb and d.verb.gender and self.gender.get(cands[0], "unknown") == "unknown":
                    conf = min(conf, 0.6)
                self._set(d, cands[0], conf, "salience",
                          f"{len(cands)} candidate(s) of that gender in the story so far"
                          + (", the first clearly in focus" if clear and len(cands) > 1 else ""), None)
                if len(cands) > 1:
                    ev.append(Evidence(kind="ambiguous", detail="other candidates: " + ", ".join(
                        self.reg.characters[c].name for c in cands[1:4] if c in self.reg.characters)))
        if not d.speaker:
            d.method, d.confidence = "unresolved", 0.0
            ev.append(Evidence(kind="unresolved", detail="no speaker evidence: the narrator reads it"))
            return
        self._checks(d, inside, vocatives)

    def _is_name(self, t: Tok) -> bool:
        return "«" in t.txt or (t.g in self.by_g and self.by_g[t.g].key.startswith("name:"))

    def _coordinated_doers(self, intro: list[Tok]) -> bool:
        """The clause right before the line is «X وَY» as the doers (nominative or unmarked, no preposition)."""
        ms = [m for m in self.mentions_in(intro[-6:]) if not m.prep and m.case not in {"acc", "gen"}]
        return any(b.g == a.g + a.n and self.book.toks[b.g].k.startswith("و") and a.key != b.key
                   for a, b in zip(ms, ms[1:]))

    def _earlier_doer(self, intro: list[Tok], before_g: int, v: Verb) -> bool:
        return any(m.g < before_g and not m.prep and m.case not in {"acc", "gen"} and self.gender_ok(m.key, v)
                   for m in self.mentions_in(intro))

    def _set(self, d: Draft, key: str, conf: float, method: str, detail: str, m: Mention | None) -> None:
        d.speaker, d.confidence, d.method = key, conf, method
        d.evidence.append(Evidence(kind=method, detail=detail, page=m.page if m else None,
                                   token_id=m.token_id if m else None, weight=conf))

    def _vocatives(self, inside: list[Tok]) -> list[str]:
        keys = []
        words = [t for t in inside if t.k]
        for i, t in enumerate(words):
            m = self.by_g.get(t.g)
            if not m or not m.key:
                continue
            if i == 0 or (i > 0 and words[i - 1].k in {"يا", "ايها", "ايتها"}) or t.k.startswith("يا"):
                keys.append(m.key)
        return keys

    def _checks(self, d: Draft, inside: list[Tok], vocatives: list[str]) -> None:
        key = d.speaker
        joined = {t.s for t in inside} | {a.s + b.s for a, b in zip(inside, inside[1:])}
        age = self.age.get(key, "unknown")
        if joined & CHILD_CUES and age in {"adult", "elderly"}:
            d.confidence = min(d.confidence, 0.4)
            d.evidence.append(Evidence(kind="speech-cue", detail="speech says «أمي/أبي»: a child speaks, "
                                       f"but the candidate is {age}", weight=-0.4))
        if joined & ADULT_CUES and age == "child":
            d.confidence = min(d.confidence, 0.4)
            d.evidence.append(Evidence(kind="speech-cue", detail="speech says «يا بني/طفلي»: an adult speaks, "
                                       "but the candidate is a child", weight=-0.4))
        if key in vocatives:
            d.confidence = min(d.confidence, 0.3)
            d.evidence.append(Evidence(kind="vocative", detail="the candidate is the one addressed in the speech",
                                       weight=-0.5))
        if not self.gender_ok(key, d.verb):
            d.confidence = min(d.confidence, 0.3)
            d.evidence.append(Evidence(kind="gender-mismatch", detail=f"verb {d.verb.lemma} is {d.verb.gender}",
                                       weight=-0.5))
        if d.broken:
            d.confidence = min(d.confidence, 0.5)
            d.evidence.append(Evidence(kind="broken-quote", detail="the closing » is missing: the end is unknown",
                                       weight=-0.3))
        if d.kind == SegmentKind.unquoted:
            d.confidence = min(d.confidence, 0.6)
            d.evidence.append(Evidence(kind="unquoted", detail="no quote marks: where the speech ends is a guess",
                                       weight=-0.2))


def learn_genders(reg: Registry, drafts: list[Draft]) -> dict[str, str]:
    """A character whose gender the text did not say gets it from the verbs that introduce their lines."""
    votes: dict[str, Counter] = {}
    for d in drafts:
        if d.speaker and d.verb and d.verb.gender and d.method in {"explicit-subject", "clause-subject"}:
            votes.setdefault(d.speaker, Counter())[d.verb.gender] += 1
    learned = {}
    for key, c in votes.items():
        ch = reg.characters.get(key)
        if ch and ch.gender == "unknown":
            g = "male" if c.most_common(1)[0][0] == "m" else "female"
            ch.gender = g
            ch.evidence.append(Evidence(kind="verb-agreement", detail=f"{sum(c.values())} speech verb(s) agree: {g}",
                                        weight=0.2))
            learned[key] = g
    return learned


# ── final segments ───────────────────────────────────────────────────────────────────────────
def to_segments(book: Book, reg: Registry, drafts: list[Draft], threshold: float) -> list[Segment]:
    spans: list[tuple[int, int, Draft | None]] = []
    cur = 0
    for d in drafts:
        if d.start > cur:
            spans.append((cur, d.start - 1, None))
        spans.append((d.start, d.end, d))
        cur = d.end + 1
    if cur < len(book.toks):
        spans.append((cur, len(book.toks) - 1, None))
    segs: list[Segment] = []
    page_count: Counter = Counter()
    for a, b, d in spans:
        pieces = _split_pages(book, a, b) if d is None else [(a, b)]
        for x, y in pieces:
            toks = book.toks[x: y + 1]
            page = toks[0].page
            ranges = _ranges(book, x, y)
            if d is None:
                seg = Segment(id="", order=0, page=page, page_order=0, story=book.story_of(page),
                              kind=SegmentKind.narration, text=" ".join(t.txt for t in toks), ranges=ranges,
                              char_id=NARRATOR, confidence=1.0, status=SegmentStatus.narrator, method="narration")
            else:
                cid = reg.characters[d.speaker].id if d.speaker in reg.characters else NARRATOR
                usable = (d.decided or d.kind != SegmentKind.group) and cid != NARRATOR
                accepted = usable and (d.decided or d.confidence >= threshold)
                status = (SegmentStatus.accepted if accepted else
                          SegmentStatus.narrator if d.decided else SegmentStatus.review)
                seg = Segment(id="", order=0, page=page, page_order=0, story=book.story_of(page), kind=d.kind,
                              text=" ".join(t.txt for t in toks), ranges=ranges,
                              char_id=cid if accepted else NARRATOR, confidence=round(d.confidence, 3),
                              status=status,
                              method=d.method, candidate=cid if (usable and not accepted) else None,
                              addressee=reg.characters[d.addressee].id if d.addressee in reg.characters else None,
                              evidence=d.evidence)
            page_count[page] += 1
            seg.page_order = page_count[page]
            segs.append(seg)
    for i, s in enumerate(segs, 1):
        s.order, s.id = i, f"s{i:04d}"
    return segs


def _split_pages(book: Book, a: int, b: int) -> list[tuple[int, int]]:
    out, s = [], a
    for g in range(a, b + 1):
        if g == b or book.toks[g + 1].page != book.toks[g].page:
            out.append((s, g))
            s = g + 1
    return out


def _ranges(book: Book, a: int, b: int) -> list[PageRange]:
    return [PageRange(page=book.toks[x].page, first=book.toks[x].i, after_last=book.toks[y].i + 1,
                      first_id=book.toks[x].id, last_id=book.toks[y].id) for x, y in _split_pages(book, a, b)]


__all__ = ["Attributor", "Draft", "NARRATOR", "learn_genders", "speech_drafts", "to_segments", "strip"]
