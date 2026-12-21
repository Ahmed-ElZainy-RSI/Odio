"""Emotion of a line of dialogue, from the narration that introduces it and from the line itself. Local rules.

The narrator's cue wins («قال بغضب», «تنهّد قائلًا», «صرخ خائفًا»), then words inside the line («أنا آسف»,
«أوه»), then punctuation. Nothing found means neutral. The result is a performance note: it never changes
which voice speaks (see voice_registry.compose_prompt).
"""
from __future__ import annotations

import re

_DIAC = re.compile(r"[ً-ٰٟـ]")
_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"})

# stems matched at word start (after optional و/ف/ب prefixes); order inside a group does not matter
CUE = {
    "whispering": ["همس", "هامس", "بهمس", "بصوت منخفض"],
    "angry": ["غضب", "بغضب", "غاضب", "بعصبيه", "منزعج", "انزعج", "صرخ في", "صاح في", "بحده", "غيره وغضب"],
    "afraid": ["خائف", "خايف", "بخوف", "خاف", "فزع", "مرتعب", "ارتجف", "مذعور"],
    "sad": ["حزين", "بحزن", "حزن", "بكي", "يبكي", "باكي", "تنهد", "دموع", "بائس"],
    "apologetic": ["اعتذر", "معتذر", "خجل", "نادم", "بندم"],
    "happy": ["سعيد", "بسعاده", "فرح", "بفرح", "ابتسم", "مبتسم", "ضحك", "مبتهج", "مسرور", "اثني"],
    "excited": ["متحمس", "بحماس", "هتف", "صاح", "تحمس"],
    "surprised": ["تفاجا", "متفاجئ", "دهش", "مندهش", "تعجب", "مستغرب"],
    "caring": ["بحنان", "بلطف", "حنون", "انحني", "عانق", "طمان"],
    "curious": ["تساءل", "متسائل", "سال", "استفسر"],
}
LINE = {
    "apologetic": ["انا اسف", "اسف", "اسفه", "سامحني", "عذرا", "اعتذر"],
    "surprised": ["اوه", "يا الله", "ياه", "معقول"],
    "caring": ["يا بني", "يا ابني", "يا بنيتي", "حبيبي", "حبيبتي", "عزيزي", "عزيزتي", "طفلي", "يا ولدي"],
    "afraid": ["النجده", "انقذوني", "ساعدوني"],
    "angry": ["اكرهه", "اكرهها", "لن اعطي"],
}
CUE_WORDS = 14  # how far back the narration is searched for a cue


def norm(s: str) -> str:
    return _DIAC.sub("", s or "").translate(_NORM)


def _has(text: str, stems: list[str]) -> str | None:
    for st in stems:
        if re.search(rf"(?:^|\s|[«(])(?:[وفب])?{re.escape(st)}", text):
            return st
    return None


def detect(line: str, before: str = "", kind: str = "direct") -> tuple[str, str]:
    """(emotion, evidence). `before` is the narration just before the line (same story)."""
    cue = " ".join(norm(before).split()[-CUE_WORDS:])
    for emo, stems in CUE.items():
        hit = _has(cue, stems)
        if hit:
            return emo, f"narration: «{hit}»"
    body = norm(line)
    for emo, stems in LINE.items():
        hit = _has(body, stems)
        if hit:
            return emo, f"line: «{hit}»"
    end = body.rstrip(" »\"'.").rstrip()
    if end.endswith("!") and kind != "thought":
        return "excited", "line ends with «!»"
    if end.endswith(("؟", "?")):
        return "curious", "a question"
    return "neutral", ""
