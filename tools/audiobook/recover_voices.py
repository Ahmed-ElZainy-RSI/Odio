"""Recover the approved voices of the golden book «الأمانة» and write config/voice_registry.json. Local, free.

    python tools/audiobook/recover_voices.py            # write the registry + reference clips
    python tools/audiobook/recover_voices.py --check    # only report whether the file on disk still matches

Approved profiles come from what actually produced الأمانة's audio, never from memory:
  * provider voice + prompt: result/دار الريادة/الأمانة/cast.json "roles" (byte for byte)
  * reference audio: the take that voice recorded (takes/takes.json), cut to its first lines (~8 s) and saved
    to config/voice_references/<voice_id>.wav with its sha256; the full take is named in source_take.
  * seed: the seed written in the take's own metadata.
Every other profile is a PROPOSAL (approval_status PENDING_AUDITION): a provider voice nobody has listened
to for this role yet. Nothing may be generated with a pending voice until a short audition is approved.
"""
from __future__ import annotations

import argparse
import json
import sys
import wave
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from pipeline.voice_registry import GUARD, sha256_file  # noqa: E402

GOLDEN = REPO / "result" / "دار الريادة" / "الأمانة"
OUT = REPO / "config" / "voice_registry.json"
REFS = REPO / "config" / "voice_references"
VERSION = "1.0.0"
MODEL = "gemini-3.1-flash-tts-preview"
TAIL = ("Pronounce the diacritics exactly as written. Speak only the text after the word Text, word for word, "
        "and do not speak these instructions.\n\nText:\n")

