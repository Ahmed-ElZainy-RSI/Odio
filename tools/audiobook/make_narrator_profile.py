"""Write config/narrator_profile_v2.json (NARRATOR_CONSISTENCY_V2, CANDIDATE) with every hash filled in.

    python tools/audiobook/make_narrator_profile.py

Run once per profile version. The prompts below are the user's texts of 2026-12-12, unchanged.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from pipeline import narrator_profile as npf  # noqa: E402

EN = """You are the permanent professional male narrator of an Arabic educational children's audiobook series.

Speak exclusively in clear Modern Standard Arabic.

Maintain the same mature, warm, calm, friendly, and moderately deep vocal identity throughout all recordings.

Never change your perceived age, gender, accent, vocal timbre, or speaker identity.

Read at a consistent, moderate pace, with natural articulation and gentle emotional expression.

Do not imitate characters, exaggerate emotions, shout, whisper, or switch into regional dialects.

Respect Arabic diacritics and grammatical context.

Read every word completely without omissions, repetitions, or additions.

Every recording should sound like the same professional narrator continuing the same audiobook session.

Do not read the instructions aloud.

Text:
"""

AR = """أنت راوٍ عربي محترف ومتخصص في قراءة القصص التربوية والتعليمية للأطفال.

الهوية الصوتية:
- صوت رجل بالغ، دافئ، هادئ، واثق، ومريح للاستماع.
- طبقة صوت متوسطة تميل إلى العمق دون مبالغة.
- صوت بشري طبيعي واحترافي، بعيد عن الأداء الآلي.
- الحفاظ على نفس البصمة الصوتية في جميع الصفحات والقصص والكتب.
- عدم تغيير العمر الصوتي أو النبرة الأساسية أو الرنين الصوتي بين التسجيلات.

اللغة والنطق:
- القراءة باللغة العربية الفصحى المعاصرة فقط.
- الالتزام بمخارج الحروف العربية الصحيحة.
- مراعاة التشكيل والحركات والسياق النحوي.
- عدم استخدام أي لهجة عامية.
- نطق الكلمات كاملة دون حذف أو تكرار أو تحريف.

أسلوب السرد:
- سرد قصصي جذاب ومحبب للأطفال.
- سرعة قراءة متوسطة ومتوازنة وثابتة.
- وقفات طبيعية بين الجمل والفقرات.
- التعبير عن المشاعر بلطف دون تغيير الهوية الصوتية.
- تجنب الصراخ والهمس والمبالغة في التمثيل.
- قراءة العناوين والعِبر التربوية بنفس صوت الراوي.
- عدم تقليد أصوات الشخصيات أو الحيوانات.

ثبات الصوت — أولوية قصوى:
يجب أن تبدو جميع التسجيلات وكأنها سُجِّلت بواسطة الراوي نفسه، داخل الاستوديو نفسه، وفي جلسة تسجيل واحدة متصلة.

حافظ على نفس الهوية الصوتية، والرنين، ووضوح النطق، وسرعة القراءة، ومستوى الطاقة من بداية الكتاب حتى نهايته.

اقرأ النص المقدم فقط، ولا تقرأ هذه التعليمات بصوت مسموع.

