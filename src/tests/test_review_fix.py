"""From listening-review findings to the lines re-recorded (2026-12-20). No request."""
import importlib

from pipeline.listen_review import Part

rf = importlib.import_module("audiobook.review_fix")

PS = [Part(8, 0, 10, "narrator", "n-1", "ذَهَبَ الوَلَدَانِ إِلَى القَلْعَةِ وَكَانَا حَذِرِيْنَ!", 0, 18500),
      Part(9, 0, 6, "narrator", "n-1", "فِي المَسَاءِ عَادَ الوَلَدَانِ", 0, 4000),
      Part(9, 6, 12, "boy", "b-1", "«لَقَدْ كَانَ يَوْمًا رَائِعًا»", 4200, 7000),
      Part(20, 30, 37, "narrator", "n-4", "لكِنَّ «غَادَةَ» كَانَتْ غَاضِبَةً جِدًّا فَصَفَعَتْ «آدَمَ».", 20000, 25000)]


def test_a_word_is_placed_on_its_line_whatever_its_tashkeel():
    f = {"page": 20, "type": "mispronounced", "words": "فَصَفَعَتْ", "heard": "فَصَفَحَتْ", "severity": "high"}
    assert [p.first for p in rf.locate(PS, f)] == [30]


def test_without_words_the_time_places_it():
    f = {"page": 9, "type": "too_fast", "time": "00:05", "severity": "medium"}
    assert [p.role for p in rf.locate(PS, f)] == ["boy"]


def test_a_leftover_at_a_page_start_fixes_the_previous_page_last_line_too():
    f = {"page": 9, "type": "glitch", "time": "00:00", "words": "فِي المَسَاءِ", "severity": "medium"}
    assert [(p.page, p.first) for p in rf.locate(PS, f)] == [(8, 0), (9, 0)]


def test_what_is_re_recorded_and_what_is_reported():
    v = {"pages": {
        20: {"findings": [{"type": "wrong_tashkeel", "words": "غَادَةَ", "severity": "low"}]},
        9: {"findings": [{"type": "wrong_voice", "words": "لَقَدْ كَانَ يَوْمًا", "severity": "high"},
                         {"type": "out_of_sync", "time": "00:04", "severity": "medium"}]},
        8: {"findings": [{"type": "noise", "time": "00:02", "severity": "low"}]}}}
    todo, report = rf.plan(PS, v)
    assert sorted(todo) == [(8, 0), (9, 0), (20, 30)]  # 5/5 wanted: every finding is re-recorded, even noise
    # and a sync finding (a clean take is timed again)
    assert [f["why"] for f in report] == ["cast"]  # a boy's voice: the cast's choice, reported


def test_a_narrator_voice_change_is_fixed_not_reported():
    v = {"pages": {9: {"findings": [{"type": "voice_changed", "words": "عَادَ الوَلَدَانِ", "severity": "high"}]}}}
    todo, report = rf.plan(PS, v)
    assert list(todo) == [(9, 0)] and report == []


def test_the_hint_names_the_word_and_never_changes_the_text():
    h = rf.hint([{"type": "mispronounced", "words": "فَصَفَعَتْ"}, {"type": "cut_off", "words": "x"}])
    assert "«فَصَفَعَتْ»" in h and "دون حذف أو زيادة" in h
