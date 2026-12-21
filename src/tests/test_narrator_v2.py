"""NARRATOR_CONSISTENCY_V2: immutable narrator profile, V2 cache keys, speaker-identity validation, selective
regeneration of a failed narrator take, budget / price, model fallback refusal, HTML playback decoding.
APPROVED_BASELINE_V1 must stay byte for byte as it was (prompts, model, cache keys)."""
import base64
import copy
import hashlib
import io
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from pipeline import narrator_profile as npf
from pipeline import speak_by_role as sbr
from pipeline import speaker_id as sid
from pipeline import tts_gemini

from test_speak_by_role import CAST, PAGES, PITCH, SR, FakeTts, page  # noqa: F401

ACTIVE = npf.load()                                                    # active: 2.4.0, the voice the user chose
V230 = npf.load(npf.ROOT / "config" / "narrator_profile_v2.3.0.json")  # 2.3.0: Puck + the English Fusha prompt
AMANA = npf.load(npf.ROOT / "config" / "narrator_profile_v2.2.0.json")  # 2.2.0: الأمانة's settings, fixed seed
PROFILE = npf.load(npf.ROOT / "config" / "narrator_profile_v2.1.0.json")  # 2.1.0: re-seeding behaviour below
PROMPT = PROFILE["prompts"]["en_master"]["text"]
CANDIDATE = {**copy.deepcopy(PROFILE), "approval": {"approved": False}, "active_prompt": None}


# ---------- the profile ----------

def test_the_active_profile_is_the_voice_the_user_chose_by_ear():
    # 2.5.0 (user, 2026-12-13): the 2.4.0 narrator (Puck + the user's Arabic prompt) with stronger tashkeel lines,
    # heard on الثقة p10-13 and chosen for the 8 books; 2.4.0 is kept
    ar = (npf.ROOT / "config" / "narrator_prompts" / "ar_user_tashkeel.txt").read_text(encoding="utf-8")
    assert ACTIVE["version"] == "2.5.0" and ACTIVE["model"] == "gemini-3.1-flash-tts-preview"
    assert npf.is_approved(ACTIVE) and ACTIVE["active_prompt"] == "ar_user_tashkeel"
    assert ACTIVE["voice"]["name"] == "Puck" and npf.narrator_prompt(ACTIVE) == ar
    assert ACTIVE["segmentation"]["narrator_take_max_chars"] == 1100
    nar = npf.apply_to_cast({"roles": {"narrator": {"voice": "Puck", "style": "x"}}, "lines": {}}, ACTIVE)["roles"]["narrator"]
    assert nar["style"] == ar and not nar.get("fixed_seed")         # an empty answer may move to the next seed
    assert sbr.take_prompt(nar) == ar                                # sent exactly as auditioned: nothing added
    old = npf.load(npf.ROOT / "config" / "narrator_profile_v2.4.0.json")
    assert old["version"] == "2.4.0" and npf.narrator_prompt(old) == (
        npf.ROOT / "config" / "narrator_prompts" / "ar_user.txt").read_text(encoding="utf-8")


def test_the_fusha_profile_2_3_0_is_kept():
    import sys
    sys.path.insert(0, str(npf.ROOT / "tools" / "audiobook"))
    from narrator_audition import PROMPT as FUSHA
    assert V230["version"] == "2.3.0" and V230["active_prompt"] == "puck_fusha"
    assert npf.narrator_prompt(V230) == FUSHA


def test_amanas_own_narrator_profile_is_kept():
    # 2.2.0 (user, 2026-12-12): الأمانة's original prompt, Puck, its seed only, takes <= 1100 chars, gates from الأمانة
    assert AMANA["version"] == "2.2.0" and AMANA["model"] == "gemini-3.1-flash-tts-preview"
    assert npf.is_approved(AMANA) and AMANA["active_prompt"] == "amana_original"
    nar = npf.apply_to_cast({"roles": {"narrator": {"voice": "Puck", "style": "x"}}, "lines": {}}, AMANA,
                            pages=[2])["narrator_profile"]["role"]
    # the take prompt of every الأمانة narrator take (its cache keys recomputed, 2026-12-12)
    assert hashlib.sha1(sbr.take_prompt(nar).encode("utf-8")).hexdigest()[:10] == "2cebf81e66"
    assert nar["seed"] == 576983389 and nar["fixed_seed"] is True
    assert AMANA["segmentation"]["narrator_take_max_chars"] == 1100
    assert AMANA["identity"]["reference"].endswith("narrator_reference_amana/reference.json")
    assert AMANA["identity"]["accept"]["rate_wps"] and AMANA["identity"]["accept"]["f0_hz"]