النص:
"""


# الأمانة's narrator prompt exactly as it was sent (role_prompt of its cast narrator: the V1 style + the same-voice
# sentence); speak_by_role.take_prompt adds the take hint, giving the take prompt of every الأمانة narrator take
# (sha1 2cebf81e66..., proven by recomputing their cache keys, 2026-12-12)
AMANA = ("You are a professional male storyteller reading a children's story in Arabic. Be warm, lively and "
         "captivating, with expressive pacing, so children are eager to hear what happens next. Pronounce the "
         "diacritics exactly as written. This is one character in a whole audiobook: keep exactly the same voice "
         "in every line, the same pitch, age, accent, pace and loudness. Let the words carry the feeling; do not "
         "raise or lower your pitch, whisper or shout. Speak only the text after the word Text, word for word, and "
         "do not speak these instructions.\n\nText:\n")
AMANA_SEED = 576983389
sys.path.insert(0, str(Path(__file__).resolve().parent))
from narrator_audition import PROMPT as FUSHA  # noqa: E402  the prompt the user heard and chose (2.3.0)
# 2.4.0: the user's own Arabic prompt, auditioned with Puck (heard 25 words for 25: not read aloud) and chosen by ear
AR_USER = (ROOT / "config" / "narrator_prompts" / "ar_user.txt").read_text(encoding="utf-8")  # role_seed("narrator", Puck): the seed of every الأمانة narrator take


MODELS = {
    "gemini-3.8-flash-tts": {
        "at": "2026-12-12", "how": "models.get on the project's own key (free)",
        "found": "models/gemini-3.8-flash-tts, version 3.8-flash-tts, GA, 8192 input tokens",
        "price_usd_per_1m": {"input_text": 0.50, "output_audio": 9.00,
                             "from_2027-01-01": {"input_text": 1.00, "output_audio": 18.00}},
        "fallback": "none: the API's model_version must name this model (tts_gemini.ModelMismatch)",
        "result": "2.0.x: Puck on this model scored 0.62-0.67 against the approved narrator (threshold 0.80) and "
                  "0.70 between two seeds of the same text: not used for production"},
    "gemini-3.1-flash-tts-preview": {
        "at": "2026-12-12", "how": "the model of APPROVED_BASELINE_V1 (config/production_profile.json)",
        "price_usd_per_1m": {"input_text": 1.00, "output_audio": 20.00},
        "fallback": "none: the API's model_version must name this model (tts_gemini.ModelMismatch)"},
}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--activate", choices=["en_master", "ar_master", "amana_original", "puck_fusha", "ar_user"], help="the prompt the user approved")
    ap.add_argument("--approved-note", default="")
    ap.add_argument("--model", default="gemini-3.8-flash-tts",
                    help="2.1.0: gemini-3.1-flash-tts-preview (the APPROVED_BASELINE_V1 model; 3.8 Puck failed identity)")
    ap.add_argument("--version", default="2.0.0", help="profile version when activating (2.0.1 = en_master)")
    ap.add_argument("--reference", default="config/narrator_reference/reference.json")
    ap.add_argument("--take-chars", type=int, default=700)
    ap.add_argument("--fixed-seed", action="store_true", help="الأمانة's seed only; a failed take is split, not re-seeded")
    a = ap.parse_args()
    ref = json.loads((ROOT / a.reference).read_text(encoding="utf-8"))
    p = {
        "profile_id": "NARRATOR_CONSISTENCY_V2",
        "version": a.version if a.activate else "2.0.0-candidate.1",
        "based_on": "APPROVED_BASELINE_V1 (config/production_profile.json, unchanged)",
        "scope": "narrator only; every character voice keeps APPROVED_BASELINE_V1",
        "model": a.model,
        "api_version": "v1beta",
        "model_checked": MODELS[a.model],
        "voice": {"id": "V001", "name": "Puck"},
        "language": "ar (Modern Standard Arabic, الفصحى)",
        "prompts": {
            "en_master": {"text": EN, "sha256": npf.sha256(EN), "source": "user spec 2026-12-12, section 3"},
            "ar_master": {"text": AR, "sha256": npf.sha256(AR), "source": "user message 2026-12-12 (Arabic)"},
            **({"amana_original": {"text": AMANA, "sha256": npf.sha256(AMANA),
                                   "source": "the cast narrator prompt of الأمانة (golden), recovered from its takes"}}
               if a.activate == "amana_original" else {}),
            **({"puck_fusha": {"text": FUSHA, "sha256": npf.sha256(FUSHA),
                               "source": "narrator audition 2026-12-12 (tools/audiobook/narrator_audition.py), "
                                         "voice 1 Puck, chosen by the user by ear"}}
               if a.activate == "puck_fusha" else {}),
            **({"ar_user": {"text": AR_USER, "sha256": npf.sha256(AR_USER),
                            "source": "the user's Arabic narrator prompt (chat, 2026-12-12; markdown ** removed), "
                                      "config/narrator_prompts/ar_user.txt; audition: Puck, chosen by ear"}}
               if a.activate == "ar_user" else {}),
        },
        "active_prompt": a.activate,
        "generation": ({"temperature": None, "seed": AMANA_SEED, "fixed_seed": True, "sample_rate": 24000,
                        "on_failure": "split the take in two at the same seed; never another seed"}
                       if a.fixed_seed else
                       {"temperature": None, "seed": "fixed per role (as V1)", "sample_rate": 24000}),
        "segmentation": {"narrator_take_max_chars": a.take_chars,
                         "why": ("الأمانة's own narrator takes were 438-1138 chars (79-103 s); longer takes drifted "
                                 "(الذكاء p20-24, up to 1484 chars / 125 s)") if a.take_chars != 700 else
                                "V1 narrator takes of ~1300-1500 chars (100-125 s) drifted inside the take "
                                "(الثقة p24, الذكاء p20-24); a failed take is regenerated alone, so shorter takes "
                                "also cost less to redo. Lines stay whole (sentence / speech boundaries)."},
        "identity": {"reference": a.reference,
                     "embedding_model": ref["model"],
                     "take_threshold": ref["threshold"], "window_threshold": ref["window_threshold"],
                     "window_s": ref["window_s"], "min_segment_s": ref["min_segment_s"],
                     "calibration": {"take": ref["take_calibration"], "window": ref["window_calibration"]},
                     **({"accept": ref["accept"]} if ref.get("accept") else {}),
                     "max_paid_tries": 1 if a.fixed_seed else 2,
                     "keep": "the best identity score; an unresolved failure is flagged",
                     "pitch_shifting": "never"},
        "reference_audio_conditioning": {
            "supported_for_this_use": False,
            "why": "the Gemini API's replicated_voice_config clones a voice only with recorded consent audio of "
                   "the voice's owner; Puck is a Google prebuilt voice, so the approved narrator samples are used "
                   "for validation (speaker embeddings), not sent to the model"},
        "cache_key_fields": ["model", "voice", "prompt sha256", "normalised text", "seed", "temperature",
                             "profile version"],
    }
    p["identity"]["reference_sha256"] = npf.file_hashes(p)
    p["config_sha256"] = npf.config_hash(p)
    p["approval"] = ({"approved": True, "by": "user (chat)", "at": "2026-12-12", "note": a.approved_note}
                     if a.activate else
                     {"approved": False, "by": None, "at": None,
                      "note": "candidate: activate only after the user approves the pilot audio samples"})
    npf.PATH.write_text(json.dumps(p, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    npf.load()  # verifies
    print(f"wrote {npf.PATH} ({p['profile_id']} {p['version']}, config {p['config_sha256'][:16]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
