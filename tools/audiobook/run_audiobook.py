"""The multi-character audiobook pipeline for a set of books, driven by the Global Voice Registry.

    python tools/audiobook/run_audiobook.py analyze                 # FREE: manifests + audio QA + plan + cost
    python tools/audiobook/run_audiobook.py stage --book الذكاء      # FREE: a copy ready to voice, in the output dir
    python tools/audiobook/run_audiobook.py audition --voice V007 --approve --budget-usd 0.05     (PAID, 1 request)
    python tools/audiobook/run_audiobook.py voice --book الذكاء --approve --budget-usd 0.50       (PAID)

Books: the eight «قيمي» story books of دار الريادة (BOOKS below); --book limits any command to one.
Golden reference: «الأمانة». Its approved recording is never re-voiced or overwritten.

Output (versioned, the source books are never written): result/audiobook_v1/<publisher>/<book>/
    character_manifest.json  dialogue_manifest.json  cast.registry.json  plan.json
    qa_report.json  sync_report.json            (analyze)
    book/                                         (stage: the copy a paid run voices; takes/ copied as cache)
and result/audiobook_v1/summary.json for the dashboard (tools/audiobook/dashboard.py).

Cost control: a paid command needs --approve AND --budget-usd. It records only takes that are not already
in the content-addressed cache (voice + prompt + text + seed), stops before a request that would pass the
budget, refuses voices that are not APPROVED in the registry (audition them first), and resumes where it
stopped. The cost per character is measured from this repo's own usage.jsonl, not assumed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from pipeline import audio_qa, audiobook, casting, production_profile, voice_check, voice_registry  # noqa: E402

PUBLISHER = "دار الريادة"
SRC = REPO / "result" / PUBLISHER
OUT_ROOT = REPO / "result" / "audiobook_v1"
OUT = OUT_ROOT / PUBLISHER
GOLDEN = "الأمانة"
BOOKS = ["الأمانة", "التسامح", "الثقة", "الذكاء", "الشجاعة", "الغضب والجدال", "الغيرة", "حسن الخلق"]
PRICE_FILE_NOTE = "config/prices.toml: gemini-3.1-flash-tts-preview $1/1M input tokens, $20/1M output (audio) tokens"


# ---------- cost ----------

def _records(f: Path):
    """usage.jsonl lines (a blank or half-written line is skipped, not fatal)."""
    for line in f.read_text(encoding="utf-8-sig").splitlines():
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


# Gemini TTS prices, $ per 1M tokens (input text, output audio), by model and effective date
# (ai.google.dev/gemini-api/docs/pricing, read 2026-12-12). A record's own model and time pick the price.
TTS_PRICES = {
    "gemini-3.1-flash-tts-preview": [("0000", 1.00, 20.00)],
    "gemini-3.8-flash-tts": [("0000", 0.50, 9.00), ("2027-01-01", 1.00, 18.00)],
}
LISTEN_PRICES = {
    # the listening review (src/pipeline/listen_review.py, operation "listen"): audio in, JSON out. The pricing
    # page gives one input rate ($0.75 to 2026-12-31, $1.50 from 2027-01-01) and does not break out audio; some
    # Flash models price audio input at 2x text, so it is counted at 2x here (never under).
    "gemini-3.8-flash": [("0000", 1.50, 3.75), ("2027-01-01", 3.00, 7.50)],
}
PAID_OPERATIONS = ("tts", "listen")  # what the spend ledger counts


def tts_usd(r: dict) -> float:
    """Cost of one usage record. An unknown model is priced at the most expensive known rate (never under)."""
    rows = TTS_PRICES.get(r.get("model") or "gemini-3.1-flash-tts-preview") or LISTEN_PRICES.get(r.get("model"))
    if rows is None:
        pin, pout = max(p[1] for v in TTS_PRICES.values() for p in v), max(p[2] for v in TTS_PRICES.values() for p in v)
    else:
        _, pin, pout = [row for row in rows if row[0] <= (r.get("at") or "9999")][-1]
    return (r.get("input_tokens", 0) * pin + r.get("output_tokens", 0) * pout) / 1e6


def measured_cost() -> dict:
    """$ per recorded character, from every paid take this repo made (empty answers included).

    usd_per_char is the 90th percentile of the takes' own $/char, not the mean: the budget guard prices the
    NEXT request with it, and the mean (empty answers and long prompts counted against few characters) said
    $0.0126 for a narrator take that cost $0.0339 (2026-12-13, the run went past the approved $0.02)."""
    n = inp = out = chars = empty = 0
    ms = 0
    usd = 0.0
    rates = []
    for f in SRC.parent.rglob("usage.jsonl"):
        for r in _records(f):
            if r.get("operation") != "tts" or r.get("stage") != "tts-gemini-takes":
                continue
            n += 1
            usd += tts_usd(r)
            if r.get("chars") and r.get("output_tokens"):
                rates.append(tts_usd(r) / r["chars"])
            inp += r.get("input_tokens", 0)
            out += r.get("output_tokens", 0)
            chars += r.get("chars") or 0
            ms += r.get("audio_ms") or 0
            empty += not r.get("output_tokens")
    return {"requests": n, "empty_answers": empty, "input_tokens": inp, "output_tokens": out,
            "chars": chars, "audio_minutes": round(ms / 60000, 1), "usd": round(usd, 4),
            "usd_per_char": float(np.percentile(rates, 90)) if rates else 0.05 / 1000,
            "usd_per_char_mean": usd / chars if chars else 0.0,
            "requests_per_take": round(n / max(1, n - empty), 2), "source": PRICE_FILE_NOTE}


def actual_spend(book: Path, since: str | None = None) -> dict:
    """Real TTS spend logged in a book's usage.jsonl (optionally only after an ISO time)."""
    n, usd = 0, 0.0
    f = book / "usage.jsonl"
    if f.exists():
        for r in _records(f):
            if r.get("operation") in PAID_OPERATIONS and (not since or r.get("at", "") >= since):
                n += 1
                usd += tts_usd(r)
    return {"requests": n, "usd": round(usd, 4)}