def test_a_failing_fixed_seed_take_is_split_never_reseeded(v2book, monkeypatch):
    d, tts = v2book
    write_cast(d, CAST)
    sbr.voice_book(None, d)
    v1_calls = len(tts.calls)
    cast = npf.apply_to_cast(CAST, AMANA, pages=sorted(PAGES))
    write_cast(d, cast)
    monkeypatch.setattr(sid, "judge_pcm", identity_by_call([0.70, 0.90, 0.60, 0.70, 0.90, 0.90]))
    monkeypatch.setattr(sid.Reference, "load", classmethod(lambda cls, p: sid.Reference(np.ones(192), 0.8, 0.75)))
    sbr.voice_book(None, d)
    new = tts.calls[v1_calls:]
    assert {c["seed"] for c in new} == {576983389}                        # one seed, always
    assert len(new) == 3 and len(new[1]["text"]) < len(new[0]["text"])    # whole take, then its two halves
    takes = json.loads((d / "takes" / "takes.json").read_text(encoding="utf-8"))
    names = [t["take"] for t in takes if t["take"].startswith("narrator-v2")]
    assert names == ["narrator-v2-1", "narrator-v2-1a"]                   # half b did worse: keeps the first take


def test_pace_or_pitch_outside_the_reference_book_fails_a_take(monkeypatch):
    good = np.ones(192) / np.sqrt(192)
    monkeypatch.setattr(sid, "embed", lambda x: good)
    monkeypatch.setattr(sid, "windows", lambda x: [(0.0, good)])
    monkeypatch.setattr(sid, "f0_hz", lambda x: 170.0)
    take = {"x": np.zeros(sid.RATE * 10, np.float32), "words": 13, "pages": {2}, "spans": [(0.0, 10.0, 2)]}
    ref = sid.Reference(good, 0.8, 0.75, {"accept": {"rate_wps": [1.13, 1.45], "f0_hz": [123.1, 155.3]}})
    j = sid.judge_take(take, ref)
    assert j["score"] == pytest.approx(1.0) and j["ok"] is False and "f0_hz" in j["note"] and j["accept_off"] > 0
    monkeypatch.setattr(sid, "f0_hz", lambda x: 140.0)
    assert sid.judge_take(take, ref)["ok"] is True


def test_the_profile_loads_with_every_hash_verified_on_the_approved_v1_model():
    # 2.1.0: the V2 system on gemini-3.1-flash-tts-preview (3.8 Puck failed identity), English master prompt
    # (the Arabic one was read aloud)
    assert PROFILE["profile_id"] == "NARRATOR_CONSISTENCY_V2" and PROFILE["version"] == "2.1.0"
    assert PROFILE["model"] == "gemini-3.1-flash-tts-preview"
    assert PROFILE["voice"] == {"id": "V001", "name": "Puck"}
    assert npf.is_approved(PROFILE) and PROFILE["active_prompt"] == "en_master"
    assert npf.narrator_prompt(PROFILE).rstrip().endswith("Text:")


def test_selective_pages_keep_the_v1_narrator_role():
    cast = {"roles": {"narrator": {"voice": "Puck", "style": "V1 style", "voice_id": "V001"}}, "lines": {}}
    out = npf.apply_to_cast(cast, PROFILE, pages=[8, 2, 2])
    assert out["roles"]["narrator"] == cast["roles"]["narrator"]
    assert out["narrator_profile"]["pages"] == [2, 8]
    assert out["narrator_profile"]["role"]["style"] == npf.narrator_prompt(PROFILE)


def test_an_edited_prompt_is_refused(tmp_path):
    p = copy.deepcopy(PROFILE)
    p["prompts"]["en_master"]["text"] += " Be dramatic."
    f = tmp_path / "p.json"
    f.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(npf.ProfileError, match="immutable"):
        npf.load(f)


