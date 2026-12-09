# Requirements Quality Checklist: Cast voices with automatic speaker attribution

**Purpose:** validate the spec before planning · **Spec:** [spec.md](spec.md)

## Content quality
- [x] No implementation details leak into user stories
- [x] Every story is independently testable (each has an independent test with recorded answers)
- [x] Written for a non-engineer stakeholder (problem shown on real pages of «أرنوب المهمل»)

## Requirement completeness
- [ ] No `[NEEDS CLARIFICATION]` markers remain: **2 open**: FR-012 max voices per book (product),
  FR-013 front matter (product, shared with 014)
- [x] Every FR is testable and unambiguous
- [x] Success criteria are measurable and technology-agnostic
- [x] Edge cases cover: empty page, quota exhaustion (429), provider non-determinism (2 passes), Arabic-specific
  normalization (alef forms, tatweel, marks, stray «»»), front matter
- [x] Cost per page and per 1,000 books stated where paid calls are involved (plan.md, marked projection)

## Constitution
- [x] Token ids preserved through every mutation (II): attribution produces ranges only (FR-008)
- [x] No letter change without independent evidence (III): no letter is changed; uncertain lines go to the
  narrator
- [x] Per-page failure isolation stated (V): FR-009
