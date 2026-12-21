"""The playable voice preview: every approved voice (الأمانة) and every new-voice audition, with the
automated check (check_auditions.py) next to each, for a person to approve by ear.

    python tools/audiobook/build_voice_preview.py

Writes result/audiobook_v1/voice_preview/index.html + audio/*.wav (local files, no paid call).
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pipeline import voice_registry  # noqa: E402
from check_auditions import MUST_DIFFER  # noqa: E402

AUD = REPO / "result" / "audiobook_v1" / "auditions"
OUT = REPO / "result" / "audiobook_v1" / "voice_preview"
LEDGER = REPO / "result" / "audiobook_v1" / "spend_ledger.json"

ROLE_AR = {
    "NARRATOR": "الراوي", "MOTHER": "الأم", "BOY_PRIMARY": "الولد الأول", "GIRL_PRIMARY": "البنت الصغيرة",
    "BOY_SECONDARY": "الولد الثاني", "GIRL_SECONDARY": "البنت الكبرى", "FATHER": "الأب",
    "MALE_TEACHER": "المعلّم", "FEMALE_TEACHER": "المعلّمة", "SHOPKEEPER": "صاحب المتجر",
    "ADULT_MAN": "رجل بالغ", "ADULT_WOMAN": "امرأة بالغة (ليست الأم)", "KING": "الملك", "MINISTER": "الوزير",
    "BIRD": "العصفورة", "TURTLE": "السلحفاة", "TREE_PRIMARY": "الشجرة الطيبة (الصنوبر)",
    "TREE_SECONDARY": "الشجرة الحازمة (البلوط)", "TREE_TERTIARY": "الشجرة الحذرة (السنديان)",
    "WIND": "الرياح", "THIEF": "اللص",
}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    cf = AUD / "check.json"
    check = json.loads(cf.read_text(encoding="utf-8")) if cf.exists() else None
    texts = json.loads((AUD / "audition_texts.json").read_text(encoding="utf-8"))
    reg = voice_registry.load()
    prof = voice_registry.profiles(reg)
    led = json.loads(LEDGER.read_text(encoding="utf-8"))
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "audio").mkdir(parents=True)
    approved, new = [], []
    for vid, pr in prof.items():
        if pr["approval_status"] != voice_registry.APPROVED:
            continue
        a = (check or {}).get("approved", {}).get(vid, {})
        shutil.copy2(REPO / pr["reference_audio_path"], OUT / "audio" / f"{vid}.wav")
        approved.append({"id": vid, "role": ROLE_AR.get(pr["role"], pr["role"]), "voice": pr["provider_voice_name"],
                         "f0": a.get("f0_hz"), "wpm": a.get("pacing_wpm"), "heard": a.get("heard"),
                         "src": f"audio/{vid}.wav"})
    for wav in sorted(AUD.glob("V0*_*.wav")):
        meta = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
        vid = meta["voice_id"]
        shutil.copy2(wav, OUT / "audio" / f"{vid}.wav")
        r = (check or {}).get("new", {}).get(vid)
        if not r:  # the local QA has not finished: the page shows the clip, marked QA pending
            new.append({"id": vid, "role": ROLE_AR.get(prof[vid]["role"], prof[vid]["role"]),
                        "voice": meta["provider_voice"], "book": texts[vid]["book"], "speaker": texts[vid]["speaker"],
                        "text": meta["text"], "src": f"audio/{vid}.wav", "auto": "PENDING", "fail": [], "warn": [],
                        "wer": None, "cer": None, "heard": "", "f0": None, "wpm": None, "db": None, "sec": None,
                        "brief": prof[vid]["performance_brief"],
                        "differ": [{"id": k, "role": ROLE_AR.get(prof[k]["role"], prof[k]["role"]), "st": None,
                                    "sim": None, "src": f"audio/{k}.wav"} for k in MUST_DIFFER.get(vid, [])]})
            continue
        w, s = r["words"], r["signal"]
        new.append({
            "id": vid, "role": ROLE_AR.get(r["role"], r["role"]), "voice": r["provider_voice"],
            "book": texts[vid]["book"], "speaker": texts[vid]["speaker"], "text": r["text"],
            "src": f"audio/{vid}.wav", "auto": r["automated"], "fail": r["fail"], "warn": r["warn"],
            "wer": w["wer"], "cer": w["cer"], "heard": w["heard"], "f0": r["f0_hz"], "wpm": r["pacing_wpm"],
            "db": s["speech_dbfs"], "sec": s["seconds"], "brief": prof[vid]["performance_brief"],
            "differ": [{"id": k, "role": ROLE_AR.get(prof[k]["role"], prof[k]["role"]),
                        "st": d["pitch_semitones"], "sim": d["timbre_similarity"],
                        "src": f"audio/{k}.wav"} for k, d in r["must_differ_from"].items()],
        })
    spent = sum(x["usd"] for x in led["runs"])
    data = {"approved": approved, "new": new, "qa": bool(check),
            "summary": check["summary"] if check else {"PASS": [], "WARNING": [], "FAIL": []},
            "spent": round(spent, 4), "cap": led["cap_usd"],
            "speaker_model": check["speaker_model"] if check else "the local QA is still running",
            "pron": check["pronunciation_limit"] if check else "results will be added when it finishes",
            "model": reg["voices"][0]["model"]}
    tpl = (Path(__file__).resolve().parent / "voice_preview_template.html").read_text(encoding="utf-8")
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (OUT / "index.html").write_text(tpl.replace("/*DATA*/null", js), encoding="utf-8")
    print(f"wrote {OUT.relative_to(REPO)}: {len(approved)} approved + {len(new)} new voices")
    return 0


if __name__ == "__main__":
    sys.exit(main())