# ---------- the $1.00 ledger (user approval 2026-12-11) ----------

LEDGER_CAP_USD = 2.944  # user approved $3.00 total on 2026-12-12 ($0.056 kept back for possibly unlogged requests of stopped jobs)


def ledger_path() -> Path:
    return OUT_ROOT / "spend_ledger.json"


def ledger() -> dict:
    """The approved additional budget and when it started. Every paid request of this tool after
    `started_at` (auditions and bulk takes, in any book) counts against the one cap."""
    f = ledger_path()
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    led = {"cap_usd": LEDGER_CAP_USD, "approved": "2026-12-11, by the user, in chat",
           "started_at": now(), "provider": "gemini TTS only", "runs": []}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(led, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return led


def ledger_spent(led: dict | None = None) -> dict:
    """ACTUAL spend since the ledger started, from every usage.jsonl under result/audiobook_v1."""
    led = led or ledger()
    n = empty = 0
    usd = 0.0
    for f in OUT_ROOT.rglob("usage.jsonl"):
        for r in _records(f):
            if r.get("operation") in PAID_OPERATIONS and r.get("at", "") >= led["started_at"]:
                n += 1
                usd += tts_usd(r)
                empty += not r.get("output_tokens")
    return {"requests": n, "empty_answers": empty, "usd": round(usd, 4),
            "left_usd": round(led["cap_usd"] - usd, 4)}


def ledger_note(kind: str, what: str, before: dict, book: Path | None = None, since: str | None = None) -> dict:
    """Log one run. With book (+ since): the run's cost is that book's own spend, so two books recorded at the
    same time do not each log both books' spend (2026-12-12: الذكاء logged $0.0961 = its $0.0261 + الأمانة's $0.07).
    The total always comes from every usage.jsonl."""
    led = ledger()
    after = ledger_spent(led)
    if book is not None:
        own = actual_spend(book, since=since)
        requests, usd = own["requests"], own["usd"]
    else:
        requests, usd = after["requests"] - before["requests"], round(after["usd"] - before["usd"], 4)
    led["runs"].append({"at": now(), "kind": kind, "what": what,
                        "requests": requests, "usd": usd, "total_usd": after["usd"]})
    ledger_path().write_text(json.dumps(led, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return dict(after, run_requests=requests, run_usd=usd)


def ledger_budget(limit_usd: float, usd_per_char: float, max_requests: int | None, run_cap_usd: float | None = None,
                  book: Path | None = None):
    """A speak_by_role.Budget that also re-reads the ACTUAL spend before every request and stops
    before the request whose estimate would carry the total past the $1.00 cap."""
    from pipeline import speak_by_role

    start, started = ledger_spent()["usd"], now()

    def run_spent(total: float) -> float:
        # with book: what THIS book has spent since the run started (its own usage.jsonl), so two books recorded
        # at the same time do not count each other's spend (2026-12-12: الثقة stopped at $0.36 = both books)
        return actual_spend(book, since=started)["usd"] if book is not None else total - start

    class LedgerBudget(speak_by_role.Budget):
        def before_request(self, chars: int) -> None:
            led = ledger()
            spent = ledger_spent(led)
            cost = chars * self.usd_per_char
            # run_cap_usd: the ACTUAL spend of this run (ledger, not the estimate) stays under what the user approved
            mine = run_spent(spent["usd"])
            if run_cap_usd is not None and mine + cost > run_cap_usd:
                raise speak_by_role.BudgetExceeded(
                    f"next request (~${cost:.4f}) would carry this run's actual spend "
                    f"${mine:.4f} past the approved ${run_cap_usd:.2f}")
            print(f"  [ledger] actual spend so far ${spent['usd']:.4f} of ${led['cap_usd']:.2f} "
                  f"({spent['requests']} requests); next ~${cost:.4f}", flush=True)
            if spent["usd"] + cost > led["cap_usd"]:
                raise speak_by_role.BudgetExceeded(
                    f"next request (~${cost:.4f}) would carry the actual total ${spent['usd']:.4f} past the "
                    f"approved ${led['cap_usd']:.2f}")
            super().before_request(chars)

    return LedgerBudget(limit_usd, usd_per_char, max_requests)


# ---------- analyze ----------

def calibration(reg: dict, built: dict) -> tuple[dict, dict]:
    """Similarity calibrated on books voiced by takes OTHER than the golden one (the references are cut
    from the golden takes, so using its own segments would flatter the score)."""
    refs = audio_qa.references(reg, REPO)
    by_voice = {p["provider_voice_name"]: p["voice_id"] for p in reg["voices"]}
    labelled = []
    for name, b in built.items():
        if name == GOLDEN:
            continue
        pages = audiobook.load_pages(SRC / name)
        if not all(r.get("align") == audiobook.TAKE_ALIGN for r in pages.values() if r.get("tokens")):
            continue
        for page, rec in pages.items():
            if not rec.get("audio") or not rec.get("cast"):
                continue
            x, rate, _ = audio_qa.read_wav(SRC / name / rec["audio"])
            for a, bb, _role, voice in rec["cast"]:
                seg = audio_qa.segment_audio(rec, x, a, bb)
                e = None if seg is None or len(seg) < SR_MIN else audio_qa.embedding(seg)
                if e is not None and by_voice.get(voice) in refs:
                    labelled.append((by_voice[voice], e))
    cal = audio_qa.calibrate(labelled, refs) if labelled else {}
    return cal, refs


SR_MIN = audio_qa.SR  # at least 1 s of audio for an embedding


def qa_book(name: str, built: dict, reg: dict, cal: dict, refs: dict) -> dict:
    book = SRC / name
    prof = voice_registry.profiles(reg)
    pages = audiobook.load_pages(book)
    page_reports, pcm = [], {}
    for page, rec in pages.items():
        r = audio_qa.check_page(rec, book)
        if "_pcm" in r:
            pcm[page] = r.pop("_pcm")
        page_reports.append(r)
    # segments: voice vs registry, loudness per voice, similarity, pitch
    segs = built["segments"]
    loud, f0s, seg_rows = defaultdict(list), defaultdict(list), []
    for s in segs:
        rec = pages[s["page_number"]]
        if s["page_number"] not in pcm or not s["token_ids"]:
            continue
        ids = {t["id"]: i for i, t in enumerate(rec["tokens"])}
        idx = [ids[t] for t in s["token_ids"] if t in ids]
        if not idx:
            continue
        audio = audio_qa.segment_audio(rec, pcm[s["page_number"]], min(idx), max(idx) + 1)
        row = {"segment_id": s["segment_id"], "page": s["page_number"], "speaker": s["speaker_name"],
               "target": s["global_voice_id"], "recorded_voice": s["current_audio"]["provider_voice"],
               "voice_ok": s["current_audio"]["status"] in ("ok", "per-request (drift risk)"),
               "status": s["current_audio"]["status"]}
        if audio is not None and len(audio) > SR_MIN // 2:
            db = audio_qa.active_db(audio, audio_qa.SR)
            f0 = voice_check.median_f0(audio, audio_qa.SR)
            row.update({"speech_dbfs": None if db is None else round(db, 1),
                        "f0_hz": None if f0 is None else round(f0, 1)})
            if db is not None:
                loud[s["provider_voice"]].append(db)
            if f0:
                f0s[s["current_audio"]["provider_voice"]].append(f0)
            if cal and len(audio) >= SR_MIN:
                e = audio_qa.embedding(audio)
                if e is not None:
                    scores = {v: cal["sim"].cos(e, r) for v, r in refs.items()}
                    near = max(scores, key=scores.get)
                    tgt = s["global_voice_id"]
                    row["similarity_to_target"] = round(scores[tgt], 3) if tgt in scores else None
                    row["nearest_reference"] = near
                    row["similarity_flag"] = bool(tgt in scores and (scores[tgt] < cal["threshold"] or near != tgt))
        seg_rows.append(row)
    for row in seg_rows:
        med = statistics.median(loud[prof[row["target"]]["provider_voice_name"]]) if loud.get(
            prof[row["target"]]["provider_voice_name"]) else None
        if med is not None and row.get("speech_dbfs") is not None and abs(row["speech_dbfs"] - med) > audio_qa.LOUDNESS_DEV_DB:
            row["loudness_flag"] = f"{row['speech_dbfs'] - med:+.1f} dB from the voice's median"
    pitch = {v: {"segments": len(fs), "median_hz": round(statistics.median(fs), 1),
                 "spread_st": round(voice_check.semitones(max(fs), min(fs)), 2)} for v, fs in f0s.items() if fs}
    # aggregate
    timing = Counter()
    ts_issues = []
    for r in page_reports:
        for k, v in (r.get("timing") or {}).items():
            timing[k] += v
        ts_issues += [f"p{r['page']}: {i}" for i in r.get("timestamp_issues", [])]
    speech = [r["speech_dbfs"] for r in page_reports if r.get("speech_dbfs") is not None and not r.get("empty")]
    corr = [r["correspondence"]["match"] for r in page_reports if r.get("correspondence", {}).get("match") is not None]
    unresolved = []
    for r in page_reports:
        unresolved += [{"page": r["page"], "severity": "error", "what": i} for i in r["issues"]]
        unresolved += [{"page": r["page"], "severity": "warning", "what": w} for w in r["warnings"]]
    for row in seg_rows:
        if not row["voice_ok"]:
            unresolved.append({"page": row["page"], "severity": "error",
                               "what": f"{row['speaker']}: recorded with {row['recorded_voice']}, registry wants "
                                       f"{row['target']} ({prof[row['target']]['provider_voice_name']})"})
        if row.get("loudness_flag"):
            unresolved.append({"page": row["page"], "severity": "warning",
                               "what": f"{row['speaker']}: loudness {row['loudness_flag']}"})
    narrator_spread = pitch.get(prof["V001"]["provider_voice_name"], {}).get("spread_st")
    voiced_by_takes = all(r.get("align") == audiobook.TAKE_ALIGN for r in pages.values() if r.get("tokens"))
    qa = {
        "book": name, "generated_at": now(), "voiced_by_takes": voiced_by_takes,
        "pages": len(pages), "pages_with_audio": sum(1 for r in pages.values() if r.get("audio")),
        "audio_seconds": round(sum(r.get("duration_ms", 0) for r in page_reports) / 1000, 1),
        "errors": sum(1 for u in unresolved if u["severity"] == "error"),
        "warnings": sum(1 for u in unresolved if u["severity"] == "warning"),
        "clipping_pages": sum(1 for r in page_reports if (r.get("clipped_fraction") or 0) > audio_qa.CLIP_FRACTION),
        "page_loudness_dbfs": {"median": round(statistics.median(speech), 1) if speech else None,
                               "min": round(min(speech), 1) if speech else None,
                               "max": round(max(speech), 1) if speech else None},
        "text_audio_match": {"median": round(statistics.median(corr), 3) if corr else None,
                             "min": round(min(corr), 3) if corr else None, "pages": len(corr)},
        "segments_checked": len(seg_rows),
        "segments_voice_mismatch": sum(1 for r in seg_rows if not r["voice_ok"]),
        "segments_similarity_flag": sum(1 for r in seg_rows if r.get("similarity_flag")),
        "segments_with_similarity": sum(1 for r in seg_rows if "similarity_flag" in r),
        "pitch_by_voice": pitch, "narrator_pitch_spread_st": narrator_spread,
        "unresolved": unresolved, "pages_detail": page_reports, "segments_detail": seg_rows,
    }
    sync = {"book": name, "tokens": timing.get("tokens", 0), "measured": timing.get("measured", 0),
            "interpolated": timing.get("interpolated", 0), "untimed": timing.get("untimed", 0),
            "timestamp_issues": ts_issues,
            "note": ("measured = the word was matched to a word Whisper heard (t_src anchor); interpolated = "
                     "placed between measured neighbours; untimed = no time, the reader shows it unhighlighted")}
    return qa, sync


PRE_EXISTING = {  # failing before this work too (checked against git HEAD, 2026-12-11)
    "test_books.py": "Windows path separators in an expected path",
    "test_build_context_review.py": "Windows path separators in an expected path",
    "test_main_work_dir.py": "pypdf is not installed in this Python",
    "test_ocr_resumability.py": "pypdf is not installed in this Python",
    "test_ratelimit_batch.py": "pypdf is not installed in this Python",
    "test_text_layer_trust.py": "pypdf is not installed in this Python",
}


def junit_summary(path: Path) -> dict | None:
    """Counts from `pytest --junitxml`, with every failure named and marked new or pre-existing."""
    if not path.exists():
        return None
    import xml.etree.ElementTree as ET
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root)
    out = {"run_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
           "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "audiobook_tests": 0, "audiobook_passed": 0,
           "problems": []}
    for suite in suites:
        for case in suite.iter("testcase"):
            where = f"{case.get('classname') or ''} {case.get('name') or ''}"
            file = next((f for f in PRE_EXISTING if f[:-3] in where), where)
            bad = case.find("failure") if case.find("failure") is not None else case.find("error")
            skipped = case.find("skipped") is not None
            mine = "test_audiobook" in (case.get("classname") or "")
            out["audiobook_tests"] += mine
            if bad is not None:
                out["failed" if bad.tag == "failure" else "errors"] += 1
                out["problems"].append({"test": f"{case.get('classname')}::{case.get('name')}",
                                        "kind": bad.tag, "pre_existing": PRE_EXISTING.get(file)})
            elif skipped:
                out["skipped"] += 1
            else:
                out["passed"] += 1
                out["audiobook_passed"] += mine
    out["new_problems"] = sum(1 for p in out["problems"] if not p["pre_existing"])
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cmd_analyze(args) -> int:
    t0 = time.time()
    reg = voice_registry.load()
    problems = voice_registry.check(reg)
    if problems:
        print("registry problems:", *problems, sep="\n  ")
        return 1
    reg = production_profile.registry_view(reg)  # APPROVED_BASELINE_V1: approved voices, narrator-first
    overrides = casting.load_overrides()
    books = args.book or BOOKS
    built = {}
    for name in books:
        built[name] = audiobook.build(SRC / name, reg, overrides, OUT / name, golden=(name == GOLDEN))
        p = built[name]["plan"]
        print(f"{name:16} {len([c for c in built[name]['characters'] if c['has_dialogue']]):>3} speaking  "
              f"{p['takes_cached']:>2}/{p['takes_total']:<2} takes cached  {p['chars_to_record']:>6} chars to record",
              flush=True)
    cal, refs = calibration(reg, built)
    if cal:
        print(f"similarity calibration: nearest-reference accuracy {cal['nearest_reference_accuracy']:.0%} on "
              f"{cal['segments']} segments, EER {cal['eer']:.0%}, AUC {cal['auc']}", flush=True)
    cost = measured_cost()
    summary_books = []
    for name in books:
        qa, sync = qa_book(name, built[name], reg, cal, refs)
        audiobook.write_json(OUT / name / "qa_report.json", qa)
        audiobook.write_json(OUT / name / "sync_report.json", sync)
        b = built[name]
        plan = b["plan"]
        cmf = b["characters"]
        summary_books.append({
            "book": name, "golden": name == GOLDEN, "stories": b["stories"], "pages": qa["pages"],
            "audio_seconds": qa["audio_seconds"], "voiced_by_takes": qa["voiced_by_takes"],
            "characters": len(cmf), "speaking": sum(c["has_dialogue"] for c in cmf),
            "voices": sorted({c["global_voice_id"] for c in cmf if c["global_voice_id"]} | {"V001"}),
            "cast": [{k: c[k] for k in ("character_name", "global_voice_id", "voice_role", "provider_voice",
                                         "voice_approval", "dialogue_segment_count", "verification_status",
                                         "cast_reason", "story_titles")} for c in cmf if c["has_dialogue"]],
            "segments": len(b["segments"]),
            "dialogue_segments": sum(s["speaker_id"] not in ("narrator", "group") for s in b["segments"]),
            "segment_status": dict(Counter(s["current_audio"]["status"] for s in b["segments"])),
            "emotions": dict(Counter(s["emotion"] for s in b["segments"] if s["speaker_id"] not in ("narrator", "group"))),
            "golden_exceptions": [s["golden_exception"] for s in b["segments"] if s.get("golden_exception")],
            "plan": {k: v for k, v in plan.items() if k != "takes"},
            "plan_takes": [{k: t[k] for k in ("take", "voice_id", "voice", "approval", "chars", "cached")} for t in plan["takes"]],
            "estimated_usd": round(plan["chars_to_record"] * cost["usd_per_char"], 4),
            "qa": {k: qa[k] for k in ("errors", "warnings", "clipping_pages", "page_loudness_dbfs", "text_audio_match",
                                      "segments_checked", "segments_voice_mismatch", "segments_similarity_flag",
                                      "segments_with_similarity", "pitch_by_voice", "narrator_pitch_spread_st")},
            "unresolved_top": qa["unresolved"][:60],
            "sync": {k: sync[k] for k in ("tokens", "measured", "interpolated", "untimed")},
            "timestamp_issues": len(sync["timestamp_issues"]),
            "actual_spend_all_time": actual_spend(SRC / name),
        })
    tests = junit_summary(OUT_ROOT / "junit.xml")
    summary = {
        "generated_at": now(), "publisher": PUBLISHER, "registry_version": reg["registry_version"],
        "golden": GOLDEN, "books": summary_books, "cost_model": cost,
        "similarity": {k: v for k, v in cal.items() if k != "sim"} if cal else None,
        "registry": [{k: p.get(k) for k in ("voice_id", "role", "provider_voice_name", "approval_status",
                                             "reference_audio_path", "speaking_style", "note")} for p in reg["voices"]],
        "voices_in_use": sorted({v for b in summary_books for v in b["voices"]}),
        "tests": tests,
        "processing_seconds": round(time.time() - t0, 1),
    }
    audiobook.write_json(OUT_ROOT / "summary.json", summary)
    total = sum(b["plan"]["chars_to_record"] for b in summary_books)
    print(f"\nplan: {sum(b['plan']['takes_to_record'] for b in summary_books)} takes, {total} chars, "
          f"~${total * cost['usd_per_char']:.2f} at the measured ${cost['usd_per_char'] * 1000:.4f}/1k chars"
          f"\nwrote {OUT_ROOT.relative_to(REPO)}/summary.json ({summary['processing_seconds']} s)")
    return 0


# ---------- stage / paid ----------

def stage(name: str) -> Path:
    """A copy of the book to voice: page records, images, the registry cast, and the existing takes as cache.
    The source book is not touched; the golden book is refused (its approved recording stays)."""
    if name == GOLDEN:
        raise SystemExit("الأمانة is the golden reference: it is not re-voiced")
    src, dst = SRC / name, OUT / name / "book"
    if not (OUT / name / "cast.registry.json").exists():
        raise SystemExit("run analyze first")
    dst.mkdir(parents=True, exist_ok=True)
    for f in list(src.glob("p[0-9][0-9][0-9].json")) + [src / "book.json"]:
        if f.exists() and not (dst / f.name).exists():
            shutil.copy2(f, dst / f.name)
    for d in ("pages", "takes"):
        if (src / d).is_dir() and not (dst / d).exists():
            shutil.copytree(src / d, dst / d)
    cast = json.loads((OUT / name / "cast.registry.json").read_text(encoding="utf-8"))
    production_profile.apply_to_cast(cast)
    cast["voice_reference"] = "../../../../" + production_profile.load()["generation"]["voice_reference"]
    (dst / "cast.json").write_text(json.dumps(cast, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    sys.path.insert(0, str(REPO / "work" / "audio"))
    from run_books import toc_in_reading_order  # the same step the standard voicing run applies
    changed = toc_in_reading_order(dst)
    print(f"staged {dst.relative_to(REPO)}  (contents page re-ordered: {changed})")
    return dst


def cmd_stage(args) -> int:
    for name in args.book or [b for b in BOOKS if b != GOLDEN]:
        stage(name)
    return 0


def _paid_guard(args) -> None:
    if not args.approve or args.budget_usd is None:
        raise SystemExit("a paid command needs --approve and --budget-usd (run `analyze` first for the estimate)")


def cmd_voice(args) -> int:
    _paid_guard(args)
    from pipeline import speak_by_role, usage, build_reader
    cost = measured_cost()
    reg = voice_registry.load()
    for name in args.book or []:
        dst = OUT / name / "book"
        if not dst.exists():
            dst = stage(name)
        cast = json.loads((dst / "cast.json").read_text(encoding="utf-8"))
        drift = production_profile.check_cast(cast)
        if drift and not args.allow_profile_change:
            raise SystemExit(f"{name}: the cast differs from the approved production profile:\n  "
                             + "\n  ".join(drift) + "\nA change needs the user's approval (--allow-profile-change).")
        pending = [r for r, v in cast["roles"].items() if v.get("approval_status") != voice_registry.APPROVED]
        if pending and not args.allow_pending:
            raise SystemExit(f"{name}: voices not approved yet: {pending}. Audition them first.")
        speak_by_role.BUDGET = ledger_budget(args.budget_usd, cost["usd_per_char"], args.max_requests,
                                             run_cap_usd=args.budget_usd)
        started = now()
        before = ledger_spent()
        try:
            with usage.recording(dst, "tts-gemini-takes"):
                summary = speak_by_role.voice_book(speak_by_role.make_client(), dst)
        except speak_by_role.BudgetExceeded as e:
            total = ledger_note("voice (stopped)", name, before)
            print(f"STOPPED before passing the budget: {e}. Recorded takes are kept; run again to resume. "
                  f"Ledger total ${total['usd']}")
            return 2
        total = ledger_note("voice", name, before)
        print(f"ledger: ${total['usd']} spent of ${LEDGER_CAP_USD:.3f}, ${total['left_usd']} left")
        spent = actual_spend(dst, since=started)
        print(f"{name}: {summary['takes']} takes, actual ${spent['usd']} in {spent['requests']} requests "
              f"(estimate ${speak_by_role.BUDGET.estimated_usd:.4f})")
        build_reader.build(dst)
    return 0


def cmd_audition(args) -> int:
    _paid_guard(args)
    from pipeline import speak_by_role, usage
    from pipeline.run_speak_cast import _write_wav, role_prompt, role_seed
    reg = voice_registry.load()
    p = voice_registry.profiles(reg)[args.voice]
    text = args.text or "كَانَ يَا مَا كَانَ، فِي قَرْيَةٍ صَغِيرَةٍ، وَلَدٌ يُحِبُّ القِرَاءَةَ كَثِيرًا."
    role = {"voice": p["provider_voice_name"], "style": p["approved_prompt"]}
    if p["approval_status"] == voice_registry.APPROVED:
        raise SystemExit(f"{args.voice} is already approved: an approved voice is never re-auditioned")
    out = OUT_ROOT / "auditions"
    wav = out / f"{args.voice}_{p['role'].lower()}_{p['provider_voice_name']}.wav"
    if wav.exists() and not args.again:
        print(f"{wav.relative_to(REPO)} exists (cached, not paid again); --again to record a new one")
        return 0
    budget = ledger_budget(args.budget_usd, measured_cost()["usd_per_char"], 1)
    try:
        budget.before_request(len(text))
    except speak_by_role.BudgetExceeded as e:
        print(f"NOT SENT: {e}")
        return 2
    out.mkdir(parents=True, exist_ok=True)
    before = ledger_spent()
    from pipeline.tts_gemini import NoAudioReturned
    try:
        with usage.recording(out, "tts-audition"):
            pcm, _ = speak_by_role.synthesize(speak_by_role.make_client(), text, role["voice"],
                                              role_prompt(role), seed=role_seed(p["cast_role"], role))
    except NoAudioReturned:
        pcm = b""
    total = ledger_note("audition", args.voice, before)
    if not pcm:
        print(f"{args.voice}: EMPTY answers only (billed). Ledger ${total['usd']}, ${total['left_usd']} left")
        return 3
    _write_wav(wav, pcm)
    (wav.with_suffix(".json")).write_text(json.dumps(
        {"voice_id": args.voice, "role": p["role"], "provider_voice": p["provider_voice_name"],
         "model": p["model"], "text": text, "prompt": role_prompt(role),
         "seed": role_seed(p["cast_role"], role), "recorded_at": now()},
        ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{args.voice}: {wav.relative_to(REPO)}. Ledger ${total['usd']} spent, ${total['left_usd']} left")
    return 0


APPROVALS = REPO / "config" / "voice_approvals.json"


def cmd_approve(args) -> int:
    """Record that a PERSON listened to a new voice's audition and approved it. Automated checks
    (check_auditions.py) never approve a voice; this command is the only way, and it needs --listened."""
    if not args.listened or not args.by:
        raise SystemExit("approve needs --listened and --by NAME: a voice is approved by a person listening, "
                         "never by the automated metrics")
    reg = voice_registry.load()
    p = voice_registry.profiles(reg)[args.voice]
    wav = OUT_ROOT / "auditions" / f"{args.voice}_{p['role'].lower()}_{p['provider_voice_name']}.wav"
    if not wav.exists():
        raise SystemExit(f"no audition for {args.voice}: record it first (run_audiobook.py audition)")
    check = OUT_ROOT / "auditions" / "check.json"
    auto = None
    if check.exists():
        auto = json.loads(check.read_text(encoding="utf-8"))["new"].get(args.voice, {}).get("automated")
    if auto == "FAIL" and not args.override_fail:
        raise SystemExit(f"{args.voice}: the automated check FAILED; re-record it, or pass --override-fail "
                         f"if you listened and judge the failure wrong")
    appr = json.loads(APPROVALS.read_text(encoding="utf-8")) if APPROVALS.exists() else {}
    appr[args.voice] = {"approved_by": args.by, "at": now(), "listened": True,
                        "audition": wav.relative_to(REPO).as_posix(), "sha256": voice_registry.sha256_file(wav),
                        "provider_voice": p["provider_voice_name"], "automated_check": auto,
                        "note": args.note or ""}
    APPROVALS.write_text(json.dumps(appr, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{args.voice} approved by {args.by}; run tools/audiobook/recover_voices.py to update the registry")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("analyze", "stage", "voice", "audition", "approve"):
        s = sub.add_parser(c)
        s.add_argument("--book", action="append")
        s.add_argument("--approve", action="store_true")
        s.add_argument("--budget-usd", type=float)
        s.add_argument("--max-requests", type=int)
        s.add_argument("--allow-pending", action="store_true")
        s.add_argument("--voice")
        s.add_argument("--text")
        s.add_argument("--again", action="store_true")
        s.add_argument("--listened", action="store_true")
        s.add_argument("--by")
        s.add_argument("--note")
        s.add_argument("--override-fail", action="store_true")
        s.add_argument("--allow-profile-change", action="store_true")
    args = ap.parse_args()
    return {"analyze": cmd_analyze, "stage": cmd_stage, "voice": cmd_voice, "audition": cmd_audition,
            "approve": cmd_approve}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
