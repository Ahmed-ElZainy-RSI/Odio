"""The dashboard as the user asked for it (2026-12-12): the book library only, with the books recorded with the
narrator the user chose (result/audiobook_v1/voice/<book>/book). Local, free. Every number is read from files.

    python tools/audiobook/build_library.py

Writes dashboard/rsi-audiobook-dashboard.html (the earlier full dashboard is kept once as
dashboard/rsi-audiobook-dashboard_full_2026-12-12.html) and dashboard/library_data.json.
"""
from __future__ import annotations

import html as H
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(Path(__file__).resolve().parent)]
import build_dashboard as bd  # noqa: E402

VOICE = REPO / "result" / "audiobook_v1" / "voice"
FIRST = ["الأمانة", "الثقة", "التسامح", "الذكاء"]


def order() -> list[str]:
    """The four books first, then every other book made with voice_books.py, by name."""
    more = sorted(p.name for p in VOICE.iterdir() if p.is_dir() and p.name not in FIRST) if VOICE.exists() else []
    return FIRST + more
GOLDEN = REPO / "result" / "دار الريادة" / "الأمانة"  # the reference book: shown as it is, never re-recorded
NARRATOR_TAKES = 5  # fallback when a book's cast cannot be read


def narrator_takes(d: Path) -> int:
    """How many narrator takes this book will have (its cast + the profile's take size)."""
    try:
        from pipeline import speak_by_role as sbr
        cast = json.loads((d / "cast.json").read_text(encoding="utf-8"))
        _, by = sbr.plan(d, cast)
        return len(sbr.split_into_takes(by.get(sbr.NARRATOR, []), cast.get("narrator_take_max_chars"))) or NARRATOR_TAKES
    except Exception:  # noqa: BLE001  a book being copied: the page still builds
        return NARRATOR_TAKES


def since(d: Path) -> str:
    """When this narrator version of the book started (voice_books.revoice_if_needed); '' = from the start."""
    return (bd.jload(d / "revoice.json", {}) or {}).get("at", "")


def spent(d: Path) -> float | None:
    """What this version of the book has cost so far (records after `since`)."""
    if not (d / "usage.jsonl").exists():
        return None
    from run_audiobook import tts_usd
    t0 = since(d)
    return round(sum(tts_usd(r) for r in bd.usage(d / "usage.jsonl")
                     if r.get("operation") == "tts" and r.get("at", "") >= t0), 4)


def progress(title: str) -> dict:
    """A book still being made: what is done so far, read from its own files."""
    d = VOICE / title / "book"
    n = 0
    t0 = since(d)
    for f in [d / "usage.jsonl"] if (d / "usage.jsonl").exists() else []:
        n = sum(1 for r in bd.usage(f) if r.get("operation") == "tts" and r.get("output_tokens")
                and r.get("at", "") >= t0)
    recs = bd.records(d) if d.exists() else []
    total = narrator_takes(d) if d.exists() else NARRATOR_TAKES
    st = (bd.jload(d / "record_state.json", {}) or {}).get("state")
    asked = (d / "usage.jsonl").exists() and any(r.get("operation") == "tts" and r.get("at", "") >= t0
                                                 for r in bd.usage(d / "usage.jsonl"))
    stage = ("متوقف مؤقتًا · هيكمّل" if st == "stopped" else
             "جاري الفحص النهائي" if st == "recorded" or n >= total else
             "جاري تسجيل الراوي" if st == "recording" or n or asked else "في الانتظار")
    return {"title": title, "pending": True, "stage": stage, "takes_done": min(n, total), "takes_total": total,
            "pages": len(recs), "words": sum(len(r.get("tokens") or []) for r in recs),
            "cover": bd.rel(d / "pages" / "p001.jpg") if (d / "pages" / "p001.jpg").exists() else None,
            "cost": {"usd": spent(d)} if spent(d) is not None else None}


def book(title: str) -> dict:
    if title == "الأمانة" and not (VOICE / title).exists():
        d, html = GOLDEN, GOLDEN / "reader.html"
    else:
        d = VOICE / title / "book"
        html = d / f"{title}.html"
    if not html.exists():
        return progress(title)
    recs = bd.records(d)
    cast = bd.jload(d / "cast.json", {}) or {}
    roles = sorted({r for lines in (cast.get("lines") or {}).values() for *_, r in lines} | {"narrator"})
    ver = bd.verify_of(d)
    np_ = cast.get("narrator_profile") or {}
    return {"title": title, "pages": len(recs), "words": sum(len(r.get("tokens") or []) for r in recs),
            "audio_s": round(sum((r.get("duration_ms") or 0) for r in recs) / 1000, 1),
            "voices": len({cast["roles"][r]["voice"] for r in roles if r in cast.get("roles", {})}),
            "narrator": f"{cast['roles']['narrator']['voice']} · {np_.get('version') or 'الأصل'}",
            "note": "الكتاب المرجعي كما هو (لم يُعد تسجيله)" if d == GOLDEN else "اتسجل بالراوي الجديد",
            "verify": ver, "cost": {"usd": spent(d)} if d != GOLDEN and spent(d) is not None else None,
            "updated": bd.newest(d), "html": bd.rel(html),
            "cover": bd.rel(d / "pages" / "p001.jpg") if (d / "pages" / "p001.jpg").exists() else None}


