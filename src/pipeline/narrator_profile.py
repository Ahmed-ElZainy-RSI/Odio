"""NARRATOR_CONSISTENCY_V2: one immutable, versioned narrator profile for every book (candidate until approved).

config/narrator_profile_v2.json holds the model, the voice (Puck), the fixed master prompt(s), the language, the
generation settings, the take size, the identity check (reference + calibrated thresholds) and a hash of all
of it. Nothing in it is rewritten per page or per story: only the narration text changes between requests.

  load()                        verifies every prompt hash, the reference files' hashes and the config hash
  narrator_prompt(p, variant)   the exact text sent ahead of the narration
  apply_to_cast(cast, p, ...)   puts the profile into a book's cast.json (refused while the profile is a
                                candidate, unless allow_candidate: the paid pilot only)
  cache_key(...)                V2 cache key: model, voice, prompt hash, settings, normalised text, profile version

APPROVED_BASELINE_V1 (config/production_profile.json) is untouched: a cast without "narrator_profile" is V1 and
keeps V1's model, prompts and cache keys byte for byte.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "config" / "narrator_profile_v2.json"


class ProfileError(RuntimeError):
    pass


def sha256(s: str | bytes) -> str:
    return hashlib.sha256(s.encode("utf-8") if isinstance(s, str) else s).hexdigest()


def config_hash(p: dict) -> str:
    """Hash of the profile without its own hash and without the approval record (approving does not change
    what is produced)."""
    body = {k: v for k, v in p.items() if k not in ("config_sha256", "approval")}
    return sha256(json.dumps(body, ensure_ascii=False, sort_keys=True))


def file_hashes(p: dict) -> dict[str, str]:
    ref = ROOT / p["identity"]["reference"]
    return {"reference.json": sha256(ref.read_bytes()), "reference.npy": sha256(ref.with_suffix(".npy").read_bytes())}


def load(path: Path = PATH, verify: bool = True) -> dict:
    p = json.loads(path.read_text(encoding="utf-8"))
    if verify:
        for name, pr in p["prompts"].items():
            if sha256(pr["text"]) != pr["sha256"]:
                raise ProfileError(f"narrator prompt {name!r} was edited (hash mismatch): prompts are immutable")
        if config_hash(p) != p["config_sha256"]:
            raise ProfileError("narrator profile changed without a new version (config hash mismatch)")
        if file_hashes(p) != p["identity"]["reference_sha256"]:
            raise ProfileError("narrator reference recordings changed (hash mismatch)")
    return p


def is_approved(p: dict) -> bool:
    return bool((p.get("approval") or {}).get("approved"))


def narrator_prompt(p: dict, variant: str | None = None) -> str:
    variant = variant or p.get("active_prompt")
    if not variant:
        raise ProfileError("no prompt variant chosen yet (the pilot decides; the user approves)")
    return p["prompts"][variant]["text"]


def normalize_text(text: str) -> str:
    """NFC + collapsed spaces (line breaks kept: they are the pauses between lines)."""
    t = unicodedata.normalize("NFC", text)
    return "\n".join(re.sub(r"[ \t ]+", " ", ln).strip() for ln in t.split("\n"))


def cache_key(model: str, voice: str, prompt: str, text: str, seed, temperature, profile_version: str) -> str:
    return sha256(json.dumps([model, voice, sha256(prompt), normalize_text(text), seed, temperature,
                              profile_version], ensure_ascii=False))[:12]


def apply_to_cast(cast: dict, p: dict, variant: str | None = None, allow_candidate: bool = False,
                  pages: list[int] | None = None) -> dict:
    """The cast with the V2 narrator: its prompt, the model, take size, identity check. Character voices and
    their prompts are not touched (they keep APPROVED_BASELINE_V1).

    pages: selective regeneration. Only the narrator lines on these pages get V2 takes (their own role,
    stored in narrator_profile["role"]); cast roles.narrator stays the approved V1 narrator, so every other
    narrator take is reused from the cache unchanged."""
    if not is_approved(p) and not allow_candidate:
        raise ProfileError(f"{p['profile_id']} is a candidate: the user has not approved it for production")
    variant = variant or p.get("active_prompt")
    prompt = narrator_prompt(p, variant)
    cast = copy.deepcopy(cast)
    nar = copy.deepcopy(cast["roles"]["narrator"]) if pages else cast["roles"]["narrator"]
    if nar.get("voice") != p["voice"]["name"]:
        raise ProfileError(f"cast narrator is {nar.get('voice')}, the profile's is {p['voice']['name']}")
    nar["style"] = prompt
    nar["same_voice"] = False          # the master prompt is sent exactly as approved, nothing added
    nar.pop("temperature", None)
    if p["generation"].get("temperature") is not None:
        nar["temperature"] = p["generation"]["temperature"]
    if p["generation"].get("fixed_seed"):  # 2.2.0: الأمانة's seed, no other (speak_by_role splits a failed take)
        nar.update(seed=int(p["generation"]["seed"]), fixed_seed=True)
    cast["narrator_profile"] = {"profile_id": p["profile_id"], "version": p["version"], "model": p["model"],
                                "prompt_variant": variant, "prompt_sha256": p["prompts"][variant]["sha256"],
                                "config_sha256": p["config_sha256"], "approved": is_approved(p)}
    if pages:
        cast["narrator_profile"].update({"pages": sorted(set(pages)), "role": nar})
    cast["narrator_take_max_chars"] = p["segmentation"]["narrator_take_max_chars"]
    cast["identity_check"] = {"reference": p["identity"]["reference"], "roles": ["narrator"],
                              "max_paid_tries": p["identity"]["max_paid_tries"]}
    return cast
