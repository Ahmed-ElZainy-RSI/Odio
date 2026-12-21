"""The local audition checks (tools/audiobook/check_auditions.py): pure parts, no Whisper, no paid call."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "audiobook"))

import check_auditions as ca  # noqa: E402

LINE = "«يَجِبُ أَنْ أَجِدَ شَيئًا مَا لآكلَهُ وَإلَّا سَأَمُوتُ»."
FREE_AR = ([], {"language": "ar", "language_probability": 0.99})


def heard(*words, p=0.9):
    return [{"text": w, "b": i * 0.4, "e": i * 0.4 + 0.3, "p": p} for i, w in enumerate(words)]


def test_a_clean_reading_has_no_errors_whatever_the_diacritics():
    r = ca.words_report(LINE, heard("يجب", "أن", "أجد", "شيئا", "ما", "لآكله", "وإلا", "سأموت"), FREE_AR)
    assert r["wer"] == 0 and r["cer"] == 0
    assert not (r["missing"] or r["repeated"] or r["hallucinated"] or r["substituted"])
    assert not r["instructions"]["suspected"]


def test_missing_repeated_and_added_words_are_told_apart():
    r = ca.words_report(LINE, heard("يجب", "يجب", "أن", "أجد", "شيئا", "لآكله", "وإلا", "سأموت", "جدا"), FREE_AR)
    assert r["missing"] == ["ما"]
    assert r["repeated"] == ["يجب"]
    assert r["hallucinated"] == ["جدا"]
    assert r["wer"] == round(3 / 8, 3)


def test_a_substitution_is_reported_for_a_pronunciation_check():
    r = ca.words_report(LINE, heard("يجب", "أن", "أجد", "شيئا", "ما", "لآكلة", "وإلا", "سأموط"), FREE_AR)
    assert [s["book"] for s in r["substituted"]] == ["ساموت"]  # normalised (one alef; ة/ه alike); ت/ط stay apart
    assert 0 < r["cer"] < 0.1


def test_spoken_instructions_are_detected():
    r = ca.words_report(LINE, heard("يجب", "أن", "أجد", "شيئا", "ما", "لآكله", "وإلا", "سأموت", "انطق", "النص"),
                        FREE_AR)
    assert r["instructions"]["prompt_words_inserted"] and r["instructions"]["suspected"]
    english = ([{"text": "Speak only the text", "b": 0, "e": 1, "p": 0.9}], {"language": "en", "language_probability": 0.9})
    r = ca.words_report(LINE, heard("يجب", "أن", "أجد", "شيئا", "ما", "لآكله", "وإلا", "سأموت"), english)
    assert r["instructions"]["latin_words"] and r["instructions"]["suspected"]


def _result(**kw):
    base = {"voice_id": "V014", "age_group": "adult", "f0_hz": 110.0, "pacing_wpm": 120.0,
            "signal": {"format_ok": True, "rate": 24000, "clipping": False, "clipped_fraction": 0, "speech_dbfs": -20.0,
                       "leading_silence_ms": 100, "trailing_silence_ms": 100, "long_inner_silences": []},
            "words": ca.words_report(LINE, heard("يجب", "أن", "أجد", "شيئا", "ما", "لآكله", "وإلا", "سأموت"), FREE_AR),
            "must_differ_from": {}}
    base.update(kw)
    return base


def test_verdict_pass_warning_fail():
    assert ca.verdict(_result(), (100, 150), None)[0] == "PASS"
    close = _result(must_differ_from={"V015": {"pitch_semitones": 0.4, "timbre_similarity": 0.8}})
    assert ca.verdict(close, (100, 150), None)[0] == "WARNING"
    clipped = _result(signal={**_result()["signal"], "clipping": True, "clipped_fraction": 0.01})
    assert ca.verdict(clipped, (100, 150), None)[0] == "FAIL"


def test_the_turtle_must_be_slower_than_the_approved_voices():
    status, _, warn = ca.verdict(_result(voice_id="V017", pacing_wpm=130.0), (100, 150), None)
    assert status == "WARNING" and "turtle" in warn[0]
    assert ca.verdict(_result(voice_id="V017", pacing_wpm=80.0), (100, 150), None)[0] == "PASS"


def test_a_child_voice_below_the_approved_children_is_warned():
    status, _, warn = ca.verdict(_result(voice_id="V016", age_group="child", f0_hz=150.0), (100, 150), (240, 320))
    assert status == "WARNING" and "age" in warn[0]
