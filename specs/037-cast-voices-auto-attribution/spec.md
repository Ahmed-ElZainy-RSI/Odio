# Feature Specification: Cast voices with automatic speaker attribution

**Feature:** `037-cast-voices-auto-attribution` · **Created:** 2026-11-24 · **Status:** Draft
**Priority:** P1 · **Depends on:** 001 (page records, `run_speak_cast.py`), 008 (page isolation), 025 (cost metering)
**Input:** product request: each book is read by a narrator, and every character who speaks (child, mother,
teacher, …) has a voice of their own. Nobody reviews the result by hand, so the speaker of each line must be
found automatically and must fail safe.

## Problem

Today a book is read by one voice, or by a cast that was **written by hand**. The hand-written cast works:
`work/الأمانة-راجل` (2026-11-02) was read by 10 voices through `src/pipeline/run_speak_cast.py` and
`cast.json` (22 of 26 pages voiced, 639 tokens anchored, 151 interpolated). But writing `cast.json` means
reading every page and counting token indexes, and at N ≥ 1,000 books nobody will do that.

The hard part is not *who the characters are*: a model given the whole book names them reliably. The hard
parts, measured on «أرنوب المهمل» (12 pages, 4 speaking characters + narrator), are:

| Page | What makes it hard |
|---|---|
| all | **no «» at all**: speech runs inline with narration, so a quote-mark rule finds nothing |
| p4 | opens with «إِلَى أَيْنَ تَذْهَبُ الْآنَ؟» and **no speaker named on the page**; the speaker (the squirrel) is only known from p3 |
| p5 | «قَالَ: نَصِيحَتُكَ جَمِيلَةٌ يَا صَدِيقِي، سَأُفَكِّرُ بِهَا، **وَتَرَكَهُ أَرْنُوبٌ، وَذَهَبَ**»: the speech **ends mid-line** and narration resumes |
| p7 | «فَرَدَّ عَلَيْهِ قَائِلًا:» with no name; the speaker follows from the previous line's vocative «وَأَنْتَ يَا أَرْنُوبُ» |
| p9 | «يُحَدِّثُ نَفْسَهُ:»: the character speaks to himself |
| p1 | title, author, ISBN: front matter |

So the risk is a **wrong span** (the narrator's words in a character's voice) more than a wrong name.
A wrong voice on a line confuses a child more than the narrator reading it, so every uncertain
line falls back to the narrator.

## User Scenarios & Testing

### User Story 1: The book's characters are found once (Priority: P1)

Given a book whose pages are ready for TTS (`status` `diacritised`/`keep`), the system reads the **whole
book** and lists its speaking characters, each with gender, age group (child / adult / elderly), a one-line
description and the names the text uses for them («سنجوب» = «السِّنْجَاب»). Characters are grouped into
roles (several boys may share one boy's voice), and every role gets a voice and style from a fixed
registry by rule (gender × age group), so no voice is chosen ad hoc.

**Why this priority:** every later step picks speakers *from this list only*.
**Independent test:** run on «أرنوب المهمل» with a recorded model answer; the list is narrator + أرنوب,
السنجاب, القندس, الفأر; زوجة السنجاب is listed as non-speaking; no role is invented.

**Acceptance scenarios:**
1. **Given** a book, **When** characters are detected, **Then** `cast.json` has `characters` and `roles`,
   and every role's `voice` and `style` come from the voice registry.
2. **Given** a character who never speaks, **Then** it gets no role.

### User Story 2: Each line is given to its speaker, or to the narrator (Priority: P1)

For each page, with the character list, the previous page and the next page as context, the model returns
every spoken line as **its exact text** plus a speaker chosen **from the list only**, and a short reason.
Code, not the model, finds that text in the page's tokens and turns it into a `[first, after_last, role]`
range. A line is kept only if every check passes; otherwise it is read by the narrator and recorded as
rejected, with the reason.

**Why this priority:** this replaces the hand-written `lines`.
**Independent test:** with recorded model answers for «أرنوب المهمل» and «الأمانة», the produced `lines`
match a hand-written reference; on «الأمانة» they are compared with the existing `cast.json`.

**Acceptance scenarios:**
1. **Given** p5 of «أرنوب المهمل», **Then** «نَصِيحَتُكَ جَمِيلَةٌ يَا صَدِيقِي، سَأُفَكِّرُ بِهَا» is أرنوب's
   and «وَتَرَكَهُ أَرْنُوبٌ، وَذَهَبَ» is the narrator's.
2. **Given** a quoted text the model returns that does not occur in the page's tokens (letters compared with
   marks stripped), **Then** that line goes to the narrator, reason `span-not-found`.
3. **Given** «قَالَتْ» right before a line and a male speaker returned, **Then** the line goes to the narrator,
   reason `gender-mismatch`.
4. **Given** «قَالَتِ الْأُمُّ:» right before a line, **Then** the speaker is the mother whatever the model said,
   and a disagreement is recorded.
5. **Given** two attribution passes that disagree on a line, **Then** that line goes to the narrator, reason
   `passes-disagree`.

### User Story 3: Check before paying (Priority: P2)