def pending_card(b: dict) -> str:
    t = H.escape(b["title"])
    pct = round(100 * b["takes_done"] / b["takes_total"])
    cost = f"${b['cost']['usd']:.3f}" if b.get("cost") else "—"
    return f"""<article class="book wait">
  <div class="cover">{f'<img loading="lazy" src="{b["cover"]}" alt="غلاف {t}">' if b['cover'] else ''}<span class="tag">⏳ {b['stage']}</span></div>
  <div class="body">
    <h3>{t}</h3>
    <div class="row"><span>أجزاء الراوي المسجلة</span><span class="ltr">{b['takes_done']} / {b['takes_total']}</span></div>
    <div class="bar"><i style="width:{pct}%"></i></div>
    <div class="row"><span>المصروف حتى الآن</span><span class="ltr">{cost}</span></div>
    <span class="btn off">{'بيتجهز' if b['stage'] == 'جاري الفحص النهائي' else 'لسه بيتسجل'}</span>
  </div>
</article>"""


def card(b: dict) -> str:
    if b.get("pending"):
        return pending_card(b)
    cost = f"${b['cost']['usd']:.3f}" if b.get("cost") else "—"
    t = H.escape(b["title"])
    return f"""<article class="book">
  <a class="cover" href="{b['html']}" target="_blank" rel="noopener">{f'<img loading="lazy" src="{b["cover"]}" alt="غلاف {t}">' if b['cover'] else ''}</a>
  <div class="body">
    <h3>{t} <span class="ok">✓ جاهز</span></h3>
    <div class="row"><span>الراوي</span><span class="ltr">{H.escape(b['narrator'])}</span></div>
    <div class="row"><span>تكلفة التسجيل</span><span class="ltr">{cost}</span></div>
    <div class="row"><span>آخر تحديث</span><span class="ltr">{(b['updated'] or '')[:10]}</span></div>
    <a class="btn" href="{b['html']}" target="_blank" rel="noopener">▶ افتح الكتاب التفاعلي</a>
  </div>
</article>"""


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    books = [book(t) for t in order()]
    out = bd.OUT
    out.mkdir(exist_ok=True)
    full = out / "rsi-audiobook-dashboard.html"
    keep = out / "rsi-audiobook-dashboard_full_2026-12-12.html"
    if full.exists() and not keep.exists():
        shutil.copy2(full, keep)
    (out / "library_data.json").write_text(json.dumps(books, ensure_ascii=False, indent=1), encoding="utf-8")
    full.write_text(page_html(books, live=True), encoding="utf-8")
    print(f"wrote {full} ({len(books)} books)")
    if "--share" in sys.argv:
        share(books)
    return 0


