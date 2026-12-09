"""What the TTS should say for a word, when the printed word is a typo.

A token's `txt` is the word as printed: the reader shows it, and the hand checks made it match the page
mark by mark. Children's books carry misprinted marks (الأمانة p5: «سَاعِدْتِنِي» for «سَاعَدْتِنِي»,
p7 «تَنْسِخَ», p8 «الِمَنْزِلِيَّة»), and the TTS read `txt`, so it spoke the typo. The OCR reading is
kept in `raw`, and when a mark was misprinted it is usually the correct word: the model read the
letters and wrote the word it knows.

So when `raw` and `txt` have the same letters and differ only in marks, the two are arbitrated, and the
spoken form goes in `say` (`say_why` says why). `txt` is never changed: the page still shows the
print, and the letters are the same, so word timing and highlighting are untouched.

The reading wins only with evidence, never by default:
  1. the printed marks break a rule of Arabic spelling that the reading keeps (a kasra before «ة»,
     a vowel on the lam of «ال», two vowels on one letter, ...), or
  2. a diacritizer (the local model tashkel.py uses, given only the letters, never either candidate)
     agrees with the reading against the print on the disputed letters.
A tie, or a page with no diacritizer and no broken rule, keeps the print and lists the word for review.
"""
import re
import unicodedata
from collections.abc import Callable

FATHA, DAMMA, KASRA, SUKUN, SHADDA = "َ", "ُ", "ِ", "ْ", "ّ"
TANWEEN = {"ً", "ٌ", "ٍ"}
VOWELS = {FATHA, DAMMA, KASRA, SUKUN} | TANWEEN
MARKS = VOWELS | {SHADDA, "ٰ"}
TATWEEL = "ـ"
ALEF, ALEF_WASLA, LAM, TA_MARBUTA = "ا", "ٱ", "ل", "ة"
ARABIC_LETTER = re.compile(r"[ء-يٱ]")
QURANIC = re.compile(r"[ۖ-ࣰۭ-ࣿ]")

# spellings that are fine to print but that a TTS may read wrongly (Egyptian print writes «في» as «فى»)
SPOKEN_SPELLING = {"فى", "وفى", "ففى"}
PUNCT = "«»\"'()[]،.:؟!؛,"


def clusters(word: str) -> list[tuple[str, frozenset]]:
    """[(base character, its marks)] in order. Tatweel is dropped."""
    out: list[tuple[str, set]] = []
    for ch in unicodedata.normalize("NFC", word):
        if ch == TATWEEL:
            continue
        if ch in MARKS and out:
            out[-1][1].add(ch)
        elif ch not in MARKS:
            out.append((ch, set()))
    return [(b, frozenset(m)) for b, m in out]


def letters(word: str) -> str:
    return "".join(b for b, _ in clusters(word))


def strip_marks(word: str) -> str:
    return letters(word)


def _vowel(marks: frozenset) -> str | None:
    v = sorted(marks & VOWELS)
    return v[0] if len(v) == 1 else ("+".join(v) if v else None)


def spelling_errors(word: str) -> list[str]:
    """Marks no correctly vocalised Arabic word carries. Empty when none is broken."""
    if QURANIC.search(word):  # Quranic orthography has its own rules: never judged here
        return []
    cl = [(b, m) for b, m in clusters(word) if ARABIC_LETTER.match(b)]
    if not cl:
        return []
    errors = []
    for i, (b, m) in enumerate(cl):
        prev = cl[i - 1][0] if i > 0 else ""
        nxt = cl[i + 1][0] if i + 1 < len(cl) else ""
        after = cl[i + 2][0] if i + 2 < len(cl) else ""
        if len(m & VOWELS) > 1:
            errors.append("two vowels on one letter")
        # «بْنِ» in a name («خالد بْن الوليد») is a liaison spelling
        if i == 0 and SUKUN in m and letters(word).strip(PUNCT) not in ("بن",):
            errors.append("a word cannot start with a sukun")
        # a fatha or sukun printed on the alef itself («لاَ», «يَاْسِر») is a typesetting habit, read the same
        # «الاِحْتِفَاظ»: a kasra on hamzat wasl after the article is a spelling convention
        if b == ALEF and i > 0 and m & {DAMMA, KASRA} and not (i == 2 and letters(word).startswith("ال")):
            errors.append("a kasra or damma on a long alef")
        if nxt == TA_MARBUTA and m & ({DAMMA, KASRA, SUKUN} | TANWEEN):
            errors.append("the letter before «ة» takes a fatha")
        # «سِا», «حياتهِا»: a kasra or damma right before a long alef. Not an error before hamzat wasl:
        # a one-letter preposition («بِاتِّجَاه»), the article («بِالبيت»), its lam («الِاجْتِمَاع»).
        wasl = i == 0 or after == LAM or (b == LAM and prev == ALEF)
        # «آتَوُا», «كَتَبُوا»: wāw al-jamāʿa before the final silent alef
        wasl = wasl or (b == "و" and i + 2 == len(cl))
        if nxt == ALEF and m & {KASRA, DAMMA} and not wasl and "مائ" not in letters(word):
            errors.append("a kasra or damma before a long alef")
    # the lam of the article takes no vowel (al- is «الْ» or bare); «الَّذي» has a shadda there,
    # and «الِاجْتِمَاع» a kasra before hamzat wasl
    if len(cl) > 2 and cl[0][0] in (ALEF, ALEF_WASLA) and cl[1][0] == LAM and cl[2][0] != ALEF:
        lam = cl[1][1]
        if lam & ({FATHA, DAMMA, KASRA} | TANWEEN) and SHADDA not in lam:
            errors.append("a vowel on the lam of «ال»")
    return sorted(set(errors))


