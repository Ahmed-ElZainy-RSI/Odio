"""NARRATOR_CONSISTENCY_V2 pilot: a few narrator passages, recorded with the CANDIDATE profile, checked locally,
laid out next to the approved V1 narrator for listening. Nothing is recorded without --approve.

    python tools/audiobook/narrator_pilot.py                      # plan + cost estimate only (free)
    python tools/audiobook/narrator_pilot.py --approve --budget-usd 0.20

Per passage and prompt variant (en_master, ar_master): one take on gemini-3.8-flash-tts with Puck, the fixed
prompt, the narrator's fixed seed; a second seed only if the speaker-identity check fails (max 2 per clip).
Checks (local, free): speaker identity vs the approved reference (take + 12 s windows), pitch / rate /
loudness, every word heard in order (Whisper), the last word heard and not cut off.
Output: result/audiobook_v1/narrator_pilot_v2/ (usage.jsonl there is counted by the project ledger),
report.json and listen.html (V1 approved narrator | V2 en | V2 ar for every passage).
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools" / "audiobook"))
from pipeline import narrator_profile as npf  # noqa: E402
from pipeline import speak_by_role as sbr  # noqa: E402
from pipeline import speaker_id as sid  # noqa: E402

OUT = ROOT / "result" / "audiobook_v1" / "narrator_pilot_v2"
STAGED = ROOT / "result" / "audiobook_v1" / "دار الريادة"
SOURCE = ROOT / "result" / "دار الريادة"

# (id, book, page, first, last, context, {token index: spoken form for a misprint})
PASSAGES = [
    ("dhakaa_toc", "الذكاء", 2, 0, 29, "title + contents (numbers)", {}),
    ("dhakaa_p23", "الذكاء", 23, 0, 34, "story opening, title", {}),
    ("dhakaa_p21", "الذكاء", 21, 0, 28, "happy change", {}),
    ("dhakaa_p7_moral", "الذكاء", 7, 29, 46, "ending + moral", {}),
    ("ijtihad_p3", "الاجتهاد", 3, 0, 24, "story opening, sad", {}),
    ("ijtihad_p21", "الاجتهاد", 21, 0, 20, "storm, dramatic", {}),
    ("ijtihad_p12_moral", "الاجتهاد", 12, 7, 27, "resolution + moral", {}),
    ("ijtihad_p8", "الاجتهاد", 8, 0, 16, "new story, light", {10: "سَعِيدَةً"}),
]
VARIANTS = ["en_master", "ar_master"]
MAX_TRIES = 2


def book_dir(book: str) -> Path:
    staged = STAGED / book / "book"
    return staged if staged.exists() else SOURCE / book


def passage_line(pid, book, page, first, last, ctx, say) -> sbr.Line:
    rec = json.loads((book_dir(book) / f"p{page:03d}.json").read_text(encoding="utf-8"))
    toks = [dict(t) for t in rec["tokens"][first:last]]
    for i, s in say.items():
        toks[i - first]["say"] = s
    return sbr.Line(page, first, last, "narrator", toks)


def v1_clip(book: str, page: int, first: int, last: int) -> np.ndarray | None:
    """The approved V1 narrator reading the same words, cut from the finished book (free comparison)."""
    d = STAGED / book / "book"
    if not (d / "audio" / f"p{page:03d}.wav").exists():
        return None
    rec = json.loads((d / f"p{page:03d}.json").read_text(encoding="utf-8"))
    ts = [t["t"] for t in rec["tokens"][first:last] if t.get("t")]
    x = sid.read_wav(d / "audio" / f"p{page:03d}.wav")
    return x[max(0, ts[0][0] - 150) * sid.RATE // 1000:(ts[-1][1] + 300) * sid.RATE // 1000]


def words_check(wav: Path, text: str) -> dict:
    from audiobook import verify_html
    from pipeline.page_boundary import norm
    heard = [(w["text"], w["b"], w["e"]) for w in sbr.align_words(wav)]
    words = [w for w in text.split() if norm(w) and not norm(w).isdigit()]
    m = verify_html.align(words, heard)
    missing = [words[i] for i, j in enumerate(m) if j is None]
    used = {j for j in m if j is not None}
    return {"coverage": round(1 - len(missing) / max(1, len(words)), 3), "missing": missing,
            "extra": [heard[j][0] for j in range(len(heard)) if j not in used],
            "last_word_heard": m[-1] is not None if m else False}


def end_check(x: np.ndarray) -> dict:
    from audiobook import verify_html
    lead, tail = sid_edges(x)
    end = len(x) * 1000 / sid.RATE - tail
    return {"tail_ms": tail, "end_decay": round(verify_html.abrupt_end((x * 32767).astype(np.int16), end), 2)}


def sid_edges(x):
    from pipeline.page_boundary import edges_ms
    return edges_ms((x * 32767).astype(np.int16), sid.RATE)


def to_wav_bytes(x: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(sid.RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


def plan() -> list[dict]:
    out = []
    for p in PASSAGES:
        ln = passage_line(*p)
        out.append({"id": p[0], "book": p[1], "page": p[2], "context": p[5], "chars": len(ln.text), "text": ln.text})
    return out


def run(budget_usd: float) -> dict:
    import run_audiobook as ra
    from pipeline import usage
    prof = npf.load()
    ref = sid.Reference.load(ROOT / prof["identity"]["reference"])
    est = ra.measured_cost()["usd_per_char"] * 9.5 / 21.0  # measured on 3.1 at $20+$1/M, scaled to 3.8's $9+$0.5
    sbr.BUDGET = ra.ledger_budget(budget_usd, est, None)
    client = sbr.make_client()
    seed0 = sbr.role_seed("narrator", {"voice": prof["voice"]["name"], "style": ""})
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"profile": prof["profile_id"], "version": prof["version"], "model": prof["model"],
              "config_sha256": prof["config_sha256"], "take_threshold": ref.threshold,
              "window_threshold": ref.window_threshold, "clips": []}
    before = ra.ledger_spent()
    with usage.recording(OUT, "tts-narrator-pilot"):
        for p in PASSAGES:
            line = passage_line(*p)
            text = line.text
            v1 = v1_clip(p[1], p[2], p[3], p[4])
            clip = {"id": p[0], "book": p[1], "page": p[2], "context": p[5], "text": text,
                    "v1": None if v1 is None else sid.judge(v1, ref, len(text.split())), "v2": {}}
            for variant in VARIANTS:
                prompt = npf.narrator_prompt(prof, variant)
                tries = []
                for k in range(MAX_TRIES):
                    seed = seed0 + 1000 * k
                    key = npf.cache_key(prof["model"], prof["voice"]["name"], prompt, text, seed, None, prof["version"])
                    wav = OUT / variant / f"{p[0]}-{key}.wav"
                    if not wav.exists():
                        sbr.BUDGET.before_request(len(text))
                        pcm, _ = sbr.synthesize(client, text, prof["voice"]["name"], prompt, seed=seed,
                                                model=prof["model"])
                        wav.parent.mkdir(parents=True, exist_ok=True)
                        sbr._write_wav(wav, pcm)
                    x = sid.read_wav(wav)
                    j = sid.judge(x, ref, len(text.split()))
                    tries.append({"seed": seed, "file": str(wav.relative_to(OUT)), "identity": j,
                                  "words": words_check(wav, text), **end_check(x)})
                    if j["ok"]:
                        break
                best = max(tries, key=lambda t: (t["identity"]["ok"], t["identity"]["score"] or 0))
                clip["v2"][variant] = {"best": best, "tries": len(tries),
                                       "flagged": not best["identity"]["ok"]}
                print(f"  {p[0]:18s} {variant}: identity {best['identity']['score']} "
                      f"({'ok' if best['identity']['ok'] else 'FLAGGED'}), {best['identity']['f0_hz'] or 0:.0f} Hz, "
                      f"words {best['words']['coverage']:.0%}, tries {len(tries)}", flush=True)
            report["clips"].append(clip)
    report["spend"] = {"before": before["usd"], "after": ra.ledger_spent()["usd"]}
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    listen_page(report)
    return report


def listen_page(report: dict) -> Path:
    """One self-contained page: for every passage the V1 narrator and both V2 prompts, with their scores."""
    def audio(x_or_path):
        x = sid.read_wav(OUT / x_or_path) if isinstance(x_or_path, str) else x_or_path
        return "data:audio/wav;base64," + base64.b64encode(to_wav_bytes(x)).decode()
    rows = []
    for c in report["clips"]:
        cells = []
        v1 = v1_clip(*next((p[1], p[2], p[3], p[4]) for p in PASSAGES if p[0] == c["id"]))
        cells.append(("V1 (approved books)", audio(v1) if v1 is not None else None, c["v1"]))
        for v in VARIANTS:
            b = c["v2"][v]["best"]
            cells.append((f"V2 {v}", audio(b["file"]), b["identity"]))
        tds = "".join(
            f"<td><b>{name}</b><br>" + (f"<audio controls src='{src}'></audio><br>" if src else "—<br>")
            + (f"identity {j['score']} · {j['f0_hz'] or 0:.0f} Hz · {j['rate_wps']} w/s" if j else "") + "</td>"
            for name, src, j in cells)
        rows.append(f"<tr><td dir=rtl><b>{c['book']} ص{c['page']}</b> — {c['context']}<br>"
                    f"<small>{c['text'][:160]}…</small></td>{tds}</tr>")
    html = ("<!DOCTYPE html><meta charset=utf-8><title>Narrator V2 pilot</title>"
            "<style>body{font-family:sans-serif;margin:24px}td{border:1px solid #ccc;padding:8px;vertical-align:top}"
            "table{border-collapse:collapse}audio{width:260px}</style>"
            f"<h2>NARRATOR_CONSISTENCY_V2 pilot — {report['model']}</h2>"
            f"<p>Identity threshold {report['take_threshold']} (approved narrator takes 0.87–0.92).</p>"
            "<table>" + "".join(rows) + "</table>")
    p = OUT / "listen.html"
    p.write_text(html, encoding="utf-8")
    return p


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--approve", action="store_true")
    ap.add_argument("--budget-usd", type=float, default=0.0)
    a = ap.parse_args()
    pl = plan()
    chars = sum(p["chars"] for p in pl)
    print(f"{len(pl)} passages, {chars} chars x {len(VARIANTS)} prompts = {chars * len(VARIANTS)} chars "
          f"(up to {chars * len(VARIANTS) * MAX_TRIES} with every second try)")
    for p in pl:
        print(f"  {p['id']:18s} {p['chars']:4d} chars  {p['context']}")
    if not a.approve:
        print("plan only: nothing sent (add --approve --budget-usd N after the user approves)")
        return 0
    run(a.budget_usd)
    print(f"wrote {OUT / 'report.json'} and {OUT / 'listen.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
