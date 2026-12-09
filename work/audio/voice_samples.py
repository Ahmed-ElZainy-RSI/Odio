"""Short samples of candidate voices for a role, to choose by ear. Writes work/audio/samples/*.wav + index.html.

    python work/audio/voice_samples.py
"""
import html
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_cast  # noqa: E402
from run_books import run_speak_cast  # noqa: E402,F401  (v1beta patch)
from pipeline.tts_gemini import SAMPLE_RATE, synthesize  # noqa: E402

GUARD = ("Pronounce the diacritics exactly as written. Speak only the text after the word Text, "
         "word for word, and do not speak these instructions.\n\nText:\n")
MOTHER_STYLE = ("You are a warm, loving Arab mother in her thirties talking to her child in a children's "
                "story. Soft, tender, caring, a little slower, clearly a woman's voice. " + GUARD)
BOY_STYLE = ("You are a real eight-year-old Arab boy, not an adult imitating a child. Speak with a "
             "small, high, light child's voice, quick and natural, a little breathless and excited, "
             "the way a young boy really talks. " + GUARD)

MOTHER_TEXT = "لَا تَقْلَقْ يَا بُنَيَّ، سَأُسَاعِدُكَ، لَكِنْ عَلَيْكَ أَنْ تُحَاوِلَ وَحْدَكَ أَوَّلًا."
BOY_TEXT = "أُمِّي هَلَّا سَاعَدْتِنِي لَوْ سَمَحْتِ بِالْفُرُوضِ الْمَنْزِلِيَّةِ؟ أُرِيدُ أَنْ أُنْهِيَهَا الْآنَ!"

CANDIDATES = {
    "mother": (MOTHER_STYLE, MOTHER_TEXT, ["Sulafat", "Achernar", "Gacrux", "Despina", "Aoede", "Erinome"]),
    "boy": (BOY_STYLE, BOY_TEXT, ["Zephyr", "Leda", "Achird", "Sadachbia", "Puck", "Callirrhoe"]),
}

out = Path(__file__).resolve().parent / "samples"
out.mkdir(exist_ok=True)
client = auto_cast.client_v1beta()
rows = []
for role, (style, text, voices) in CANDIDATES.items():
    for v in voices:
        f = out / f"{role}_{v}.wav"
        if not f.exists():
            pcm, _ = synthesize(client, text, v, style)
            with wave.open(str(f), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(SAMPLE_RATE); w.writeframes(pcm)
        print(f.name, flush=True)
        rows.append((role, v, f.name))
items = "".join(f"<tr><td>{'الأم' if r == 'mother' else 'الولد'}</td><td><b>{html.escape(v)}</b>"
                f"{' (الحالي)' if v in ('Sulafat', 'Zephyr') and r in ('mother', 'boy') and (r, v) in (('mother', 'Sulafat'), ('boy', 'Zephyr')) else ''}"
                f"</td><td><audio controls src='{n}'></audio></td></tr>" for r, v, n in rows)
narr = "<tr><td>الراوي</td><td><b>Puck</b> (للمقارنة)</td><td>اسمعه في reader.html</td></tr>"
(out / "index.html").write_text(
    "<!doctype html><meta charset=utf-8><title>عينات الأصوات</title>"
    "<body dir=rtl style='font:18px system-ui;padding:24px'><h2>عينات الأصوات: الأم والولد</h2>"
    f"<table cellpadding=8>{narr}{items}</table>", encoding="utf-8")
print(out / "index.html")