def test_a_setting_changed_without_a_new_version_is_refused(tmp_path):
    p = copy.deepcopy(PROFILE)
    p["segmentation"]["narrator_take_max_chars"] = 2000
    f = tmp_path / "p.json"
    f.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(npf.ProfileError, match="config hash"):
        npf.load(f)


def test_approval_does_not_change_the_config_hash():
    p = copy.deepcopy(PROFILE)
    p["approval"] = {"approved": True, "by": "user", "at": "2026-12-13"}
    assert npf.config_hash(p) == PROFILE["config_sha256"]


def test_a_candidate_never_reaches_production():
    with pytest.raises(npf.ProfileError, match="candidate"):
        npf.apply_to_cast(CAST, CANDIDATE, "en_master")


def test_v2_changes_only_the_narrator_and_sends_the_prompt_exactly():
    cast = npf.apply_to_cast(CAST, PROFILE, "en_master", allow_candidate=True)
    assert cast["roles"]["narrator"]["style"] == PROMPT
    assert sbr.take_prompt(cast["roles"]["narrator"]) == PROMPT          # nothing added per page or story
    for r in ("mother", "boy"):
        assert cast["roles"][r] == CAST["roles"][r]                     # approved character voices untouched
    assert cast["narrator_profile"]["model"] == PROFILE["model"]


def test_the_narrator_voice_must_be_the_profiles():
    bad = copy.deepcopy(CAST)
    bad["roles"]["narrator"]["voice"] = "Charon"
    with pytest.raises(npf.ProfileError, match="Puck"):
        npf.apply_to_cast(bad, PROFILE, "en_master", allow_candidate=True)


# ---------- cache keys ----------

def test_the_v2_key_covers_model_prompt_version_settings_and_text():
    base = ("gemini-3.8-flash-tts", "Puck", PROMPT, "قال الولد", 7, None, "2.0.0")
    k = npf.cache_key(*base)
    for i, other in ((0, "gemini-3.1-flash-tts-preview"), (2, PROMPT + "x"), (6, "2.0.1"), (3, "قال البنت"),
                     (5, 0.9), (4, 8)):
        changed = list(base)
        changed[i] = other
        assert npf.cache_key(*changed) != k, i
    assert npf.cache_key("gemini-3.8-flash-tts", "Puck", PROMPT, "قال  الولد ", 7, None, "2.0.0") == k


@pytest.fixture
def v2book(tmp_path, monkeypatch):
    """The test book of test_speak_by_role, with a synthesize that also records the model it was asked for."""
    tts = FakeTts()
    plain = tts.synthesize

    def synth(client, text, voice, style="", seed=None, temperature=None, **kw):
        out = plain(client, text, voice, style, seed, temperature)
        tts.calls[-1]["model"] = kw.get("model")
        return out
    monkeypatch.setattr(sbr, "GOOD_SEEDS", tmp_path / "good_seeds.json")
    monkeypatch.setattr(sbr, "synthesize", synth)
    monkeypatch.setattr(sbr, "align_words", tts.align_words)
    for n, text in PAGES.items():
        tokens = [{"id": f"p{n:03d}w{i:03d}", "raw": w, "txt": w, "fixes": []} for i, w in enumerate(text.split())]
        (tmp_path / f"p{n:03d}.json").write_text(json.dumps(
            {"book": "b", "page": n, "source": "ocr", "box_level": "word", "diac_ratio": 1.0, "path": "keep",
             "status": "diacritised", "tokens": tokens}, ensure_ascii=False), encoding="utf-8")
    return tmp_path, tts


def write_cast(d, cast):
    (d / "cast.json").write_text(json.dumps(cast, ensure_ascii=False), encoding="utf-8")


def test_v1_cache_keys_are_byte_for_byte_unchanged(v2book):
    d, tts = v2book
    write_cast(d, CAST)
    sbr.voice_book(None, d)
    role = CAST["roles"]["mother"]
    prompt = sbr.take_prompt(role)
    text = next(c["text"] for c in tts.calls if c["voice"] == "Achernar")
    seed = sbr.role_seed("mother", role)
    old = hashlib.sha1(json.dumps([role["voice"], prompt, text, seed, None], ensure_ascii=False)
                       .encode("utf-8")).hexdigest()[:12]
    assert (d / "takes" / f"mother-1-{old}.wav").exists()
    assert all(c["model"] is None for c in tts.calls)                    # V1: the baseline model, as before


