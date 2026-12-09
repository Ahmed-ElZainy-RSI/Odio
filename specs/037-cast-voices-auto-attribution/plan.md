# Implementation Plan: Cast voices with automatic speaker attribution

**Feature:** `037-cast-voices-auto-attribution` · **Date:** 2026-11-24 · **Spec:** [spec.md](spec.md)

## Summary

Generate `cast.json` automatically and keep `run_speak_cast.py` as it is. Two text-only model passes do the
work. The first runs once per book and finds the characters. The second runs per page and returns each
spoken line's **verbatim text** and its speaker, chosen from an enum. Code then locates each line in the
tokens and runs mechanical checks: span, gender, explicit speaker, and agreement between the two passes.
A line that fails any check is read by the narrator. Voices are assigned by rule from a registry.

## Technical context

| | |
|---|---|
| Language / version | Python 3.11 (`requirements-pipeline.lock`) |
| Primary dependencies | `google-genai` (text model, JSON schema output). Already a dependency |
| Storage | files in the book's work dir: `cast.json`, `cast_pages/pNNN.json` (per-page cache), `usage.jsonl` |
| Testing | pytest, `src/tests/`; recorded model answers as fixtures, zero network |
| Target platform | CLI pipeline (`src/pipeline`), Windows + macOS |
| Performance goals | a 30-page book attributed in < 2 min wall clock (paid tier) |
| Constraints (cost, quota) | no paid call without an explicit command; `--dry-run` estimates cost; free-tier quota stops resume cleanly |
| Scale | N ≥ 1,000 books, ~31 pages/book |

### Cost (constitution VII): projection, not measured

Text-only `gemini-3.8-flash` at $0.75 / $3.75 per 1M in/out tokens (`config/prices.toml`, until 2026-12-31;
it doubles on 2027-01-01):

| Call | Count | Tokens in / out (estimate) | $ |
|---|---|---|---|
| characters | 1 per book | ~12,000 / ~600 | ~$0.011 / book |
| attribution, 2 passes | 2 per page | ~1,500 / ~300 each | ~$0.0045 / page |
| **per book** (31 pages) | | | **≈ $0.15** |
| **per 1,000 books** | | | **≈ $150** (≈ $75 with Batch) |

TTS does not change: cost follows audio minutes (~$0.03/min, ≈ $0.30 per 26-page book). A cast adds
requests, not minutes. These are estimates from page sizes in `usage.jsonl`, and the first real run
replaces them with measured numbers (constitution X).

## Constitution check

| Principle | Status | Note |
|---|---|---|
| I Correct before diacritize | ✅ | runs after tashkeel and reads text only |
| II Stable token anchoring | ✅ | output is token ranges and never edits `txt` or ids (FR-008) |
| III Uncertain ⇒ keep the original | ✅ | the same idea applied to voices: an uncertain line goes to the narrator, the safe default (FR-006) |
| IV Stage proves its lane | ✅ | span / gender / explicit / agreement checks, evidence per line (FR-007); existing instructions-read-aloud check in `run_speak_cast.py` |
| V Per-page isolation & resume | ✅ | per-page cache `cast_pages/`; a failed page is narrator-only (FR-009) |
| VI Prefer free exact path | ✅ | explicit «قَالَتِ الْأُمُّ:» found by rule first; the model is the second source |
| VII Cost is a design input | ✅ | table above; `--dry-run`; metered via `usage.record` |
| VIII Test without paying | ✅ | fake client returning recorded answers |
| IX Layering | ✅ | CLI pipeline only; no service changes |
| X Honest reporting | ✅ | cost marked as projection; SC measured on two hand references only |

## Project structure

```
config/voices.toml                       NEW  voice registry: kind → voice + style; series → character → voice
src/pipeline/cast_detect.py              NEW  characters(), attribute_page(), locate_span(), checks
src/pipeline/run_cast_detect.py          NEW  driver: book dir → cast.json (+ --dry-run, --pages, resume)
src/pipeline/run_speak_cast.py           unchanged (reads roles + lines)
tools/check_cast.py                      NEW  free check (from work/audio/check_cast.py)
src/tests/test_cast_detect.py            NEW  locate_span, checks, fallback, resume, with recorded answers
src/tests/fixtures/cast/                 NEW  أرنوب المهمل + الأمانة: pages, recorded answers, hand reference
docs/tools-reference.html                add run_cast_detect / check_cast
```

