"""The frozen production profile (config/production_profile.json, APPROVED_BASELINE_V1): what the user
approved by listening to «التسامح». Every book voiced from now on uses it, and a paid run refuses a cast
that differs from it (voice name, prompt) unless the user approved a new profile.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROFILE = REPO / "config" / "production_profile.json"
NARRATOR = "V001"


def load(path: Path = PROFILE) -> dict:
    p = json.loads(path.read_text(encoding="utf-8"))
    for vid, v in p["voices"].items():  # the file itself must not have been edited by hand
        if hashlib.sha256(v["prompt"].encode()).hexdigest() != v["prompt_sha256"]:
            raise ValueError(f"{p['profile']}: the prompt of {vid} no longer matches its approved hash")
    return p


def registry_view(reg: dict, prof: dict | None = None) -> dict:
    """The registry as the profile casts it: approved voices only, non-human classes -> the narrator."""
    prof = prof or load()
    r = copy.deepcopy(reg)
    r["casting"]["class_chain"] = copy.deepcopy(prof["class_chain"])
    r["casting"]["profile"] = prof["profile"]
    return r


def is_narrator_voice(voice_id: str | None) -> bool:
    return voice_id == NARRATOR


def apply_to_cast(cast: dict, prof: dict | None = None) -> dict:
    """Write the profile's generation settings into a book's cast.json (what speak_by_role reads)."""
    prof = prof or load()
    g = prof["generation"]
    cast["production_profile"] = prof["profile"]
    cast["voice_reference_roles"] = g["voice_reference_roles"]
    cast["voice_reference_range"] = g["voice_reference_range"]
    cast["max_paid_tries"] = g["max_paid_tries"]
    cast["policy"] = prof["policy"]["narrator_reads"]
    return cast


def check_cast(cast: dict, prof: dict | None = None) -> list[str]:
    """Differences between a book's cast and the approved profile (empty = conforms)."""
    prof = prof or load()
    bad = []
    v2 = cast.get("narrator_profile")
    if v2:  # NARRATOR_CONSISTENCY_V2: the narrator conforms to the APPROVED V2 profile instead (verified hashes)
        from pipeline import narrator_profile as npf
        p2 = npf.load()
        # selective (narrator_profile["pages"]): the V2 role lives in the profile entry, roles.narrator stays V1
        nar = v2["role"] if v2.get("pages") else cast["roles"].get("narrator", {})
        if not npf.is_approved(p2) or not v2.get("approved"):
            bad.append("narrator: NARRATOR_CONSISTENCY_V2 is not approved")
        if v2.get("config_sha256") != p2["config_sha256"] or v2.get("version") != p2["version"]:
            bad.append("narrator: the cast names another version of NARRATOR_CONSISTENCY_V2")
        if nar.get("voice") != p2["voice"]["name"] or nar.get("style") != npf.narrator_prompt(p2, v2["prompt_variant"]):
            bad.append("narrator: voice / prompt differ from NARRATOR_CONSISTENCY_V2")
    for role, r in cast["roles"].items():
        if v2 and role == "narrator" and not v2.get("pages"):
            continue
        v = prof["voices"].get(r.get("voice_id"))
        if v is None:
            bad.append(f"{role}: voice {r.get('voice_id')} ({r.get('voice')}) is not in {prof['profile']}")
            continue
        if r["voice"] != v["provider_voice"]:
            bad.append(f"{role}: {r['voice']} instead of {v['provider_voice']}")
        if r["style"] != v["prompt"]:
            bad.append(f"{role}: prompt differs from the approved prompt of {r['voice_id']}")
        if r.get("temperature") is not None:
            bad.append(f"{role}: temperature set ({r['temperature']}); the profile uses the model default")
    if cast.get("max_paid_tries") != prof["generation"]["max_paid_tries"]:
        bad.append("max_paid_tries differs from the profile")
    return bad
