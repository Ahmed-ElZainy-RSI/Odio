"""Build the management quality dashboard from result/audiobook_v1/summary.json (real measurements only).

    python tools/audiobook/dashboard.py     ->  result/audiobook_v1/dashboard/index.html (+ audio/ reference clips)

Every number on the page is read from summary.json, which `run_audiobook.py analyze` writes from the books'
files; nothing is typed in by hand. Open the page directly; the reference clips sit beside it in audio/.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "result" / "audiobook_v1"
OUT = ROOT / "dashboard"
TEMPLATE = Path(__file__).with_name("dashboard_template.html")


def data() -> dict:
    s = json.loads((ROOT / "summary.json").read_text(encoding="utf-8"))
    books = s["books"]
    takes_total = sum(b["plan"]["takes_total"] for b in books)
    takes_cached = sum(b["plan"]["takes_cached"] for b in books)
    seg_status = {}
    for b in books:
        for k, v in b["segment_status"].items():
            seg_status[k] = seg_status.get(k, 0) + v
    sync = {k: sum(b["sync"][k] for b in books) for k in ("tokens", "measured", "interpolated", "untimed")}
    pending_needed = sorted({t["voice_id"] for b in books for t in b["plan_takes"]
                             if not t["cached"] and t["approval"] != "APPROVED"})
    reg = {r["voice_id"]: r for r in s["registry"]}
    clips = []
    (OUT / "audio").mkdir(parents=True, exist_ok=True)
    for r in s["registry"]:
        if r["approval_status"] == "APPROVED" and r.get("reference_audio_path"):
            src = REPO / r["reference_audio_path"]
            shutil.copy2(src, OUT / "audio" / src.name)
            clips.append({"id": r["voice_id"], "role": r["role"], "voice": r["provider_voice_name"],
                          "file": f"audio/{src.name}", "style": r["speaking_style"]})
    return {
        "generated_at": s["generated_at"], "registry_version": s["registry_version"], "golden": s["golden"],
        "totals": {
            "books": len(books), "pages": sum(b["pages"] for b in books),
            "stories": sum(b["stories"] for b in books),
            "characters": sum(b["characters"] for b in books), "speaking": sum(b["speaking"] for b in books),
            "audio_minutes": round(sum(b["audio_seconds"] for b in books) / 60, 1),
            "approved_voices": sum(r["approval_status"] == "APPROVED" for r in s["registry"]),
            "registry_voices": len(s["registry"]), "voices_in_use": len(s["voices_in_use"]),
            "segments": sum(b["segments"] for b in books),
            "dialogue_segments": sum(b["dialogue_segments"] for b in books),
            "segment_status": seg_status, "takes_total": takes_total, "takes_cached": takes_cached,
            "takes_to_record": takes_total - takes_cached,
            "chars_to_record": sum(b["plan"]["chars_to_record"] for b in books),
            "estimated_usd": round(sum(b["estimated_usd"] for b in books), 2),
            "spent_so_far_usd": round(sum(b["actual_spend_all_time"]["usd"] for b in books), 2),
            "errors": sum(b["qa"]["errors"] for b in books), "warnings": sum(b["qa"]["warnings"] for b in books),
            "timestamp_issues": sum(b["timestamp_issues"] for b in books), "sync": sync,
            "pending_needed": [{"id": v, "role": reg[v]["role"], "voice": reg[v]["provider_voice_name"]}
                               for v in pending_needed],
            "processing_seconds": s["processing_seconds"],
        },
        "cost_model": s["cost_model"], "similarity": s["similarity"], "tests": s["tests"],
        "books": [{k: b[k] for k in ("book", "golden", "stories", "pages", "audio_seconds", "voiced_by_takes",
                                     "characters", "speaking", "segments", "dialogue_segments", "segment_status",
                                     "plan", "estimated_usd", "qa", "sync", "timestamp_issues", "cast",
                                     "golden_exceptions", "emotions", "plan_takes")} for b in books],
        "registry": s["registry"], "clips": clips,
    }


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    d = data()
    blob = json.dumps(d, ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*DATA*/null", blob)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "index.html").write_text(html, encoding="utf-8")
    print(f"wrote {(OUT / 'index.html').relative_to(REPO)} ({len(html) // 1024} KB) + {len(d['clips'])} clips")
    return 0


if __name__ == "__main__":
    sys.exit(main())
