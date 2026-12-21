"""voice_books.py redo-line: one line of a book recorded again on its own (2026-12-12, التسامح p25: the narrator's
take skipped the line's first words). Fake TTS and Whisper, a ledger in a temp folder: nothing is paid."""
import importlib
import json

import pytest

from pipeline import speak_by_role as sbr
from test_speak_by_role import CAST, PAGES, FakeTts, page  # noqa: F401

vb = importlib.import_module("audiobook.voice_books")
import run_audiobook as ra  # noqa: E402  the module voice_books itself uses (its own folder is on sys.path)

LINE = "قالت له أمه:"  # p7 [0, 3), narrator


class SkipsOnce(FakeTts):
    """The first take of the line leaves its first two words out, as the narrator did on التسامح p25."""

    def __init__(self):
        super().__init__()
        self.skipped, self.asked = False, []  # asked: every request as sent (calls: what the fake then said)

    def synthesize(self, client, text, voice, style="", seed=None, temperature=None):
        self.asked.append({"text": text, "voice": voice, "style": style, "seed": seed})
        if text == LINE and not self.skipped:
            self.skipped = True
            text = "أمه:"
        return super().synthesize(client, text, voice, style, seed, temperature)


@pytest.fixture
def made(tmp_path, monkeypatch):
    book = tmp_path / "voice" / "b" / "book"
    book.mkdir(parents=True)
    for n, text in PAGES.items():
        tokens = [{"id": f"p{n:03d}w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(text.split())]
        (book / f"p{n:03d}.json").write_text(json.dumps(
            {"book": "b", "page": n, "source": "ocr", "box_level": "word", "diac_ratio": 1.0, "path": "keep",
             "status": "diacritised", "tokens": tokens}, ensure_ascii=False), encoding="utf-8")
    (book / "cast.json").write_text(json.dumps(CAST, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "spend_ledger.json").write_text(json.dumps(
        {"cap_usd": 10.0, "started_at": "2000-01-01T00:00:00+00:00", "runs": []}), encoding="utf-8")
    tts = SkipsOnce()
    monkeypatch.setattr(vb, "VOICE", tmp_path / "voice")
    monkeypatch.setattr(ra, "OUT_ROOT", tmp_path)
    monkeypatch.setattr(ra, "measured_cost", lambda: {"usd_per_char": 4e-5})
    monkeypatch.setattr(sbr, "GOOD_SEEDS", tmp_path / "good_seeds.json")
    monkeypatch.setattr(sbr, "synthesize", tts.synthesize)
    monkeypatch.setattr(sbr, "align_words", tts.align_words)
    monkeypatch.setattr(sbr, "make_client", lambda: None)
    monkeypatch.setattr(sbr, "BUDGET", None)  # module state that redo_line / record set: restored after each test
    finished = []
    monkeypatch.setattr(vb, "finish", lambda name: finished.append(name) or 0)
    sbr.voice_book(None, book)  # the book as made: every take saved
    tts.asked.clear()
    return book, tts, finished


def test_a_skipped_line_is_recorded_again_and_used_from_the_next_cut(made):
    book, tts, finished = made
    assert vb.redo_line("b", 7, 0, 0.05) == 0
    # the first take of the line skipped two words: not kept; the next seed said all three, same voice and prompt
    said = [c for c in tts.asked if c["text"] == LINE]
    assert len(said) == 2 and len({c["seed"] for c in said}) == 2 and len({c["style"] for c in said}) == 1
    assert {c["voice"] for c in said} == {CAST["roles"]["narrator"]["voice"]}
    ov = json.loads((book / "cast.json").read_text(encoding="utf-8"))["line_overrides"]["7:0"]
    assert ov["text"] == LINE and (book / "takes" / ov["file"]).exists()
    # the book was cut again from its saved takes: nothing else was asked for, and p7's line is the new take
    assert [c["text"] for c in tts.asked] == [LINE, LINE]
    rec = page(book, 7)
    assert rec["voice_check"][0]["take"] == ov["file"].rsplit("-", 1)[0]
    assert [w["text"] for w in rec["whisper_words"]] == PAGES[7].split()
    assert finished == ["b"]


def test_no_take_is_kept_when_the_budget_stops_it(made, monkeypatch):
    book, tts, finished = made
    assert vb.redo_line("b", 7, 0, 0.0) == 2  # nothing may be paid: stops before the first request
    assert tts.asked == [] and finished == []
    assert "line_overrides" not in json.loads((book / "cast.json").read_text(encoding="utf-8"))


def test_a_line_that_does_not_start_there_is_refused(made):
    with pytest.raises(SystemExit):
        vb.redo_line("b", 7, 1, 0.05)


def test_a_line_is_judged_by_its_letters_as_one_string():
    # التسامح p25: Whisper joined and respelled a complete take («أتل ولدان للعمراضي»); the book's take had skipped
    # four words, and one missing word still counts
    toks = [{"id": str(i), "raw": w, "txt": w, "fixes": []}
            for i, w in enumerate("أَتَىَ الوَلَدَانِ للعَمِّ «رَاضِي» حَيْثُ قَالَ لَهُمَا:".split())]

    def missing(heard):
        line = sbr.Line(25, 0, 7, "narrator", toks)
        line.words = [{"text": w} for w in heard.split()]
        return vb.missing_words(line)
    assert missing("أتل ولدان للعمراضي حيث قال لهما؟") == []
    assert missing("أتل ولدان للعمراضي حيث قال لهم") == []
    assert missing("حيف قال لهم") == ["اتي", "الولدان", "للعم", "راضي"]
    assert missing("أتى الولدان راضي حيث قال لهما") == ["للعم"]


def test_a_number_spoken_wrong_is_missing():
    # حسن الخلق p2 (2026-12-13): «22 - 24» read «إثنان وعشرين إلى سبعة وعشرين»
    from types import SimpleNamespace
    toks = [{"txt": w} for w in "الحَجَرُ الثَّمِينُ 22 - 24".split()]
    said = lambda s: SimpleNamespace(tokens=toks, words=[{"text": w} for w in s.split()])  # noqa: E731
    assert vb.missing_words(said("الحجر الثمين إثنان وعشرين إلى سبعة وعشرين")) == ["24"]
    assert vb.missing_words(said("الحجر الثمين إثنان وعشرين إلى أربعة وعشرين")) == []
    assert vb.heard_numbers("احدي عشر اثن عشر سبعه عشر واحد وعشرين".split()) == [11, 12, 17, 21]


def test_each_character_gets_the_users_rules_with_its_own_identity():
    mother = vb.character_rules("mother", {"voice": "Achernar", "voice_id": "V002"})
    assert "الفصحى" in mother and "الأم: صوت أنثوي ناضج" in mother and "{identity}" not in mother
    assert "البنت الصغيرة" in vb.character_rules("little_girl", {"voice": "Laomedeia"})
    assert "المعلم: صوت رجولي" in vb.character_rules("man2", {"voice_id": "V008"})
    assert "اختيار صوت مناسب" in vb.character_rules("owl", {})
