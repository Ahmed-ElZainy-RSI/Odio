"""An empty TTS answer is asked again with the next seed: the same seed gives the same empty answer."""
import pytest

pytest.importorskip("google.genai")
from types import SimpleNamespace

from pipeline import tts_gemini


class Client:
    def __init__(self, empty):
        self.empty, self.seeds = empty, []
        self.models = self

    def generate_content(self, model, contents, config):
        self.seeds.append(config.seed)
        part = SimpleNamespace(inline_data=SimpleNamespace(data=b"" if len(self.seeds) <= self.empty else b"\0\0" * 240))
        cand = [] if len(self.seeds) <= self.empty else [SimpleNamespace(content=SimpleNamespace(parts=[part]))]
        return SimpleNamespace(candidates=cand, usage_metadata=None)


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(tts_gemini.ratelimit, "acquire", lambda *a: None)
    monkeypatch.setattr(tts_gemini.usage, "record", lambda *a, **k: None)
    monkeypatch.setattr(tts_gemini.usage, "gemini_units", lambda r: {})


def test_each_try_after_an_empty_answer_uses_the_next_seed():
    c = Client(empty=2)
    tts_gemini.synthesize(c, "نعم", "Achernar", seed=100)
    assert c.seeds == [100, 101, 102]


def test_no_seed_stays_no_seed():
    c = Client(empty=1)
    tts_gemini.synthesize(c, "نعم", "Achernar")
    assert c.seeds == [None, None]
