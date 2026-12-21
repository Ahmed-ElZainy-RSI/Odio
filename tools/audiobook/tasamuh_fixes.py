"""Narrator-first fixes for the pilot book «التسامح» (2026-12-11), applied to the STAGED copy only:
result/audiobook_v1/دار الريادة/التسامح/book/. The source book result/دار الريادة/التسامح is not touched.

    python tools/audiobook/run_audiobook.py stage --book التسامح
    python tools/audiobook/tasamuh_fixes.py
    python tools/audiobook/run_audiobook.py voice --book التسامح --approve --budget-usd 0.60     (PAID)

1. p23 «أوه لقد فاتتنا الحافلة…» (اندفع الولدان واستغربا) is collective speech of the two boys: it takes
   the voice of نبيل (role "boy", Leda), the same as the collective line on p25. Everything else stays
   as the registry cast has it: humans only speak in their voice, all narration and attribution is the narrator.
2. TTS-only pronunciation fixes (`say`); the printed `txt` the reader shows is unchanged. Each was checked
   against the page text: diacritic misprints of the print or the OCR that a child would hear wrongly.
3. Narrator, mother and boy are matched in pitch to the golden book «الأمانة» (speak_by_role voice_reference,
   up to MATCH_TRIES seeds, same voice and same approved prompt).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BOOK = REPO / "result" / "audiobook_v1" / "دار الريادة" / "التسامح" / "book"

P23_GROUP = [34, 41, "boy"]

# page -> {token index: (printed, say)}
SAY = {
    2: {22: ("أَلِبرْتَ", "أَلْبِرْت")},
    3: {17: ("جَدًّا", "جِدًّا"), 21: ("بِالصَّفِ", "بِالصَّفِّ"), 26: ("يَتَلَقُّونَ", "يَتَلَقَّوْنَ")},
    6: {23: ("عَلاقَتْكُمَا.", "عَلَاقَتَكُمَا."), 34: ("تَحْضَرَ", "تَحْضُرَ")},
    7: {19: ("أعْتذِرُ", "أَعْتَذِرُ")},
    9: {12: ("جَيدَةٌ", "جَيِّدَةٌ"), 26: ("مِثْلُ", "مِثْلَ")},
    10: {11: ("سَتُسَاعِدْنِي", "سَتُسَاعِدُنِي"), 16: ("لَدَيَ.", "لَدَيَّ.")},
    11: {25: ("أَعْطْنِي", "أَعْطِنِي")},
    12: {26: ("عَمَلْتُ", "عَمِلْتُ"), 40: ("قَضِيةً", "قَضِيَّةً")},
    13: {12: ("المفَضَّلَةُ", "المُفَضَّلَةُ")},
    15: {19: ("تَلْمسَ", "تَلْمِسَ")},
    16: {10: ("وَاحْتَضَنَتَهَا", "وَاحْتَضَنَتْهَا")},
    17: {18: ("بِعْضِهِمَا.", "بَعْضِهِمَا."), 24: ("سَاَمَحَا", "سَامَحَا"), 25: ("بَعْضَهِمَا،", "بَعْضَهُمَا،")},
    20: {9: ("فجَأَةً", "فَجْأَةً"), 17: ("وَيَجِبَ", "وَيَجِبُ")},
    21: {19: ("يَدِهُ", "يَدِهِ")},
    22: {19: ("اعْتَذِرَ", "اعْتَذَرَ")},
    23: {9: ("بَعْضَهُمْا", "بَعْضَهُمَا")},
    24: {31: ("بُنِيَّ».", "بُنَيَّ».")},
    25: {20: ("أَدْرَك", "أَدْرَكَ"), 21: ("الوَالَدَانِ", "الوَلَدَانِ")},
}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    cast_p = BOOK / "cast.json"
    cast = json.loads(cast_p.read_text(encoding="utf-8"))
    lines = cast["lines"].setdefault("23", [])
    if P23_GROUP not in lines:
        lines.append(P23_GROUP)
        lines.sort()
    cast["voice_reference"] = "../../../../دار الريادة/الأمانة"
    cast["voice_reference_roles"] = ["narrator", "mother", "boy"]
    # user decision 2026-12-11 (resume): the narrator is the same voice anywhere inside الأمانة's own approved
    # range; at most 2 paid requests per take; cached tries are reused for free
    cast["voice_reference_range"] = {"narrator": [123, 155]}
    cast["max_paid_tries"] = 2
    cast["policy"] = ("narrator-first (2026-12-11): the narrator reads everything except direct human speech; "
                      "no non-human voices; collective speech takes one participant's voice")
    cast_p.write_text(json.dumps(cast, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    assert (BOOK / cast["voice_reference"] / "takes" / "takes.json").exists(), "voice_reference path"

    n = 0
    for page, fixes in SAY.items():
        p = BOOK / f"p{page:03d}.json"
        rec = json.loads(p.read_text(encoding="utf-8"))
        for i, (printed, say) in fixes.items():
            tok = rec["tokens"][i]
            if tok["txt"] != printed:
                raise SystemExit(f"p{page} token {i} is {tok['txt']!r}, expected {printed!r}")
            if tok.get("say") != say:
                tok["say"] = say
                n += 1
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"cast: p23 collective line -> boy; voice_reference = الأمانة for narrator, mother, boy; {n} say forms set")
    return 0


if __name__ == "__main__":
    sys.exit(main())
