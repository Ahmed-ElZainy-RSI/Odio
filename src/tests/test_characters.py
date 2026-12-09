"""Tests for src/pipeline/characters (spec 038): local speaker attribution, voices, checks, LLM guard rails.

Unit tests run on tiny synthetic books (page records written to tmp_path); the integration tests copy the
page records of a real Dar Al-Riyada book when it is present and skip otherwise. No test calls a paid API:
the LLM tests use a fake client.
"""
import json
import shutil
from pathlib import Path

import pytest

from pipeline.characters import llm, voices
from pipeline.characters.lexicon import case_of, fold, verb_of
from pipeline.characters.models import RunConfig, SegmentKind, SegmentStatus
from pipeline.characters.pipeline import process_book
from pipeline.characters.registry import build_registry
from pipeline.characters.speakers import Attributor, speech_drafts, to_segments
from pipeline.characters.text import load_book, scan_quotes

REPO = Path(__file__).resolve().parents[2]
REAL = REPO / "result" / "دار الريادة" / "الأمانة"


def make_book(tmp_path: Path, pages: list[str]) -> Path:
    d = tmp_path / "book"
    d.mkdir()
    for n, text in enumerate(pages, start=1):
        toks = [{"id": f"p{n:03d}w{i + 1:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(text.split())]
        (d / f"p{n:03d}.json").write_text(json.dumps({"page": n, "tokens": toks}, ensure_ascii=False), encoding="utf-8")
    return d


def attribute(book_dir: Path):
    book = load_book(book_dir)
    q = scan_quotes(book)
    reg = build_registry(book, q.quotes)
    drafts = speech_drafts(book, reg, q.quotes)
    Attributor(book, reg).run(drafts)
    return book, reg, drafts


def speaker_name(reg, d):
    return reg.characters[d.speaker].name if d.speaker else None


# ── lexicon ────────────────────────────────────────────────────────────────────────────────────
def test_case_from_final_vowel():
    assert case_of("عَاصِمٌ") == "nom"
    assert case_of("عَاصِمًا") == "acc"
    assert case_of("رَضْوَىَ") is None
    assert case_of("البَيْتِ") == "gen"


def test_speech_verbs_and_gender():
    assert verb_of("قَالَتْ").gender == "f"
    assert verb_of("قَالَ").gender == "m"
    assert verb_of("سَأَلَهُ").lemma == "سأل"  # object suffix
    assert verb_of("قَالَا").number != "sg"
    assert verb_of("بِغَضَبٍ") is None  # preposition + tanween: not a verb


def test_who_parsing_keeps_kin_phrases_whole():
    assert voices.parse_who("والدة ياسر، والدة عمر ومهند") == ["والده ياسر", "والده عمر ومهند"]
    assert voices.parse_who("أكرم، ألبرت، وليد وفريد") == ["اكرم", "البرت", "وليد", "فريد"]


# ── attribution ────────────────────────────────────────────────────────────────────────────────
def test_explicit_subject_after_verb(tmp_path):
    d = make_book(tmp_path, ["ذَهَبَ «عَاصِمٌ» إِلَى البَيْتِ. قَالَ «عَاصِمٌ»: «أَنَا جَائِعٌ».",
                             "قَالَتْ «سَلْمَى»: «تَعَالَ نَأْكُلْ»."])
    _, reg, drafts = attribute(d)
    assert [speaker_name(reg, x) for x in drafts] == ["عَاصِمٌ", "سَلْمَى"]
    assert all(x.method == "explicit-subject" for x in drafts)


def test_quoted_name_is_not_a_verb(tmp_path):
    # «نَادِيَة» looks like the verb نادى; the speaker is the teacher after «قالت»
    d = make_book(tmp_path, ["قَالَتِ الآنِسَةُ «نَادِيَة»: «اجْلِسُوا يَا أَطْفَالُ»."])
    _, reg, drafts = attribute(d)
    assert fold(speaker_name(reg, drafts[0])) == fold("نَادِيَة")


def test_group_speech_goes_to_narrator(tmp_path):
    d = make_book(tmp_path, ["جَاءَ «شَادِي» وَ«هَادِي». قَالَا مَعًا: «مَرْحَبًا»."])
    _, _, drafts = attribute(d)
    assert drafts[0].speaker is None and drafts[0].kind == SegmentKind.group


def test_coordinated_doers_go_to_narrator(tmp_path):
    d = make_book(tmp_path, ["جَلَسَ «عُمَرُ» مَعَ أَخِيهِ. كَذِبَ «عُمَرُ» وَ«مُهَنَّدُ»: «لَمْ نَفْعَلْ شَيْئًا»."])
    _, _, drafts = attribute(d)
    assert drafts[0].speaker is None


def test_vocative_is_not_the_speaker(tmp_path):
    d = make_book(tmp_path, ["دَخَلَ «سَامِي» الغُرْفَةَ وَنَادَتْهُ «لَيْلَى». قَالَتْ: «يَا سَامِي، تَعَالَ»."])
    _, reg, drafts = attribute(d)
    assert fold(speaker_name(reg, drafts[0]) or "") != fold("سَامِي")


def test_segments_cover_every_token_in_order(tmp_path):
    d = make_book(tmp_path, ["قَالَ «عَاصِمٌ»: «أَنَا جَائِعٌ». ثُمَّ نَامَ.", "انْتَهَتِ القِصَّةُ."])
    book, reg, drafts = attribute(d)
    segs = to_segments(book, reg, drafts, 0.7)
    ids = [book.pages[r.page][i].id for s in segs for r in s.ranges for i in range(r.first, r.after_last)]
    assert ids == [t.id for t in book.toks]


# ── voices ─────────────────────────────────────────────────────────────────────────────────────
def test_slots_have_distinct_voices():
    slots = voices.load_slots()
    assert slots["narrator"].voice
    assert len({s.voice for s in slots.values()}) == len(slots)


# ── LLM guard rails (fake client, nothing paid) ────────────────────────────────────────────────
def test_retry_backoff_then_success():
    calls, sleeps = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    assert llm.call_with_retry(flaky, sleep=sleeps.append) == "ok"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0] - 1


def test_retry_does_not_hide_bugs():
    def bug():
        raise KeyError("x")
    with pytest.raises(KeyError):
        llm.call_with_retry(bug, sleep=lambda s: None)


def _ambiguous_book(tmp_path):
    return make_book(tmp_path, ["كَانَ «سَامِي» وَ«عَادِلٌ» فِي الحَدِيقَةِ. قَالَ: «هَيَّا نَلْعَبْ».",
                                "ضَحِكَ وَقَالَ: «حَسَنًا»."])


def test_llm_off_and_dry_run_never_call(tmp_path):
    d = _ambiguous_book(tmp_path)

    class Boom:
        def __getattr__(self, name):
            raise AssertionError("a paid client was touched")

    for mode in ("off", "dry-run"):
        rep = process_book(d, RunConfig(llm=mode), force=True, client=Boom())
        assert rep.get("cost", {}).get("llm", {}).get("calls_made", 0) == 0 if "cost" in rep else True


def test_budget_cap_stops_before_spending(tmp_path, monkeypatch):
    d = _ambiguous_book(tmp_path)
    monkeypatch.setattr(llm, "_ask", lambda *a, **k: pytest.fail("called past the budget"))
    book = load_book(d)
    q = scan_quotes(book)
    reg = build_registry(book, q.quotes)
    drafts = speech_drafts(book, reg, q.quotes)
    Attributor(book, reg).run(drafts)
    segs = to_segments(book, reg, drafts, 0.99)  # everything goes to review
    if not llm.select(segs):
        pytest.skip("no review lines in the synthetic book")
    with pytest.raises(llm.BudgetExceeded):
        llm.run(book, segs, [], RunConfig(llm="on", budget_usd=0.0), tmp_path / "out", {}, client=object(),
                ask=lambda *a: pytest.fail("called past the budget"))


# ── integration on a real book ─────────────────────────────────────────────────────────────────
@pytest.fixture
def real_book(tmp_path):
    if not REAL.exists():
        pytest.skip("Dar Al-Riyada book not present")
    d = tmp_path / REAL.name
    d.mkdir()
    for f in list(REAL.glob("p[0-9][0-9][0-9].json")) + [REAL / "book.json", REAL / "cast.json"]:
        if f.exists():
            shutil.copy2(f, d / f.name)
    return d


OUTPUTS = ["characters.json", "dialogues.json", "voice_mapping.json", "review_required.json", "cast.proposed.json"]


def test_real_book_idempotent_and_resumable(real_book):
    before = {p.name: p.read_bytes() for p in real_book.glob("p*.json")}
    process_book(real_book, RunConfig())
    out = real_book / "characters"
    first = {n: (out / n).read_bytes() for n in OUTPUTS}
    rep = process_book(real_book, RunConfig())
    assert rep.get("skipped")  # unchanged input -> nothing redone
    process_book(real_book, RunConfig(), force=True)
    assert {n: (out / n).read_bytes() for n in OUTPUTS} == first  # same input -> same bytes
    assert {p.name: p.read_bytes() for p in real_book.glob("p*.json")} == before  # OCR untouched


def test_real_book_checks_and_voice_consistency(real_book):
    process_book(real_book, RunConfig())
    out = real_book / "characters"
    report = json.loads((out / "character_analysis_report.json").read_text(encoding="utf-8"))
    assert all(c["passed"] or c["severity"] != "error" for c in report["checks"])
    mapping = json.loads((out / "voice_mapping.json").read_text(encoding="utf-8"))
    dialogues = json.loads((out / "dialogues.json").read_text(encoding="utf-8"))
    segs = dialogues["segments"] if isinstance(dialogues, dict) else dialogues
    voice_of = {a["char_id"]: a["voice"] for a in mapping["characters"]}
    for s in segs:  # one voice per character, everywhere
        if s["status"] == SegmentStatus.accepted.value and s["char_id"] in voice_of:
            assert s["voice"] == voice_of[s["char_id"]]


# ── hand decisions (characters_decisions.json) and stories ───────────────────────────────────
from pipeline.characters import decisions  # noqa: E402
from pipeline.characters.text import _toc_first_pages  # noqa: E402


def _decide(tmp_path, pages, dec):
    d = make_book(tmp_path, pages)
    (d / decisions.FILE).write_text(json.dumps(dec, ensure_ascii=False), encoding="utf-8")
    process_book(d, RunConfig(use_prior_cast=False))
    segs = json.loads((d / "characters" / "dialogues.json").read_text(encoding="utf-8"))["segments"]
    chars = json.loads((d / "characters" / "characters.json").read_text(encoding="utf-8"))["characters"]
    return d, [s for s in segs if s["kind"] != "narration"], {c["id"]: c for c in chars}


def test_decision_adds_unnamed_character_and_is_final(tmp_path):
    _, segs, chars = _decide(tmp_path, ["أَتَتْ غَيْمَةٌ نَحْوَهُمْ، وَقَالَتْ: «صَلَاتُكُمْ لَيْسَتْ قَوِيَّةً»."], {
        "new_characters": {"cloud": {"name": "الغيمة", "gender": "female", "age_group": "adult", "role": "cloud",
                                     "first": "p001w002"}},
        "lines": [{"first": "p001w005", "speaker": "cloud"}]})
    assert segs[0]["status"] == "accepted" and segs[0]["method"] == "decided"
    assert chars[segs[0]["char_id"]]["name"] == "الغيمة"


def test_decision_splits_an_unclosed_quote(tmp_path):
    # «...طويل؟ قالت له أمه: «...». : one unclosed quote holds two speakers
    page = ("قَالَ «مَرْوَانُ»: «لِمَاذَا يَجِبُ أَنْ أَتَمَرَّنَ؟ قَالَتْ لَهُ أُمُّهُ: «المُثَابَرَةُ مُهِمَّةٌ». "
            "وَاظَبَ «مَرْوَانُ».")
    d, segs, chars = _decide(tmp_path, [page], {
        "new_characters": {"mother": {"name": "الأم", "gender": "female", "age_group": "adult", "role": "mother",
                                      "first": "p001w009"}},
        "lines": [{"first": "p001w003", "last": "p001w006", "speaker": "narrator"},
                  {"first": "p001w010", "last": "p001w011", "speaker": "mother", "add": True}]})
    assert [s["text"] for s in segs] == ["«لِمَاذَا يَجِبُ أَنْ أَتَمَرَّنَ؟", "«المُثَابَرَةُ مُهِمَّةٌ»."]
    assert segs[0]["status"] == "narrator" and chars[segs[1]["char_id"]]["name"] == "الأم"


def test_decision_rejects_unknown_speaker(tmp_path):
    d = make_book(tmp_path, ["قَالَ «عَاصِمٌ»: «أَنَا جَائِعٌ»."])
    (d / decisions.FILE).write_text(json.dumps({"lines": [{"first": "p001w003", "speaker": "nobody"}]}),
                                    encoding="utf-8")
    with pytest.raises(decisions.DecisionError):
        process_book(d, RunConfig(use_prior_cast=False))


def test_toc_page_numbers_both_orders(tmp_path):
    after = make_book(tmp_path, ["الكتاب المُحْتَوَى نَقْضُ العَهْدِ 2 - 6 جَمْعُ الطَّوَابِعِ 7 - 11"])
    assert _toc_first_pages(load_book(after)) == [2, 7]
    (tmp_path / "b2").mkdir()
    before = make_book(tmp_path / "b2", ["الكتاب المُحْتَوَى 6 - 2 القَلْعَةُ 11 - 7 المَزْهَرِيَّةُ"])
    assert _toc_first_pages(load_book(before)) == [2, 7]