# The briefs' voice directions (performance requirements). For an approved voice they are kept as
# `performance_brief` next to the approved prompt and do NOT replace it.
BRIEF = {
    "NARRATOR": "Deliver professional Arabic children's audiobook narration. Use a warm, engaging, reassuring, and expressive voice. Speak in clear Modern Standard Arabic with natural storytelling rhythm, accurate pronunciation, meaningful pauses, and balanced pacing. Maintain exactly the same vocal identity across all books. Never sound robotic, excessively dramatic, or monotonous.",
    "MOTHER": "Speak with a warm, gentle, caring maternal voice. Express affection, patience, tenderness, and emotional reassurance. Use natural conversational Modern Standard Arabic. Preserve the same vocal identity, timbre, and maturity across every story and emotional situation.",
    "BOY_PRIMARY": "Speak with a natural young boy's voice, innocent, curious, lively, and expressive. The performance should sound genuinely childlike, not like an adult imitating a child. Maintain clear Arabic pronunciation and natural emotional reactions. Avoid exaggerated cartoon acting.",
    "BOY_SECONDARY": "Speak as a cheerful young boy aged approximately 8-10 years. Use a youthful, friendly, energetic voice with a slightly different vocal timbre from the primary boy. Sound natural, spontaneous, and believable. Maintain the same identity across all books.",
    "GIRL_PRIMARY": "Speak with the soft, sweet, delicate voice of a young girl approximately 6-8 years old. The voice should be innocent, gentle, naturally feminine, youthful, and emotionally expressive. Use clear Modern Standard Arabic with a warm, light vocal tone. Sound like a genuine little girl, not an adult woman imitating a child. Avoid artificial high pitch, excessive sweetness, exaggerated cartoon voices, and robotic delivery.",
    "GIRL_SECONDARY": "Speak as a young girl approximately 9-11 years old. Use a bright, cheerful, confident, and naturally youthful feminine voice. Maintain a distinct vocal identity from the primary girl. Express curiosity, excitement, sadness, and happiness naturally while keeping the same voice.",
    "FATHER": "Speak with a mature, warm, reassuring male voice, a caring father about 35-45 years old. Calm, kind authority and emotional warmth; he guides his children gently. Clear Modern Standard Arabic with natural conversational pacing. Clearly a different man from the narrator and the teachers. Avoid aggressive, stern, or excessively deep delivery.",
    "MALE_TEACHER": "Speak with a mature, educated, patient, and authoritative male voice. Explain ideas clearly with a calm educational tone. Sound respectful, encouraging, and professional. Maintain consistent vocal identity across all books.",
    "FEMALE_TEACHER": "Speak with a mature, gentle, educated female voice. Sound patient, encouraging, friendly, and professional. Use clear educational pronunciation and natural conversational delivery suitable for young children.",
    "SHOPKEEPER": "Speak with a friendly, mature, middle-aged male voice. Use a natural conversational tone with warmth and everyday realism. Maintain clear pronunciation and a distinctive identity separate from the father and teacher voices.",
    "ELDERLY_MAN": "Speak with a mature elderly male voice approximately 65-75 years old. Convey wisdom, kindness, patience, and life experience. Use slightly slower natural pacing without excessive trembling or artificial aging effects.",
    "ADULT_MAN": "Speak with a natural mature male voice. Maintain realistic conversational delivery, clear Arabic pronunciation, and appropriate emotional expression without exaggerated acting.",
    "ADULT_WOMAN": "Speak with a natural mature woman's voice, about 30-50 years old, warm and expressive, with clear Modern Standard Arabic. She is NOT the mother of the story: use a clearly different timbre and manner from the warm maternal voice and from the female teacher, a little brighter and more matter-of-fact, everyday and realistic.",
    "KING": "Speak with a dignified, confident, mature male voice of a wise and just king. Calm authority, wisdom, and royal presence; measured, unhurried phrasing. Clear Arabic pronunciation without theatrical exaggeration, and never frightening for children.",
    "MINISTER": "Speak with an educated, intelligent, respectful adult male voice of a royal minister. Confident, diplomatic, thoughtful, slightly quicker and lighter than the king. A vocal identity clearly distinguishable from the king.",
    "BIRD": "Speak with a light, gentle, youthful, cheerful voice for a small kind bird. Curious, innocent, and kind, with a lively quick rhythm. Fully understandable Arabic speech, with no squeaking, chirping sounds, or artificial high pitch.",
    "TURTLE": "Speak with a gentle, friendly, thoughtful voice for a fictional turtle. Speak slightly slower than normal, with relaxed, unhurried pacing and natural warmth, but still fluent and clear. Avoid exaggerated slowness, dragging words, or cartoon effects.",
    "TREE_PRIMARY": "Speak as a kind, generous old tree: a warm, deep-hearted, comforting mature voice, soft and protective, with slow, gentle pacing. Convey generosity, patience, and reassurance. This tree must sound clearly different from the other two trees of the story.",
    "TREE_SECONDARY": "Speak as a proud, firm, reserved tree: a mature, cool, clipped voice that answers curtly and keeps its distance. Never frightening for children. This tree must sound clearly different from the warm kind tree and from the third tree.",
    "TREE_TERTIARY": "Speak as a cautious, worried tree that protects its nuts: a calm but slightly tense, serious, hurried voice, a little higher and lighter than the other trees. This tree must sound clearly different from the warm kind tree and the proud firm tree.",
    "WIND": "Speak with a smooth, flowing, airy, expressive voice representing the wind as a fictional character, with long breathy phrases and a gentle sweeping rhythm. Keep the Arabic speech clear. Do not add wind noises, whooshing, or any sound effects.",
    "THIEF": "Speak with a slightly nervous, secretive adult male voice, a little hushed and hesitant, as someone who knows he is doing wrong. Keep it entirely suitable for young children: not frightening, not menacing, no villain laugh, no growling, no horror effects.",
    "BOY_TERTIARY": "Speak as a natural young boy aged about 9 years, clearly different in timbre from the other boys of the story. Sound genuinely childlike, not like an adult imitating a child.",
    "GIRL_TERTIARY": "Speak as a natural young girl aged about 10 years, clearly different in timbre from the other girls of the story. Sound genuinely childlike, not like an adult imitating a child.",
}

