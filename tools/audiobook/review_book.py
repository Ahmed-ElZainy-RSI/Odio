"""Gemini listens to a finished audiobook and reports what a listener would notice (2026-12-20).

    python tools/audiobook/review_book.py estimate --book الشجاعة                          (no request: size + cost)
    python tools/audiobook/review_book.py listen --book الشجاعة --approve --budget-usd 0.10  (PAID, Gemini)
    python tools/audiobook/review_book.py listen --book الشجاعة --pages 5,6 --approve --budget-usd 0.03

or  run_review.bat الشجاعة 0.10

Per page: reading speed, whether the narrator's voice stayed the same (or sounds like a woman / a child), lines
read by the wrong voice, mispronounced words and wrong tashkeel, skipped / added / repeated words, glitches,
noise, cut-offs, long silences, dialect instead of Fusha, and a 1-5 score (src/pipeline/listen_review.py).

Output, in voice/<book>/book/review/ (the book itself is never changed):
    listen.json    Gemini's answers per page        verdict.json   ok / check / fail per page, every finding
    <book>_مراجعة.html  the report: each flagged page with its audio player and findings, in Arabic
and a copy of the report in Desktop/RSI Audiobooks/مراجعة السمع/.

Cost: audio in at 25 tokens a second; a 25-page book (~9 minutes) is ~5 requests. Stops BEFORE a request that
would carry this run past --budget-usd or the project ledger past its cap (result/audiobook_v1/spend_ledger.json);
every request is logged in the book's usage.jsonl and counted in the ledger. An unchanged page is answered from
the cache (review/cache/), not sent again.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(Path(__file__).resolve().parent)]

VOICE = REPO / "result" / "audiobook_v1" / "voice"
MODEL = "gemini-3.8-flash"
DESKTOP = Path.home() / "Desktop" / "RSI Audiobooks" / "مراجعة السمع"
REF_BOOK, REF_PAGE = "الأمانة", 4  # the approved narrator (p4: 17.6 s at 139 Hz), sent with every request


def narrator_ref() -> tuple:
    """(book dir, page, start ms, end ms) of the approved narrator: its longest part on REF_PAGE, at most 8 s."""
    from pipeline import listen_review as lr
    d = VOICE / REF_BOOK / "book"
    p = max((p for p in lr.parts(d) if p.page == REF_PAGE and p.role == "narrator"), key=lambda p: p.end_ms - p.start_ms)
    return (d, p.page, p.start_ms, min(p.end_ms, p.start_ms + 8000))


NARRATOR_VOICE = "الراوي: رجل بالغ، صوت هادئ رزين ثابت في الكتاب كله، فصحى مشكّلة بوضوح"


def voices(name: str) -> dict[str, str]:
    """Each role of the book with the voice it must have: the user's identity line for its registry role."""
    import voice_books as vb
    cast = json.loads((VOICE / name / "book" / "cast.json").read_text(encoding="utf-8"))
    ids = json.loads((vb.CHARACTER_PROMPTS / "identities.json").read_text(encoding="utf-8"))
    reg = json.loads((REPO / "config" / "voice_registry.json").read_text(encoding="utf-8"))["voices"]
    by_id = {v["voice_id"]: v["role"] for v in reg}
    out = {}
    for role, r in cast["roles"].items():
        if role == "narrator":
            out[role] = NARRATOR_VOICE
            continue
        kind = by_id.get(r.get("voice_id")) or vb.ROLE_BY_NAME.get(role)
        out[role] = ids.get(kind) or ids["_other"]
    return out