## Design

### Pipeline

```
pNNN.json (diacritised/keep)
   │
   ├─ 1. characters(book text)       one call  → characters[]  ─┐
   │                                                            ├─ roles + voices by rule (voices.toml)
   ├─ 2. explicit rules per page     free      → named speakers ┘
   │
   ├─ 3. attribute_page ×2 passes    2 calls/page → [{quote, speaker, reason}]
   │
   ├─ 4. locate_span(quote)          free      → [first, after_last] or reject
   ├─ 5. checks                      free      → keep | narrator(reason)
   │
   └─ cast.json  {characters, roles, lines, evidence}  → check_cast.py → run_speak_cast.py
```

### `cast.json` (additive to today's shape)

```jsonc
{
  "version": 2,
  "characters": [{"name": "أرنوب", "aliases": ["أرنوب"], "gender": "m", "age": "child",
                  "description": "أرنب صغير مهمل", "speaks": true, "role": "boy"}],
  "who":   {"boy": "أرنوب"},                       // as today
  "roles": {"narrator": {"voice": "Puck", "style": "…Text:\n", "kind": "narrator"},
            "boy":      {"voice": "Zephyr", "style": "…Text:\n", "kind": "child-m"}},
  "lines": {"5": [[12, 20, "boy"]]},              // as today: what run_speak_cast.py reads
  "evidence": [
    {"page": 5, "range": [12, 20], "role": "boy", "quote": "نَصِيحَتُكَ جَمِيلَةٌ يَا صَدِيقِي، سَأُفَكِّرُ بِهَا",
     "reason": "ضحك أرنوب وقال", "kept": true,
     "checks": {"span": "unique", "gender": "ok", "explicit": "أرنوب", "agree": true}},
    {"page": 4, "quote": "…", "role": "squirrel", "kept": false, "why": "passes-disagree"}
  ]
}
```

### Checks (all free, all in code)

| Check | Rule | On failure |
|---|---|---|
| span | quote's letters (marks, tatweel, punctuation, alef forms folded) occur exactly once in the page's tokens | narrator, `span-not-found` / `span-ambiguous` |
| overlap | kept spans on a page do not overlap | the later one → narrator |
| gender | «قَالَتْ/صَاحَتْ/رَدَّتْ…» within 3 tokens before ⇒ female; «قَالَ/صَاحَ/رَدَّ…» ⇒ male | narrator, `gender-mismatch` |
| explicit | «قَالَ/قَالَتْ + <alias>» right before the span names the speaker | rule wins; disagreement recorded |
| agree | both passes give the same role for the same span | narrator, `passes-disagree` |
| front matter | page 1 / pages with ISBN or «تأليف» | no character lines |

### Prompts

- **characters**: whole book text. Output: JSON schema. Instruction: list only beings who speak or are
  spoken to; merge aliases; mark `speaks`.
- **attribute_page**: character list + previous page + page + next page. Output: JSON schema with `speaker`
  as an enum of role names. Instruction: copy each spoken line exactly as printed, excluding the speech
  verb and the narrator's words before or after it.
- Pass 2 uses the same prompt with the context order changed (page first), so the passes are not identical.

## Phases

- **Phase 0, Research**: hand references for «أرنوب المهمل» and «الأمانة» (`fixtures/cast/*/reference.json`).
  Compare the existing hand-written `الأمانة` `cast.json` with the reference.
- **Phase 1, Design**: `voices.toml`, `cast.json` v2, prompts, check table above.
- **Phase 2, Tasks**: [tasks.md](tasks.md).

## Complexity tracking

| Violation | Why needed | Simpler alternative rejected because |
|---|---|---|
| 2 attribution passes per page (doubles that cost) | no human review; agreement is the independent evidence | one pass has no way to detect its own wrong spans |
