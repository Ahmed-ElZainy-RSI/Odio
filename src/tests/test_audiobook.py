"""The registry-driven audiobook: casting, manifests, emotion, budget, cache, resume, timing repair, QA.

Hermetic except the tests marked `golden`, which read the real «الأمانة» folder when it is on this machine
(result/ is not in git) and are skipped otherwise. No test calls a paid API: TTS is a fake.
"""
import json
import wave
from pathlib import Path

import numpy as np
import pytest

from pipeline import audio_qa, audiobook, casting, emotion, speak_by_role as sbr, timing_repair, voice_registry
from test_speak_by_role import CAST, PAGES, FakeTts  # the same fake TTS / Whisper the take tests use

REPO = Path(__file__).resolve().parents[2]
REG = voice_registry.load()
P = voice_registry.profiles(REG)
GOLDEN = REPO / "result" / "دار الريادة" / "الأمانة"
golden = pytest.mark.skipif(not (GOLDEN / "cast.json").exists(), reason="the golden book is not on this machine")
BOOKS = ["الأمانة", "التسامح", "الثقة", "الذكاء", "الشجاعة", "الغضب والجدال", "الغيرة", "حسن الخلق"]


def ch(id_, role, gender, age, stories, lines=1, page=4, speaks=True, name=None):
    return {"id": id_, "name": name or id_, "role": role, "gender": gender, "age_group": age, "stories": stories,
            "lines": lines, "speaks": speaks, "pages": [page], "first_appearance": {"page": page}}


def cast_of(chars, overrides=None, locks=None):
    return {k: v.voice_id for k, v in casting.cast_book(chars, REG, overrides, locks).items()}


# ---------- registry ----------

def test_registry_is_consistent_and_every_approved_voice_has_its_reference():
    assert voice_registry.check(REG) == []
    approved = [p for p in REG["voices"] if p["approval_status"] == "APPROVED"]
    assert {p["voice_id"] for p in approved} == {"V001", "V002", "V003", "V004", "V005", "V006", "V008", "V009",
                                                  "V010", "V012"}
    assert all(p["reference_audio_checksum"] for p in approved)


def test_registry_check_catches_unsafe_profiles():
    bad = json.loads(json.dumps(REG))
    bad["voices"][0]["approved_prompt"] = "read this"                 # no guard: would be read aloud
    bad["voices"][1]["reference_audio_checksum"] = "0" * 64           # reference changed under it
    bad["voices"][2]["provider_voice_name"] = bad["voices"][3]["provider_voice_name"]  # two roles, one voice
    problems = " | ".join(voice_registry.check(bad))
    assert "guard" in problems and "checksum" in problems and "approved for two roles" in problems


@golden
def test_approved_profiles_are_byte_for_byte_the_golden_recording():
    cast = json.loads((GOLDEN / "cast.json").read_text(encoding="utf-8"))
    for p in REG["voices"]:
        if p["approval_status"] != "APPROVED":
            continue
        role = cast["roles"][p["cast_role"]]
        assert (p["provider_voice_name"], p["approved_prompt"]) == (role["voice"], role["style"]), p["voice_id"]
        assert p["generation_settings"]["seed"] == p["generation_settings"]["seed_rule_value"]


def test_emotion_never_changes_the_identity():
    mother = P["V002"]
    for emo in REG["emotions"]:
        prompt = voice_registry.compose_prompt(mother, emo, REG)
        head = mother["approved_prompt"].split(voice_registry.GUARD)[0]
        assert prompt.startswith(head) and prompt.endswith(mother["approved_prompt"][len(head):])
    roles = voice_registry.cast_roles(REG, ["V002"])
    assert roles["mother"]["voice"] == "Achernar"  # the voice comes from the registry, never from the emotion


# ---------- casting ----------

def test_the_narrator_and_every_mother_use_the_approved_voices():
    c = cast_of([ch("m1", "mother", "female", "adult", [1]), ch("m2", "mother", "female", "adult", [2])])
    assert c == {"m1": "V002", "m2": "V002"}
    assert P["V001"]["provider_voice_name"] == "Puck" and P["V002"]["provider_voice_name"] == "Achernar"