# voice_id, role, golden cast role (approved) or None, cast_role, proposed provider voice, gender, age, note
TABLE = [
    ("V001", "NARRATOR", "narrator", "narrator", None, "male", "adult", ""),
    ("V002", "MOTHER", "mother", "mother", None, "female", "adult", ""),
    ("V003", "BOY_PRIMARY", "boy", "boy", None, "male", "child", ""),
    ("V004", "GIRL_PRIMARY", "little_girl", "little_girl", None, "female", "child",
     "golden role little_girl (روبي, a six-year-old)"),
    ("V005", "BOY_SECONDARY", "boy2", "boy2", None, "male", "child", ""),
    ("V006", "GIRL_SECONDARY", "girl", "girl", None, "female", "child",
     "golden role girl (نانسي, the big sister); its approved prompt says thirteen, the brief says 9-11: the "
     "approved prompt is kept, change it only with a new audition"),
    ("V007", "FATHER", None, "father", "Iapetus", "male", "adult",
     "dedicated father voice; until 2026-12 fathers were recorded with Charon (now ADULT_MAN)"),
    ("V008", "MALE_TEACHER", "man2", "man2", None, "male", "adult", "golden role man2 (السيد حاتم, the teacher)"),
    ("V009", "FEMALE_TEACHER", "teacher", "teacher", None, "female", "adult", ""),
    ("V010", "SHOPKEEPER", "man3", "man3", None, "male", "adult", "golden role man3 (صاحب المتجر)"),
    ("V011", "ELDERLY_MAN", None, "grandfather", "Rasalgethi", "male", "elderly", "config/voices.toml slot grandfather"),
    ("V012", "ADULT_MAN", "man", "man", None, "male", "adult", "golden role man (السيد مينا)"),
    ("V013", "ADULT_WOMAN", None, "woman3", "Sulafat", "female", "adult",
     "Sulafat was the first mother voice (2026-12-03) and was replaced because it sounded too close to the "
     "narrator; proposed for ADULT_WOMAN, audition before use"),
    ("V014", "KING", None, "king", "Orus", "male", "adult", "config/voices.toml slot man4 (prefers king)"),
    ("V015", "MINISTER", None, "minister", "Sadaltager", "male", "adult", "new provider voice"),
    ("V016", "BIRD", None, "bird", "Aoede", "female", "child", "config/voices.toml slot girl4"),
    ("V017", "TURTLE", None, "turtle", "Achird", "neutral", "adult", "config/voices.toml slot boy4"),
    ("V018", "TREE_PRIMARY", None, "tree", "Gacrux", "female", "adult", "config/voices.toml slot grandmother"),
    ("V019", "TREE_SECONDARY", None, "tree2", "Kore", "female", "adult", "config/voices.toml slot boy3"),
    ("V020", "TREE_TERTIARY", None, "tree3", "Erinome", "female", "adult", "config/voices.toml slot woman4"),
    ("V021", "WIND", None, "wind", "Enceladus", "neutral", "adult", "new provider voice"),
    ("V022", "THIEF", None, "thief", "Fenrir", "male", "adult", "the brief's VILLAIN / THIEF"),
    ("V023", "BOY_TERTIARY", None, "boy3", "Zubenelgenubi", "male", "child", "config/voices.toml slot boy5"),
    ("V024", "GIRL_TERTIARY", None, "girl3", "Despina", "female", "child", "config/voices.toml slot girl3"),
]

EMOTIONS = {
    "neutral": "Natural conversational delivery.",
    "happy": "Bright, joyful, and warm.",
    "sad": "Soft, subdued, and emotionally believable.",
    "angry": "Firm and frustrated without excessive shouting.",
    "afraid": "Slightly tense and hesitant.",
    "surprised": "Natural spontaneous surprise.",
    "excited": "Energetic and enthusiastic.",
    "apologetic": "Gentle, sincere, and regretful.",
    "caring": "Warm and reassuring.",
    "curious": "Interested and naturally inquisitive.",
    "whispering": "Quiet and intelligible.",
}