def _votes(printed: list, reading: list, model: list) -> tuple[int, int, list[int]]:
    """(votes for the reading, votes for the print, disputed positions). The model breaks each
    disagreement; a bare letter means "the TTS decides", so a printed mark the model contradicts
    is a vote for the reading even where the reading is bare."""
    for_reading = for_print = 0
    disputed = []
    for i, ((_, p), (_, r), (_, d)) in enumerate(zip(printed, reading, model)):
        for feature in (_vowel, lambda m: SHADDA in m):
            fp, fr, fd = feature(p), feature(r), feature(d)
            if fp == fr:
                continue
            disputed.append(i)
            if fd == fr:
                for_reading += 1
            elif fd == fp:
                for_print += 1
            elif fp and not fr:  # the model contradicts the printed mark; bare lets the TTS decide
                for_reading += 1
            elif fr and not fp:
                for_print += 1
    return for_reading, for_print, sorted(set(disputed))


def decide(printed: str, reading: str | None, model: str | None = None) -> tuple[str | None, str]:
    """(spoken form or None to speak the print, why). `model` is the diacritizer's form of the word."""
    if reading is None or reading == printed or letters(reading) != letters(printed):
        if strip_marks(printed).strip(PUNCT) in SPOKEN_SPELLING:
            at = printed.rfind("ى")
            return printed[:at] + "ي" + printed[at + 1:], "spoken spelling «فى» -> «في»"
        return None, ""
    p, r = clusters(printed), clusters(reading)
    if [x[1] for x in p] == [x[1] for x in r]:
        return None, ""
    p_err, r_err = spelling_errors(printed), spelling_errors(reading)
    if p_err and not r_err:
        return reading, "printed typo: " + "; ".join(p_err)
    if model and letters(model) == letters(printed) and not r_err:
        for_reading, for_print, _ = _votes(p, r, clusters(model))
        if for_reading > for_print:
            return reading, f"diacritizer agrees with the OCR reading ({for_reading} to {for_print})"
        return None, f"kept as printed (diacritizer {for_print} to {for_reading})"
    return None, "kept as printed (no evidence either way)"


def corrects_a_mark(printed: str, say: str) -> bool:
    """True when `say` replaces or removes a printed mark (the TTS was saying something else);
    False when it only adds marks to bare letters (the TTS most likely said it right already)."""
    if letters(printed) != letters(say):
        return False  # «فى» -> «في»: a spelling for the TTS, not a misprint
    for (b, p), (_, s) in zip(clusters(printed), clusters(say)):
        if not p or p == s or p <= s:
            continue
        # «عَلَىَ» -> «عَلَى», «أَلَّاْ» -> «أَلَّا»: a fatha / sukun set on a long alef is read the same
        if b in ("ى", ALEF) and s <= p and (p - s) <= {FATHA, SUKUN}:
            continue
        return True
    return False


Diacritize = Callable[[str], str]


def annotate(tokens: list[dict], diacritize: Diacritize | None = None) -> dict:
    """Set or clear `say` / `say_why` on every token of a page. Returns a report."""
    model_words: list[str | None] = [None] * len(tokens)
    disputed = [i for i, t in enumerate(tokens)
                if t.get("raw") not in (None, t["txt"]) and letters(t["raw"]) == letters(t["txt"])]
    if diacritize and disputed:
        bare = [strip_marks(t["txt"]) or "-" for t in tokens]
        out = diacritize(" ".join(bare)).split()
        if len(out) == len(tokens):
            model_words = [w if letters(w) == b else None for w, b in zip(out, bare)]
    spoken, kept = [], []
    for i, t in enumerate(tokens):
        say, why = decide(t["txt"], t.get("raw"), model_words[i])
        t.pop("say", None), t.pop("say_why", None)
        if say and say != t["txt"]:
            t["say"], t["say_why"] = say, why
            spoken.append({"id": t["id"], "printed": t["txt"], "say": say, "why": why,
                           "misprint": corrects_a_mark(t["txt"], say)})
        elif why.startswith("kept"):
            kept.append({"id": t["id"], "printed": t["txt"], "reading": t.get("raw"), "why": why})
    return {"spoken_differently": spoken, "kept_as_printed": kept}


def spoken(tokens: list[dict]) -> str:
    """The text a TTS is given for these tokens."""
    return " ".join(t.get("say") or t["txt"] for t in tokens)


def digest(tokens: list[dict]) -> str:
    """Short fingerprint of what a page says. The TTS stores it with the audio (`spoken_sha`), so a
    later change to the words is seen as audio that no longer matches."""
    import hashlib
    return hashlib.sha1(spoken(tokens).encode("utf-8")).hexdigest()[:12]


def load_diacritizer() -> Diacritize | None:
    """The local diacritizer tashkel.py uses, or None when it isn't installed (rules only)."""
    try:
        from diacritize import Diacritizer
    except ImportError:
        return None
    model = Diacritizer.from_pretrained()
    return model.diacritize