def test_two_boys_talking_get_the_primary_and_secondary_boy():
    c = cast_of([ch("a", "child", "male", "child", [1], lines=1), ch("b", "child", "male", "child", [1], lines=3)])
    assert c == {"b": "V003", "a": "V005"}  # the one who speaks more is the primary boy


def test_two_girls_talking_get_different_voices_and_a_third_boy_a_third_voice():
    c = cast_of([ch("g1", "child", "female", "child", [1], 2), ch("g2", "sister", "female", "child", [1], 1),
                 ch("b1", "child", "male", "child", [2], 3), ch("b2", "child", "male", "child", [2], 2),
                 ch("b3", "child", "male", "child", [2], 1)])
    assert (c["g1"], c["g2"]) == ("V004", "V006")
    assert (c["b1"], c["b2"], c["b3"]) == ("V003", "V005", "V023")


def test_the_same_role_in_different_stories_reuses_the_global_voice():
    c = cast_of([ch("a", "child", "male", "child", [1]), ch("b", "child", "male", "child", [2]),
                 ch("t1", "teacher", "female", "adult", [1]), ch("t2", "teacher", "male", "adult", [2])])
    assert c == {"a": "V003", "b": "V003", "t1": "V009", "t2": "V008"}


def test_two_mothers_in_one_story_do_not_share_a_voice():
    c = cast_of([ch("nora", "mother", "female", "adult", [4], 2), ch("nancy", "mother", "female", "adult", [4], 1)])
    assert c == {"nora": "V002", "nancy": "V013"}


def test_a_character_keeps_one_voice_across_its_stories():
    chars = [ch("marwan", "child", "male", "child", [1, 3], 4), ch("amir", "child", "male", "child", [1], 4),
             ch("x", "child", "male", "child", [3], 9)]
    c = cast_of(chars)
    # x (story 3) is the main boy; marwan shares story 3 with him, so he takes the secondary voice in BOTH
    # his stories; amir only shares story 1 with marwan, so the primary voice is free for him there
    assert c["x"] == "V003" and c["marwan"] == "V005" and c["amir"] == "V003"


def test_silent_characters_get_no_voice():
    assert cast_of([ch("s", "child", "male", "child", [1], lines=0, speaks=False)]) == {}


def test_non_human_characters_get_their_own_distinct_voices():
    c = cast_of([ch("bird", "bird", "female", "child", [4], 3), ch("t1", "tree", "female", "adult", [4]),
                 ch("t2", "tree", "female", "adult", [4]), ch("t3", "tree", "female", "adult", [4]),
                 ch("wind", "wind", "female", "adult", [4]), ch("turtle", "tortoise", "female", None, [2], 3)])
    assert c["bird"] == "V016" and c["wind"] == "V021" and c["turtle"] == "V017"
    assert sorted([c["t1"], c["t2"], c["t3"]]) == ["V018", "V019", "V020"]


def test_a_child_whose_role_says_adult_is_still_a_child_voice():
    assert cast_of([ch("peter", "adult", "male", "child", [3])]) == {"peter": "V003"}


def test_golden_locks_win_and_others_avoid_them():
    chars = [ch("a", "child", "male", "child", [1], 1), ch("b", "child", "male", "child", [1], 5)]
    c = cast_of(chars, locks={"a": "V003"})
    assert c == {"a": "V003", "b": "V005"}  # b speaks more but a is locked to the primary voice


def test_an_override_with_evidence_changes_the_class():
    c = cast_of([ch("bakri", "adult", "male", "adult", [1])], overrides={"bakri": {"class": "TEACHER/male"}})
    assert c == {"bakri": "V008"}


# ---------- emotion ----------

@pytest.mark.parametrize("before,line,expected", [
    ("فَقَالَ بِغَضَبٍ:", "«لا أُرِيدُ».", "angry"),
    ("تَنَهَّدَ «بِيتَرُ»:", "«لأَنَّنِي غَيْرُ مَحْظُوظٍ».", "sad"),
    ("قَالَ لَهُ:", "«أنَا آسِفٌ لَقَدْ كَذَبْتُ عَلَيكَ».", "apologetic"),
    ("سَأَلَتِ الوَلَدَيْنِ:", "«لِمَاذَا تَتَشَاجَرَانِ؟»", "curious"),
    ("قَالَ:", "«هَذِهِ أُوَزَّتِي».", "neutral"),
    ("قالت الأم:", "«لا يَا بُنَيَّ، لا تَدَعِ الفَشَلَ يُفْقِدَكَ ثِقَتَكَ».", "caring"),
])
def test_emotion_from_the_narration_and_the_line(before, line, expected):
    assert emotion.detect(line, before)[0] == expected