# How a detected character becomes a voice (src/pipeline/casting.py reads this; it is data, not code).
CASTING = {
    "group_speech": "participant: the approved voice of one of the characters saying it (config/group_speakers.json), never the narrator",
    "written_text": "V001",
    "role_class": {
        "narrator": "NARRATOR", "mother": "MOTHER", "grandmother": "ADULT_WOMAN", "father": "FATHER",
        "teacher": "TEACHER", "principal": "TEACHER", "coach": "TEACHER",
        "shopkeeper": "SHOPKEEPER", "seller": "SHOPKEEPER", "grandfather": "ELDERLY_MAN", "elder": "ELDERLY_MAN",
        "king": "KING", "minister": "MINISTER", "thief": "THIEF", "villain": "THIEF", "wolf": "THIEF",
        "bird": "BIRD", "tortoise": "TURTLE", "turtle": "TURTLE", "tree": "TREE", "wind": "WIND",
        "sister": "GIRL", "brother": "BOY",
    },
    "class_chain": {
        "NARRATOR": ["V001"], "MOTHER": ["V002", "V013"], "FATHER": ["V007", "V012"],
        "TEACHER/male": ["V008", "V012", "V010"], "TEACHER/female": ["V009", "V013"],
        "SHOPKEEPER": ["V010", "V012"], "ELDERLY_MAN": ["V011", "V012"],
        "KING": ["V014"], "MINISTER": ["V015", "V012"], "THIEF": ["V022", "V012"],
        "BIRD": ["V016"], "TURTLE": ["V017"], "TREE": ["V018", "V019", "V020"], "WIND": ["V021"],
        "BOY": ["V003", "V005", "V023"], "GIRL": ["V004", "V006", "V024"],
        "ADULT/male": ["V012", "V010", "V011"], "ADULT/female": ["V013", "V009"],
    },
    "note": ("A character's class comes from its role, or, for any other role, from age and gender (a child "
             "is a BOY or GIRL even when its role says adult). Within a book, characters are cast in order "
             "of how much they speak; each takes the first voice of its class chain that no other character "
             "sharing a story with it already has, so two boys (or two mothers) in a story never share a "
             "voice. Locked characters (the golden book) keep their approved voice."),
}


