"""Narrator line fixes (2026-12-13): where a too-high line is split, and the run's order of steps. Nothing paid."""
import importlib
import json

vb = importlib.import_module("audiobook.voice_books")


def toks(text):
    return [{"txt": w} for w in text.split()]


def test_cuts_at_sentence_ends_as_on_alshajaa_p5():
    t = toks("فَجْأَةً سَمِعَا صَوْتًا غَيْرَ طَبِيعِي. أَحَدُهُمْ يَبْكِي مِنَ الأَلَمَ . صَرَخَ «مَرْوَانُ»،")
    assert vb.sentence_cuts(t) == [5, 10]


def test_cuts_after_the_moral_heading():
    assert vb.sentence_cuts(toks("العِبْرَةُ: قَوْلُ الحَقِيقَةِ يَجْعَلُكَ أكْثَرَ شَجَاعَة.")) == [1]


def test_one_sentence_is_not_cut():
    assert vb.sentence_cuts(toks("صَرَخُوا بُكَاءً مِنَ الأَلَمِ.")) == []


def test_run_sets_pitch_fixes_narrator_then_copies(monkeypatch, tmp_path):
    book = tmp_path / "ك" / "book"
    book.mkdir(parents=True)
    (book / "cast.json").write_text("{}", encoding="utf-8")
    (book / "html_verify.json").write_text('{"problems": []}', encoding="utf-8")
    calls = []
    monkeypatch.setattr(vb, "VOICE", tmp_path)
    monkeypatch.setattr(vb, "revoice_if_needed", lambda n: False)
    monkeypatch.setattr(vb, "record", lambda n, b: calls.append("record") or 0)
    monkeypatch.setattr(vb, "finish", lambda n: calls.append("finish") or 0)
    monkeypatch.setattr(vb, "fix_narrator", lambda n: calls.append("fix") or [])
    monkeypatch.setattr(vb, "to_new_dir", lambda n: calls.append("copy"))
    import build_library
    monkeypatch.setattr(build_library, "main", lambda: None)
    monkeypatch.setattr(build_library, "share", lambda books: None)
    monkeypatch.setattr(build_library, "order", lambda: [])
    assert vb.run("ك", 0.3) == 0
    assert calls == ["record", "finish", "fix", "copy"]
    assert json.loads((book / "cast.json").read_text(encoding="utf-8"))["narrator_pitch_hz"] == vb.NARRATOR_HZ


def test_a_stopped_finish_copies_nothing(monkeypatch, tmp_path):
    book = tmp_path / "ك" / "book"
    book.mkdir(parents=True)
    (book / "cast.json").write_text("{}", encoding="utf-8")
    copied = []
    monkeypatch.setattr(vb, "VOICE", tmp_path)
    monkeypatch.setattr(vb, "revoice_if_needed", lambda n: False)
    monkeypatch.setattr(vb, "record", lambda n, b: 0)

    def stop(n):
        raise SystemExit("page boundary")
    monkeypatch.setattr(vb, "finish", stop)
    monkeypatch.setattr(vb, "to_new_dir", lambda n: copied.append(n))
    assert vb.run("ك", 0.3) == 1
    assert copied == []


def test_the_pipeline_run_does_not_copy_before_approval(monkeypatch, tmp_path):
    book = tmp_path / "ك" / "book"
    book.mkdir(parents=True)
    (book / "cast.json").write_text("{}", encoding="utf-8")
    (book / "html_verify.json").write_text('{"problems": []}', encoding="utf-8")
    copied = []
    monkeypatch.setattr(vb, "VOICE", tmp_path)
    monkeypatch.setattr(vb, "revoice_if_needed", lambda n: False)
    monkeypatch.setattr(vb, "record", lambda n, b: 0)
    monkeypatch.setattr(vb, "finish", lambda n: 0)
    monkeypatch.setattr(vb, "fix_narrator", lambda n: [])
    monkeypatch.setattr(vb, "to_new_dir", lambda n: copied.append(n))
    import build_library
    monkeypatch.setattr(build_library, "main", lambda: None)
    monkeypatch.setattr(build_library, "share", lambda books: None)
    monkeypatch.setattr(build_library, "order", lambda: [])
    assert vb.run("ك", 0.3, copy=False) == 0 and copied == []
