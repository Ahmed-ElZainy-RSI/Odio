"""One character, one voice: pitch is measured on every stretch and a take that drifts is asked for again."""
import json

import numpy as np
import pytest

from pipeline import run_speak_cast as cast_run
from pipeline import voice_check as vc

SR = 24000


def voice(hz: float, seconds: float = 2.0) -> bytes:
    """A voiced, harmonic signal at `hz` (a stand-in for speech), as 16-bit PCM."""
    t = np.arange(int(SR * seconds)) / SR
    x = sum(np.sin(2 * np.pi * hz * k * t) / k for k in range(1, 6))
    return (0.3 * x / np.abs(x).max() * 32767).astype(np.int16).tobytes()


@pytest.mark.parametrize("hz", [110, 205, 250, 363])
def test_pitch_is_measured(hz):
    assert vc.median_f0(voice(hz), SR) == pytest.approx(hz, rel=0.03)


def test_silence_and_a_blip_have_no_pitch():
    assert vc.median_f0(b"\0\0" * SR, SR) is None
    assert vc.median_f0(voice(200, 0.3), SR) is None  # too short for a stable median


def test_semitones():
    assert vc.semitones(440, 220) == pytest.approx(12)
    assert vc.semitones(205, 247.4) == pytest.approx(-3.25, abs=0.05)  # الأمانة p8 mother vs the book


def test_the_reference_is_given_or_the_books_own(tmp_path):
    p = vc.VoiceProfile(tmp_path / "voice_profile.json")
    assert p.reference("mother", {"voice": "Achernar"}) is None
    for f in (250, 247, 205):
        p.add("mother", "Achernar", f)
    assert p.reference("mother", {"voice": "Achernar"}) == 247
    assert p.reference("mother", {"voice": "Achernar", "f0_hz": 231}) == 231
    p.add("mother", "Sulafat", 190)  # recast: the old voice's pitch is forgotten
    assert p.reference("mother", {"voice": "Sulafat"}) == 190
    p.save()
    assert vc.VoiceProfile(tmp_path / "voice_profile.json").data["mother"]["f0"] == [190]


# ---- the cast reader ----

CAST = {"roles": {"narrator": {"voice": "Puck", "style": "Read. Speak only the text after the word Text, word for word.\n\nText:\n"},
                  "mother": {"voice": "Achernar", "style": "A mother. Speak only the text after the word Text, word for word.\n\nText:\n"}},
        "lines": {"5": [[2, 4, "mother"]]}}