# ---------- manifests: a tiny book ----------

def write_book(d: Path, pages: dict, segments: list, characters: list, stories=None):
    for n, (words, extra) in pages.items():
        toks = [{"id": f"p{n:03d}w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(words.split())]
        (d / f"p{n:03d}.json").write_text(json.dumps({"book": "b", "page": n, "tokens": toks, **extra},
                                                     ensure_ascii=False), encoding="utf-8")
    (d / "characters").mkdir()
    st = stories or [{"index": 0, "title": "front matter", "pages": []}, {"index": 1, "title": "قصة", "pages": list(pages)}]
    (d / "characters" / "characters.json").write_text(json.dumps(
        {"book": "b", "stories": st, "characters": characters}, ensure_ascii=False), encoding="utf-8")
    (d / "characters" / "dialogues.json").write_text(json.dumps({"segments": segments}, ensure_ascii=False),
                                                       encoding="utf-8")


def seg(id_, page, kind, char, ranges, text="x"):
    return {"id": id_, "page": page, "story": 1, "kind": kind, "text": text, "char_id": char, "method": "test",
            "confidence": 1.0, "status": "accepted",
            "ranges": [{"page": p, "first": a, "after_last": b} for p, a, b in ranges]}


@pytest.fixture
def tiny(tmp_path):
    book = tmp_path / "b"
    book.mkdir()
    write_book(book, {
        4: ("قال الولد بغضب «أنا لن أذهب اليوم", {"audio": "audio/p004.wav", "align": sbr.TAKE_ALIGN,
                                                 "cast": [[0, 3, "narrator", "Puck"], [3, 7, "boy", "Zephyr"]]}),
        5: ("إلى المدرسة» فكرت البنت «سأساعده» وقالا معا «هيا»", {}),
    }, [
        seg("s1", 4, "narration", "narrator", [(4, 0, 3)], "قال الولد بغضب"),
        seg("s2", 4, "direct", "boy", [(4, 3, 7), (5, 0, 2)], "«أنا لن أذهب اليوم إلى المدرسة»"),
        seg("s3", 5, "narration", "narrator", [(5, 2, 4)], "فكرت البنت"),
        seg("s4", 5, "thought", "girl", [(5, 4, 5)]),
        seg("s5", 5, "narration", "narrator", [(5, 5, 7)]),
        seg("s6", 5, "group", "narrator", [(5, 7, 8)]),
    ], [ch("narrator", "narrator", "male", "adult", []), ch("boy", "child", "male", "child", [1], 1),
        ch("girl", "child", "female", "child", [1], 1), ch("silent", "child", "male", "child", [1], 0, speaks=False)])
    return book, tmp_path / "out"


GROUPS = {"s6": {"char_id": "boy", "speakers": "الولد والبنت", "reason": "«وقالا معا»"}}


def test_dialogue_crossing_a_page_keeps_its_speaker_and_tokens(tiny):
    book, out = tiny
    r = audiobook.build(book, REG, {}, out, groups=GROUPS)
    line = next(s for s in r["segments"] if s["segment_id"].endswith("s2"))
    assert line["token_ids"] == ["p004w003", "p004w004", "p004w005", "p004w006", "p005w000", "p005w001"]
    assert line["global_voice_id"] == "V003" and line["emotion"] == "angry"
    assert r["cast"]["lines"]["4"] == [[3, 7, "boy"]] and r["cast"]["lines"]["5"][0] == [0, 2, "boy"]


def test_thoughts_keep_the_character_and_group_speech_takes_a_participant_voice(tiny):
    book, out = tiny
    r = audiobook.build(book, REG, {}, out, groups=GROUPS)
    by = {s["segment_id"][-2:]: s for s in r["segments"]}
    assert by["s4"]["global_voice_id"] == "V004" and by["s4"]["segment_type"] == "thought"
    # a collective line is said by one of its speakers (the boy), never by the narrator
    assert by["s6"]["global_voice_id"] == "V003" and by["s6"]["speaker_id"] == "group"
    assert by["s6"]["speaker_name"] == "الولد والبنت (جماعي)"
    assert [7, 8, "boy"] in r["cast"]["lines"]["5"]
    silent = next(c for c in r["characters"] if c["character_id"] == "silent")
    assert silent["global_voice_id"] is None and not silent["has_dialogue"]


def test_a_collective_line_without_a_decided_speaker_is_refused(tiny):
    book, out = tiny
    with pytest.raises(ValueError, match="never does"):
        audiobook.build(book, REG, {}, out, groups={})


def test_a_collective_line_can_take_a_fixed_registry_voice(tiny):
    book, out = tiny
    r = audiobook.build(book, REG, {}, out, groups={"s6": {"voice_id": "V006", "speakers": "جنى وآية"}})
    s6 = next(s for s in r["segments"] if s["segment_id"].endswith("s6"))
    assert s6["global_voice_id"] == "V006"


def test_every_collective_line_of_the_real_books_has_a_speaker():
    groups = json.loads((audiobook.GROUP_SPEAKERS).read_text(encoding="utf-8"))
    for book in ("الأمانة", "التسامح", "الثقة", "الذكاء", "الشجاعة", "الغضب والجدال", "الغيرة", "حسن الخلق"):
        dl = json.loads((REPO / "result" / "دار الريادة" / book / "characters" / "dialogues.json").read_text(encoding="utf-8"))
        for s in dl["segments"]:
            if s["kind"] == "group":
                d = groups[book][s["id"]]
                assert d.get("char_id") or d.get("voice_id"), (book, s["id"])


def test_a_line_recorded_with_another_voice_is_flagged(tiny):
    book, out = tiny
    r = audiobook.build(book, REG, {}, out, groups=GROUPS)
    line = next(s for s in r["segments"] if s["segment_id"].endswith("s2"))
    assert line["current_audio"]["provider_voice"] == "Zephyr"
    assert line["current_audio"]["status"] == "voice-mismatch"  # the registry wants Leda (BOY_PRIMARY)


def test_manifests_are_deterministic(tiny):
    book, out = tiny
    audiobook.build(book, REG, {}, out, groups=GROUPS)
    first = {f.name: f.read_bytes() for f in out.iterdir()}
    audiobook.build(book, REG, {}, out, groups=GROUPS)
    assert first == {f.name: f.read_bytes() for f in out.iterdir()}


def test_cache_reuse_is_seen_by_the_plan(tiny):
    book, out = tiny
    plan = audiobook.build(book, REG, {}, out, groups=GROUPS)["plan"]
    assert plan["takes_cached"] == 0
    (book / "takes").mkdir()
    t = plan["takes"][0]
    for ext in (".wav", ".json"):
        (book / "takes" / f"{t['take']}-{t['key']}{ext}").write_bytes(b"x")
    again = audiobook.build(book, REG, {}, out, groups=GROUPS)["plan"]
    assert again["takes_cached"] == 1 and again["chars_to_record"] == plan["chars_to_record"] - t["chars"]


# ---------- paid path, with the fake TTS ----------

@pytest.fixture
def voiced(tmp_path, monkeypatch):
    tts = FakeTts()
    monkeypatch.setattr(sbr, "GOOD_SEEDS", tmp_path / "good_seeds.json")
    monkeypatch.setattr(sbr, "synthesize", tts.synthesize)
    monkeypatch.setattr(sbr, "align_words", tts.align_words)
    for page, text in PAGES.items():
        toks = [{"id": f"p{page:03d}w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(text.split())]
        (tmp_path / f"p{page:03d}.json").write_text(json.dumps(
            {"book": "b", "page": page, "source": "ocr", "box_level": "word", "diac_ratio": 1.0, "path": "keep",
             "status": "diacritised", "tokens": toks}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "cast.json").write_text(json.dumps(CAST, ensure_ascii=False), encoding="utf-8")
    yield tmp_path, tts
    sbr.BUDGET = None


def test_budget_stops_before_the_request_that_would_pass_it(voiced):
    d, tts = voiced
    sbr.BUDGET = sbr.Budget(limit_usd=0.0005, usd_per_char=0.00002)  # room for ~25 characters
    with pytest.raises(sbr.BudgetExceeded):
        sbr.voice_book(None, d)
    assert sbr.BUDGET.estimated_usd <= 0.0005
    assert sum(len(c["text"]) for c in tts.calls) * 0.00002 <= 0.0005


def test_a_run_stopped_by_the_budget_resumes_without_paying_twice(voiced):
    d, tts = voiced
    sbr.BUDGET = sbr.Budget(limit_usd=1.0, usd_per_char=0.00001, max_requests=1)
    with pytest.raises(sbr.BudgetExceeded):
        sbr.voice_book(None, d)
    first = [c["voice"] for c in tts.calls]
    assert len(first) == 1
    sbr.BUDGET = None
    sbr.voice_book(None, d)
    later = [c["voice"] for c in tts.calls[1:]]
    assert first[0] not in later  # the take already recorded came from the cache
    assert sorted(first + later) == sorted({"Puck", "Achernar", "Leda"})


def test_an_api_failure_is_retried_in_the_same_voice_and_never_silently_recast(voiced, monkeypatch):
    d, tts = voiced
    fails = {"n": 0}

    def flaky(client, text, voice, style="", seed=None, temperature=None):
        if voice == "Achernar" and fails["n"] == 0:
            fails["n"] += 1
            raise sbr.NoAudioReturned("empty candidate")
        return tts.synthesize(client, text, voice, style, seed, temperature)
    monkeypatch.setattr(sbr, "synthesize", flaky)
    sbr.voice_book(None, d)
    assert [c["voice"] for c in tts.calls].count("Achernar") == 1 and fails["n"] == 1
    rec = json.loads((d / "p007.json").read_text(encoding="utf-8"))
    assert [c[3] for c in rec["cast"] if c[2] == "mother"] == ["Achernar"]


def test_every_new_page_has_valid_timestamps(voiced):
    d, _ = voiced
    sbr.voice_book(None, d)
    for n in PAGES:
        rec = json.loads((d / f"p{n:03d}.json").read_text(encoding="utf-8"))
        counts, issues = audio_qa.timestamp_issues(rec["tokens"], rec["duration_ms"])
        assert issues == [] and counts["untimed"] == 0


# ---------- timing repair ----------

def toks(times, src=None):
    return [{"id": f"w{i}", "txt": "كلمة", "t": list(t), "t_src": (src or ["anchor"] * len(times))[i]}
            for i, t in enumerate(times)]


def test_repair_fixes_zero_length_late_and_backward_words_and_keeps_good_anchors():
    tokens = toks([(0, 250), (300, 300), (310, 600), (500, 550), (700, 4000), (4100, 4500)],
                  ["anchor", "interpolated", "anchor", "anchor", "anchor", "interpolated"])
    rep = timing_repair.repair(tokens, 1000)
    assert rep["left"] == 0 and timing_repair.problems(tokens, 1000) == 0
    assert tokens[0]["t"] == [0, 250] and tokens[2]["t"] == [310, 600]  # measured words untouched
    assert 250 <= tokens[1]["t"][0] < tokens[1]["t"][1] <= 310           # the empty word got the gap
    assert all(t["t"][1] <= 1000 for t in tokens)


def test_repair_leaves_a_valid_page_alone():
    tokens = toks([(0, 100), (120, 300), (300, 450)])
    before = json.dumps(tokens)
    assert timing_repair.repair(tokens, 500) == {"repaired": 0} and json.dumps(tokens) == before


def test_qa_reports_bad_timestamps():
    _, issues = audio_qa.timestamp_issues(toks([(0, 100), (100, 100), (50, 80), (90, 9000)]), 1000)
    text = " ".join(issues)
    assert "not before end" in text and "starts before" in text and "after the audio" in text


# ---------- audio QA ----------

def write_wav(path, x, rate=24000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(np.asarray(x, np.int16).tobytes())


def test_qa_finds_clipping_long_silence_and_a_missing_file(tmp_path):
    t = np.arange(24000) / 24000
    tone = (np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16)  # full scale: clipped
    write_wav(tmp_path / "a.wav", np.concatenate([tone, np.zeros(24000 * 2, np.int16), tone]))
    rec = {"page": 1, "audio": "a.wav", "duration_ms": 4000,
           "tokens": [{"id": "w0", "txt": "كلمة", "t": [0, 900], "t_src": "anchor"}], "whisper_words": [{"text": "كلمة"}]}
    r = audio_qa.check_page(rec, tmp_path)
    assert any("clipping" in i for i in r["issues"]) and any("silence of" in w for w in r["warnings"])
    gone = audio_qa.check_page({**rec, "audio": "missing.wav"}, tmp_path)
    assert any("unreadable" in i for i in gone["issues"])


def test_qa_empty_cover_page_is_not_an_error(tmp_path):
    write_wav(tmp_path / "c.wav", np.zeros(24000 * 3 // 2, np.int16))
    r = audio_qa.check_page({"page": 1, "audio": "c.wav", "voice": "silence", "tokens": []}, tmp_path)
    assert r["issues"] == [] and r.get("empty")


def test_qa_text_audio_correspondence_finds_skipped_added_and_repeated_words():
    text = [{"id": f"w{i}", "txt": w} for i, w in enumerate("ذهب الولد إلى المدرسة في الصباح الباكر جدا".split())]
    heard = [{"text": w} for w in "ذهب الولد الولد إلى إلى جدا وهذا كلام زائد هنا".split()]
    c = audio_qa.correspondence(text, heard)
    assert c["missing_runs"] and c["extra_runs"] and c["repeats"]


def test_qa_ignores_numbers_printed_as_digits():
    text = [{"id": "a", "txt": "الأمانة"}, {"id": "b", "txt": "2"}, {"id": "c", "txt": "-"}, {"id": "d", "txt": "6"}]
    c = audio_qa.correspondence(text, [{"text": "الأمانة"}, {"text": "اثنان"}, {"text": "إلى"}, {"text": "ستة"}])
    assert c["extra_runs"] == [] and c["match"] == 1.0


def test_qa_flags_a_contents_page_read_numbers_first(tmp_path):
    write_wav(tmp_path / "t.wav", (np.sin(np.arange(48000) / 5) * 8000).astype(np.int16))
    words = "المحتوى 2 - 6 القصة الأولى 7 - 11 القصة الثانية".split()
    rec = {"page": 2, "audio": "t.wav", "duration_ms": 2000,
           "tokens": [{"id": f"p002w{i:03d}", "txt": w, "t": [i * 100, i * 100 + 90], "t_src": "anchor"}
                      for i, w in enumerate(words)]}
    r = audio_qa.check_page(rec, tmp_path)
    assert any("contents page" in i for i in r["issues"])


def test_speaker_similarity_tells_two_synthetic_voices_apart():
    rng = np.random.default_rng(0)

    def voice(f0, n=48000):
        t = np.arange(n) / 24000
        x = sum(np.sin(2 * np.pi * f0 * k * t) / k ** (1.2 if f0 < 200 else 2.2) for k in range(1, 12))
        return (x / np.abs(x).max() * 12000 + rng.normal(0, 300, n)).astype(np.int16)
    refs = {"low": audio_qa.embedding(voice(120)), "high": audio_qa.embedding(voice(300))}
    labelled = [("low", audio_qa.embedding(voice(125))), ("high", audio_qa.embedding(voice(290)))]
    cal = audio_qa.calibrate(labelled, refs)
    assert cal["nearest_reference_accuracy"] == 1.0


# ---------- golden regression and the real books ----------

@golden
def test_the_golden_book_needs_no_new_recording(tmp_path):
    r = audiobook.build(GOLDEN, REG, casting.load_overrides(), tmp_path, golden=True)
    assert r["plan"]["takes_to_record"] == 0
    assert all(s["current_audio"]["status"] == "ok" for s in r["segments"])


@golden
def test_the_narrator_is_the_same_approved_voice_in_every_book(tmp_path):
    for name in BOOKS:
        book = GOLDEN.parent / name
        r = audiobook.build(book, REG, casting.load_overrides(), tmp_path / name, golden=(name == "الأمانة"))
        narr = {s["provider_voice"] for s in r["segments"] if s["speaker_id"] == "narrator"}
        assert narr == {"Puck"}, name
        assert r["cast"]["roles"]["narrator"]["style"] == P["V001"]["approved_prompt"]
        by_class = {}
        for c in r["characters"]:
            if c["voice_role"] in ("MOTHER",):
                by_class.setdefault(c["voice_role"], set()).add(c["provider_voice"])
        assert by_class.get("MOTHER", {"Achernar"}) == {"Achernar"}, name