def test_v2_narrator_uses_the_profile_model_and_characters_keep_v1(v2book, monkeypatch):
    d, tts = v2book
    write_cast(d, {k: v for k, v in npf.apply_to_cast(CAST, PROFILE, "en_master", allow_candidate=True).items()
                   if k != "identity_check"})
    sbr.voice_book(None, d)
    narr = [c for c in tts.calls if c["voice"] == "Puck"]
    others = [c for c in tts.calls if c["voice"] != "Puck"]
    assert narr and all(c["model"] == PROFILE["model"] and c["style"] == PROMPT for c in narr)
    assert others and all(c["model"] is None for c in others)
    nar_files = [f.name for f in (d / "takes").glob("narrator-*.wav")]
    role = json.loads((d / "cast.json").read_text(encoding="utf-8"))["roles"]["narrator"]
    k = npf.cache_key(PROFILE["model"], "Puck", PROMPT, narr[0]["text"], narr[0]["seed"], None,
                      PROFILE["version"])
    assert f"narrator-1-{k}.wav" in nar_files and role["style"] == PROMPT


# ---------- identity: selective regeneration ----------

def identity_by_call(scores):
    """judge_pcm answering the given scores for successive narrator takes (threshold 0.8)."""
    it = iter(scores)

    def judge(pcm, rate, ref, words=None):
        s = next(it)
        return {"score": s, "window_min": s, "ok": s >= 0.8, "reliable": True, "seconds": 1.0, "f0_hz": 150,
                "rms_db": -20.0, "rate_wps": 2.0, "drift_pages": [], "windows": []}
    return judge


def v2_with_identity(d, monkeypatch, scores, tries=2):
    cast = npf.apply_to_cast(CAST, PROFILE, "en_master", allow_candidate=True)
    cast["max_paid_tries"] = tries
    write_cast(d, cast)
    monkeypatch.setattr(sid, "judge_pcm", identity_by_call(scores))
    monkeypatch.setattr(sid.Reference, "load", classmethod(lambda cls, p: sid.Reference(np.ones(192), 0.8, 0.75)))


def test_a_narrator_take_failing_identity_is_recorded_again_alone(v2book, monkeypatch):
    d, tts = v2book
    v2_with_identity(d, monkeypatch, [0.70, 0.86])
    summary = sbr.voice_book(None, d)
    narr = [c for c in tts.calls if c["voice"] == "Puck"]
    assert len(narr) == 2 and narr[0]["seed"] != narr[1]["seed"] and narr[0]["text"] == narr[1]["text"]
    assert len([c for c in tts.calls if c["voice"] == "Achernar"]) == 1   # other takes are not redone
    takes = json.loads((d / "takes" / "takes.json").read_text(encoding="utf-8"))
    t = next(t for t in takes if t["take"] == "narrator-1")
    assert t["identity"]["score"] == 0.86 and not t["problems"] and not summary["check"]


def test_an_unresolved_identity_failure_keeps_the_best_and_is_flagged_within_the_cap(v2book, monkeypatch):
    d, tts = v2book
    v2_with_identity(d, monkeypatch, [0.70, 0.76, 0.99], tries=2)
    summary = sbr.voice_book(None, d)
    assert len([c for c in tts.calls if c["voice"] == "Puck"]) == 2      # never more than max_paid_tries
    t = next(t for t in summary["check"] if t["take"] == "narrator-1")
    assert t["identity"]["score"] == 0.76 and any("FLAGGED" in p for p in t["problems"])


def test_takes_respect_the_profiles_size_and_never_split_a_line():
    lines = [sbr.Line(1, i, i + 1, "narrator", [{"txt": "كلمة " * 30}]) for i in range(10)]
    takes = sbr.split_into_takes(lines, 400)
    assert sum(len(t) for t in takes) == 10 and all(sum(len(ln.text) + 2 for ln in t) <= 400 for t in takes)
    assert [ln for t in takes for ln in t] == lines


# ---------- speaker identity ----------

