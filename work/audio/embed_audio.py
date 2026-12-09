"""Put each page's audio inside reader.html itself (MP3, base64), so the one file works alone
(sent by mail / Drive, no audio\\ folder needed). Free: local encoding only.

    python work/audio/embed_audio.py "result/دار الريادة/الأمانة" [...]

The original reader.html is kept once as work/audio/reader_backup/<book>/reader.html.
Run again after any build_reader rebuild (the rebuild puts back the audio/pNNN.wav links).
"""
import base64
import io
import re
import shutil
import sys
from pathlib import Path

import av

HERE = Path(__file__).resolve().parent
BITRATE = 64_000


def to_mp3(wav: Path) -> bytes:
    out = io.BytesIO()
    with av.open(str(wav)) as src, av.open(out, "w", format="mp3") as dst:
        st = dst.add_stream("libmp3lame", rate=24000)
        st.bit_rate = BITRATE
        st.layout = "mono"
        res = av.AudioResampler(format="s16p", layout="mono", rate=24000)
        for frame in src.decode(audio=0):
            for f in res.resample(frame):
                for pkt in st.encode(f):
                    dst.mux(pkt)
        for f in res.resample(None):
            for pkt in st.encode(f):
                dst.mux(pkt)
        for pkt in st.encode(None):
            dst.mux(pkt)
    return out.getvalue()


def embed(book: Path) -> None:
    reader = book / "reader.html"
    backup = HERE / "reader_backup" / book.name / "reader.html"
    if not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(reader, backup)
    html = reader.read_text(encoding="utf-8")
    n = 0

    def repl(m: re.Match) -> str:
        nonlocal n
        n += 1
        data = base64.b64encode(to_mp3(book / m.group(1))).decode()
        return f'"audio":"data:audio/mpeg;base64,{data}"'

    html = re.sub(r'"audio":"(audio/p\d+\.wav)"', repl, html)
    reader.write_text(html, encoding="utf-8")
    print(f"{book.name}: {n} pages embedded, reader.html = {reader.stat().st_size / 1e6:.1f} MB", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    for arg in sys.argv[1:]:
        embed(Path(arg).resolve())
