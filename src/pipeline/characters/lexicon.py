"""Arabic text keys and the small closed-class lexicon the analysis relies on.

Two keys per word:
  strip(s)  marks, tatweel and punctuation removed; letters as printed (ة, ى, hamza seats kept), so
            «وَالِدَةُ» (mother) and «وَالِدُهُ» (his father) stay different.
  fold(s)   strip + alef/hamza/ta-marbuta/ya folded: the key for matching names and verbs whatever
            the OCR did with hamzas.

The lexicon is closed-class on purpose (speech verbs, kinship and role nouns, titles, animals): open
vocabulary (names) is discovered from the book itself, not listed here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MARKS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")
NON_LETTER = re.compile(r"[^\w]", re.UNICODE)
_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

SENTENCE_END = re.compile(r"[.!؟?]+[»\"']*$|\.\.$")
CLAUSE_END = re.compile(r"[،,؛;]+[»\"']*$")


def strip(s: str) -> str:
    return NON_LETTER.sub("", MARKS.sub("", s)).replace("_", "")


def fold(s: str) -> str:
    return strip(s).translate(_FOLD).replace("ء", "")


def case_of(word: str) -> str | None:
    """Grammatical case from the final vowel mark: 'nom' (ُ ٌ), 'acc' (َ ً), 'gen' (ِ ٍ) or None.

    The books are diacritized, so a name's last mark says whether it is the doer (nominative) or the
    one acted on (accusative) - the cue a human reader uses in «سَأَلَ عَاصِمٌ وَالِدَتَهُ».
    """
    core = re.sub(r"[^ء-يً-ْ]", "", word)
    m = re.search(r"[ء-ي]([ً-ْ]*)$", core)
    if not m:
        return None
    marks = m.group(1)
    if re.search(r"(ًا|اً)$", core):  # «عَاصِمًا»: the accusative tanween sits on an added alef
        return "acc"
    if m.group(0)[0] in "اىيو":  # «رَضْوَىَ»: a mark on a final long vowel is decoration, not case
        return None
    if "ُ" in marks or "ٌ" in marks:
        return "nom"
    if "َ" in marks or "ً" in marks:
        return "acc"
    if "ِ" in marks or "ٍ" in marks:
        return "gen"
    return None


PROCLITICS = ("و", "ف")
PREPS = ("ب", "ل", "ك")


def bases(key: str) -> list[str]:
    """A word and the words it may be once proclitics are removed (وَ، فَ then بِ، لِ، كَ; لل -> ال)."""
    out = [key]
    k = key
    if len(k) > 3 and k[0] in PROCLITICS:
        k = k[1:]
        out.append(k)
    if len(k) > 3 and k[0] in PREPS:
        rest = k[1:]
        out.append(rest)
        if k.startswith("لل"):
            out.append("ا" + rest)
    return out


# ── speech verbs ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Verb:
    lemma: str
    gender: str | None  # "m", "f" or None (unknown)
    number: str  # "sg", "du", "pl"
    kind: str  # "say", "reply", "thought", "react"
    participle: bool = False


def _past(lemma: str, base: str, kind: str) -> dict[str, Verb]:
    return {
        base: Verb(lemma, "m", "sg", kind),
        base + "ت": Verb(lemma, "f", "sg", kind),
        base + "ا": Verb(lemma, "m", "du", kind),
        base + "تا": Verb(lemma, "f", "du", kind),
        base + "وا": Verb(lemma, "m", "pl", kind),
    }


def _present(lemma: str, stem: str, kind: str) -> dict[str, Verb]:
    return {"ي" + stem: Verb(lemma, "m", "sg", kind), "ت" + stem: Verb(lemma, "f", "sg", kind)}


VERBS: dict[str, Verb] = {}
for _lemma, _base, _stem, _kind in [
    ("قال", "قال", "قول", "say"), ("سأل", "سال", "سال", "say"), ("أجاب", "اجاب", "جيب", "reply"),
    ("رد", "رد", "رد", "reply"), ("صرخ", "صرخ", "صرخ", "say"), ("صاح", "صاح", "صيح", "say"),
    ("همس", "همس", "همس", "say"), ("نادى", "نادي", "نادي", "say"), ("تساءل", "تسال", "تسال", "say"),
    ("تابع", "تابع", "تابع", "say"), ("أضاف", "اضاف", "ضيف", "say"), ("هتف", "هتف", "هتف", "say"),
    ("علق", "علق", "علق", "say"), ("اعترض", "اعترض", "عترض", "say"), ("شرح", "شرح", "شرح", "say"),
    ("أخبر", "اخبر", "خبر", "say"), ("صرح", "صرح", "صرح", "say"),
    ("فكر", "فكر", "فكر", "thought"), ("حدث", "حدث", "حدث", "thought"),
    ("اندهش", "اندهش", "ندهش", "react"), ("تعجب", "تعجب", "تعجب", "react"), ("ضحك", "ضحك", "ضحك", "react"),
    ("بكى", "بكي", "بكي", "react"), ("ابتسم", "ابتسم", "بتسم", "react"), ("غضب", "غضب", "غضب", "react"),
    ("خطب", "خطب", "خطب", "say"), ("اعتذر", "اعتذر", "عتذر", "react"), ("شكر", "شكر", "شكر", "react"),
    ("أعلن", "اعلن", "علن", "say"), ("خاطب", "خاطب", "خاطب", "say"), ("كلم", "كلم", "كلم", "say"),
    ("نصح", "نصح", "نصح", "say"), ("أمر", "امر", "امر", "say"), ("طمأن", "طمان", "طمين", "say"),
]:
    VERBS.update(_past(_lemma, _base, _kind))
    VERBS.update(_present(_lemma, _stem, _kind))
# participles: «قَائِلًا» / «قَائِلَةً» introduce speech whose doer is the clause's subject
VERBS.update({
    "قايلا": Verb("قال", "m", "sg", "say", True), "قايله": Verb("قال", "f", "sg", "say", True),
    "قايلين": Verb("قال", "m", "pl", "say", True), "قايلتين": Verb("قال", "f", "du", "say", True),
    "مجيبا": Verb("أجاب", "m", "sg", "reply", True), "مجيبه": Verb("أجاب", "f", "sg", "reply", True),
    "متسايلا": Verb("تساءل", "m", "sg", "say", True), "متسايله": Verb("تساءل", "f", "sg", "say", True),
    "صارخا": Verb("صرخ", "m", "sg", "say", True), "صارخه": Verb("صرخ", "f", "sg", "say", True),
})
SELF_TALK = {"نفسه": "m", "نفسها": "f", "لنفسه": "m", "لنفسها": "f"}  # «قال لنفسه»، «يحدث نفسه»، «في نفسه»
# a plain «وَ» + these after a comma means the narrator is back (unquoted speech ends there)
NOT_SPEECH_INTRO = {"العبره", "عبره", "المحتوي", "المحتويات", "الفهرس", "ملاحظه", "تنبيه"}
NARRATION_RESUMES = {"ثم", "فجاه", "عندها", "عندما", "بينما", "وعندما", "وبينما", "وبعد", "بعدها", "وانتهي"}


OBJECT_SUFFIXES = ("هما", "هم", "ها", "ه", "ني", "كما", "كم", "ك")
# verbs whose listener is a direct object: in «وَأَخْبَرَ أَمْجَدَ» the name after the verb can be the one
# told, not the teller, when the doer was named earlier in the sentence
TRANSITIVE = {"سأل", "أخبر", "خاطب", "نادى", "أجاب", "كلم", "نصح", "شكر", "أمر", "طمأن"}


def has_object_suffix(token_text: str) -> bool:
    """«سَأَلَهُ»: the verb carries its object, so a name after it is the doer."""
    for b in verb_bases(token_text):
        if b in VERBS:
            return False
        if any(len(b) > len(s) + 2 and b.endswith(s) and b[: -len(s)] in VERBS for s in OBJECT_SUFFIXES):
            return True
    return False


def verb_bases(token_text: str) -> list[str]:
    """A verb takes «وَ»/«فَ» but never a preposition, and never tanween: «بِغَضَبٍ» is a noun."""
    if any(c in token_text for c in "\u064B\u064C\u064D"):
        return []
    k = fold(token_text)
    return [k, k[1:]] if len(k) > 3 and k[0] in PROCLITICS else [k]


def verb_of(token_text: str) -> Verb | None:
    """A speech verb, with its proclitic and an object pronoun allowed: «وَسَأَلَهُ»، «فَأَجَابَتْهَا»."""
    for b in verb_bases(token_text):
        if b in VERBS:
            return VERBS[b]
        for suf in OBJECT_SUFFIXES:
            if len(b) > len(suf) + 2 and b.endswith(suf) and b[: -len(suf)] in VERBS:
                v = VERBS[b[: -len(suf)]]
                return None if v.participle else v
    return None


# ── people nouns ───────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Noun:
    role: str  # mother, father, grandmother, grandfather, teacher, ...
    gender: str  # "male" / "female"
    age: str  # "child" / "adult" / "elderly"
    kind: str  # "family", "school", "community", "animal"


# keys are strip() forms with ال removed; possessive suffixes handled in noun_of()
NOUNS: dict[str, Noun] = {
    "أم": Noun("mother", "female", "adult", "family"), "والدة": Noun("mother", "female", "adult", "family"),
    "والدت": Noun("mother", "female", "adult", "family"), "ماما": Noun("mother", "female", "adult", "family"),
    "أب": Noun("father", "male", "adult", "family"), "والد": Noun("father", "male", "adult", "family"),
    "أبو": Noun("father", "male", "adult", "family"), "بابا": Noun("father", "male", "adult", "family"),
    "جد": Noun("grandfather", "male", "elderly", "family"), "جدة": Noun("grandmother", "female", "elderly", "family"),
    "جدت": Noun("grandmother", "female", "elderly", "family"),
    "أخ": Noun("brother", "male", "child", "family"), "أخو": Noun("brother", "male", "child", "family"),
    "أخت": Noun("sister", "female", "child", "family"),
    "معلمة": Noun("teacher", "female", "adult", "school"), "معلمت": Noun("teacher", "female", "adult", "school"),
    "معلم": Noun("teacher", "male", "adult", "school"), "مدرس": Noun("teacher", "male", "adult", "school"),
    "أستاذ": Noun("teacher", "male", "adult", "school"), "أستاذة": Noun("teacher", "female", "adult", "school"),
    "مدير": Noun("principal", "male", "adult", "school"), "مديرة": Noun("principal", "female", "adult", "school"),
    "طبيب": Noun("doctor", "male", "adult", "community"), "طبيبة": Noun("doctor", "female", "adult", "community"),
    "بائع": Noun("shopkeeper", "male", "adult", "community"), "تاجر": Noun("shopkeeper", "male", "adult", "community"),
    "شرطي": Noun("policeman", "male", "adult", "community"), "جار": Noun("neighbour", "male", "adult", "community"),
    "جارة": Noun("neighbour", "female", "adult", "community"), "ملك": Noun("king", "male", "adult", "community"),
    "ملكة": Noun("queen", "female", "adult", "community"), "حارس": Noun("guard", "male", "adult", "community"),
    "مدرب": Noun("coach", "male", "adult", "school"), "مدربة": Noun("coach", "female", "adult", "school"),
    "رجل": Noun("man", "male", "adult", "community"), "امرأة": Noun("woman", "female", "adult", "community"),
    "فتاة": Noun("child", "female", "child", "family"), "فتى": Noun("child", "male", "child", "family"),
    "صبي": Noun("child", "male", "child", "family"), "شيخ": Noun("elder", "male", "elderly", "community"),
    "عم": Noun("uncle", "male", "adult", "family"), "خال": Noun("uncle", "male", "adult", "family"),
    "عمة": Noun("aunt", "female", "adult", "family"), "خالة": Noun("aunt", "female", "adult", "family"),
    "خادم": Noun("servant", "male", "adult", "community"), "وزير": Noun("minister", "male", "adult", "community"),
    "حطاب": Noun("woodcutter", "male", "adult", "community"), "مزارع": Noun("farmer", "male", "adult", "community"),
    "صياد": Noun("fisherman", "male", "adult", "community"), "لص": Noun("thief", "male", "adult", "community"),
    "أحد": Noun("someone", "male", "adult", "community"), "إحدى": Noun("someone", "female", "adult", "community"),
    "طفل": Noun("child", "male", "child", "family"), "طفلة": Noun("child", "female", "child", "family"),
    "ولد": Noun("child", "male", "child", "family"), "بنت": Noun("child", "female", "child", "family"),
    # animals that talk in these books (age unknown -> adult unless the text says small)
    "أسد": Noun("lion", "male", "unknown", "animal"), "لبؤة": Noun("lioness", "female", "unknown", "animal"),
    "قرد": Noun("monkey", "male", "unknown", "animal"), "ذئب": Noun("wolf", "male", "unknown", "animal"),
    "ثعلب": Noun("fox", "male", "unknown", "animal"), "أرنب": Noun("rabbit", "male", "unknown", "animal"),
    "دب": Noun("bear", "male", "unknown", "animal"), "فيل": Noun("elephant", "male", "unknown", "animal"),
    "زرافة": Noun("giraffe", "female", "unknown", "animal"), "نحلة": Noun("bee", "female", "unknown", "animal"),
    "سنجاب": Noun("squirrel", "male", "unknown", "animal"), "قندس": Noun("beaver", "male", "unknown", "animal"),
    "فأر": Noun("mouse", "male", "unknown", "animal"), "قطة": Noun("cat", "female", "unknown", "animal"),
    "قط": Noun("cat", "male", "unknown", "animal"), "كلب": Noun("dog", "male", "unknown", "animal"),
    "حصان": Noun("horse", "male", "unknown", "animal"), "نمر": Noun("tiger", "male", "unknown", "animal"),
    "بومة": Noun("owl", "female", "unknown", "animal"), "سلحفاة": Noun("tortoise", "female", "unknown", "animal"),
    "عصفور": Noun("bird", "male", "unknown", "animal"), "حمامة": Noun("dove", "female", "unknown", "animal"),
    "نملة": Noun("ant", "female", "unknown", "animal"), "ديك": Noun("rooster", "male", "unknown", "animal"),
    "دجاجة": Noun("hen", "female", "unknown", "animal"), "عجوز": Noun("elder", "unknown", "elderly", "community"), "بطة": Noun("duck", "female", "unknown", "animal"),
    "سمكة": Noun("fish", "female", "unknown", "animal"), "أخطبوط": Noun("octopus", "male", "unknown", "animal"),
}
# multi-word role nouns, matched on two strip() keys: «صاحب المتجر»، «كبير القرود»
NOUN_PAIRS: dict[tuple[str, str], Noun] = {
    ("صاحب", "متجر"): Noun("shopkeeper", "male", "adult", "community"),
    ("صاحب", "محل"): Noun("shopkeeper", "male", "adult", "community"),
    ("صاحبة", "متجر"): Noun("shopkeeper", "female", "adult", "community"),
    ("كبير", "قرود"): Noun("monkey_chief", "male", "elderly", "animal"),
    ("ملك", "غابة"): Noun("king", "male", "adult", "animal"),
}
TITLES = {"السيد": "male", "السيدة": "female", "سيد": "male", "سيدة": "female",
          "الآنسة": "female", "آنسة": "female", "الانسة": "female", "الأنسة": "female",
          "الأستاذ": "male", "الأستاذة": "female", "الدكتور": "male", "الدكتورة": "female"}
POSSESSIVE = {"ه": "m", "ها": "f", "هما": "du", "هم": "pl", "هن": "pl", "ي": "me", "ك": "you", "كم": "pl",
              "نا": "us"}
ADDRESSEE = {"له": ("m", "sg"), "لها": ("f", "sg"), "لهما": (None, "du"), "لهم": ("m", "pl"),
             "لهن": ("f", "pl"), "إليه": ("m", "sg"), "إليها": ("f", "sg"), "إليهما": (None, "du"),
             "عليه": ("m", "sg"), "عليها": ("f", "sg")}
FEMALE_NAMES = {"مريم", "يارا", "لميس", "نانسي", "روبي", "غادة", "سارة", "هند", "ليلى", "فاطمة", "زينب",
                "سلمى", "نور", "ريم", "هدى", "منى", "دينا", "رنا", "لينا", "جنى", "حلا", "رغد",
                "أسماء", "آية", "سلوى", "عبير", "هالة", "دعاء", "شيماء", "ندى", "سما", "تالا", "جود",
                "ليان", "رهف", "لمى", "مها", "نادية", "سعاد", "أمل", "هاجر", "آسية", "فرح", "ياسمين"}
FUNCTION_WORDS = {"في", "من", "الى", "علي", "عن", "مع", "هذا", "هذه", "ذلك", "تلك", "كان", "كانت", "لكن",
                  "لقد", "قد", "ان", "انه", "انها", "هو", "هي", "هم", "لا", "لم", "لن", "ما", "كل", "بعض",
                  "عند", "عندما", "حين", "ثم", "او", "ام", "يا", "اي", "التي", "الذي", "الذين", "جدا",
                  "منه", "منها", "عنه", "عنها", "معه", "معها", "اليه", "اليها", "عليه", "عليها", "به", "بها",
                  "فيه", "فيها", "لديه", "لديها", "نفسه", "نفسها", "الجميع", "الكل", "بعضهم",
                  "بعد", "قبل", "فوق", "تحت", "امام", "خلف", "بين", "حتي", "كيف", "لماذا", "متي", "اين",
                  "هل", "الان", "ايضا", "دائما", "اذا", "لو", "لكي", "كي", "مثل", "غير", "سوي", "فقط", "قليلا",
                  "كثيرا", "بسرعه", "هنا", "هناك", "ذات", "يوم", "مره", "اخري", "بعدها", "عندها"}


def _shadda_ok(token_text: str, noun: "Noun") -> bool:
    """«جَدَّتُهُ» (his grandmother) has a shadda; «وَجَدَتْهُ» (and she found him) has none. When the word
    is diacritized, a grandparent noun must carry it."""
    if noun.role not in {"grandmother", "grandfather"}:
        return True
    marked = bool(MARKS.search(token_text))
    return not marked or "\u0651" in token_text


BARE_NEEDS_GENITIVE = {"أم", "أب", "أخ", "جد", "أبو"}  # «أم» alone is also "or": needs «أم عمر»


@dataclass(frozen=True)
class NounHit:
    noun: Noun
    possessor: str | None  # "m", "f", "du", "pl", "me", ... from a pronoun suffix
    definite: bool  # «الأم»
    bare: bool  # no article and no suffix: a person only if a name follows («والدة شادي»)


def noun_of(token_text: str) -> NounHit | None:
    """A people noun, e.g. «وَالِدَتُهُ» -> mother of 'm', «الأُمُّ» -> the mother, «وَالِدَةَ» -> bare."""
    s = strip(token_text)
    cands = [s]
    if len(s) > 2 and s[0] in "وف":
        cands.append(s[1:])
    for c in list(cands):
        if len(c) > 2 and c[0] in "بلك":
            cands.append(c[1:])
            if c.startswith("لل"):
                cands.append("ال" + c[2:])
    for c in cands:
        definite = c.startswith("ال")
        core = c[2:] if definite else c
        if core in NOUNS:
            if not _shadda_ok(token_text, NOUNS[core]):
                return None
            return NounHit(NOUNS[core], None, definite, not definite)
        for suf in sorted(POSSESSIVE, key=len, reverse=True):
            stem = core[: -len(suf)]
            if not definite and core.endswith(suf) and stem in NOUNS:
                if not _shadda_ok(token_text, NOUNS[stem]):
                    return None
                return NounHit(NOUNS[stem], POSSESSIVE[suf], False, False)
    return None


def title_of(token_text: str) -> str | None:
    s = strip(token_text)
    for c in (s, s[1:] if s[:1] in "وفل" else s):
        if c in TITLES:
            return TITLES[c]
        if c.startswith("لل") and ("ال" + c[2:]) in TITLES:
            return TITLES["ال" + c[2:]]
    return None


def name_gender_guess(name: str) -> str:
    """Last-resort gender for a name: a list of common girls' names, else the feminine endings."""
    s = strip(name)
    if s in FEMALE_NAMES or fold(s) in {fold(n) for n in FEMALE_NAMES}:
        return "female"
    if s.endswith(("ة", "اء")):
        return "female"
    return "unknown"