@pytest.fixture
def book(tmp_path, monkeypatch):
    """A page of 5 words: narrator, mother, narrator. `takes` lists the pitch of each successive take per voice."""
    takes = {"Puck": [], "Achernar": []}
    sent = []

    def fake_synthesize(client, text, voice_name, style="", seed=None, temperature=None):
        sent.append({"voice": voice_name, "text": text, "style": style, "seed": seed})
        hz = takes[voice_name].pop(0) if takes[voice_name] else 150
        return voice(hz), 2000.0

    monkeypatch.setattr(cast_run, "synthesize", fake_synthesize)
    monkeypatch.setattr(cast_run, "align_words", lambda wav: [])
    words = ["قال", "الراوي", "سَاعِدْتِنِي", "يا", "ولد"]
    tokens = [{"id": f"p005w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(words)]
    tokens[2].update(raw="سَاعَدْتِنِي", say="سَاعَدْتِنِي", say_why="test")
    path = tmp_path / "p005.json"
    path.write_text(json.dumps({"book": "b", "page": 5, "source": "ocr", "box_level": "word", "diac_ratio": 1.0,
                                "path": "keep", "status": "diacritised", "tokens": tokens}, ensure_ascii=False),
                    encoding="utf-8")
    return path, takes, sent


def run_page(path, profile, force=False):
    cast_run.do_page(None, path, path.parent / "audio", CAST, profile, force=force)
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_tts_is_given_the_spoken_form_and_the_page_keeps_the_print(book):
    path, _, sent = book
    rec = run_page(path, None)
    assert sent[1]["text"] == "سَاعَدْتِنِي يا"
    assert rec["tokens"][2]["txt"] == "سَاعِدْتِنِي"


def test_each_role_has_one_seed_on_every_page(book):
    path, _, sent = book
    run_page(path, None)
    narrator = [s["seed"] for s in sent if s["voice"] == "Puck"]
    assert narrator[0] == narrator[1] == cast_run.role_seed("narrator", CAST["roles"]["narrator"])
    assert sent[1]["seed"] != narrator[0]


def test_every_style_asks_for_the_same_voice_before_its_closing_instruction(book):
    path, _, sent = book
    run_page(path, None)
    for s in sent:
        assert cast_run.SAME_VOICE in s["style"]
        assert s["style"].index(cast_run.SAME_VOICE) < s["style"].index(cast_run.STYLE_TAIL)
    assert cast_run.role_prompt({"voice": "x", "style": "tell: "}) == "tell: "  # not a cast style: as it is


def test_a_take_in_another_voice_is_asked_for_again_and_the_closer_one_kept(book, tmp_path):
    path, takes, sent = book
    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    for f in (247, 250, 245):
        profile.add("mother", "Achernar", f)
    takes["Achernar"] += [363, 252]  # first take 6.7 semitones high (الأمانة p10), the second on the voice

    rec = run_page(path, profile)

    mother = [s for s in sent if s["voice"] == "Achernar"]
    assert len(mother) == 2 and mother[0]["seed"] != mother[1]["seed"]
    check = next(c for c in rec["voice_check"] if c["role"] == "mother")
    assert check["tries"] == 2 and check["ok"] and check["f0_hz"] == pytest.approx(252, rel=0.03)


def test_a_voice_still_off_after_the_retries_is_kept_and_flagged(book, tmp_path):
    path, takes, sent = book
    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    profile.add("mother", "Achernar", 247)
    takes["Achernar"] += [363, 340]

    rec = run_page(path, profile)

    check = next(c for c in rec["voice_check"] if c["role"] == "mother")
    assert check["tries"] == 1 + cast_run.VOICE_RETRIES and not check["ok"]
    assert check["f0_hz"] == pytest.approx(340, rel=0.03)  # the closer of the two
    assert rec["status"] == "spoken"  # a flag for the listening check, not a failed page


def test_a_voice_on_its_reference_costs_no_extra_request(book, tmp_path):
    path, takes, sent = book
    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    profile.add("mother", "Achernar", 247)
    takes["Achernar"] += [240]
    run_page(path, profile)
    assert len(sent) == 3


def test_the_narrator_is_measured_but_never_asked_again(book, tmp_path):
    path, takes, sent = book
    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    profile.add("narrator", "Puck", 150)
    takes["Puck"] += [220, 220]
    rec = run_page(path, profile)
    assert len(sent) == 3
    assert all(c["ok"] for c in rec["voice_check"] if c["role"] == "narrator")


def test_the_first_lines_of_a_role_set_its_reference(book, tmp_path):
    path, takes, _ = book
    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    takes["Achernar"] += [230]
    run_page(path, profile)
    assert profile.reference("mother", CAST["roles"]["mother"]) == pytest.approx(230, rel=0.03)


def test_a_voiced_page_is_only_voiced_again_when_forced(book):
    path, _, sent = book
    run_page(path, None)
    run_page(path, None)
    assert len(sent) == 3  # skipped: already spoken
    run_page(path, None, force=True)
    assert len(sent) == 6


def test_a_page_voiced_again_is_timed_on_the_new_audio_only(book, monkeypatch):
    path, _, _ = book
    rec = json.loads(path.read_text(encoding="utf-8"))
    for t in rec["tokens"]:
        t["t"], t["t_src"] = [90000, 90500], "anchor"  # timings of an older, longer wav
    rec["status"] = "spoken"
    path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")

    rec = run_page(path, None, force=True)

    assert all(t["t"][1] <= rec["duration_ms"] for t in rec["tokens"])
    assert rec["bind_report"]["interpolated"] == len(rec["tokens"])


def test_a_book_voiced_before_the_check_lends_its_voices_to_the_pages_redone(book, tmp_path):
    path, takes, _ = book
    takes["Achernar"] += [247]
    run_page(path, None)  # page 5 voiced the old way, no profile
    other = json.loads(path.read_text(encoding="utf-8"))
    other["page"] = 6
    (tmp_path / "audio" / "p006.wav").write_bytes((tmp_path / "audio" / "p005.wav").read_bytes())
    other["audio"] = "audio/p006.wav"
    (tmp_path / "p006.json").write_text(json.dumps(other, ensure_ascii=False), encoding="utf-8")

    profile = vc.VoiceProfile(tmp_path / "voice_profile.json")
    added = profile.seed_from_book(tmp_path, skip={5})

    assert added == 3  # page 6 only: page 5 is the one being redone
    assert profile.reference("mother", CAST["roles"]["mother"]) == pytest.approx(247, rel=0.03)