def excerpt(take_wav: Path, meta: dict, dst: Path, lo_s: float = 5.0, hi_s: float = 12.0) -> None:
    """The take's opening seconds, cut in the first pause after lo_s (at most hi_s)."""
    with wave.open(str(take_wav)) as w:
        rate, pcm = w.getframerate(), w.readframes(w.getnframes())
    words = meta.get("words") or []
    end_ms = int(hi_s * 1000)
    for a, b in zip(words, words[1:]):
        if a["e"] >= lo_s * 1000 and b["b"] - a["e"] >= 200:
            end_ms = min(end_ms, (a["e"] + b["b"]) // 2)
            break
    end_ms = min(end_ms, len(pcm) // 2 * 1000 // rate)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(pcm[: end_ms * rate // 1000 * 2])


APPROVALS = REPO / "config" / "voice_approvals.json"


def build() -> dict:
    approvals = json.loads(APPROVALS.read_text(encoding="utf-8")) if APPROVALS.exists() else {}
    cast = json.loads((GOLDEN / "cast.json").read_text(encoding="utf-8"))
    takes = json.loads((GOLDEN / "takes" / "takes.json").read_text(encoding="utf-8"))
    first_take = {}
    for t in takes:
        first_take.setdefault(t["role"], t)
    voices = []
    for vid, role, golden, cast_role, proposed, gender, age, note in TABLE:
        base = {"voice_id": vid, "role": role, "provider": "gemini", "model": MODEL,
                "language": "ar (Modern Standard Arabic, fusha, read with the printed diacritics)",
                "gender": gender, "age_group": age, "cast_role": cast_role,
                "performance_brief": BRIEF[role], "registry_version": VERSION, "note": note}
        if golden:
            r = cast["roles"][golden]
            take = first_take[golden]
            take_wav = GOLDEN / "takes" / take["file"]
            meta = json.loads(take_wav.with_suffix(".json").read_text(encoding="utf-8"))
            ref = REFS / f"{vid}_{role.lower()}.wav"
            excerpt(take_wav, meta, ref)
            base.update({
                "provider_voice_name": r["voice"], "speaking_style": r["style"].split(". ")[0] + ".",
                "approved_prompt": r["style"],
                "reference_audio_path": ref.relative_to(REPO).as_posix(),
                "reference_audio_checksum": sha256_file(ref),
                "source_take": {"path": take_wav.relative_to(REPO).as_posix(), "sha256": sha256_file(take_wav),
                                "take": take["take"], "f0_hz": take.get("f0_hz")},
                "generation_settings": {
                    "model": MODEL, "api_version": "v1beta", "sample_rate_hz": 24000, "channels": 1,
                    "seed": meta.get("seed"), "seed_rule": "crc32(cast_role:voice) & 0x7FFFFFFF",
                    "seed_rule_value": zlib.crc32(f"{cast_role}:{r['voice']}".encode()) & 0x7FFFFFFF,
                    "temperature": r.get("temperature"),
                    "prompt_sent": "take_prompt(role_prompt(approved_prompt)): + SAME_VOICE + TAKE_HINT (speak_by_role.py)",
                    "take_mode": "one take per character per book", "max_take_chars": 1500,
                    "pause_between_speakers_ms": 250},
                "approval_status": "APPROVED",
                "approved_by": "user, by ear (voices 2026-12-03; الأمانة voiced by takes 2026-12-07)",
                "approved_in": "الأمانة (دار الريادة)",
            })
        else:
            ok = approvals.get(vid)
            base.update({
                "provider_voice_name": proposed, "speaking_style": BRIEF[role].split(". ")[0] + ".",
                "approved_prompt": BRIEF[role] + " " + TAIL,
                "reference_audio_path": None, "reference_audio_checksum": None,
                "generation_settings": {"model": MODEL, "api_version": "v1beta", "sample_rate_hz": 24000,
                                        "channels": 1, "seed_rule": "crc32(cast_role:voice) & 0x7FFFFFFF",
                                        "temperature": None, "take_mode": "one take per character per book",
                                        "max_take_chars": 1500, "pause_between_speakers_ms": 250},
                "approval_status": "PENDING_AUDITION",
                "approved_by": None,
                "audition": "record one short sample (about 2 sentences, 1 request) and approve it by ear before bulk use",
            })
            if ok:
                wav = REPO / ok["audition"]
                if not wav.exists() or sha256_file(wav) != ok["sha256"]:
                    raise SystemExit(f"{vid}: the approved audition changed or is missing; approve it again")
                if ok["provider_voice"] != proposed:
                    raise SystemExit(f"{vid}: approved with {ok['provider_voice']}, registry proposes {proposed}")
                base.update({"approval_status": "APPROVED", "reference_audio_path": ok["audition"],
                             "reference_audio_checksum": ok["sha256"],
                             "approved_by": f"{ok['approved_by']}, by ear ({ok['at']})",
                             "approved_in": "audition (result/audiobook_v1/auditions)"})
        assert GUARD in base["approved_prompt"], vid
        voices.append(base)
    return {"registry_version": VERSION, "schema": "voice_registry/1",
            "source": "tools/audiobook/recover_voices.py from result/دار الريادة/الأمانة (golden reference)",
            "golden_book": "دار الريادة/الأمانة", "emotions": EMOTIONS, "emotion_mode": "record-only",
            "emotion_mode_note": ("Emotion is detected and stored per line, but by default it is NOT sent: a "
                                  "character is recorded in one take for the whole book (that is what keeps "
                                  "its voice identical), and one take has one prompt. Setting emotion_mode to "
                                  "'per-take' groups a character's lines by emotion (more takes, more voice "
                                  "variation) and is a decision for a listening test."),
            "casting": CASTING, "voices": voices}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    reg = build()
    text = json.dumps(reg, ensure_ascii=False, indent=1) + "\n"
    if args.check:
        same = OUT.exists() and OUT.read_text(encoding="utf-8") == text
        print("registry matches the golden book" if same else "registry differs from what الأمانة gives")
        return 0 if same else 1
    OUT.write_text(text, encoding="utf-8")
    ok = sum(v["approval_status"] == "APPROVED" for v in reg["voices"])
    print(f"wrote {OUT.relative_to(REPO)}: {len(reg['voices'])} voices, {ok} approved from الأمانة, "
          f"{len(reg['voices']) - ok} pending audition")
    return 0


if __name__ == "__main__":
    sys.exit(main())
