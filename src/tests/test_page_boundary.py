"""Page boundaries checked on the page AUDIO (regression: «التسامح» p23, the last word «اليوم» ended 60 ms
before the end of the page and was lost at the automatic page turn)."""
import numpy as np

from pipeline import page_boundary as pb

SR = 24000
P23 = "«أوهْ لَقَدْ فَاتتَنَا الحافلة مَرَّةً أُخْرَىَ اليوَمَ»."
P24 = "صَرَخَ «نَبِيلُ» بِغَضَبٍ: «إِنَّهُ خَطَؤُكَ»"


def speech(ms):
    t = np.arange(int(SR * ms / 1000)) / SR
    return (0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16)


def silence(ms):
    return np.zeros(int(SR * ms / 1000), np.int16)


def record(text, word_ms=300, lead=0):
    toks, at = [], lead
    for w in text.split():
        toks.append({"txt": w, "t": [at, at + word_ms]})
        at += word_ms
    return {"tokens": toks, "whisper_words": [{"text": t["txt"], "b": t["t"][0], "e": t["t"][1]} for t in toks]}


def heard(words):
    """A fake Whisper that hears `words` (the test decides what the audio really says)."""
    return lambda x, rate: [(w, 0, 0) for w in words]


def test_p23_last_word_against_the_end_of_the_audio_is_reported():
    rec = record(P23, lead=60)
    x = np.concatenate([silence(60), speech(300 * 7), silence(60)])  # 60 ms after «اليوم», as on p23
    probs = pb.check_page(x, SR, rec, [], pb.spoken_words(record(P24)["tokens"]), heard(P23.split()))
    assert any("after the last word" in p for p in probs)


def test_margins_fix_it_and_move_the_times_with_the_audio():
    rec = record(P23, lead=20)
    x = np.concatenate([silence(20), speech(300 * 7), silence(60)])
    before = [list(t["t"]) for t in rec["tokens"]]
    pcm = pb.ensure_margins(rec, x.tobytes(), SR)
    y = np.frombuffer(pcm, np.int16)
    lead, tail = pb.edges_ms(y, SR)
    assert lead >= pb.LEAD_MS and tail >= pb.TAIL_MS
    shift = rec["tokens"][0]["t"][0] - before[0][0]
    assert shift == pb.LEAD_MS - 20
    assert all(t["t"] == [a + shift, b + shift] for t, (a, b) in zip(rec["tokens"], before))
    assert rec["duration_ms"] == len(y) * 1000 // SR
    assert rec["tokens"][-1]["t"][1] <= rec["duration_ms"] - pb.MIN_TAIL_MS
    assert pb.check_page(y, SR, rec, [], [], heard(P23.split())) == []
    assert pb.ensure_margins(rec, pcm, SR) == pcm  # already right: unchanged


def test_last_word_heard_on_the_next_page_is_reported():
    p24 = record(P24, lead=200)
    x = np.concatenate([silence(200), speech(300 * 6), silence(800)])
    # the next page's audio starts with the previous page's last word
    probs = pb.check_page(x, SR, p24, pb.spoken_words(record(P23)["tokens"]), [],
                          heard(["اليوم"] + P24.split()))
    assert any("previous page's last word" in p for p in probs)


def test_a_page_that_says_the_next_pages_first_word_is_reported():
    rec = record(P23, lead=200)
    x = np.concatenate([silence(200), speech(300 * 8), silence(800)])
    probs = pb.check_page(x, SR, rec, [], pb.spoken_words(record(P24)["tokens"]),
                          heard(P23.split() + ["صرخ"]))
    assert any("next page's first word" in p for p in probs)


def test_a_page_missing_its_last_word_is_reported():
    rec = record(P23, lead=200)
    x = np.concatenate([silence(200), speech(300 * 6), silence(800)])
    probs = pb.check_page(x, SR, rec, [], [], heard(P23.split()[:-2]))
    assert any("ends with" in p for p in probs)


