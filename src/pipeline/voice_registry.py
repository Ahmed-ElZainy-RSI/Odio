"""The Global Voice Registry: one versioned file (config/voice_registry.json), the only place a character
voice is defined. Every book's cast is derived from it, so a role sounds the same in every book.

A profile has a fixed identity (provider voice + approved prompt + generation settings) and, separately,
emotion directions. Emotion never changes the identity: compose_prompt() keeps the identity prompt as it is
and only adds one performance sentence before the closing "Speak only the text after ..." guard, so the
model still never reads the instructions aloud.

Approved profiles were recovered from the golden book «الأمانة» (tools/audiobook/recover_voices.py): their
prompt is byte-for-byte the style that produced its audio, and `cast_role` is the role name it was recorded
under. speak_by_role.py derives the sampling seed and the take cache key from that name, the voice and the
prompt, so a golden take is found again in the cache instead of being paid for twice.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REGISTRY = REPO / "config" / "voice_registry.json"
GUARD = "Speak only the text after the word Text"   # = run_speak_cast.STYLE_TAIL
APPROVED, PENDING, UNVERIFIED, REJECTED = "APPROVED", "PENDING_AUDITION", "UNVERIFIED", "REJECTED"
REQUIRED = ("voice_id", "role", "provider", "model", "provider_voice_name", "language", "speaking_style",
            "approved_prompt", "reference_audio_path", "reference_audio_checksum", "generation_settings",
            "registry_version", "approval_status")


def load(path: Path = REGISTRY) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def profiles(reg: dict) -> dict[str, dict]:
    return {p["voice_id"]: p for p in reg["voices"]}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compose_prompt(profile: dict, emotion: str | None = None, reg: dict | None = None) -> str:
    """Identity prompt, plus one emotion sentence when asked for (inserted before the guard)."""
    prompt = profile["approved_prompt"]
    if not emotion or emotion == "neutral" or reg is None:
        return prompt
    direction = reg.get("emotions", {}).get(emotion)
    if not direction:
        raise KeyError(f"unknown emotion {emotion!r}")
    sentence = (f"In this line the feeling is {emotion}: {direction} Keep exactly the same voice, age and "
                "timbre as always; only the feeling changes. ")
    at = prompt.find(GUARD)
    return prompt[:at] + sentence + prompt[at:] if at >= 0 else prompt + " " + sentence


def cast_roles(reg: dict, voice_ids) -> dict[str, dict]:
    """cast.json "roles" for these voices, keyed by each profile's cast_role (what speak_by_role reads)."""
    out = {}
    for vid in voice_ids:
        p = profiles(reg)[vid]
        out[p["cast_role"]] = {"voice": p["provider_voice_name"], "style": p["approved_prompt"],
                               "voice_id": vid, "registry_version": reg["registry_version"],
                               "approval_status": p["approval_status"]}
    return out


def check(reg: dict, repo: Path = REPO) -> list[str]:
    """Problems that make the registry unsafe to generate from (empty list = consistent)."""
    problems = []
    seen_ids, seen_roles = set(), set()
    for p in reg["voices"]:
        vid = p.get("voice_id", "?")
        missing = [k for k in REQUIRED if k not in p]
        if missing:
            problems.append(f"{vid}: missing {missing}")
        if vid in seen_ids:
            problems.append(f"{vid}: duplicate voice_id")
        if p.get("cast_role") in seen_roles:
            problems.append(f"{vid}: cast_role {p.get('cast_role')!r} used twice")
        seen_ids.add(vid)
        seen_roles.add(p.get("cast_role"))
        if GUARD not in p.get("approved_prompt", ""):
            problems.append(f"{vid}: prompt lacks the guard sentence (the model may read it aloud)")
        if p.get("registry_version") != reg["registry_version"]:
            problems.append(f"{vid}: registry_version {p.get('registry_version')} != {reg['registry_version']}")
        if p.get("approval_status") == APPROVED:
            ref = p.get("reference_audio_path")
            if not ref or not (repo / ref).exists():
                problems.append(f"{vid}: approved without its reference audio ({ref})")
            elif sha256_file(repo / ref) != p.get("reference_audio_checksum"):
                problems.append(f"{vid}: reference audio checksum does not match {ref}")
    approved = [p for p in reg["voices"] if p.get("approval_status") == APPROVED]
    names = [p["provider_voice_name"] for p in approved]
    for n in set(names):
        if names.count(n) > 1:
            problems.append(f"provider voice {n} is approved for two roles")
    return problems
