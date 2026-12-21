# Audiobook pipeline: voice → Gemini listening review → fix → approve (5/5)

Built December 2026 for the «دار الريادة» children's books. This document explains what the code does, why each
rule exists, and how to run it. (Arabic summary at the end.)

## 1. The flow, per book

```
source book (result/دار الريادة/<book>)            never modified
      │  prepare / revoice
      ▼
result/audiobook_v1/voice/<book>/book/             all work happens here
      │  1. VOICE   Gemini TTS, one take per line; narrator pitch guard; finish (loudness, word timing, HTML)
      │  2. LISTEN  Gemini listens to every page against its script → findings per page + score 0–5
      │  3. FIX     only the lines with a finding are recorded again (new seeds, a hint; the text never changes)
      │  4. RE-CUT  the book is cut and finished again (free), the changed pages are listened to again
      │  … up to 3 rounds a run, up to 3 runs a book
      ▼
APPROVED (every page 5/5, nothing blocking, clean HTML check)
      → copied to Desktop/RSI Audiobooks/الجديد
      → report in Desktop/RSI Audiobooks/مراجعة السمع/<book>_مراجعة.html
      → the new audio (audio/pNNN.wav), pages (pNNN.json), cast and reader copied into the book's own folder
        result/دار الريادة/<book>/ (old files kept once in backups/<date>_source_before_new/<book>/)
        (tools/audiobook/export_pages.py; by hand: `python tools/audiobook/export_pages.py --all-approved`)
```

## 2. How to run

| What | Command |
|---|---|
| New books, end to end | `run_pipeline.bat التسامح الغيرة "حسن الخلق" الذكاء` |
| Books already voiced: review + fix only | `run_fix.bat "الغضب والجدال"` |
| Listen only (a report, no fixing) | `run_review.bat <book> <usd>` |
| Expected cost only (no request) | `python tools/audiobook/book_pipeline.py --book <book>` |

Arabic launchers with the same effect: `التحسين/شغل_كتب_جديدة.bat`, `التحسين/صلح_كتب_متسجلة.bat`.

Budgets: `VOICE_USD` (default 0.45 a book), `REVIEW_USD` (0.45; 0.35 in `run_fix.bat`), `TRIES` (3 approve runs).

## 3. The files

| File | Role |
|---|---|
| `tools/audiobook/book_pipeline.py` | The pipeline: voice → approve, repeated up to `--tries`; `--review-only` for voiced books. |
| `tools/audiobook/voice_books.py` | Recording with Gemini TTS. `redo_line()` records one line again (hint, new seeds from `round_`), with the narrator pitch gate and a "every word heard" check. `fix_narrator()` re-records narrator lines off pitch. |
| `tools/audiobook/review_book.py` | Commands `estimate`, `listen`, `approve`. The approve loop (section 4), the ledger guard, network retry (`_net`), the report and `approval.json`. |
| `tools/audiobook/review_fix.py` | The rules: which finding is re-recorded (`fix`), reported only (`cast`, `text`), and the hint sent to the reader. Maps a finding to its line (`locate`, `plan`). |
| `src/pipeline/listen_review.py` | The Gemini listening layer: page audio + script with `@MM:SS` highlight times + reference clips → JSON findings (schema), cached; `verdict()`, `report_html()`. |
| `tools/audiobook/verify_html.py` | Local check of the finished HTML: every word highlighted, in order, inside the audio. |
| `tools/audiobook/run_audiobook.py` | Prices (`LISTEN_PRICES`), `PAID_OPERATIONS=("tts","listen")`, actual spend from `usage.jsonl`. |
| `src/tests/test_listen_review.py`, `test_review_fix.py`, `test_voice_books_narrator_fix.py` | Tests (no paid call). |

## 4. The approve loop (`review_book.approve`)

