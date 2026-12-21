"""APPROVED_BASELINE_V1: narrator-first casting with approved voices only, and a frozen cast."""
import copy
import json

import pytest

from pipeline import casting, production_profile as pp, voice_registry


@pytest.fixture(scope="module")
def reg():
    return pp.registry_view(voice_registry.load())


def char(cid, role, age="adult", gender="male", stories=(1,), lines=1):
    return {"id": cid, "name": cid, "role": role, "age_group": age, "gender": gender,
            "stories": list(stories), "speaks": True, "lines": lines, "pages": [3]}


def test_non_human_speakers_are_read_by_the_narrator(reg):
    cast = casting.cast_book([char("t", "tortoise", "unknown", "female"), char("b", "bird", "child", "female"),
                              char("tr", "tree"), char("w", "wind")], reg)
    assert {c.voice_id for c in cast.values()} == {"V001"}
    assert all(c.status == "narrator-first" for c in cast.values())


def test_people_get_approved_voices_only(reg):
    prof = pp.load()
    cast = casting.cast_book([char("k", "king", lines=3), char("m", "minister", lines=2), char("s", "servant"),
                              char("f", "father", stories=(2,)), char("th", "thief", stories=(3,)),
                              char("boy", "child", "child", "male", stories=(2,)),
                              char("girl", "child", "child", "female", stories=(2,))], reg)
    approved = {p["voice_id"] for p in voice_registry.load()["voices"] if p["approval_status"] == "APPROVED"}
    for c in cast.values():
        assert c.voice_id in approved and c.voice_id in prof["voices"], (c.name, c.voice_id)
    story1 = [cast[x].voice_id for x in ("k", "m", "s")]
    assert len(set(story1)) == 3  # three men talking in one story: three voices
    assert cast["boy"].voice_id == "V003" and cast["girl"].voice_id == "V004"


def test_the_approved_pilot_cast_conforms_and_a_changed_prompt_is_refused():
    prof = pp.load()
    roles = {v["cast_role"]: {"voice": v["provider_voice"], "voice_id": vid, "style": v["prompt"]}
             for vid, v in prof["voices"].items()}
    cast = pp.apply_to_cast({"roles": roles, "lines": {}})
    assert pp.check_cast(cast) == []
    bad = copy.deepcopy(cast)
    bad["roles"]["narrator"]["style"] = bad["roles"]["narrator"]["style"].replace("warm", "cold")
    bad["roles"]["boy"]["voice"] = "Kore"
    problems = pp.check_cast(bad)
    assert any("narrator: prompt differs" in p for p in problems) and any("boy: Kore" in p for p in problems)


def test_the_profile_file_is_protected_against_hand_edits(tmp_path):
    p = json.loads(pp.PROFILE.read_text(encoding="utf-8"))
    p["voices"]["V001"]["prompt"] += " Be faster."
    f = tmp_path / "profile.json"
    f.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        pp.load(f)