def page_html(books: list[dict], live: bool) -> str:
    """live: the dashboard on this machine (progress cards, refresh every minute). Not live: the copy that is
    sent to someone else (ready books only, nothing that points to this machine)."""
    mins = sum(b.get("audio_s", 0) for b in books) / 60
    ready = sum(not b.get("pending") for b in books)
    sub = (f"{ready} من {len(books)} كتب جاهزة · {mins:.1f} دقيقة صوت · الصفحة بتتحدث كل دقيقة" if live else
           f"{len(books)} كتب صوتية · {mins:.1f} دقيقة صوت · اضغط على أي كتاب لتسمعه")
    cards = "".join(card(b) if live else share_card(b) for b in books)
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>RSI | مكتبة الكتب</title>
{'<meta http-equiv="refresh" content="60">' if live else ''}
<link href="https://fonts.googleapis.com/css2?family=Alexandria:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{{--mark:#BF0031;--ink:#1d1d27;--mute:#6b6b78;--rule:#e3e3e9;--panel:#f6f6f8}}
*{{box-sizing:border-box}}
body{{margin:0;font:400 16px/1.7 Alexandria,"Segoe UI",Tahoma,Arial,sans-serif;color:var(--ink);background:#fff}}
.hero{{background:radial-gradient(ellipse at 75% -10%,#2a2c4a 0,transparent 60%),linear-gradient(#0b0c16,#171829);color:#fff;padding:28px max(4vw,16px) 40px}}
.hero .in,.wrap{{max-width:1200px;margin:0 auto}}
.logo{{width:200px;height:auto;display:block;margin-bottom:28px}}
h1{{font-size:clamp(28px,4vw,44px);margin:0 0 6px;font-weight:700}}
.hero p{{margin:0;color:#c3c5d6}}
.wrap{{padding:32px max(4vw,16px) 48px}}
.lib{{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:20px}}
.book{{border:1px solid var(--rule);border-radius:16px;overflow:hidden;display:flex;flex-direction:column;box-shadow:0 1px 2px #10111c0d,0 8px 24px -12px #10111c26;transition:transform .25s}}
.book:hover{{transform:translateY(-3px)}}
.cover{{display:block;aspect-ratio:4/3;background:#eef0f4;overflow:hidden}}
.cover img{{width:100%;height:100%;object-fit:cover;object-position:top;display:block}}
.body{{padding:14px 16px 16px;display:flex;flex-direction:column;gap:9px;flex:1}}
h3{{font-size:22px;margin:0}}
.facts{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:0}}
.facts div{{background:var(--panel);border-radius:8px;padding:6px 8px}}
.facts dt{{font-size:11px;color:var(--mute)}}.facts dd{{margin:0;font-weight:600}}
.row{{display:flex;justify-content:space-between;gap:8px;font-size:13.5px;border-top:1px dashed var(--rule);padding-top:7px}}
.row span:first-child{{color:var(--mute)}}
.ltr{{direction:ltr;unicode-bidi:isolate}}
.btn{{margin-top:auto;display:block;text-align:center;background:var(--mark);color:#fff;text-decoration:none;border-radius:999px;padding:10px 16px;font-weight:600}}
.btn:hover{{background:#9c0028}}
.wait{{opacity:.92}}.cover{{position:relative}}
.tag{{position:absolute;top:10px;right:10px;background:#10111ccc;color:#fff;border-radius:999px;padding:3px 12px;font-size:13px}}
.bar{{height:10px;background:#eef0f4;border-radius:999px;overflow:hidden}}.bar i{{display:block;height:100%;background:var(--mark)}}
.ok{{font-size:13px;color:#1F7A4D;font-weight:600}}.note{{font-size:13px;color:var(--mute)}}
.btn.off{{background:#c9cad3;cursor:default}}
a:focus-visible{{outline:3px solid #ff4d6d;outline-offset:2px}}
</style></head><body>
<header class="hero"><div class="in">{bd.logo_svg()}
<h1>مكتبة الكتب</h1>
<p>{sub}</p></div></header>
<main class="wrap"><div class="lib">
{cards}
</div></main>
</body></html>"""


# ---------- the copy to send (user, 2026-12-12: "when I send him the html it must play on his machine") ----------

SHARE = REPO / "للمدير"                        # the folder to send, and its zip next to it
SHARE_NAMES = {"الأمانة": "Al-Amana", "الثقة": "Al-Thiqa", "التسامح": "Al-Tasamuh", "الذكاء": "Al-Dhakaa",
               "الشجاعة": "Al-Shajaa", "الغضب والجدال": "Al-Ghadab-wal-Jidal", "الغيرة": "Al-Ghira",
               "حسن الخلق": "Husn-Al-Khuluq"}


def _local(rel: str) -> Path:
    from urllib.parse import unquote
    return (bd.OUT / unquote(rel)).resolve()


def _cover_uri(rel: str | None) -> str | None:
    """The cover as a small JPEG inside the page (no file next to it is needed)."""
    if not rel:
        return None
    import base64
    import io
    from PIL import Image
    im = Image.open(_local(rel)).convert("RGB")
    im.thumbnail((720, 720))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=82)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def share_card(b: dict) -> str:
    t = H.escape(b["title"])
    return f"""<article class="book">
  <a class="cover" href="{b['html']}">{f'<img src="{b["cover"]}" alt="غلاف {t}">' if b['cover'] else ''}</a>
  <div class="body">
    <h3>{t}</h3>
    <a class="btn" href="{b['html']}">▶ اسمع الكتاب</a>
  </div>
</article>"""


def share(books: list[dict]) -> Path:
    """للمدير/: RSI-Library.html + every ready book's own file (audio and page images are inside each book file,
    so it plays on any computer), and للمدير.zip to send as one file. ASCII file names inside, so the links
    survive any unzip tool; the titles shown are Arabic."""
    import zipfile
    waiting = [b["title"] for b in books if b.get("pending")]
    if waiting:  # never a half-made package: the last complete one stays as it is until every book is ready
        print(f"share: not updated, still being made: {waiting} (the existing {SHARE.with_suffix('.zip').name} is kept)")
        return SHARE.with_suffix(".zip")
    SHARE.mkdir(exist_ok=True)
    ready = books
    out = []
    for i, b in enumerate(ready, 1):
        name = f"{i:02d}-{SHARE_NAMES.get(b['title'], 'Book')}.html"
        src, dst = _local(b["html"]), SHARE / name
        if not dst.exists() or src.stat().st_mtime > dst.stat().st_mtime or src.stat().st_size != dst.stat().st_size:
            shutil.copy2(src, dst)
        out.append({**b, "html": name, "cover": _cover_uri(b.get("cover"))})
    for f in SHARE.glob("[0-9][0-9]-*.html"):   # a book file left from an earlier list
        if f.name not in {x["html"] for x in out}:
            f.unlink()
    (SHARE / "RSI-Library.html").write_text(page_html(out, live=False), encoding="utf-8")
    z = SHARE.with_suffix(".zip")
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(SHARE.iterdir()):
            zf.write(f, f"RSI-Audiobooks/{f.name}")
    print(f"share: {SHARE} ({len(out)} books), {z} ({z.stat().st_size / 1e6:.1f} MB)")
    return z


if __name__ == "__main__":
    sys.exit(main())
