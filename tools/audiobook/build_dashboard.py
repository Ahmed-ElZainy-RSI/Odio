"""Build the RSI executive & technical dashboard from the project's real files (read-only, no paid request).

    python tools/audiobook/build_dashboard.py            # collect data, write the dashboard
    python tools/audiobook/build_dashboard.py --tests    # also re-run the test suite first (local, free)

Writes:
    dashboard/dashboard_data.json          every number the page shows, with the file it came from
    dashboard/rsi-audiobook-dashboard.html the page (template: tools/audiobook/dashboard_rsi_template.html,
                                           data inlined, so it opens from disk without a server)
    dashboard/test_results.xml             (--tests) the JUnit report of the run

Nothing here writes to a book, a profile or the ledger. Backup folders (any path part containing "backup")
are never counted: not in pages, not in audio, not in cost.
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

RESULT = REPO / "result"
V1 = RESULT / "audiobook_v1"
PUBLISHER = "دار الريادة"
OUT = REPO / "dashboard"
TEMPLATE = Path(__file__).with_name("dashboard_rsi_template.html")
LOGO_FROM = REPO / "docs" / "backend-handbook-rsi.html"
TARGET_PAGES = 50_000
SOURCE_DIRS = ["دار الريادة", "دار المستقبل", "مؤسسة حورس", "مؤسسة طيبة"]  # OCR result folders (publishers)


def rel(p: Path | str) -> str:
    """A link from dashboard/ to a project file, percent-encoded per segment (Arabic names, spaces)."""
    r = os.path.relpath(Path(p), OUT).replace("\\", "/")
    return "/".join(quote(seg) if seg not in ("..", ".") else seg for seg in r.split("/"))


def jload(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def is_backup(p: Path) -> bool:
    return any("backup" in part.lower() for part in Path(p).parts)


def records(d: Path) -> list[dict]:
    return [r for r in (jload(p) for p in sorted(d.glob("p[0-9][0-9][0-9].json"))) if r]


def usage(f: Path) -> list[dict]:
    out = []
    if not f.exists():
        return out
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def newest(d: Path) -> str | None:
    ts = [f.stat().st_mtime for f in d.rglob("*") if f.is_file()] if d.exists() else []
    return iso(max(ts)) if ts else None


# ---------- inventory: every OCR-processed book ----------

def inventory() -> dict:
    pubs, books = [], []
    for pub in SOURCE_DIRS:
        d = RESULT / pub
        if not d.is_dir():
            continue
        n_books = pages = tokens = 0
        for b in sorted(x for x in d.iterdir() if x.is_dir()):
            recs = records(b)
            if not recs:
                continue
            st = Counter(r.get("status") for r in recs)
            t = sum(len(r.get("tokens") or []) for r in recs)
            n_books += 1
            pages += len(recs)
            tokens += t
            books.append({"publisher": pub, "title": b.name, "pages": len(recs), "words": t,
                          "status": dict(st), "reader": rel(b / "reader.html") if (b / "reader.html").exists() else None,
                          "cover": rel(b / "pages" / "p001.jpg") if (b / "pages" / "p001.jpg").exists() else None,
                          "updated": iso(max(p.stat().st_mtime for p in b.glob("p[0-9][0-9][0-9].json"))),
                          "ocr_check": rel(b / "ocr_check.html") if (b / "ocr_check.html").exists() else None})
        pubs.append({"publisher": pub, "books": n_books, "pages": pages, "words": tokens})
    pc = jload(RESULT / "page_counts.json", {}) or {}
    by = Counter()
    nb = Counter()
    for k, v in pc.items():
        by[k.split("/")[0]] += v.get("pages", 0)
        nb[k.split("/")[0]] += 1
    return {"publishers": pubs, "books": books,
            "ocr_books": sum(p["books"] for p in pubs), "ocr_pages": sum(p["pages"] for p in pubs),
            "ocr_words": sum(p["words"] for p in pubs),
            "source_pdf_inventory": {"file": "result/page_counts.json", "pdfs": len(pc), "pages": sum(by.values()),
                                     "by_publisher": [{"publisher": k, "pdfs": nb[k], "pages": by[k]} for k in by]}}


# ---------- production books ----------

def identity_of(book_dir: Path) -> dict | None:
    ni = jload(book_dir / "narrator_identity.json")
    if not ni:
        return None
    return {"take_threshold": ni.get("take_threshold"), "window_threshold": ni.get("window_threshold"),
            "takes": [{"take": k, "score": v.get("score"), "window_min": v.get("window_min"), "ok": v.get("ok"),
                       "pages": v.get("pages"), "drift_pages": v.get("drift_pages"), "f0_hz": v.get("f0_hz"),
                       "seconds": v.get("seconds"),
                       "windows": [[w.get("from_s"), w.get("score"), w.get("ok")] for w in (v.get("windows") or [])
                                   if isinstance(w, dict)][:120]}
                      for k, v in ni.get("takes", {}).items()],
            "file": rel(book_dir / "narrator_identity.json"),
            "updated": iso((book_dir / "narrator_identity.json").stat().st_mtime)}


def verify_of(book_dir: Path) -> dict | None:
    hv = jload(book_dir / "html_verify.json")
    if not hv:
        return None
    pages = hv.get("pages", {})
    spoken = {k: v for k, v in pages.items() if "coverage" in v}
    cov = [v["coverage"] for v in spoken.values()]
    return {"pages": len(pages), "ok": sum(bool(v.get("ok")) for v in pages.values()),
            "issues": [{"page": int(k), "issues": v.get("issues") or v.get("missing_runs")} for k, v in pages.items()
                       if not v.get("ok")],
            "coverage_min": min(cov) if cov else None, "coverage_mean": round(sum(cov) / len(cov), 4) if cov else None,
            "last_word_heard": sum(bool(v.get("last_word_heard")) for v in spoken.values()),
            "spoken_pages": len(spoken),
            "highlight_monotonic": sum(bool(v.get("highlight_monotonic")) for v in spoken.values()),
            "tail_ms_min": min((v.get("tail_ms") for v in spoken.values() if v.get("tail_ms") is not None), default=None),
            "per_page": [{"page": int(k), "coverage": v.get("coverage"), "tail_ms": v.get("tail_ms"),
                          "lead_ms": v.get("lead_ms"), "decay": v.get("end_decay"), "ok": v.get("ok"),
                          "last_word": v.get("last_word"), "heard": v.get("last_word_heard")}
                         for k, v in sorted(pages.items(), key=lambda kv: int(kv[0]))],
            "file": rel(book_dir / "html_verify.json"),
            "updated": iso((book_dir / "html_verify.json").stat().st_mtime)}


def book_cost(book_dir: Path) -> dict:
    from run_audiobook import tts_usd
    rs = [r for r in usage(book_dir / "usage.jsonl") if r.get("operation") == "tts"]
    by_model = Counter()
    for r in rs:
        by_model[r.get("model")] += tts_usd(r)
    return {"requests": len(rs), "usd": round(sum(by_model.values()), 4),
            "empty_answers": sum(not r.get("output_tokens") for r in rs),
            "audio_s": round(sum(r.get("audio_ms", 0) for r in rs) / 1000, 1),
            "by_model": {k: round(v, 4) for k, v in by_model.items()}}


def stories_of(top: Path) -> int | None:
    cm = jload(top / "character_manifest.json")
    dm = jload(top / "dialogue_manifest.json")
    ids = set()
    for s in (dm or {}).get("segments", []):
        sid = s.get("story_id") or ""
        if sid and not sid.endswith("-s00"):
            ids.add(sid)
    if not ids and cm:
        for c in cm.get("characters", []):
            ids.update(c.get("story_ids") or [])
    return len(ids) or None


def dialogue_of(top: Path) -> dict | None:
    dm = jload(top / "dialogue_manifest.json")
    if not dm:
        return None
    return dict(Counter(s.get("segment_type") for s in dm.get("segments", [])))


def fixes_of(title: str) -> dict | None:
    f = REPO / "config" / "book_fixes" / f"{title}.json"
    d = jload(f)
    if not d:
        return None
    say = sum(len(v) for v in d.get("say", {}).values()) if isinstance(d.get("say"), dict) else len(d.get("say") or [])
    lines = sum(len(v) for v in d.get("lines", {}).values()) if isinstance(d.get("lines"), dict) else 0
    examples = []
    for pg, m in list((d.get("say") or {}).items())[:40]:
        for tok, pair in (m.items() if isinstance(m, dict) else []):
            if isinstance(pair, list) and len(pair) == 2:
                examples.append({"page": int(pg), "printed": pair[0], "spoken": pair[1]})
    return {"say": say, "recast_lines": lines, "examples": examples[:12], "file": f"config/book_fixes/{title}.json",
            "about": d.get("_about")}


def takes_of(book_dir: Path) -> list[dict]:
    t = jload(book_dir / "takes" / "takes.json") or []
    return [{"take": x.get("take"), "role": x.get("role"), "voice": x.get("voice"), "lines": x.get("lines"),
             "seconds": x.get("seconds"), "problems": x.get("problems") or [],
             "identity": x.get("identity"), "file": x.get("file")} for x in t]


def production_books() -> list[dict]:
    summary = jload(V1 / "summary.json", {}) or {}
    golden = summary.get("golden", "الأمانة")
    out = []
    names = sorted({p.name for p in (V1 / PUBLISHER).iterdir() if p.is_dir()} | {golden})
    for title in names:
        top = V1 / PUBLISHER / title
        book = top / "book"
        src = RESULT / PUBLISHER / title
        is_golden = title == golden
        d = src if is_golden else book  # the golden book lives in its source folder
        recs = records(d) if d.exists() else []
        html = None
        for cand in ([d / f"{title}.html", d / "reader.html"]):
            if cand.exists() and recs and any(r.get("status") == "spoken" for r in recs):
                html = cand
                break
        approved = sorted(p.name for p in top.glob("approved_listened_*")) if top.exists() else []
        cast = jload(d / "cast.json", {}) or {}
        roles = sorted(set(r for lines in (cast.get("lines") or {}).values() for *_, r in lines) - {"narrator"}) \
            if cast.get("lines") else []
        takes = takes_of(d) if html else []
        flagged = [t for t in takes if any("FLAGGED" in p for p in t["problems"])]
        ver = verify_of(d) if html else None
        if is_golden:
            status, detail = "approved", "Golden reference (APPROVED_BASELINE_V1)"
        elif approved:
            status, detail = "approved", f"Approved after human listening ({approved[-1].split('_')[-1]})"
        elif html and flagged:
            status, detail = "review", f"Built and verified; {len(flagged)} narrator segment(s) flagged for listening review"
        elif html and ver and ver["ok"] == ver["pages"]:
            status, detail = "validated", "Automated QA passed; awaiting human listening approval"
        elif html and ver:
            bad = [i["page"] for i in ver["issues"]]
            status, detail = "review", f"Built; automated playback check flagged page(s) {bad} for listening review"
        elif html:
            status, detail = "review", "Built; automated playback check not run yet"
        elif recs:
            status, detail = "staged", "Text staged, pronunciation reviewed; audio not produced yet"
        else:
            status, detail = "pending", "Not staged"
        cover = d / "pages" / "p001.jpg"
        cm = jload(top / "character_manifest.json") or jload(src / "characters" / "character_manifest.json")
        audio_s = sum((r.get("duration_ms") or 0) for r in recs) / 1000 if html else 0.0
        out.append({
            "title": title, "status": status, "status_detail": detail, "golden": is_golden,
            "approved_marker": approved[-1] if approved else None,
            "pages": len(recs), "words": sum(len(r.get("tokens") or []) for r in recs),
            "audio_s": round(audio_s, 1), "stories": stories_of(top) if top.exists() else None,
            "characters": len((cm or {}).get("characters", [])) or None,
            "speaking_roles": roles, "voices": sorted({cast["roles"][r]["voice"] for r in roles if r in cast.get("roles", {})}
                                                     | ({cast["roles"]["narrator"]["voice"]} if "narrator" in cast.get("roles", {}) else set())),
            "dialogue": dialogue_of(top) if top.exists() else None,
            "narrator_profile": {k: v for k, v in (cast.get("narrator_profile") or {}).items() if k != "role"} or None,
            "identity": identity_of(d) if html else None, "verify": ver,
            "takes": takes, "flagged": [{"take": t["take"], "problems": t["problems"]} for t in flagged],
            "cost": book_cost(d) if (d / "usage.jsonl").exists() and not is_golden else None,
            "cost_phase": "earlier phase (source folder)" if is_golden else "production ledger",
            "finish": {k: v for k, v in (jload(d / "finish_report.json") or {}).items() if k in ("profile", "page_boundaries")},
            "sync": (lambda s: {"words": sum(x.get("words", 0) for x in s.values()),
                                "measured_before": sum(x.get("measured_before", 0) for x in s.values()),
                                "measured_after": sum(x.get("measured_after", 0) for x in s.values())} if s else None)(
                (jload(d / "finish_report.json") or {}).get("sync")),
            "fixes": fixes_of(title),
            "updated": newest(d) if d.exists() else None,
            "html": rel(html) if html else None,
            "cover": rel(cover) if cover.exists() else None,
            "pages_dir": rel(d / "pages") if (d / "pages").exists() else None,
            "audio_dir": rel(d / "audio") if (d / "audio").exists() else None,
        })
    order = {"approved": 0, "validated": 1, "review": 2, "staged": 3, "pending": 4}
    out.sort(key=lambda b: (order[b["status"]], not b["golden"], b["title"]))
    return out


# ---------- demo pages: the real page image, text, audio and word times ----------

def demo(books: list[dict]) -> list[dict]:
    out = []
    for b in books:
        if not b["html"]:
            continue
        d = RESULT / PUBLISHER / b["title"] if b["golden"] else V1 / PUBLISHER / b["title"] / "book"
        pages = []
        for r in records(d):
            if r.get("status") != "spoken" or not r.get("tokens"):
                continue
            cast = r.get("cast") or []
            roles = []
            for c in cast:
                if isinstance(c, list) and len(c) >= 3:
                    roles.append([c[0], c[1], c[2], c[3] if len(c) > 3 else None])
            toks = [{"w": t.get("txt") or t.get("raw") or "", "t": t.get("t")} for t in r["tokens"]]
            pg = r["page"]
            pages.append({"page": pg, "image": rel(d / "pages" / f"p{pg:03d}.jpg"),
                          "audio": rel(d / r["audio"]) if r.get("audio") else None,
                          "duration_ms": r.get("duration_ms"), "tokens": toks, "cast": roles})
        out.append({"title": b["title"], "status": b["status"], "pages": pages})
    return out


# ---------- voices and profiles ----------

def voices() -> dict:
    reg = jload(REPO / "config" / "voice_registry.json", {}) or {}
    vs = []
    for v in reg.get("voices", []):
        ref = v.get("reference_audio_path")
        vs.append({"id": v["voice_id"], "role": v["role"], "voice": v.get("provider_voice_name"),
                   "approval": v.get("approval_status"), "gender": v.get("gender"), "age": v.get("age_group"),
                   "audio": rel(REPO / ref) if ref and (REPO / ref).exists() else None})
    prof = jload(REPO / "config" / "production_profile.json", {}) or {}
    np2 = jload(REPO / "config" / "narrator_profile_v2.json", {}) or {}
    history = []
    for f in sorted((REPO / "config").glob("narrator_profile_v2*.json")):
        p = jload(f) or {}
        history.append({"file": f"config/{f.name}", "version": p.get("version"), "model": p.get("model"),
                        "prompt": p.get("active_prompt"), "approved": (p.get("approval") or {}).get("approved"),
                        "note": (p.get("approval") or {}).get("note")})
    history.sort(key=lambda h: [int(x) if x.isdigit() else x for x in re.split(r"[.\-]", h["version"] or "0")])
    ref = jload(REPO / "config" / "narrator_reference" / "reference.json", {}) or {}
    return {"registry_version": reg.get("registry_version"), "golden_book": reg.get("golden_book"),
            "voices": vs, "approved": sum(v["approval"] == "APPROVED" for v in vs),
            "pending": sum(v["approval"] != "APPROVED" for v in vs),
            "v1": {"profile": prof.get("profile"), "approved": prof.get("approved"),
                   "model": (prof.get("tts") or {}).get("model"), "generation": prof.get("generation"),
                   "policy": prof.get("policy"), "page_boundaries": prof.get("page_boundaries")},
            "v2": {"profile_id": np2.get("profile_id"), "version": np2.get("version"), "model": np2.get("model"),
                   "voice": (np2.get("voice") or {}).get("name"), "prompt": np2.get("active_prompt"),
                   "config_sha256": (np2.get("config_sha256") or "")[:16],
                   "identity": {k: v for k, v in (np2.get("identity") or {}).items()
                                if k in ("embedding_model", "take_threshold", "window_threshold", "window_s",
                                         "min_segment_s", "max_paid_tries", "pitch_shifting", "keep")},
                   "segmentation": np2.get("segmentation"), "cache_key_fields": np2.get("cache_key_fields"),
                   "reference_audio_conditioning": np2.get("reference_audio_conditioning")},
            "history": history,
            "reference": {"model": ref.get("model"), "segments": len(ref.get("segments") or {}) or None,
                          "books": [Path(b.replace("\\", "/")).name if Path(b.replace("\\", "/")).name != "book"
                                    else Path(b.replace("\\", "/")).parent.name for b in ref.get("built_from") or []],
                          "genuine_take_scores": ref.get("genuine_take_scores"),
                          "impostor_take_scores_by_voice": ref.get("impostor_take_scores_by_voice"),
                          "threshold": ref.get("threshold"),
                          "window_threshold": ref.get("window_threshold"),
                          "take_calibration": ref.get("take_calibration"),
                          "window_calibration": ref.get("window_calibration")}}


# ---------- costs ----------

def costs(books: list[dict]) -> dict:
    import cost_report
    from run_audiobook import LEDGER_CAP_USD, tts_usd
    led = jload(V1 / "spend_ledger.json", {}) or {}
    started = led.get("started_at", "")
    events = []
    for f in sorted(V1.rglob("usage.jsonl")):
        if is_backup(f):
            continue
        where = f.relative_to(V1).parts
        label = where[1] if where[0] == PUBLISHER else where[0]
        for r in usage(f):
            if r.get("operation") == "tts" and r.get("at", "") >= started:
                events.append({"at": r["at"], "book": label, "model": r.get("model"), "usd": round(tts_usd(r), 6),
                               "audio_s": round(r.get("audio_ms", 0) / 1000, 1), "empty": not r.get("output_tokens"),
                               "stage": r.get("stage")})
    events.sort(key=lambda e: e["at"])
    total = sum(e["usd"] for e in events)
    cum, run = [], 0.0
    for e in events:
        run += e["usd"]
        cum.append([e["at"], round(run, 4), e["book"]])
    by_book = Counter()
    for e in events:
        by_book[e["book"]] += e["usd"]
    by_model = Counter()
    for e in events:
        by_model[e["model"]] += e["usd"]
    regen = [e for e in events if e["book"] == "الذكاء" and e["at"] >= "2026-12-12T14:00"]
    # earlier phases (before the production ledger): the source folders' own usage logs, priced by cost_report
    dirs = [Path(f).parent for f in glob.glob(str(RESULT / "**" / "usage.jsonl"), recursive=True)
            if "audiobook_v1" not in f and not is_backup(Path(f))]
    with contextlib.redirect_stdout(io.StringIO()):
        early = cost_report.run(dirs, by=("provider", "model", "operation"))
    produced = [b for b in books if b["cost"] and b["status"] in ("approved", "validated", "review")]
    pages = sum(b["pages"] for b in produced)
    usd = sum(b["cost"]["usd"] for b in produced)
    ocr = next((ln for ln in early["lines"] if ln["operation"] == "ocr"), None)
    return {"ledger_file": "result/audiobook_v1/spend_ledger.json", "started_at": started,
            "budget_usd": 3.00, "cap_usd": LEDGER_CAP_USD, "reserve_unlogged_usd": round(3.00 - LEDGER_CAP_USD, 3),
            "spent_usd": round(total, 4), "requests": len(events),
            "empty_answers": sum(e["empty"] for e in events),
            "left_under_cap_usd": round(LEDGER_CAP_USD - total, 4),
            "cumulative": cum, "by_book": {k: round(v, 4) for k, v in by_book.most_common()},
            "by_model": {k: round(v, 4) for k, v in by_model.items()},
            "regeneration": {"what": "الذكاء narrator corrections and model evaluation (2026-12-12 after 14:00 UTC)",
                             "requests": len(regen), "usd": round(sum(e["usd"] for e in regen), 4),
                             "by_model": {m: round(sum(e["usd"] for e in regen if e["model"] == m), 4)
                                          for m in sorted({e["model"] for e in regen})}},
            "earlier_phases": {"calls": early["calls"], "usd": round(early["usd"], 2), "unpriced": early["unpriced_calls"],
                               "prices_as_of": early["prices_as_of"],
                               "lines": [{k: ln[k] for k in ("provider", "model", "operation", "calls", "usd")}
                                         for ln in early["lines"]]},
            "per_produced_book_usd": round(usd / len(produced), 4) if produced else None,
            "per_produced_page_usd": round(usd / pages, 5) if pages else None,
            "produced_books_priced": [b["title"] for b in produced],
            "ocr_usd_per_call": round(ocr["usd"] / ocr["calls"], 5) if ocr and ocr["calls"] else None,
            "model_prices": [{"model": "gemini-3.1-flash-tts-preview", "input_per_1m": 1.0, "audio_per_1m": 20.0,
                              "status": "production"},
                             {"model": "gemini-3.8-flash-tts", "input_per_1m": 0.5, "audio_per_1m": 9.0,
                              "status": "evaluated, rejected for the narrator", "note": "$1 / $18 from 2027-01-01"}],
            "price_source": "tools/audiobook/run_audiobook.py TTS_PRICES; config/prices.toml"}


# ---------- tests ----------

def tests(run: bool) -> dict | None:
    xml = OUT / "test_results.xml"
    if run:
        subprocess.run([sys.executable, "-m", "pytest", "-q", "src/tests", "--continue-on-collection-errors",
                        f"--junitxml={xml}"], cwd=REPO, capture_output=True, text=True)
    src = xml if xml.exists() else V1 / "junit.xml"
    if not src.exists():
        return None
    import xml.etree.ElementTree as ET
    root = ET.parse(src).getroot()
    suites = [root] if root.tag == "testsuite" else list(root)
    t = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    problems = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            el = case.find(kind)
            if el is not None:
                msg = (el.get("message") or "")[:160]
                problems.append({"test": f"{case.get('classname')}::{case.get('name')}", "kind": kind, "message": msg,
                                 "cause": "hume SDK not installed (Gemini-TTS-only policy)" if "hume" in (el.text or "") + msg else None})
    files = sorted({(c.get("classname") or "").split(".")[-1] for c in root.iter("testcase")})
    return {**t, "passed": t["tests"] - t["failures"] - t["errors"] - t["skipped"], "problems": problems,
            "file": rel(src), "run_at": suites[0].get("timestamp"), "modules": len(files),
            "narrator_v2_tests": sum(1 for c in root.iter("testcase") if "test_narrator_v2" in (c.get("classname") or ""))}


# ---------- pipeline evidence ----------

STAGES = [
    ("pdf", "PDF Input", "إدخال PDF", ["src/pipeline/books.py", "src/pipeline/pages.py"]),
    ("inspect", "PDF Inspection", "فحص ملف PDF", ["src/pipeline/text_layer_trust.py", "src/pipeline/extract.py"]),
    ("ocr", "Arabic OCR", "التعرف الضوئي العربي", ["src/pipeline/ocr_gemini.py", "src/pipeline/ocr_gemini_batch.py",
                                                    "src/pipeline/run_ocr_gemini.py"]),
    ("verify", "Text Verification", "التحقق من النص", ["tools/build_ocr_check.py", "tools/apply_corrections.py",
                                                       "tools/cleanup_book.py", "src/pipeline/toc.py"]),
    ("tashkeel", "Arabic Diacritization", "التشكيل العربي", ["src/pipeline/tashkel.py", "src/pipeline/run_tashkel.py",
                                                            "src/pipeline/speech_form.py", "tools/audiobook/book_fixes.py"]),
    ("characters", "Character Extraction", "استخراج الشخصيات", ["src/pipeline/run_characters.py", "src/pipeline/characters"]),
    ("dialogue", "Dialogue Classification", "تصنيف الحوار", ["src/pipeline/casting.py", "src/pipeline/audiobook.py"]),
    ("voices", "Voice Mapping", "ربط الأصوات", ["config/voice_registry.json", "config/production_profile.json",
                                              "src/pipeline/voice_registry.py", "src/pipeline/production_profile.py"]),
    ("tts", "Gemini TTS", "تحويل النص إلى كلام (Gemini)", ["src/pipeline/tts_gemini.py", "src/pipeline/speak_by_role.py"]),
    ("identity", "Speaker Identity Validation", "التحقق من هوية المتحدث", ["src/pipeline/speaker_id.py",
                                                                          "src/pipeline/narrator_profile.py",
                                                                          "tools/audiobook/narrator_identity.py",
                                                                          "config/narrator_reference/reference.json"]),
    ("audio", "Audio Processing", "معالجة الصوت", ["src/pipeline/audio_qa.py", "src/pipeline/voice_check.py",
                                                 "tools/audiobook/finish_book.py"]),
    ("align", "Whisper Alignment", "المحاذاة بـ Whisper", ["src/pipeline/align_whisper.py", "src/pipeline/timing.py",
                                                         "src/pipeline/timing_repair.py"]),
    ("boundary", "Page Boundary Validation", "التحقق من حدود الصفحات", ["src/pipeline/page_boundary.py",
                                                                        "tools/audiobook/verify_html.py"]),
    ("json", "JSON Artifacts", "ملفات JSON", ["src/pipeline/page-record.schema.json", "src/pipeline/records.py"]),
    ("reader", "Interactive HTML Reader", "القارئ التفاعلي HTML", ["src/pipeline/build_reader.py"]),
]


def pipeline() -> list[dict]:
    out = []
    for key, en, ar, files in STAGES:
        ev = []
        for f in files:
            p = REPO / f
            if p.exists():
                lines = None
                if p.is_file() and p.suffix == ".py":
                    lines = sum(1 for _ in p.open(encoding="utf-8", errors="ignore"))
                ev.append({"file": f, "lines": lines, "dir": p.is_dir()})
        out.append({"key": key, "en": en, "ar": ar, "files": ev, "implemented": len(ev) == len(files),
                    "missing": [f for f in files if not (REPO / f).exists()]})
    return out


# ---------- the page ----------

def logo_svg() -> str:
    s = LOGO_FROM.read_text(encoding="utf-8") if LOGO_FROM.exists() else ""
    m = re.search(r'<svg class="logo".*?</svg>', s, re.S)
    return m.group(0) if m else ""


def collect(run_tests: bool) -> dict:
    books = production_books()
    inv = inventory()
    v = voices()
    c = costs(books)
    t = tests(run_tests)
    ev = jload(V1 / "narrator_v2_checks" / "model_evaluation_2026-12-12.json")
    produced = [b for b in books if b["status"] in ("approved", "validated", "review")]
    p23 = V1 / PUBLISHER / "التسامح"
    fixes = [b["fixes"] | {"title": b["title"]} for b in books if b["fixes"]]
    kpi = {
        "books_discovered": inv["ocr_books"],
        "production_series_books": len(books),
        "completed": len(produced),
        "approved": sum(b["status"] == "approved" for b in books),
        "validated": sum(b["status"] == "validated" for b in books),
        "review": sum(b["status"] == "review" for b in books),
        "staged": sum(b["status"] == "staged" for b in books),
        "remaining_series": sum(b["status"] in ("staged", "pending") for b in books),
        "remaining_discovered": inv["ocr_books"] - len(produced),
        "ocr_pages": inv["ocr_pages"], "ocr_words": inv["ocr_words"],
        "audiobook_pages": sum(b["pages"] for b in produced),
        "audiobook_words": sum(b["words"] for b in produced),
        "audio_s": round(sum(b["audio_s"] for b in produced), 1),
        "characters": sum(b["characters"] or 0 for b in produced),
        "characters_series": sum(b["characters"] or 0 for b in books),
        "voices_approved": v["approved"], "voices_total": len(v["voices"]),
        "pronunciation_fixes": sum(f["say"] for f in fixes),
        "recast_lines": sum(f["recast_lines"] for f in fixes),
        "spent_usd": c["spent_usd"], "per_book_usd": c["per_produced_book_usd"],
        "per_page_usd": c["per_produced_page_usd"],
        "tests_passed": t["passed"] if t else None, "tests_total": t["tests"] if t else None,
        "target_pages": TARGET_PAGES,
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "project": "Arabic Audiobook AI Engine", "organization": "Research Science Investment (RSI)",
        "publisher": PUBLISHER, "kpi": kpi, "books": books, "inventory": inv, "voices": v, "costs": c,
        "tests": t, "model_evaluation": ev, "pipeline": pipeline(), "demo": demo(books),
        "qa": {"fixes": fixes,
               "p23": {"before": rel(p23 / "p23_ending_before.wav"), "after": rel(p23 / "p23_ending_after.wav"),
                       "book": "التسامح", "page": 23,
                       "fix": "src/pipeline/page_boundary.py (ensure_margins) + tools/audiobook/tasamuh_p23_redo.py",
                       "rule": (v["v1"].get("page_boundaries") or {})} if (p23 / "p23_ending_before.wav").exists() else None,
               "qa_reports": {b["title"]: jload(V1 / PUBLISHER / b["title"] / "qa_report.json") for b in books
                              if (V1 / PUBLISHER / b["title"] / "qa_report.json").exists()}},
        "examples": {"rejected_38": rel(V1 / PUBLISHER / "الذكاء" / "book" / "takes" / "narrator-1-4ad4d56cac31.wav"),
                     "prompt_read_aloud_38": rel(V1 / PUBLISHER / "الذكاء" / "book" / "takes" / "narrator-1-5c2b024c15cb.wav"),
                     "passed_31_v2": rel(V1 / PUBLISHER / "الذكاء" / "book" / "takes" / "narrator-v2-2-d33836559c0c.wav")},
        "sources": ["result/audiobook_v1/دار الريادة/*/book (p*.json, cast.json, takes/takes.json, narrator_identity.json, "
                    "html_verify.json, finish_report.json, usage.jsonl)", "result/<publisher>/<book>/p*.json",
                    "config/voice_registry.json", "config/production_profile.json", "config/narrator_profile_v2*.json",
                    "config/narrator_reference/reference.json", "config/book_fixes/*.json",
                    "result/audiobook_v1/spend_ledger.json", "result/page_counts.json",
                    "result/audiobook_v1/narrator_v2_checks/model_evaluation_2026-12-12.json", "dashboard/test_results.xml"],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tests", action="store_true", help="re-run the test suite (local, free) before collecting")
    a = ap.parse_args()
    OUT.mkdir(exist_ok=True)
    data = collect(a.tests)
    (OUT / "dashboard_data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    page = TEMPLATE.read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = page.replace("/*__DATA__*/null", blob).replace("<!--__LOGO__-->", logo_svg())
    (OUT / "rsi-audiobook-dashboard.html").write_text(page, encoding="utf-8")
    k = data["kpi"]
    print(f"wrote {OUT / 'rsi-audiobook-dashboard.html'}  ({len(page) // 1024} KB)")
    print(f"  books: {k['books_discovered']} discovered, {k['completed']} produced ({k['approved']} approved, "
          f"{k['validated']} validated, {k['review']} review), {k['staged']} staged")
    print(f"  pages: {k['audiobook_pages']} audiobook / {k['ocr_pages']} OCR / target {k['target_pages']}")
    print(f"  spend: ${k['spent_usd']} production ledger; tests {k['tests_passed']}/{k['tests_total']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
