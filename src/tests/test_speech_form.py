"""The TTS says the word, not the misprint: `say` when the printed marks are a typo, the print stays on screen."""
import pytest

from pipeline import speech_form as sf
from pipeline.speak import key


def tok(i, txt, raw=None):
    return {"id": f"p005w{i:03d}", "raw": txt if raw is None else raw, "txt": txt, "fixes": []}


# ---- spelling rules: real misprints from the books are caught ----

@pytest.mark.parametrize("word, rule", [
    ("وَظِيفِةُ", "the letter before «ة» takes a fatha"),
    ("الِمَنْزِلِيَّة", "a vowel on the lam of «ال»"),
    ("الَوَلَدُ", "a vowel on the lam of «ال»"),
    ("حياتهِا،", "a kasra or damma before a long alef"),
    ("مْهمَّةٌ", "a word cannot start with a sukun"),
    ("كِرُِكِيتِ", "two vowels on one letter"),
    ("البِحَاِر", "a kasra or damma on a long alef"),
])
def test_a_misprint_breaks_a_spelling_rule(word, rule):
    assert rule in sf.spelling_errors(word)


# ---- ... and correct spellings found in the same books are not (each one was a false alarm once) ----

@pytest.mark.parametrize("word", [
    "سَاعَدْتِنِي", "وَالِدَتُهُ", "المَنْزِلِيَّةِ",
    "لاَ", "إلاَّ", "«يَاْسِرُ»", "أَماَنةِ",          # a fatha / sukun set on the alef: a typesetting habit
    "بِاتِّجَاهِ", "بِالفُرُوضِ", "الِاجْتِمَاعُ", "وَالِاعْتِنَاءِ", "الاِحْتِفَاظُ",  # hamzat wasl
    "وَآتَوُا", "الَّذِي", "بْنِ", "ٱلْأَرْضِ", "مِائَةُ", "صَلَاةٌ", "جِدًّا",
])
def test_a_correct_spelling_breaks_no_rule(word):
    assert sf.spelling_errors(word) == []


# ---- arbitration ----

def test_a_misprint_that_breaks_a_rule_is_spoken_as_the_ocr_read_it():
    say, why = sf.decide("وَظِيفِةُ", "وَظِيفَةُ")
    assert say == "وَظِيفَةُ" and why.startswith("printed typo")


def test_the_diacritizer_settles_a_misprint_no_rule_sees():
    # الأمانة p5: printed «سَاعِدْتِنِي», read «سَاعَدْتِنِي»; the model, given only the letters, agrees with the reading
    say, why = sf.decide("سَاعِدْتِنِي", "سَاعَدْتِنِي", model="سَاعَدْتِنِي")
    assert say == "سَاعَدْتِنِي" and "diacritizer" in why


def test_the_print_wins_when_the_model_agrees_with_it():
    say, why = sf.decide("الخَاصِّ", "الخَاصَّ", model="الخَاصِّ")
    assert say is None and why.startswith("kept")


def test_without_evidence_the_print_is_spoken():
    say, why = sf.decide("سَاعِدْتِنِي", "سَاعَدْتِنِي")  # no model, no rule broken
    assert say is None and why == "kept as printed (no evidence either way)"


def test_a_reading_that_breaks_a_rule_never_wins():
    say, _ = sf.decide("وَظِيفَةُ", "وَظِيفِةُ", model="وَظِيفِةُ")
    assert say is None


def test_different_letters_are_never_swapped():
    # a letter correction is the OCR fixes' job, decided on the page image; speech only changes marks
    assert sf.decide("عَلَى", "عَلِي", model="عَلِي") == (None, "")


def test_the_egyptian_spelling_of_fi_is_spoken_fi():
    assert sf.decide("فى", "في")[0] == "في"
    assert sf.decide("وَفى", None)[0] == "وَفي"
    assert sf.decide("على", None) == (None, "")  # only the preposition, never «على»


# ---- a page ----

def page():
    return [tok(0, "أُمِّي"), tok(1, "سَاعِدْتِنِي", "سَاعَدْتِنِي"), tok(2, "فى", "في"), tok(3, "وَظِيفِةُ", "وَظِيفَةُ")]


def test_annotate_keeps_the_print_and_adds_what_to_say():
    tokens = page()
    printed = [t["txt"] for t in tokens]

    report = sf.annotate(tokens, diacritize=lambda s: "أُمِّي سَاعَدْتِنِي فِي وَظِيفَةُ")

    assert [t["txt"] for t in tokens] == printed  # the reader still shows the page as printed
    assert sf.spoken(tokens) == "أُمِّي سَاعَدْتِنِي في وَظِيفَةُ"
    assert "say" not in tokens[0]
    assert len(report["spoken_differently"]) == 3


def test_the_diacritizer_only_ever_sees_the_letters():
    seen = []
    sf.annotate(page(), diacritize=lambda s: seen.append(s) or s)
    assert seen == ["أمي ساعدتني فى وظيفة"]  # «أ» is a letter, not a mark


def test_a_diacritizer_that_loses_a_word_is_ignored_not_misaligned():
    tokens = page()
    sf.annotate(tokens, diacritize=lambda s: "سَاعَدْتِنِي")  # one word back for four
    assert "say" not in tokens[1]                    # no evidence: printed
    assert tokens[3]["say"] == "وَظِيفَةُ"           # the rule still applies


def test_annotating_again_gives_the_same_result():
    tokens = page()
    model = lambda s: "أُمِّي سَاعَدْتِنِي فِي وَظِيفَةُ"
    sf.annotate(tokens, model)
    first = [dict(t) for t in tokens]
    sf.annotate(tokens, model)
    assert tokens == first


def test_a_word_is_timed_the_same_whatever_is_said():
    # alignment keys on letters: `say` never changes them, so timing and highlighting are unaffected
    for t in page():
        say, _ = sf.decide(t["txt"], t["raw"], model=t["raw"])
        assert key(say or t["txt"]) == key(t["txt"])


def test_whisper_spelling_matches_the_printed_spelling():
    assert key("فى") == key("في") and key("أُمِّي") == key("امي") and key("العُطْلَةِ") == key("العطله")