def test_the_threshold_comes_from_measured_scores():
    sep = sid.calibrate([0.86, 0.9, 0.92], [0.3, 0.5, 0.74])
    assert sep["separated"] and sep["threshold"] == pytest.approx(0.80) and sep["frr"] == sep["far"] == 0
    over = sid.calibrate([0.6, 0.8, 0.9, 0.95], [0.3, 0.5, 0.7, 0.85])
    assert not over["separated"] and abs(over["frr"] - over["far"]) <= 0.25


def test_short_audio_is_measured_but_never_judged_on_its_embedding():
    j = sid.judge(np.zeros(int(sid.RATE * 2), np.float32), sid.Reference(np.ones(192) / np.sqrt(192), 0.8, 0.75))
    assert j["reliable"] is False and j["ok"] is True and j["score"] is None


def test_a_drifting_window_fails_the_take_and_names_its_pages(monkeypatch):
    good = np.ones(192) / np.sqrt(192)
    bad = np.r_[np.ones(96), -np.ones(96)] / np.sqrt(192)
    monkeypatch.setattr(sid, "embed", lambda x: good)
    monkeypatch.setattr(sid, "windows", lambda x: [(0.0, good), (6.0, bad), (12.0, good)])
    monkeypatch.setattr(sid, "f0_hz", lambda x: 150.0)
    take = {"x": np.zeros(sid.RATE * 30, np.float32), "words": 60, "pages": {4, 5, 6},
            "spans": [(0.0, 8.0, 4), (8.0, 16.0, 5), (16.0, 30.0, 6)]}
    j = sid.judge_take(take, sid.Reference(good, 0.8, 0.75))
    assert j["score"] == pytest.approx(1.0) and j["ok"] is False and j["drift_pages"] == [4, 5, 6]


# ---------- money and model ----------

def test_spend_is_priced_by_the_records_own_model_and_date():
    import audiobook.run_audiobook as ra
    r = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert ra.tts_usd({**r, "model": "gemini-3.1-flash-tts-preview", "at": "2026-12-12"}) == pytest.approx(21.0)
    assert ra.tts_usd({**r, "model": "gemini-3.8-flash-tts", "at": "2026-12-12T10:00"}) == pytest.approx(9.5)
    assert ra.tts_usd({**r, "model": "gemini-3.8-flash-tts", "at": "2027-01-02"}) == pytest.approx(19.0)
    assert ra.tts_usd({**r, "model": "unknown-tts", "at": "2026-12-12"}) == pytest.approx(21.0)  # never under


def test_the_budget_stops_a_request_before_it_is_sent():
    b = sbr.Budget(limit_usd=0.02, usd_per_char=0.00002)
    b.before_request(500)
    with pytest.raises(sbr.BudgetExceeded):
        b.before_request(600)


def test_a_candidate_model_never_falls_back_silently(monkeypatch):
    monkeypatch.setattr(tts_gemini.ratelimit, "acquire", lambda *a: None)
    monkeypatch.setattr(tts_gemini.usage, "record", lambda *a, **k: None)
    part = SimpleNamespace(inline_data=SimpleNamespace(data=b"\0\0" * 2400))
    reply = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))], usage_metadata=None,
                            model_version="gemini-3.1-flash-tts-preview")
    client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_: reply))
    with pytest.raises(tts_gemini.ModelMismatch):
        tts_gemini.synthesize(client, "نص", "Puck", model="gemini-3.8-flash-tts")
    assert tts_gemini.synthesize(client, "نص", "Puck")[0]                 # V1 call: unchanged behaviour


# ---------- HTML playback ----------

