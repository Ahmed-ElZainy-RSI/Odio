"""The Gemini listening review (2026-12-20): request form, cache, budget stop, verdict, report. Fake client."""
import json
import wave
from types import SimpleNamespace

import pytest

from pipeline import listen_review as lr


def book(tmp_path, pages=6):
    d = tmp_path / "book"
    (d / "audio").mkdir(parents=True)
    for n in range(1, pages + 1):
        toks = [{"txt": w, "t": [i * 300, i * 300 + 250]} for i, w in enumerate("قَالَ الوَلَدُ أَنَا هُنَا".split())]
        rec = {"page": n, "tokens": toks, "voice_check": [{"first": 0, "last": 2, "role": "narrator", "take": "n-1"},
                                                          {"first": 2, "last": 4, "role": "boy", "take": "b-1"}]}
        (d / f"p{n:03d}.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        with wave.open(str(d / "audio" / f"p{n:03d}.wav"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000)
            w.writeframes(b"\0\0" * 24000 * 2)
    return d


class FakeClient:
    def __init__(self, issues=None):
        self.calls = []
        self.models = SimpleNamespace(generate_content=self.generate)
        self.issues = issues or {}

    def generate(self, model, contents, config):
        self.calls.append(contents)
        pages = [int(c.split("PAGE ")[1].split(" ")[0]) for c in contents if isinstance(c, str) and "script ===" in c]
        ans = {"pages": [{"page": n, "score": 5, "speed": "ok", "narrator_voice": "ok",
                          "issues": self.issues.get(n, [])} for n in pages]}
        return SimpleNamespace(text=json.dumps(ans), usage_metadata=SimpleNamespace(
            prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=0))


VOICES = {"narrator": "الراوي", "boy": "الولد"}


def test_pages_go_four_per_request_with_timed_script_and_audio(tmp_path):
    d, c = book(tmp_path), FakeClient()
    heard = lr.listen(d, c, "m", VOICES)
    assert heard["requests"] == 2 and sorted(heard["pages"]) == [1, 2, 3, 4, 5, 6]
    first = c.calls[0]
    assert "@00:00.0 [narrator - الراوي] قَالَ الوَلَدُ" in first[1] and "@00:00.6 [boy - الولد] أَنَا هُنَا" in first[1]
    assert sum(1 for x in first if not isinstance(x, str)) == 4  # one audio part per page


def test_the_approved_narrator_is_sent_as_reference(tmp_path):
    d, c = book(tmp_path, pages=1), FakeClient()
    lr.listen(d, c, "m", VOICES, narrator_ref=(d, 1, 0, 1500))
    assert any("REFERENCE: narrator" in x for x in c.calls[0] if isinstance(x, str))
    assert sum(1 for x in c.calls[0] if not isinstance(x, str)) == 2  # the reference + the page


def test_an_unchanged_book_is_answered_from_the_cache(tmp_path):
    d = book(tmp_path)
    lr.listen(d, FakeClient(), "m", VOICES)
    c = FakeClient()
    heard = lr.listen(d, c, "m", VOICES)
    assert c.calls == [] and heard["cached"] == 2


def test_budget_stop_sends_nothing_more(tmp_path):
    d, c = book(tmp_path), FakeClient()

    def guard(seconds, chars):
        if c.calls:
            raise lr.BudgetStop("past the approved budget")
    heard = lr.listen(d, c, "m", VOICES, before_request=guard)
    assert len(c.calls) == 1 and heard["stopped"] and sorted(heard["pages"]) == [1, 2, 3, 4]


def test_every_request_is_logged_as_listen(tmp_path):
    from pipeline import usage
    d = book(tmp_path, pages=2)
    with usage.recording(d, "listen-review"):
        lr.listen(d, FakeClient(), "m", VOICES)
    rows = [json.loads(x) for x in (d / "usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["operation"] for r in rows] == ["listen"] and rows[0]["input_tokens"] == 1000


def test_verdict_and_report():
    heard = {"model": "m", "stopped": None, "pages": {
        5: {"page": 5, "score": 2, "speed": "ok", "narrator_voice": "sounds_female", "issues": []},
        6: {"page": 6, "score": 4, "speed": "too_fast", "narrator_voice": "ok", "issues": [
            {"type": "wrong_tashkeel", "time": "00:07", "words": "الأَلَمِ", "heard": "الأَلَمَ", "severity": "medium",
             "note_ar": "فتحة بدل كسرة"}]},
        7: {"page": 7, "score": 5, "speed": "ok", "narrator_voice": "ok", "issues": []}}}
    v = lr.verdict(heard)
    assert v["pages"][5]["verdict"] == "fail" and v["pages"][6]["verdict"] == "check" and v["pages"][7]["verdict"] == "ok"
    assert (v["fail"], v["check"], v["ok"]) == (1, 1, 1)
    html = lr.report_html("الشجاعة", heard, v)
    assert "الراوي بيبان صوت ست" in html and "تشكيل غلط" in html and "p006.wav" in html


def test_ledger_counts_listen_requests():
    import importlib
    ra = importlib.import_module("audiobook.run_audiobook")
    r = {"operation": "listen", "model": "gemini-3.8-flash", "input_tokens": 1_000_000, "output_tokens": 0,
         "at": "2026-12-20T00:00:00"}
    assert "listen" in ra.PAID_OPERATIONS and ra.tts_usd(r) == pytest.approx(1.50)