Before any TTS call, a free check prints every page split into speakers exactly as it will be sent, lists
errors (range outside the page, unknown role, role without voice) and counts the TTS requests the
missing pages will take. (A first version exists: `work/audio/check_cast.py`.)

**Independent test:** run on a fixture book; no network; exit code 1 on any error.

### User Story 4: A character keeps the same voice across a series (Priority: P2)

A series registry (e.g. «حكايات الغابة») records each recurring character's voice. A book of the series
reuses it, so أرنوب sounds the same in every book.

### Edge cases

- A page with no speech: one narrator stretch, as today.
- Speech that starts on one page and continues on the next.
- Speech that ends mid-line, followed by narration («…، وَتَرَكَهُ أَرْنُوبٌ، وَذَهَبَ»).
- An unnamed reply («فَرَدَّ عَلَيْهِ قَائِلًا:»): taken from turn-taking or a vocative, else narrator.
- Self-talk («يُحَدِّثُ نَفْسَهُ»): the character's voice.
- Stray quote marks left by OCR («عَاصِمٌ»»): ignored when locating spans.
- The same sentence twice on one page: the span must be unique in its search window, else narrator.
- Front matter (title, ISBN): never attributed to a character.
- All characters of one gender: the gender check cannot separate them; the other checks still apply.
- The model returns a speaker not in the list: rejected (the schema enum prevents it; checked anyway).
- Quota (429) mid-book: attribution resumes from the next unattributed page; nothing already paid is repaid.

## Requirements

### Functional requirements

- **FR-001**: The system MUST detect characters from the whole book's text in one request and write them to
  `cast.json` → `characters` (name, aliases, gender, age group, description, speaks: bool).
- **FR-002**: The system MUST map characters to roles and roles to voices **by rule** from a voice registry
  (gender × age group → voice + style), never by free model choice. The narrator voice is fixed per series.
- **FR-003**: Every `style` MUST end with the guard sentence proven on «الأمانة»:
  `Speak only the text after the word Text, word for word, and do not speak these instructions.\n\nText:\n`.
- **FR-004**: Attribution MUST ask for the line's **verbatim text** and a speaker from an enum of the book's
  roles, and MUST NOT ask the model for token indexes.
- **FR-005**: Code MUST locate each returned line in the page's tokens by letters only (marks, tatweel,
  punctuation and alef forms folded), and MUST require a unique match.
- **FR-006**: A line MUST pass all of: span found and unique; gender agreement with an adjacent speech verb
  when one exists; agreement with an explicitly named speaker when one exists; agreement of two attribution
  passes. A line that fails any check MUST be read by the narrator.
- **FR-007**: Every kept and every rejected line MUST be recorded in `cast.json` → `evidence` with page,
  range, role, quoted text, the model's reason and each check's result.
- **FR-008**: Attribution MUST never change a token's text or id (constitution II): it only produces ranges.
- **FR-009**: Attribution MUST be per page, resumable, and isolated: one page's failure leaves that page
  narrator-only and reported, and the run continues (constitution V).
- **FR-010**: No paid call runs without an explicit command; a `--dry-run` MUST print the number of requests
  and the estimated cost and call nothing.
- **FR-011**: The output `cast.json` MUST stay readable by the unchanged `run_speak_cast.py` (`roles`,
  `lines` keep their current shape; new keys are additive).
- **FR-012**: [NEEDS CLARIFICATION: product] the maximum number of distinct voices per book (الأمانة used 10).
- **FR-013**: [NEEDS CLARIFICATION: product] narrate front matter (title, author) or skip it. Shared with 014.

### Key entities

- **Character**: someone in the story. Name, aliases, gender, age group, description, `speaks`.
- **Role**: one voice. One or more characters, a `voice`, a `style`, a `kind` (narrator, child, woman, man,
  elderly, …).
- **Line**: `[first, after_last, role]` on a page, as `run_speak_cast.py` reads it today.
- **Evidence**: why a line was kept or sent to the narrator.
- **Voice registry**: gender × age group → voice + style; plus per-series character → voice.

## Success Criteria

- **SC-001**: On «أرنوب المهمل» and «الأمانة», ≥ 95% of spoken lines get the same speaker as the hand
  reference, and **0** narration words are put in a character's voice (a wrong span is worse than a missed line).
- **SC-002**: Every line not kept is read by the narrator and listed with a reason; no page fails because of
  attribution.
- **SC-003**: The free check (US3) runs with zero network calls and finds 100% of the planted errors in its
  test fixture.
- **SC-004**: Attribution cost is stated per page and per 1,000 books (plan.md) and metered in `usage.jsonl`.

## Assumptions & Out of scope

- The text is already corrected and diacritized (constitution I); attribution reads it, never changes it.
- TTS engine, word timing and audio assembly are unchanged (`run_speak_cast.py`, `align_whisper.py`).
- No human review per book. One listening check of the first two books, once, before scaling (SC-001 is
  measured against hand references for those two only).
- Out of scope: multi-speaker single-request TTS (limited to 2 speakers), emotion per line, speaker colors in
  the reader, the service (Job B carries one narrator; see 032).
