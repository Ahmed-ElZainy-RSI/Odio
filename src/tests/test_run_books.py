"""work/audio/run_books.py: every book goes the way الأمانة went (contents order, spoken forms, one take
per character), and a batch stops cleanly when it cannot go on. No API is called: voicing is faked."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "work" / "audio"))
run_books = pytest.importorskip("run_books")

OCR_TOC = "الأَمَانَةُ المُحْتَوَى 6 - 2 وَظِيفَةُ يَومِ العُطْلَةِ 11 - 7 الحَقِيبَةُ المَفْقُودَةُ"
READ_TOC = "الأَمَانَةُ المُحْتَوَى وَظِيفَةُ يَومِ العُطْلَةِ 2 - 6 الحَقِيبَةُ المَفْقُودَةُ 7 - 11"


def write_page(d: Path, n: int, text: str) -> None:
    tokens = [{"id": f"p{n:03d}w{i:03d}", "raw": w, "txt": w, "fixes": [], "box": [i, 0, 1, 1]}
              for i, w in enumerate(text.split())]
    (d / f"p{n:03d}.json").write_text(json.dumps(
        {"book": "b", "page": n, "source": "ocr", "box_level": "word", "diac_ratio": 1.0, "path": "keep",
         "status": "diacritised", "tokens": tokens}, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def book(tmp_path):
    write_page(tmp_path, 3, OCR_TOC)
    write_page(tmp_path, 5, "قَالَتِ الأُمُّ نَعَم")
    (tmp_path / "cast.json").write_text(json.dumps(
        {"roles": {"narrator": {"voice": "Puck"}, "mother": {"voice": "Achernar"}},
         "lines": {"5": [[2, 3, "mother"]]}}, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def words(d, n):
    return " ".join(t["txt"] for t in json.loads((d / f"p{n:03d}.json").read_text(encoding="utf-8"))["tokens"])


def test_the_contents_page_is_put_in_reading_order_and_story_pages_are_not_touched(book):
    assert run_books.toc_in_reading_order(book) == 1
    assert words(book, 3) == READ_TOC
    assert words(book, 5) == "قَالَتِ الأُمُّ نَعَم"
    assert run_books.toc_in_reading_order(book) == 0  # twice changes nothing more


def test_a_contents_page_with_cast_lines_is_left_alone(book):
    cast = json.loads((book / "cast.json").read_text(encoding="utf-8"))
    cast["lines"]["3"] = [[0, 1, "mother"]]
    (book / "cast.json").write_text(json.dumps(cast, ensure_ascii=False), encoding="utf-8")
    assert run_books.toc_in_reading_order(book) == 0
    assert words(book, 3) == OCR_TOC


def test_a_book_already_voiced_by_takes_costs_nothing(book, monkeypatch):
    monkeypatch.setattr(run_books.speak_by_role, "is_voiced", lambda d: True)
    monkeypatch.setattr(run_books.speak_by_role, "voice_book", lambda *a: pytest.fail("paid for nothing"))
    assert run_books.voice(book, None) == "skipped"


def test_force_voices_again_when_a_role_changed(book, monkeypatch):
    seen = []
    monkeypatch.setattr(run_books.speak_by_role, "is_voiced", lambda d: True)
    monkeypatch.setattr(run_books.speak_by_role, "voice_book",
                        lambda client, d: seen.append(d) or {"pages": 1, "takes": 2, "check": []})
    assert run_books.voice(book, None, force=True) == "done" and seen == [book]


@pytest.mark.parametrize("error, result", [
    (Exception("429 RESOURCE_EXHAUSTED quota"), "stop"),
    (Exception("[Errno 11001] getaddrinfo failed"), "stop"),
    (RuntimeError("take mother-1 (Achernar): no audio"), "failed"),
])
def test_a_batch_stops_on_quota_or_no_network_and_goes_on_after_a_bad_book(book, monkeypatch, error, result):
    def boom(client, d):
        raise error
    monkeypatch.setattr(run_books.speak_by_role, "is_voiced", lambda d: False)
    monkeypatch.setattr(run_books.speak_by_role, "voice_book", boom)
    assert run_books.voice(book, None) == result


def test_a_bug_is_not_hidden_as_a_failed_book(book, monkeypatch):
    def bug(client, d):
        raise TypeError("voice_book() takes 2 arguments")
    monkeypatch.setattr(run_books.speak_by_role, "is_voiced", lambda d: False)
    monkeypatch.setattr(run_books.speak_by_role, "voice_book", bug)
    with pytest.raises(TypeError):
        run_books.voice(book, None)