1. Listen to the whole book: `gemini-3.8-flash`, 4 pages a request, reference clips (the approved narrator,
   الأمانة p4, ≤8 s; each character's longest line, ≤8 s). Answers are cached in `review/cache/` by
   model + instructions + references + page audio + script, so the same audio is never paid for twice.
2. `review_fix.plan()` turns findings into lines to record again.
3. Each line: `redo_line(..., hint=..., round_=n)`; the seed range moves on each round and is persisted in
   `review/line_rounds.json`, so a restarted run never retries a take already rejected. A hint that Gemini TTS
   refuses (HTTP 400) is retried without the hint.
4. `record(name, 0)` re-cuts the book, `finish` re-times words and rebuilds the HTML (free, local).
5. Only the changed pages are listened to again. Up to `ROUNDS = 3`.
6. `review/approval.json`: `approved`, `pages_below_5`, `blocking`, `for_the_user` (boy-voice notes),
   `for_the_teachers` (mistakes in the printed text), `spent_usd`.

**Never stop a run during `finish`**: the audio has been re-cut, the listen cache no longer matches, and the next
run pays for a full listen again.

## 5. The rules (decisions of the project owner, 2026-12-20)

| Finding | What happens | Why |
|---|---|---|
| Mispronunciation, wrong tashkeel/i'rab, skipped/added/repeated words, cut-off, glitch, noise, speed, pauses, volume | re-recorded (any severity) | "5/5 — Arabic teachers will listen" |
| Reader read the words exactly as written, Gemini objects to the **printed** tashkeel (`heard == words`) | `text`: listed for the teachers, not re-recorded, does not block | «القارئ يقرا المكتوب» — the text is never changed |
| A boy's line sounds like a girl | `cast`: reported only, does not block | «أسيب الصوت زي ما هو» — keep each voice print the same in all books |
| Any other character in a wrong voice (e.g. the mother read by a child voice) | re-recorded | only the boy voices were kept |
| Words read differently from the text, whatever the finding's type | re-recorded | the reader must read what is written |
| Narrator voice changed / sounds female / child | re-recorded | the narrator must be 100% consistent |
| Highlight out of sync | re-recorded (a clean take is timed again) | a click + long silence before a take threw timing off by 1 s (الغضب والجدال p3) |

A page with a score below 5 passes only if its remaining findings are all `cast` or `text`.

## 6. Money

* Every paid call (TTS and listening) goes through `result/audiobook_v1/spend_ledger.json`: a run stops
  **before** a request that would pass its own budget or the ledger's `cap_usd`. Each cap change is recorded in
  `cap_changes` with the owner's approval.
* Real costs seen: a full listen ≈ $0.15–0.23 a book (≈ $0.026 a 4-page request); voicing a book ≈ $0.25;
  a fix round ≈ $0.05–0.10.
* Listening is priced at 2× the text input rate as a safety margin.
* Gemini scores vary a little between two listens of the same audio (±0.2).

## 7. What must never be committed or changed

* `.env` (the Gemini key) — already in `.gitignore`.
* `result/`, `backups/`, `result_backup_*`, `work/`, `models/`, `tmp/`: books, audio, large files.
* The source books (`result/دار الريادة/…`) and the staged books (`result/audiobook_v1/دار الريادة/…`).
* `usage.jsonl` keeps its name (the spend is read from it).

---

## ملخص بالعربي

* **الفكرة:** كل كتاب بيتسجّل بـ Gemini TTS، وبعدين Gemini بيسمعه صفحة صفحة ويقارنه بالنص. أي سطر فيه غلط بيتسجّل
  لوحده تاني من غير ما النص يتغير. الكتاب بيتعمد بس لما كل صفحة تاخد 5/5.
* **التشغيل:** `run_pipeline.bat` للكتب الجديدة، و `run_fix.bat` للكتب المتسجلة. أو من فولدر `التحسين`.
* **القواعد:** القارئ بيقرا المكتوب بالظبط، وأخطاء الكتاب نفسه بتتكتب للمدرسين. أصوات الولاد بتفضل زي ما هي.
  أي غلط تاني في القراءة أو الصوت أو التظليل بيتصلح.
* **الفلوس:** كل حاجة مدفوعة بتقف قبل ما تعدّي الحد المكتوب في `spend_ledger.json`.
* **الملفات المهمة:** `book_pipeline.py`، `review_book.py`، `review_fix.py`، `listen_review.py`، `voice_books.py`.
