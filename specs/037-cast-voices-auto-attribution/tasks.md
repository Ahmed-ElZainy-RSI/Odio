# Tasks: Cast voices with automatic speaker attribution

**Input:** `specs/037-cast-voices-auto-attribution/` (plan.md, spec.md)

Format: `- [ ] T### [P] [US#] description — path`
- `[P]` = can run in parallel (different files, no dependency)
- `[US#]` = user story it serves
- `[x]` = done (with evidence: test name / commit / file)

## Phase 1: Setup

- [x] T001 Working folder for cast audio, README with the technique, template, «الأمانة» copied from
  `D:\Full_Project\Odio\work\الأمانة-راجل` (22/26 pages voiced). Evidence: `work/audio/` (git-ignored)
- [x] T002 [US3] Free cast check, first version. Evidence: `work/audio/check_cast.py` run on «الأمانة»:
  0 errors, pages 20/23/24/26 missing = 12 TTS requests
- [ ] T003 [P] Hand reference for «أرنوب المهمل» (12 pages): every spoken line, speaker, range —
  `src/tests/fixtures/cast/arnoub/reference.json`
- [ ] T004 [P] Hand reference for «الأمانة» from its existing `cast.json`, checked against the text —
  `src/tests/fixtures/cast/amana/reference.json`

## Phase 2: Foundational (blocks all stories)

- [ ] T010 Voice registry: kind (narrator, child-m, child-f, woman, man, elderly-m, elderly-f) → voice + style
  with the guard sentence (FR-003); seed from «الأمانة»'s 10 roles — `config/voices.toml`
- [ ] T011 `cast.json` v2 reader/writer, additive keys, v1 still accepted — `src/pipeline/cast_detect.py`
- [ ] T012 Letter-folding key for span search (reuse `speak.key` / `normalize_for_compare`) —
  `src/pipeline/cast_detect.py`

## Phase 3: User Story 2 (P1), line attribution and checks

Tests first (they must fail before implementation):
- [ ] T020 [P] [US2] `locate_span`: unique match, not found, ambiguous, stray «»» ignored —
  `src/tests/test_cast_detect.py`
- [ ] T021 [P] [US2] checks: gender mismatch, explicit speaker wins, passes disagree, overlap, front matter —
  `src/tests/test_cast_detect.py`
- [ ] T022 [P] [US2] p5 of «أرنوب المهمل»: «وَتَرَكَهُ أَرْنُوبٌ، وَذَهَبَ» stays with the narrator —
  `src/tests/test_cast_detect.py`

Implementation:
- [ ] T025 [US2] `explicit_speakers(page)`: rule-based named speaker before a colon — `cast_detect.py`
- [ ] T026 [US2] `attribute_page(client, roles, prev, page, next)` with JSON schema, enum speaker, usage
  recorded — `cast_detect.py`
- [ ] T027 [US2] `decide(page, pass1, pass2, explicit)` → lines + evidence — `cast_detect.py`

**Checkpoint:** US2 testable alone with recorded answers.

## Phase 4: User Story 1 (P1), characters and roles

- [ ] T030 [P] [US1] test: recorded answer for «أرنوب المهمل» → 4 speaking characters + narrator, wife
  non-speaking — `src/tests/test_cast_detect.py`
- [ ] T031 [US1] `characters(client, book_text)` → characters[] — `cast_detect.py`
- [ ] T032 [US1] `assign_roles(characters, registry, series)` by rule (FR-002) — `cast_detect.py`

## Phase 5: Driver

- [ ] T040 [US1][US2] `run_cast_detect.py <book dir> [--pages] [--dry-run]`: resumable per page in
  `cast_pages/`, failed page → narrator-only + `failures` record — `src/pipeline/run_cast_detect.py`
- [ ] T041 [US1][US2] test: resume after a simulated 429 repays nothing — `src/tests/test_cast_detect.py`
- [ ] T042 test: output `cast.json` is accepted by `run_speak_cast.stretches` for every page —
  `src/tests/test_cast_detect.py`

## Phase 6: User Story 3 (P2), free check

- [ ] T050 [US3] Move `work/audio/check_cast.py` → `tools/check_cast.py`; add evidence summary (kept /
  narrator by reason) — `tools/check_cast.py`
- [ ] T051 [US3] test with planted errors (range outside page, unknown role, no voice) — `src/tests/`

## Phase 7: User Story 4 (P2), series consistency

- [ ] T060 [US4] Series → character → voice in `config/voices.toml`; `assign_roles` reuses it
- [ ] T061 [US4] test: two books of «حكايات الغابة» give أرنوب the same voice

## Phase 8: Measure (paid, needs approval)

- [ ] T070 Run on «أرنوب المهمل» and «الأمانة» (≈ $0.30 total, attribution only); compare with T003/T004;
  record SC-001 numbers and measured cost/page in this file
- [ ] T071 Finish «الأمانة» audio: `run_speak_cast.py work/audio/books/الأمانة 20 23 24 26` (12 TTS requests)
- [ ] T072 One listening check of both books (once, before scaling)

## Phase N: Polish

- [ ] T090 `docs/tools-reference.html`: `run_cast_detect.py`, `check_cast.py`
- [ ] T091 `specs/README.md` status → done when SC-001 is met

## Dependencies

T003–T004 → T020–T022 (fixtures) → T025–T027 → T031–T032 → T040–T042 → T070.
T010–T012 block everything after Phase 2. T050–T051 and T060–T061 can run in parallel after T040.
Paid tasks (T070–T072) run only after approval.
