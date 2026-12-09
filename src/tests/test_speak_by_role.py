"""One take per character: every line a character says in the book comes from the same recording."""
import hashlib
import json
import wave

import numpy as np
import pytest

from pipeline import speak_by_role as sbr
from pipeline.speak import key

SR = 24000
PITCH = {"Puck": 150, "Achernar": 250, "Leda": 320}


def tone(hz, ms):
    t = np.arange(int(SR * ms / 1000)) / SR
    x = sum(np.sin(2 * np.pi * hz * k * t) / k for k in range(1, 6))
    return (0.3 * x / np.abs(x).max() * 32767).astype(np.int16)


class FakeTts:
    """Speaks each word as a 250 ms tone at the voice's pitch, 60 ms between words, 500 ms between
    lines; remembers what it said so the fake Whisper can hear it back."""

    def __init__(self):
        self.calls, self.said = [], {}

    def synthesize(self, client, text, voice, style="", seed=None, temperature=None):
        self.calls.append({"voice": voice, "text": text, "style": style, "seed": seed})
        parts, words, at = [], [], 0
        for i, line in enumerate(text.split(sbr.LINE_BREAK)):
            if i:
                parts.append(np.zeros(SR // 2, np.int16)); at += 500
            for w in line.split():
                parts.append(tone(PITCH[voice], 250)); words.append({"text": w, "b": at, "e": at + 250}); at += 250
                parts.append(np.zeros(int(SR * 0.06), np.int16)); at += 60
        pcm = np.concatenate(parts).tobytes()
        self.said[hashlib.sha1(pcm).hexdigest()] = words
        return pcm, len(pcm) / 2 / SR * 1000

    def align_words(self, wav):
        with wave.open(str(wav)) as w:
            return self.said[hashlib.sha1(w.readframes(w.getnframes())).hexdigest()]


CAST = {"roles": {r: {"voice": v, "style": f"{r}. Speak only the text after the word Text, word for word.\n\nText:\n"}
                  for r, v in (("narrator", "Puck"), ("mother", "Achernar"), ("boy", "Leda"))},
        "lines": {"7": [[3, 6, "mother"]], "8": [[1, 4, "mother"]], "9": [[0, 2, "boy"], [3, 5, "mother"]]}}

PAGES = {7: "قالت له أمه: يا ياسر هذا خطأ", 8: "تابعت: طفلي العزيز كن صادقا فقط", 9: "أمي ساعدتني قالت نعم يا بني"}


@pytest.fixture
def book(tmp_path, monkeypatch):
    tts = FakeTts()
    monkeypatch.setattr(sbr, "GOOD_SEEDS", tmp_path / "good_seeds.json")
    monkeypatch.setattr(sbr, "synthesize", tts.synthesize)
    monkeypatch.setattr(sbr, "align_words", tts.align_words)
    for page, text in PAGES.items():
        tokens = [{"id": f"p{page:03d}w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(text.split())]
        (tmp_path / f"p{page:03d}.json").write_text(json.dumps(
            {"book": "b", "page": page, "source": "ocr", "box_level": "word", "diac_ratio": 1.0, "path": "keep",
             "status": "diacritised", "tokens": tokens}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "p001.json").write_text(json.dumps(
        {"book": "b", "page": 1, "source": "ocr", "box_level": "none", "diac_ratio": 0, "path": "keep",
         "status": "spoken", "voice": "silence", "tokens": [], "cover": True}), encoding="utf-8")
    (tmp_path / "cast.json").write_text(json.dumps(CAST, ensure_ascii=False), encoding="utf-8")
    return tmp_path, tts


def page(d, n):
    return json.loads((d / f"p{n:03d}.json").read_text(encoding="utf-8"))


def test_each_character_is_recorded_once_for_the_whole_book(book):
    d, tts = book
    sbr.voice_book(None, d)
    voices = [c["voice"] for c in tts.calls]
    assert voices.count("Achernar") == 1 and voices.count("Leda") == 1
    mother = next(c for c in tts.calls if c["voice"] == "Achernar")
    assert mother["text"] == sbr.LINE_BREAK.join(["يا ياسر هذا", "طفلي العزيز كن", "نعم يا"])
    assert sbr.TAKE_HINT in mother["style"] and mother["style"].endswith("Text:\n")


def test_every_mother_line_comes_from_the_same_take(book):
    d, _ = book
    sbr.voice_book(None, d)
    takes = [c["take"] for n in (7, 8, 9) for c in page(d, n)["voice_check"] if c["role"] == "mother"]
    assert takes == ["mother-1"] * 3
    f0 = [c["f0_hz"] for n in (7, 8, 9) for c in page(d, n)["voice_check"] if c["role"] == "mother"]
    f0 = [f for f in f0 if f]  # a two-word line is too short to measure
    assert len(f0) >= 2 and max(f0) - min(f0) < 5  # one recording: one voice


def test_each_page_gets_exactly_its_own_words_in_order(book):
    d, _ = book
    sbr.voice_book(None, d)
    for n, text in PAGES.items():
        rec = page(d, n)
        assert [w["text"] for w in rec["whisper_words"]] == text.split()
        assert rec["bind_report"]["anchored"] == len(text.split())


def test_timings_fit_the_page_audio_and_never_go_back(book):
    d, _ = book
    sbr.voice_book(None, d)
    for n in PAGES:
        rec = page(d, n)
        with wave.open(str(d / rec["audio"])) as w:
            ms = w.getnframes() * 1000 // w.getframerate()
        assert abs(ms - rec["duration_ms"]) <= 2
        times = [t["t"] for t in rec["tokens"]]
        assert all(0 <= a <= b <= rec["duration_ms"] for a, b in times)
        assert all(x[0] <= y[0] for x, y in zip(times, times[1:]))
        # every word is timed inside the audio of its own speaker
        for c in rec["voice_check"]:
            spans = times[c["first"]:c["last"]]
            assert spans[0][0] < spans[-1][1]


def test_a_cut_line_is_its_words_with_a_little_silence(book):
    d, _ = book
    sbr.voice_book(None, d)
    rec = page(d, 8)  # narrator 1 word, mother 3 words, narrator 2 words
    first_mother = rec["tokens"][1]["t"][0]
    narrator_end = rec["tokens"][0]["t"][1]
    gap = first_mother - narrator_end
    assert sbr.PAUSE_MS <= gap <= sbr.PAUSE_MS + 2 * sbr.EDGE_PAD_MS + 20


def test_the_spoken_form_is_what_the_take_says(book):
    d, tts = book
    rec = page(d, 9)
    rec["tokens"][1].update(raw="سَاعَدْتِنِي", say="سَاعَدْتِنِي")
    (d / "p009.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    sbr.voice_book(None, d)
    assert next(c for c in tts.calls if c["voice"] == "Leda")["text"] == "أمي سَاعَدْتِنِي"
    assert page(d, 9)["tokens"][1]["txt"] == "ساعدتني"


def test_takes_are_kept_so_a_second_run_pays_nothing(book):
    d, tts = book
    sbr.voice_book(None, d)
    n = len(tts.calls)
    sbr.voice_book(None, d)
    assert len(tts.calls) == n
    assert page(d, 7)["status"] == "spoken"


def test_a_changed_line_records_that_character_again_only(book):
    d, tts = book
    sbr.voice_book(None, d)
    rec = page(d, 8)
    rec["tokens"][2]["say"] = "العزيزُ"
    (d / "p008.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    n = len(tts.calls)
    sbr.voice_book(None, d)
    assert [c["voice"] for c in tts.calls[n:]] == ["Achernar"]  # the whole mother take, nobody else


def test_a_long_role_is_split_into_takes_in_reading_order(monkeypatch):
    lines = [sbr.Line(p, 0, 1, "narrator", [{"txt": "ك" * 400}]) for p in range(1, 9)]
    takes = sbr.split_into_takes(lines)
    assert all(sum(len(l.text) + 2 for l in t) <= sbr.MAX_TAKE_CHARS for t in takes)
    assert [l.page for t in takes for l in t] == list(range(1, 9))


def test_instructions_read_aloud_are_recorded_again_then_fail(book, monkeypatch):
    d, tts = book
    monkeypatch.setattr(sbr, "align_words", lambda wav: [{"text": "x", "b": 0, "e": 1}] * 80)
    with pytest.raises(sbr.NoAudioReturned):
        sbr.voice_book(None, d)
    assert len(tts.calls) == sbr.MAX_ATTEMPTS + 1  # the seeds, then the no-seed fallback


def test_empty_cover_pages_are_left_alone(book):
    d, _ = book
    before = (d / "p001.json").read_text(encoding="utf-8")
    sbr.voice_book(None, d)
    assert (d / "p001.json").read_text(encoding="utf-8") == before


# ---- retries and fallback keep the voice ----

def failing(tts, fail_seeds):
    """synthesize that answers with no audio for the given seeds (like the preview model did)."""
    def synth(client, text, voice, style="", seed=None, temperature=None):
        if seed in fail_seeds:
            tts.calls.append({"voice": voice, "text": text, "style": style, "seed": seed, "empty": True})
            raise sbr.NoAudioReturned("no audio after 3 attempts")
        return tts.synthesize(client, text, voice, style, seed, temperature)
    return synth


def test_no_audio_is_asked_again_with_another_seed_in_the_same_voice(book, monkeypatch):
    d, tts = book
    first = sbr.role_seed("mother", CAST["roles"]["mother"])
    monkeypatch.setattr(sbr, "synthesize", failing(tts, {first}))
    sbr.voice_book(None, d)
    mother = [c for c in tts.calls if c["text"].startswith("يا ياسر")]
    assert [c["seed"] for c in mother] == [first, first + 1000]
    assert {c["voice"] for c in mother} == {"Achernar"}
    assert page(d, 7)["status"] == "spoken"


def test_the_fallback_keeps_the_voice_and_says_so(book, monkeypatch, capsys):
    d, tts = book
    first = sbr.role_seed("mother", CAST["roles"]["mother"])
    monkeypatch.setattr(sbr, "synthesize", failing(tts, {first + 1000 * a for a in range(sbr.MAX_ATTEMPTS)}))
    summary = sbr.voice_book(None, d)
    mother = [c for c in tts.calls if c["text"].startswith("يا ياسر")]
    assert mother[-1]["seed"] is None and {c["voice"] for c in mother} == {"Achernar"}
    assert "fallback" in capsys.readouterr().out
    assert any(t["take"] == "mother-1" and t["fallback"] for t in summary["check"])


def test_a_take_with_no_audio_at_all_fails_the_book_loudly(book, monkeypatch):
    d, tts = book
    first = sbr.role_seed("mother", CAST["roles"]["mother"])
    monkeypatch.setattr(sbr, "synthesize", failing(tts, {first + 1000 * a for a in range(sbr.MAX_ATTEMPTS)} | {None}))
    with pytest.raises(sbr.NoAudioReturned, match="Achernar"):
        sbr.voice_book(None, d)


def test_a_test_on_a_few_pages_shares_one_take_among_them_only(book):
    d, tts = book
    before = (d / "p009.json").read_text(encoding="utf-8")
    sbr.voice_book(None, d, pages={7, 8})
    mother = next(c for c in tts.calls if c["voice"] == "Achernar")
    assert mother["text"] == sbr.LINE_BREAK.join(["يا ياسر هذا", "طفلي العزيز كن"])
    assert {c["take"] for n in (7, 8) for c in page(d, n)["voice_check"] if c["role"] == "mother"} == {"mother-1"}
    assert (d / "p009.json").read_text(encoding="utf-8") == before
    assert not any(c["voice"] == "Leda" for c in tts.calls)  # the boy speaks only on page 9


def test_a_book_is_voiced_only_when_every_page_matches_its_words_and_cast(book):
    d, _ = book
    assert not sbr.is_voiced(d)
    sbr.voice_book(None, d)
    assert sbr.is_voiced(d)
    rec = page(d, 8)  # a spoken form changed after voicing: the words no longer match the audio
    rec["tokens"][2]["say"] = "العزيزُ"
    (d / "p008.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    assert not sbr.is_voiced(d)
    sbr.voice_book(None, d)
    assert sbr.is_voiced(d)
    cast = json.loads((d / "cast.json").read_text(encoding="utf-8"))
    cast["roles"]["mother"]["voice"] = "Leda"  # a role got another voice
    (d / "cast.json").write_text(json.dumps(cast, ensure_ascii=False), encoding="utf-8")
    assert not sbr.is_voiced(d)


def test_a_book_voiced_page_by_page_is_not_taken_for_voiced_by_takes(book):
    d, _ = book
    sbr.voice_book(None, d)
    rec = page(d, 7)
    rec["align"] = "forced-whisper-small"
    (d / "p007.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    assert not sbr.is_voiced(d)


def test_a_take_paid_for_but_not_yet_timed_is_not_paid_again(book):
    d, tts = book
    sbr.voice_book(None, d)
    for meta in (d / "takes").glob("mother-1-*.json"):
        meta.unlink()  # the run stopped after the audio was saved, before Whisper
    n = len(tts.calls)
    sbr.voice_book(None, d)
    assert len(tts.calls) == n and sbr.is_voiced(d)


def test_a_voice_whose_first_seed_was_empty_starts_from_the_seed_that_worked(book, monkeypatch):
    d, tts = book
    mother_seed = sbr.role_seed("mother", json.loads((d / "cast.json").read_text(encoding="utf-8"))["roles"]["mother"])
    monkeypatch.setattr(sbr, "synthesize", failing(tts, {mother_seed}))
    sbr.voice_book(None, d)
    for f in (d / "takes").iterdir():
        f.unlink()
    tts.calls.clear()
    sbr.voice_book(None, d)
    mother = [c["seed"] for c in tts.calls if c["voice"] == "Achernar"]
    assert mother == [mother_seed + 1000]  # no wasted empty request the second time


def pitch_by_seed(tts, hz_for):
    """A voice that comes out at another pitch with each seed, like Gemini from book to book."""
    def synth(client, text, voice, style="", seed=None, temperature=None):
        old = PITCH[voice]
        PITCH[voice] = hz_for(voice, seed)
        try:
            return tts.synthesize(client, text, voice, style, seed, temperature)
        finally:
            PITCH[voice] = old
    return synth


def reference_book(d, f0):
    ref = d / "ref"
    (ref / "takes").mkdir(parents=True)
    (ref / "takes" / "takes.json").write_text(json.dumps(
        [{"take": f"{r}-1", "role": r, "f0_hz": hz} for r, hz in f0.items()]), encoding="utf-8")
    cast = json.loads((d / "cast.json").read_text(encoding="utf-8"))
    cast["voice_reference"] = "ref"
    (d / "cast.json").write_text(json.dumps(cast, ensure_ascii=False), encoding="utf-8")


def test_a_take_off_the_reference_voice_is_recorded_again_until_it_matches(book, monkeypatch):
    d, tts = book
    reference_book(d, {"mother": 250})
    base = sbr.role_seed("mother", json.loads((d / "cast.json").read_text(encoding="utf-8"))["roles"]["mother"])
    hz = {base: 200, base + 1000: 300, base + 2000: 252}  # low, high, then the reference voice
    monkeypatch.setattr(sbr, "synthesize", pitch_by_seed(tts, lambda v, s: hz.get(s, PITCH[v]) if v == "Achernar" else PITCH[v]))
    sbr.voice_book(None, d)
    assert [c["seed"] for c in tts.calls if c["voice"] == "Achernar"] == [base, base + 1000, base + 2000]
    take = next(t for t in json.loads((d / "takes" / "takes.json").read_text(encoding="utf-8")) if t["role"] == "mother")
    assert abs(take["f0_hz"] - 250) < 8 and not take["problems"]


def test_when_no_take_matches_the_closest_is_kept_and_flagged(book, monkeypatch):
    d, tts = book
    reference_book(d, {"mother": 250})
    base = sbr.role_seed("mother", json.loads((d / "cast.json").read_text(encoding="utf-8"))["roles"]["mother"])
    hz = {base + 1000 * a: f for a, f in enumerate([180, 330, 215, 190, 320])}
    monkeypatch.setattr(sbr, "synthesize", pitch_by_seed(tts, lambda v, s: hz.get(s, 400) if v == "Achernar" else PITCH[v]))
    sbr.voice_book(None, d)
    mother = [c for c in tts.calls if c["voice"] == "Achernar"]
    assert len(mother) == sbr.MATCH_TRIES + 1  # the cap: five seeds and the no-seed fallback, no more
    take = next(t for t in json.loads((d / "takes" / "takes.json").read_text(encoding="utf-8")) if t["role"] == "mother")
    assert 205 < take["f0_hz"] < 225  # 215 Hz: the closest to 250
    assert any("from the reference voice" in p for p in take["problems"])
    for n in (7, 8, 9):  # the pages carry the kept take, not the last one tried
        assert all(c["f0_hz"] is None or 200 < c["f0_hz"] < 230 for c in page(d, n)["voice_check"] if c["role"] == "mother")


def test_without_a_reference_one_good_take_is_enough(book):
    d, tts = book
    sbr.voice_book(None, d)
    assert [c["voice"] for c in tts.calls].count("Achernar") == 1
