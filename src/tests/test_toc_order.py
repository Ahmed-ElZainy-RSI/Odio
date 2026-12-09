"""A table of contents is read title first, then its pages, lowest page first, whatever order the OCR used."""
import json

import pytest

from pipeline.toc import reading_order

HEAD = ["الأَمَانَةُ", "المُحْتَوَى"]
CORRECT = "الأَمَانَةُ المُحْتَوَى وَظِيفَةُ يَومِ العُطْلَةِ 2 - 6 الحَقِيبَةُ المَفْقُودَةُ 7 - 11 لِمَنْ هَذِهِ النُّقُودُ؟ 22 - 24"


def toks(text: str) -> list[dict]:
    return [{"id": f"p003w{i:03d}", "raw": w, "txt": w, "fixes": [], "box": [i, 0, 1, 1]}
            for i, w in enumerate(text.split())]


def words(tokens):
    return " ".join(t["txt"] for t in tokens)


@pytest.mark.parametrize("ocr", [
    # the whole row read left to right (الأمانة, الأنانية, الشجاعة, الطاعة, ...)
    "الأَمَانَةُ المُحْتَوَى 6 - 2 وَظِيفَةُ يَومِ العُطْلَةِ 11 - 7 الحَقِيبَةُ المَفْقُودَةُ 24 - 22 لِمَنْ هَذِهِ النُّقُودُ؟",
    # title first, the range read left to right (التعاون, الثقة, الذكاء, حسن الخلق)
    "الأَمَانَةُ المُحْتَوَى وَظِيفَةُ يَومِ العُطْلَةِ 6 - 2 الحَقِيبَةُ المَفْقُودَةُ 11 - 7 لِمَنْ هَذِهِ النُّقُودُ؟ 24 - 22",
])
def test_every_layout_comes_out_title_then_pages(ocr):
    out, report = reading_order(toks(ocr))
    assert words(out) == CORRECT
    assert report["changed"] and report["entries"] == 3 and report["ranges_flipped"] == 3


def test_a_list_already_in_reading_order_is_untouched():
    tokens = toks(CORRECT)
    out, report = reading_order(tokens)
    assert out == tokens and not report["changed"]


def test_reordering_twice_changes_nothing_more():
    once, _ = reading_order(toks("الأَمَانَةُ المُحْتَوَى 6 - 2 أ ب 11 - 7 ج د"))
    twice, report = reading_order(once)
    assert twice == once and not report["changed"]


def test_tokens_keep_their_id_text_and_box():
    tokens = toks("الأَمَانَةُ المُحْتَوَى 6 - 2 أ ب 11 - 7 ج د")
    out, _ = reading_order(tokens)
    assert sorted(map(json.dumps, out)) == sorted(map(json.dumps, tokens))
    assert {t["id"]: t["box"] for t in out} == {t["id"]: t["box"] for t in tokens}


def test_the_heading_and_book_title_stay_first():
    out, _ = reading_order(toks("الأَمَانَةُ المُحْتَوَى 6 - 2 أ ب 11 - 7 ج د"))
    assert [t["txt"] for t in out[:2]] == HEAD


@pytest.mark.parametrize("ocr, expected", [
    ("الفهرس 5 المقدمة 9 الفصل الأول", "الفهرس المقدمة 5 الفصل الأول 9"),                 # single pages
    ("المحتويات المقدمة ..... ٥ الفصل الأول ..... ٩", "المحتويات المقدمة ..... ٥ الفصل الأول ..... ٩"),  # leaders, Arabic digits
    ("المحتوى 6-2 أ ب 11-7 ج", "المحتوى أ ب 6-2 ج 11-7"),                                  # a range read as one token
])
def test_other_contents_layouts(ocr, expected):
    out, _ = reading_order(toks(ocr))
    assert words(out) == expected


@pytest.mark.parametrize("ocr", [
    "قصة جميلة كانت هناك فتاة صغيرة",                      # no contents heading
    "المحتوى أ ب 2 - 6 ج د 7 - 11 ه و",                   # titles on both ends: pairing unknown
    "المحتوى 6 - 2 أ ب",                                  # a single entry is not a list
    "المحتوى أ 2 - 6 ب 20 - 24 ج 7 - 11",                 # first pages go down: not a contents list
])
def test_anything_unclear_is_left_as_it_is(ocr):
    tokens = toks(ocr)
    out, report = reading_order(tokens)
    assert out == tokens and not report["changed"]


# ---- the cleanup step that applies it (tools/cleanup_book.py) ----

def spoken_toc():
    tokens = toks("الأَمَانَةُ المُحْتَوَى 6 - 2 أ ب 11 - 7 ج د")
    for i, t in enumerate(tokens):
        t["t"], t["t_src"] = [i * 100, i * 100 + 90], "anchor"
    return {"page": 3, "status": "spoken", "voice": "cast", "audio": "audio/p003.wav", "duration_ms": 900,
            "cast": [[0, 10, "narrator", "Puck"]], "whisper_words": [], "tokens": tokens}


def test_a_voiced_contents_page_goes_back_to_the_tts_once_reordered():
    from cleanup_book import toc_reading_order
    rec = spoken_toc()

    order = toc_reading_order(rec, [])

    assert order["changed"] and order["needs_tts"]
    assert rec["status"] == "diacritised" and "audio" not in rec and "cast" not in rec
    assert not any("t" in t or "t_src" in t for t in rec["tokens"])  # old timings no longer match
    assert words(rec["tokens"]) == "الأَمَانَةُ المُحْتَوَى أ ب 2 - 6 ج د 7 - 11"


def test_a_contents_page_with_cast_lines_is_not_reordered():
    from cleanup_book import toc_reading_order
    rec = spoken_toc()
    before = json.dumps(rec)

    order = toc_reading_order(rec, [[2, 4, "boy"]])

    assert not order["changed"] and json.dumps(rec) == before