def test_the_html_check_decodes_exactly_what_the_reader_plays(tmp_path):
    av = pytest.importorskip("av")
    from audiobook import verify_html
    t = np.arange(SR) / SR
    pcm = (0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp3") as out:
        st = out.add_stream("libmp3lame", rate=SR)
        st.layout = "mono"
        frame = av.AudioFrame.from_ndarray(pcm[None], format="s16", layout="mono")
        frame.sample_rate = SR
        for f in av.AudioResampler(format="s16p", layout="mono", rate=SR).resample(frame):
            for p in st.encode(f):
                out.mux(p)
        for p in st.encode(None):
            out.mux(p)
    uri = "data:audio/mpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    html = tmp_path / "b.html"
    html.write_text("<script>\nconst P=" + json.dumps([{"page": 1, "audio": uri, "dur": 1000, "tokens": []}])
                    + ";\n</script>", encoding="utf-8")
    pages = verify_html.load_pages(html)
    x = verify_html.decode(pages[0]["audio"])
    assert abs(len(x) / verify_html.RATE - 1.0) < 0.1 and np.abs(x).max() > 3000


def test_selective_v2_reuses_every_v1_take_and_redoes_only_the_named_pages(v2book):
    d, tts = v2book
    write_cast(d, CAST)
    sbr.voice_book(None, d)                                              # the V1 book
    v1_calls = len(tts.calls)
    cast = {k: v for k, v in npf.apply_to_cast(CAST, PROFILE, pages=[8]).items() if k != "identity_check"}
    write_cast(d, cast)
    sbr.voice_book(None, d)
    new = tts.calls[v1_calls:]
    assert new and all(c["voice"] == "Puck" and c["model"] == PROFILE["model"] and c["style"] == PROMPT
                       for c in new)                                     # V1 takes all came from the cache
    rec = json.loads((d / "p008.json").read_text(encoding="utf-8"))
    takes = {c["take"] for c in rec["voice_check"] if c["role"] == "narrator"}
    assert takes == {"narrator-v2-1"}
    rec7 = json.loads((d / "p007.json").read_text(encoding="utf-8"))
    assert all(not c["take"].startswith("narrator-v2") for c in rec7["voice_check"])


def test_a_books_run_cap_counts_only_its_own_spend(tmp_path, monkeypatch):
    # two books recorded side by side (2026-12-12): each run's cap is measured on its own usage.jsonl
    import audiobook.run_audiobook as ra
    monkeypatch.setattr(ra, "OUT_ROOT", tmp_path)
    (tmp_path / "spend_ledger.json").write_text(json.dumps(
        {"cap_usd": 10.0, "started_at": "2000-01-01T00:00:00+00:00", "runs": []}), encoding="utf-8")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    bud = ra.ledger_budget(1.0, 0.0, None, run_cap_usd=0.30, book=a)

    def spend(book, out_tokens):  # $20 per 1M audio tokens
        with (book / "usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"operation": "tts", "at": ra.now(), "model": "gemini-3.1-flash-tts-preview",
                                "input_tokens": 0, "output_tokens": out_tokens}) + "\n")
    spend(b, 20000)              # the OTHER book spends $0.40
    bud.before_request(10)       # book a has spent nothing: goes on
    spend(a, 16000)              # book a spends $0.32
    with pytest.raises(sbr.BudgetExceeded):
        bud.before_request(10)


def test_a_books_ledger_note_logs_only_its_own_spend(tmp_path, monkeypatch):
    # 2026-12-12: الذكاء logged "this run $0.0961" = its own $0.0261 + الأمانة's $0.07 recorded at the same time
    import audiobook.run_audiobook as ra
    monkeypatch.setattr(ra, "OUT_ROOT", tmp_path)
    (tmp_path / "spend_ledger.json").write_text(json.dumps(
        {"cap_usd": 10.0, "started_at": "2000-01-01T00:00:00+00:00", "runs": []}), encoding="utf-8")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()

    def spend(book, out_tokens):  # $20 per 1M audio tokens
        with (book / "usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"operation": "tts", "at": ra.now(), "model": "gemini-3.1-flash-tts-preview",
                                "input_tokens": 0, "output_tokens": out_tokens}) + "\n")
    spend(a, 5000)                       # book a spent $0.10 in an EARLIER run
    time.sleep(1.1)                      # timestamps have 1-second steps: that run is before this one starts
    before, started = ra.ledger_spent(), ra.now()
    spend(a, 1000)                       # this run of book a: $0.02
    spend(b, 3500)                       # book b, recording at the same time: $0.07
    total = ra.ledger_note("voice", "a", before, book=a, since=started)
    assert total["run_usd"] == pytest.approx(0.02) and total["run_requests"] == 1
    assert total["usd"] == pytest.approx(0.19)  # the ledger total still counts every book
    run = json.loads((tmp_path / "spend_ledger.json").read_text(encoding="utf-8"))["runs"][-1]
    assert run["usd"] == pytest.approx(0.02) and run["total_usd"] == pytest.approx(0.19)
    # without a book: the old whole-ledger difference (both books)
    assert ra.ledger_note("x", "a", before)["run_usd"] == pytest.approx(0.09)