def test_numbers_read_as_words_match_their_digits():
    rec = record("نَقْضُ العَهْدِ 22 - 24", lead=200)
    x = np.concatenate([silence(200), speech(300 * 4), silence(800)])
    assert pb.check_page(x, SR, rec, [], [], heard(["نقض", "العهد", "إثنان", "وعشرين", "إلى", "أربعة", "وعشرين"])) == []


def test_whisper_merging_or_misspelling_edge_words_is_not_a_problem():
    """Real cases: p25 heard «أتلولدان للعمراضي» for «أتى الولدان للعم», p17 heard «تحيق» for «تحب»."""
    p25 = record("أَتَىَ الوَلَدَانِ للعَمِّ «رَاضِي» حَيْثُ", lead=200)
    x = np.concatenate([silence(200), speech(300 * 5), silence(800)])
    assert pb.check_page(x, SR, p25, [], [], heard(["أتلولدان", "للعمراضي", "حيث"])) == []
    p17 = record("العِبْرَةُ: دَائِمًا سَامِحْ مَنْ تُحِبُّ.", lead=200)
    x = np.concatenate([silence(200), speech(300 * 5), silence(800)])
    assert pb.check_page(x, SR, p17, [], [], heard(["العبرة", "دائما", "سامح", "من", "تحيق"])) == []


def test_a_first_word_heard_split_is_not_taken_for_the_previous_page():
    # الغيرة p6 (2026-12-13): «انْحَنَىَ الأَبُّ «حَمْدِي»» heard «إن حن الأبو حمدي»; p5 ends «أَنَا أكْرَهُهَا»
    import numpy as np
    from pipeline import page_boundary as pb
    rate = 24000
    x = np.zeros(rate * 6, np.int16)
    x[rate // 2: rate * 5] = 8000
    rec = {"tokens": [{"txt": w, "t": [600 + 300 * i, 800 + 300 * i]}
                      for i, w in enumerate("انْحَنَىَ الأَبُّ «حَمْدِي» عَلَىَ رُكْبَتِيْهِ".split())]}
    heard = lambda seg, r: [(w, 0, 0) for w in "إن حن الأبو حمدي على رقبتي".split()]  # noqa: E731
    probs = pb.check_page(x, rate, rec, ["أَنَا", "أكْرَهُهَا»."], [], transcribe=heard)
    assert not any("previous page" in p for p in probs), probs


def test_a_page_ending_on_a_sound_written_with_dots_is_not_flagged():
    # الشجاعة p5 (2026-12-13): the boy's last word is a sound, «طِشْشْ....ش...بَبْ..حْ»; Whisper writes nothing for it
    import numpy as np
    from pipeline import page_boundary as pb
    rate = 24000
    x = np.zeros(rate * 6, np.int16)
    x[rate // 2: rate * 5] = 8000
    rec = {"tokens": [{"txt": w, "t": [600 + 300 * i, 800 + 300 * i]}
                      for i, w in enumerate("صَرَخَ «مَرْوَانُ»، طِشْشْ....ش...بَبْ..حْ».".split())]}
    rec["tokens"][-1]["say"] = "طِشْشْ... ش... بَبْ... حْ!»."  # spoken with the dots spaced out
    for end in ([], ["صرخ", "مروان"], ["تش..ش..بم.."], ["ش", "بب"]):
        said = iter([["صرخ", "مروان"], end])  # the start of the page, then its end
        heard = lambda seg, r, said=said: [(w, 0, 0) for w in next(said)]  # noqa: E731
        assert not any("ends with" in p for p in pb.check_page(x, rate, rec, [], [], transcribe=heard))
    # a page that ends on an ordinary word still has to be heard ending on it
    rec["tokens"] = rec["tokens"][:2]
    said = iter([["صرخ"], ["صرخ"]])
    heard = lambda seg, r: [(w, 0, 0) for w in next(said)]  # noqa: E731
    assert any("ends with" in p for p in pb.check_page(x, rate, rec, [], [], transcribe=heard))