def estimate(name: str, pages: set[int] | None = None) -> dict:
    import run_audiobook as ra
    from pipeline import listen_review as lr
    d = VOICE / name / "book"
    ps = lr.parts(d)
    nums = sorted({p.page for p in ps if pages is None or p.page in pages})
    secs = sum(lr.page_audio(d, n)[1] for n in nums)
    chars = sum(len(p.text) for p in ps if p.page in nums)
    reqs = -(-len(nums) // lr.PAGES_PER_REQUEST)
    pin, pout = [row for row in ra.LISTEN_PRICES[MODEL] if row[0] <= ra.now()][-1][1:]
    usd = lr.estimate_usd(secs, chars, pin, pout, reqs)
    left = ra.ledger_spent()["left_usd"]
    print(f"{name}: {len(nums)} pages, {secs / 60:.1f} min of audio, {reqs} requests to {MODEL}; "
          f"expected ~${usd:.3f} (up to ~${usd * 1.5:.3f}); ledger has ${left} left")
    return {"pages": len(nums), "seconds": secs, "requests": reqs, "usd": usd, "left": left}


def listen(name: str, budget: float, pages: set[int] | None = None, client=None, quiet: bool = False) -> int:
    import run_audiobook as ra
    from pipeline import listen_review as lr, usage
    d = VOICE / name / "book"
    pin, pout = [row for row in ra.LISTEN_PRICES[MODEL] if row[0] <= ra.now()][-1][1:]
    before, started = ra.ledger_spent(), ra.now()

    def guard(seconds: float, chars: int) -> None:
        est = lr.estimate_usd(seconds, chars, pin, pout, 1)
        led = ra.ledger()
        spent = ra.ledger_spent(led)
        mine = ra.actual_spend(d, since=started)["usd"]
        if mine + est > budget:
            raise lr.BudgetStop(f"next request (~${est:.4f}) would carry this run's spend ${mine:.4f} past the "
                                f"approved ${budget:.2f}")
        if spent["usd"] + est > led["cap_usd"]:
            raise lr.BudgetStop(f"next request (~${est:.4f}) would carry the ledger ${spent['usd']} past its cap "
                                f"${led['cap_usd']}")
        print(f"  [ledger] ${spent['usd']:.4f} of ${led['cap_usd']:.2f}; next ~${est:.4f}", flush=True)

    if client is None:
        from dotenv import load_dotenv
        from google import genai
        import os
        load_dotenv(REPO / ".env")
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    with usage.recording(d, "listen-review"):
        heard = lr.listen(d, client, MODEL, voices(name), pages, before_request=guard, narrator_ref=narrator_ref())
    total = ra.ledger_note("listen review", name, before, book=d, since=started)
    out = d / "review"
    out.mkdir(exist_ok=True)
    old = json.loads((out / "listen.json").read_text(encoding="utf-8")) if (out / "listen.json").exists() else {}
    if pages and old.get("pages"):  # a few pages listened to again: the others keep their earlier answers
        heard["pages"] = {**{int(k): v for k, v in old["pages"].items()}, **heard["pages"]}
    v = lr.verdict(heard)
    (out / "listen.json").write_text(json.dumps(heard, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "verdict.json").write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    html = out / f"{name}_مراجعة.html"
    html.write_text(lr.report_html(name, heard, v, audio_rel=(d / "audio").as_uri()), encoding="utf-8")
    DESKTOP.mkdir(parents=True, exist_ok=True)
    shutil.copy(html, DESKTOP / html.name)
    print(f"{name}: {len(heard['pages'])} pages listened ({heard['requests']} requests, {heard['cached']} from cache)"
          f"; fail {v['fail']}, check {v['check']}, ok {v['ok']}; score {v['score']}"
          + (f"\n  STOPPED before passing the budget: {heard['stopped']}" if heard["stopped"] else "")
          + f"\n  this run ${total['run_usd']:.4f}; ledger ${total['usd']}, ${total['left_usd']} left"
          + f"\n  report: {DESKTOP / html.name}")
    for n, e in ({} if quiet else v["pages"]).items():
        for f in e["findings"]:
            print(f"  p{n:02d} {f.get('severity', ''):6} {f.get('type', ''):22} {f.get('time') or '':6} "
                  f"{f.get('words') or ''} {('-> ' + f['heard']) if f.get('heard') else ''} {f.get('note_ar') or ''}")
    return 2 if heard["stopped"] else (1 if v["fail"] else 0)


NET_TRIES, NET_WAIT_S = 20, 30  # the line dropped twice on 2026-12-20 (getaddrinfo failed): wait and try again


def _net(fn, *a, **kw):
    """fn(*a, **kw), tried again while the network is down. A request that never reached Google is not billed,
    and a take or an answer already saved is reused from its cache."""
    import time
    for k in range(NET_TRIES):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            down = any(m in f"{type(e).__name__} {e}" for m in
                       ("ConnectError", "ConnectTimeout", "getaddrinfo", "ReadTimeout", "RemoteProtocolError",
                        "ServerDisconnected", "Connection reset", "503", "UNAVAILABLE"))
            if not down or k == NET_TRIES - 1:
                raise
            print(f"  network: {type(e).__name__}: {str(e)[:80]}; trying again in {NET_WAIT_S} s", flush=True)
            time.sleep(NET_WAIT_S)


def approve(name: str, budget: float, client=None) -> int:
    """Listen to the whole book, re-record every line with a finding that blocks it (review_fix), cut the book
    again (free) and finish it, listen to the changed pages, up to review_fix.ROUNDS times; the book is approved
    only when nothing blocks it and the HTML check passes. Paid: Gemini listening + Gemini TTS, all under budget."""
    import run_audiobook as ra
    import review_fix as rf
    import voice_books as vb
    from pipeline import listen_review as lr
    d = VOICE / name / "book"
    out = d / "review"
    started = ra.now()

    def left() -> float:
        return round(budget - ra.actual_spend(d, since=started)["usd"], 4)

    print(f"===== {name}: listening to the whole book", flush=True)
    rc = _net(listen, name, left(), None, client, quiet=True)
    history, rounds_done = [], 0
    # how many times each line was already recorded again (any earlier run): a line Gemini still flags gets NEW
    # seeds, never the takes already heard (2026-12-20: a restarted run would have reused them from the cache)
    tries_file = out / "line_rounds.json"
    tries = json.loads(tries_file.read_text(encoding="utf-8")) if tries_file.exists() else {}
    for rnd in range(rf.ROUNDS):
        v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
        ps = lr.parts(d)
        todo, report = rf.plan(ps, v)
        rf.save(out / f"fix_round{rnd + 1}.json", {"lines": [{"page": k[0], "first": k[1], "role": t["part"].role,
                                                              "text": t["part"].text, "findings": t["findings"]}
                                                             for k, t in todo.items()], "reported": report})
        if not todo or rc == 2:
            break
        print(f"===== {name}: round {rnd + 1}, {len(todo)} line(s) to record again; ${left()} of ${budget} left", flush=True)
        changed = set()
        for (page, first), t in sorted(todo.items()):
            if left() < 0.01:
                print(f"{name}: the budget is spent; the other lines are left", flush=True)
                break
            narr = t["part"].role == "narrator"
            h = rf.hint(t["findings"])
            r = 2
            for hh in dict.fromkeys([h, ""]):  # Gemini TTS may refuse a prompt with the hint (400): then without it
                try:
                    r = _net(vb.redo_line, name, page, first, left(), pitch_hz=vb.NARRATOR_HZ if narr else None,
                             calm=narr, recut=False, hint=hh, round_=tries.get(f"{page}:{first}", 0))
                    break
                except Exception as e:  # noqa: BLE001  one line that cannot be recorded does not stop the book
                    print(f"  p{page}:{first}: {type(e).__name__}: {str(e)[:120]}"
                          + ("; again without the hint" if hh else "; the line is left as it is"), flush=True)
            history.append({"round": rnd + 1, "page": page, "first": first, "kept": r == 0})
            tries[f"{page}:{first}"] = tries.get(f"{page}:{first}", 0) + 1
            rf.save(tries_file, tries)
            if r == 0:
                changed.add(page)
                # a glitch at a page start is fixed on the previous page's last line: listen to both
                changed |= {f["page"] for f in t["findings"]}
        rounds_done = rnd + 1
        if not changed:
            break
        vb.record(name, 0.0)  # free: cut again from the saved takes with the new lines
        try:
            vb.finish(name)
        except SystemExit as e:
            print(f"{name}: finish stopped: {e}", flush=True)
            rc = 1
            break
        rc = _net(listen, name, left(), changed, client, quiet=True)
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    ps = lr.parts(d)
    blocks = rf.blocking_left(ps, v)
    _, report = rf.plan(ps, v)
    html_problems = json.loads((d / "html_verify.json").read_text(encoding="utf-8"))["problems"]
    # 5/5 on every page (the user, 2026-12-20): a page Gemini scored below 5 is not approved even with no finding
    # 2026-12-20, the user: the boy voices stay as they are, and the reader reads the text as written; a page
    # whose only findings are those ("cast", "text") counts as 5/5
    fixable = {int(f["page"]) for f in blocks} | {int(f["page"]) for f in report if f["why"] not in ("cast", "text")}
    below5 = sorted(int(n) for n, e in v["pages"].items() if (e.get("score") or 0) < 5 and int(n) in fixable)
    ok = not blocks and not html_problems and rc != 2 and not below5
    rf.save(out / "approval.json", {"book": name, "approved": ok, "at": ra.now(), "rounds": rounds_done,
                                    "re_recorded": history, "blocking": blocks, "html_problems": html_problems,
                                    "pages_below_5": below5,
                                    "for_the_user": [f for f in report if f["why"] == "cast"],
                                    "for_the_teachers": [f for f in report if f["why"] == "text"],
                                    "spent_usd": round(budget - left(), 4)})
    if ok:
        vb.to_new_dir(name)
        import export_pages  # the new work into the book's own folder, result/دار الريادة/<book> (free)
        export_pages.export(name)
    print(f"===== {name}: {'APPROVED' if ok else 'NOT APPROVED'}; pages below 5/5: {below5}; "
          f"{len(blocks)} blocking finding(s), "
          f"{len(html_problems)} HTML problem(s); spent ${budget - left():.4f}", flush=True)
    for f in blocks:
        print(f"  BLOCKS p{f['page']:02d} {f.get('type')} {f.get('time') or ''} {f.get('words') or ''} "
              f"{('-> ' + f['heard']) if f.get('heard') else ''} {f.get('note_ar') or ''}", flush=True)
    return 0 if ok else 1


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["estimate", "listen", "approve"])
    ap.add_argument("--book", action="append", required=True)
    ap.add_argument("--pages", default="", help="only these pages, e.g. 5,6,12")
    ap.add_argument("--approve", action="store_true")
    ap.add_argument("--budget-usd", type=float)
    a = ap.parse_args()
    pages = {int(v) for v in a.pages.split(",") if v.strip()} or None
    rc = 0
    for b in a.book:
        if a.cmd == "estimate":
            estimate(b, pages)
        elif a.cmd == "approve":
            if not a.approve or a.budget_usd is None:
                raise SystemExit("paid: approve needs --approve and --budget-usd")
            rc |= approve(b, a.budget_usd)
        else:
            if not a.approve or a.budget_usd is None:
                raise SystemExit("paid: listen needs --approve and --budget-usd (see `estimate` first)")
            rc |= listen(b, a.budget_usd, pages)
    return rc


if __name__ == "__main__":
    sys.exit(main())
