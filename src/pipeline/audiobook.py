"""Audiobook manifests and the regeneration plan, per book. Local and free: reads, never calls an API.

For one book folder (result/<publisher>/<book>/, already OCR'd, cleaned and analysed by run_characters.py):
  * character_manifest.json  every detected character, its global voice and why
  * dialogue_manifest.json   every segment (narration and speech): speaker, voice, emotion, text as printed and
                             as spoken, token ids, and where it sits in the current audio
  * cast.registry.json       the book's cast.json derived from the Global Voice Registry (what a paid run uses)
  * plan.json                which takes speak_by_role.py would record, which are already in the cache
                             (content-addressed: voice + prompt + text + seed), and what the rest would cost

Nothing in the book folder is changed. Output goes to the versioned output directory given.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pipeline import casting, emotion, voice_registry
from pipeline.run_speak_cast import NARRATOR, role_seed
from pipeline.speech_form import spoken
from pipeline import speak_by_role

REPO = Path(__file__).resolve().parents[2]
PRONUNCIATION = REPO / "config" / "pronunciation.json"
GROUP_SPEAKERS = REPO / "config" / "group_speakers.json"
TAKE_ALIGN = speak_by_role.TAKE_ALIGN


def _read(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_pages(book: Path) -> dict[int, dict]:
    return {r["page"]: r for r in (_read(p) for p in sorted(book.glob("p[0-9][0-9][0-9].json")))}


def group_speakers(book_name: str, path: Path = GROUP_SPEAKERS) -> dict:
    """The decided speaker of each collective line of a book (config/group_speakers.json)."""
    return _read(path).get(book_name, {}) if path.exists() else {}


def group_voice(seg: dict, decided: dict, cast: dict) -> tuple[str, str]:
    """(voice_id, speaker name) of a collective line: the approved voice of one of the characters
    actually saying it, never the narrator. A line with no decision is an error, not a narrator line."""
    d = decided.get(seg["id"])
    if not d:
        raise ValueError(f"collective line {seg['id']} (p{seg['page']}) has no speaker in "
                         f"config/group_speakers.json: decide who says it; the narrator never does")
    if d.get("char_id"):
        c = cast[d["char_id"]]
        if not c.voice_id:
            raise ValueError(f"collective line {seg['id']}: character {d['char_id']} has no voice")
        return c.voice_id, d.get("speakers") or c.name
    return d["voice_id"], d.get("speakers", "")


def pronunciation(path: Path = PRONUNCIATION) -> dict:
    return _read(path) if path.exists() else {"entries": []}


def tts_tokens(tokens: list[dict], pron: dict) -> list[dict]:
    """The tokens as a TTS run would speak them: an APPROVED pronunciation entry sets `say` where the
    page record has none (the printed `txt` is never changed)."""
    approved = {casting.plain(e["written"]): e["say"] for e in pron.get("entries", [])
                if e.get("status") == "approved"}
    out = []
    for t in tokens:
        say = t.get("say") or approved.get(casting.plain(t["txt"]))
        out.append({**t, "say": say} if say and say != t["txt"] else t)
    return out


def book_id(pages: dict[int, dict], name: str) -> str:
    sha = next((r.get("pdf_sha256_16") for r in pages.values() if r.get("pdf_sha256_16")), None)
    return f"bk-{sha}" if sha else "bk-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:16]


def current_voice(rec: dict, first: int, after: int) -> tuple[str | None, str | None]:
    """(provider voice, cast role) the current audio used for most of these tokens."""
    best, size = (None, None), 0
    for a, b, role, voice in rec.get("cast") or []:
        ov = min(b, after) - max(a, first)
        if ov > size:
            best, size = (voice, role), ov
    if not rec.get("cast") and rec.get("status") == "spoken":
        return rec.get("voice"), None
    return best


def build(book: Path, reg: dict, overrides: dict, out: Path, golden: bool = False,
          groups: dict | None = None) -> dict:
    pages = load_pages(book)
    chars = _read(book / "characters" / "characters.json")
    dl = _read(book / "characters" / "dialogues.json")
    bid = book_id(pages, book.name)
    prof = voice_registry.profiles(reg)
    locks = casting.golden_locks(book, reg) if golden else {}
    cast = casting.cast_book(chars["characters"], reg, overrides.get(book.name, {}), locks)
    narrator = "V001"
    groups = group_speakers(book.name) if groups is None else groups
    pron = pronunciation()
    approved_by_voice = {p["provider_voice_name"]: p["voice_id"] for p in reg["voices"]
                         if p["approval_status"] == voice_registry.APPROVED}
    story_title = {s["index"]: s["title"] for s in chars["stories"]}

    def sid(i):
        return f"{bid}-s{i:02d}"

    # ---- dialogue manifest
    segs, by_char = [], {}
    last_narration: dict[int, str] = {}
    for s in dl["segments"]:
        is_line = s["kind"] != "narration" and s["char_id"] != casting.NARRATOR_ID
        group_name = None
        if s["kind"] == "group":
            vid, group_name = group_voice(s, groups, cast)
        else:
            vid = cast[s["char_id"]].voice_id if is_line else narrator
        if is_line and vid == narrator:  # narrator-first: a non-human speaker is read by the narrator
            is_line, group_name = False, None
        token_ids, tokens, t0, t1, cur = [], [], None, None, None
        for r in s["ranges"]:
            rec = pages[r["page"]]
            toks = rec["tokens"][r["first"]:r["after_last"]]
            tokens += toks
            token_ids += [t["id"] for t in toks]
            times = [t["t"] for t in toks if t.get("t")]
            if times:
                t0 = times[0][0] if t0 is None else t0
                t1 = times[-1][1]
            cur = cur or current_voice(rec, r["first"], r["after_last"])
        emo, why = (emotion.detect(s["text"], last_narration.get(s["story"], ""), s["kind"])
                    if is_line else ("neutral", ""))
        if s["kind"] == "narration":
            last_narration[s["story"]] = s["text"]
        rec0 = pages[s["page"]]
        golden_note = None
        if golden and cur and cur[0] in approved_by_voice and approved_by_voice[cur[0]] != vid:
            # the golden book keeps its approved recording, whatever a rule would say now
            golden_note = f"approved recording keeps {cur[0]} (rule would give {vid})"
            vid = approved_by_voice[cur[0]]
        target = prof[vid]["provider_voice_name"]
        in_take = rec0.get("align") == TAKE_ALIGN
        if not rec0.get("audio"):
            status = "missing"
        elif cur[0] != target:
            status = "voice-mismatch"
        elif not in_take:
            status = "per-request (drift risk)"
        else:
            status = "ok"
        seg = {
            "segment_id": f"{bid}-{s['id']}", "page_number": s["page"], "story_id": sid(s["story"]),
            "speaker_id": s["char_id"] if is_line else ("group" if s["kind"] == "group" else "narrator"),
            "speaker_name": cast[s["char_id"]].name if is_line else (
                f"{group_name} (جماعي)" if group_name is not None else "الراوي"),
            "global_voice_id": vid, "provider_voice": target,
            "segment_type": {"direct": "dialogue", "unquoted": "dialogue"}.get(s["kind"], s["kind"]),
            "original_text": " ".join(t["txt"] for t in tokens) or s["text"],
            "tts_text": spoken(tts_tokens(tokens, pron)),
            "token_ids": token_ids, "emotion": emo, "emotion_evidence": why,
            "audio_path": rec0.get("audio"), "start_time": t0, "end_time": t1,
            "attribution": {"method": s.get("method"), "confidence": s.get("confidence"),
                            "status": s.get("status")},
            "golden_exception": golden_note,
            "current_audio": {"provider_voice": cur[0], "cast_role": cur[1], "voiced_by_take": in_take,
                              "status": status},
        }
        segs.append(seg)
        if is_line:
            by_char.setdefault(s["char_id"], []).append(seg)

    # ---- character manifest
    cmf = []
    decided = (book / "characters_decisions.json").exists()
    for c in chars["characters"]:
        if c["id"] == casting.NARRATOR_ID:
            continue
        x = cast.get(c["id"])
        lines = by_char.get(c["id"], [])
        cmf.append({
            "book_id": bid, "story_id": sid(c["stories"][0]) if c.get("stories") else None,
            "story_ids": [sid(i) for i in c.get("stories", [])],
            "story_titles": [story_title.get(i, "") for i in c.get("stories", [])],
            "character_id": c["id"], "character_name": c["name"], "aliases": c.get("aliases", []),
            "role": c.get("role"), "gender": c.get("gender"), "age_group": c.get("age_group"),
            "importance": c.get("importance"), "has_dialogue": bool(lines),
            "global_voice_id": x.voice_id if x else None,
            "voice_role": prof[x.voice_id]["role"] if x else None,
            "provider_voice": prof[x.voice_id]["provider_voice_name"] if x else None,
            "voice_approval": prof[x.voice_id]["approval_status"] if x else None,
            "cast_class": x.cls if x else None, "cast_reason": x.reason if x else None,
            "first_page": casting.first_page(c) if c.get("pages") else None,
            "appearance_pages": c.get("pages", []),
            "dialogue_pages": sorted({s["page_number"] for s in lines}),
            "dialogue_segment_count": len(lines), "confidence": c.get("confidence"),
            "verification_status": (x.status if x else ("mentioned-only" if c.get("mentions") else "unverified"))
                                   + ("; lines checked by hand 2026-12-09" if decided and x else ""),
            "flags": x.flags if x else [],
        })
    narr = {"character_id": "narrator", "character_name": "الراوي", "global_voice_id": narrator,
            "provider_voice": prof[narrator]["provider_voice_name"], "has_dialogue": True,
            "dialogue_segment_count": sum(1 for s in segs if s["global_voice_id"] == narrator)}

    # ---- the cast a paid run would use, and the plan
    used = sorted({s["global_voice_id"] for s in segs})
    roles = voice_registry.cast_roles(reg, used)
    role_of = {vid: prof[vid]["cast_role"] for vid in used}
    lines_by_page: dict[str, list] = {}
    for s in dl["segments"]:
        if s["kind"] == "group":
            v_ = group_voice(s, groups, cast)[0]
        elif s["kind"] == "narration" or s["char_id"] == casting.NARRATOR_ID:
            continue
        else:
            v_ = cast[s["char_id"]].voice_id
        if v_ == narrator:  # read as part of the narration, no separate stretch
            continue
        r_ = role_of[v_]
        for r in s["ranges"]:
            lines_by_page.setdefault(str(r["page"]), []).append([r["first"], r["after_last"], r_])
    for v in lines_by_page.values():
        v.sort()
    if golden:  # the approved recording's own lines: nothing of the golden book is re-recorded
        lines_by_page = _read(book / "cast.json")["lines"]
        used = sorted(set(used) | {approved_by_voice[r["voice"]] for r in _read(book / "cast.json")["roles"].values()
                                   if r["voice"] in approved_by_voice})
        used = [v for v in used if prof[v]["cast_role"] in {x[2] for ls in lines_by_page.values() for x in ls}
                or v == narrator]
        roles = voice_registry.cast_roles(reg, used)
    reg_cast = {"registry_version": reg["registry_version"], "who": {}, "roles": roles,
                "lines": lines_by_page, "generated_by": "src/pipeline/audiobook.py"}
    for c in cmf:
        if c["global_voice_id"]:
            reg_cast["who"].setdefault(role_of[c["global_voice_id"]], []).append(casting.plain(c["character_name"]))
    reg_cast["who"] = {k: "، ".join(v) for k, v in reg_cast["who"].items()}
    plan = take_plan(book, pages, reg_cast, pron)

    write_json(out / "character_manifest.json", {"book": book.name, "book_id": bid,
                                                 "registry_version": reg["registry_version"],
                                                 "narrator": narr, "characters": cmf})
    write_json(out / "dialogue_manifest.json", {"book": book.name, "book_id": bid,
                                                "registry_version": reg["registry_version"], "segments": segs})
    write_json(out / "cast.registry.json", reg_cast)
    write_json(out / "plan.json", plan)
    return {"book": book.name, "book_id": bid, "characters": cmf, "segments": segs, "plan": plan,
            "cast": reg_cast, "stories": len([s for s in chars["stories"] if s["index"] > 0])}


def take_plan(book: Path, pages: dict[int, dict], cast: dict, pron: dict) -> dict:
    """The takes speak_by_role.voice_book would record for this cast, with their cache keys, and which
    of them <book>/takes/ already holds (first seed; the key is the one record_take computes)."""
    by_role: dict[str, list] = {}
    for page, rec in sorted(pages.items()):
        if not rec.get("tokens"):
            continue
        toks = tts_tokens(rec["tokens"], pron)
        for first, last, role in speak_by_role.stretches(len(toks), cast["lines"].get(str(page), [])):
            by_role.setdefault(role, []).append(speak_by_role.Line(page, first, last, role, toks[first:last]))
    takes = []
    for name in sorted(by_role, key=lambda r: (r == NARRATOR, r)):
        role = cast["roles"][name]
        prompt = speak_by_role.take_prompt(role)
        for i, lines in enumerate(speak_by_role.split_into_takes(by_role[name]), 1):
            text = speak_by_role.LINE_BREAK.join(ln.text for ln in lines)
            seed = role_seed(name, role)
            key = hashlib.sha1(json.dumps([role["voice"], prompt, text, seed, role.get("temperature")],
                                          ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
            take_id = f"{name}-{i}"
            wav = book / "takes" / f"{take_id}-{key}.wav"
            takes.append({"take": take_id, "voice_id": role["voice_id"], "voice": role["voice"],
                          "approval": role["approval_status"], "lines": len(lines),
                          "pages": sorted({ln.page for ln in lines}), "chars": len(text), "key": key,
                          "cached": wav.exists() and wav.with_suffix(".json").exists()})
    todo = [t for t in takes if not t["cached"]]
    return {"takes": takes, "takes_total": len(takes), "takes_cached": len(takes) - len(todo),
            "takes_to_record": len(todo), "chars_to_record": sum(t["chars"] for t in todo),
            "pending_voices_needed": sorted({t["voice_id"] for t in todo if t["approval"] != "APPROVED"})}
