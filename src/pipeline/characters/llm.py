"""Optional, paid: a text LLM looks only at the lines the local analysis is unsure about.

  --llm off      (default) nothing is sent anywhere
  --llm dry-run  the requests are built and priced, nothing is sent: prints what it would cost
  --llm on       sends them, within --budget-usd per book; needs GEMINI_API_KEY

Cost control:
  * only review lines are sent (most books: a handful), never the whole book;
  * one request per chunk: lines are packed per story up to max_context_tokens, each with its sentence
    before and after, and every chunk carries the book's character registry (context-aware chunking);
  * every answer is cached under <book>/characters/cache/ by a hash of model + prompt: a rerun, or a run
    that stopped half way, pays nothing for what it already has;
  * the cost is estimated before each call and the call is refused if it would cross the budget;
  * calls go through pipeline.ratelimit (shared across processes) and are metered in usage.jsonl.

Trust: the model picks a speaker from the registry's ids only (enum). Its answer can confirm the local
candidate (two methods agree -> accepted) or stand alone (-> still review, with its suggestion recorded).
It never changes a token, and an unknown id or a gender clash with the speech verb is rejected.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path

from .models import Character, Evidence, ReviewItem, RunConfig, Segment, SegmentKind, SegmentStatus, Severity
from .text import Book

log = logging.getLogger("characters.llm")
REPO = Path(__file__).resolve().parents[3]
CHARS_PER_TOKEN = 2.2  # Arabic with diacritics tokenizes densely: a conservative (high) estimate
OUT_TOKENS_PER_LINE = 60
RETRYABLE = ("429", "500", "502", "503", "504", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE", "timed out")


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Item:
    seg: Segment
    before: str
    after: str


@dataclass
class Chunk:
    story: int
    items: list[Item]
    prompt: str = ""
    est_in: int = 0
    est_out: int = 0
    est_usd: float = 0.0


def select(segs: list[Segment]) -> list[Segment]:
    return [s for s in segs if s.status == SegmentStatus.review and s.kind != SegmentKind.group]


def _context(book: Book, s: Segment, n_before: int = 40, n_after: int = 15) -> tuple[str, str]:
    first = book.pages[s.ranges[0].page][s.ranges[0].first].g
    last = book.pages[s.ranges[-1].page][s.ranges[-1].after_last - 1].g
    story_pages = next((st.pages for st in book.stories if st.index == s.story), [])
    lo = max(0, first - n_before)
    while lo < first and book.toks[lo].page not in story_pages:
        lo += 1
    before = " ".join(t.txt for t in book.toks[lo:first])
    after = " ".join(t.txt for t in book.toks[last + 1: last + 1 + n_after])
    return before, after


def registry_text(chars: list[Character]) -> str:
    rows = [f'- id "{c.id}": {c.name} ({c.gender}, {c.age_group}, {c.role}); also called: '
            f'{"، ".join(c.aliases[:5]) or "-"}' for c in chars]
    return "\n".join(rows)


def build_prompt(registry: str, items: list[Item]) -> str:
    lines = "\n\n".join(
        f'[{it.seg.id}] page {it.seg.page}\nBEFORE: {it.before}\nLINE: {it.seg.text}\nAFTER: {it.after}'
        for it in items)
    return f"""You attribute lines of an Arabic children's book to the character who says them.

The book's characters (use these ids only):
{registry}
- id "narrator": the storyteller (not a character's speech)

For every LINE below decide who says it, using the sentences BEFORE and AFTER it.
Rules:
- Answer "narrator" if the LINE is narration, and "unknown" if the text does not make the speaker clear.
  Do not guess: a wrong voice confuses a child more than the narrator reading the line.
- A line spoken by two characters together is "narrator".
- If the LINE is speech followed by narration, give in "spoken_text" ONLY the spoken words, copied exactly
  from the start of the LINE; otherwise copy the whole LINE.
- Do not change, correct or add any word.

Answer only JSON: {{"answers": [{{"id": "s0001", "speaker": "<id>|narrator|unknown",
"spoken_text": "...", "reason": "<one short sentence>"}}]}}

LINES:
{lines}
"""


THINKING_TOKENS_PER_REQUEST = 1300


def estimate(prompt: str, n_items: int, cfg: RunConfig) -> tuple[int, int, float]:
    tin = int(len(prompt) / CHARS_PER_TOKEN) + 50
    # + the model's thinking, billed as output: measured 2026-12-09 on 51 real requests (66,008 output
    # tokens, ~1,300 per request) - the first estimate left it out and came out 3x low
    tout = OUT_TOKENS_PER_LINE * n_items + 50 + THINKING_TOKENS_PER_REQUEST
    return tin, tout, _price(cfg.llm_model, tin, tout)


def _price(model: str, tin: int, tout: int) -> float:
    from pipeline.usage_model import PriceTable, UsageRecord, cost_of
    table = PriceTable.from_toml((REPO / "config" / "prices.toml").read_text(encoding="utf-8"))
    usd = cost_of(UsageRecord(provider="gemini", model=model, operation="estimate",
                              input_tokens=tin, output_tokens=tout), table)
    if usd is None:
        raise BudgetExceeded(f"{model} has no price in config/prices.toml: refusing to spend blind")
    return usd


def plan(book: Book, segs: list[Segment], chars: list[Character], cfg: RunConfig) -> list[Chunk]:
    asked = select(segs)
    registry = registry_text(chars)
    by_story: dict[int, list[Item]] = {}
    for s in asked:
        b, a = _context(book, s)
        by_story.setdefault(s.story, []).append(Item(s, b, a))
    chunks: list[Chunk] = []
    for story, items in sorted(by_story.items()):
        cur: list[Item] = []
        for it in items:
            trial = build_prompt(registry, cur + [it])
            if cur and len(trial) / CHARS_PER_TOKEN > cfg.max_context_tokens:
                chunks.append(Chunk(story, cur))
                cur = []
            cur.append(it)
        if cur:
            chunks.append(Chunk(story, cur))
    for c in chunks:
        c.prompt = build_prompt(registry, c.items)
        c.est_in, c.est_out, c.est_usd = estimate(c.prompt, len(c.items), cfg)
    return chunks


def _cache_path(cache_dir: Path, model: str, prompt: str) -> Path:
    digest = hashlib.sha256((model + "\n" + prompt).encode()).hexdigest()[:24]
    return cache_dir / f"llm_{digest}.json"


def _spent(ledger: Path) -> float:
    return json.loads(ledger.read_text(encoding="utf-8")).get("usd", 0.0) if ledger.exists() else 0.0


def _add_spend(ledger: Path, usd: float, tin: int, tout: int) -> None:
    d = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {"usd": 0.0, "calls": 0,
                                                                                  "input_tokens": 0, "output_tokens": 0}
    d["usd"] = round(d["usd"] + usd, 6)
    d["calls"] += 1
    d["input_tokens"] += tin
    d["output_tokens"] += tout
    ledger.write_text(json.dumps(d, indent=1), encoding="utf-8")


def call_with_retry(fn, tries: int = 4, base: float = 2.0, sleep=time.sleep):
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - classified below; programming errors re-raise at once
            if isinstance(e, (TypeError, AttributeError, KeyError, NameError)):
                raise
            msg = f"{type(e).__name__}: {e}"
            if attempt == tries or not any(r in msg for r in RETRYABLE):
                raise
            wait = base ** attempt + random.uniform(0, 1)
            log.warning("llm retry", extra={"attempt": attempt, "wait_s": round(wait, 1), "error": msg[:200]})
            sleep(wait)


def _default_client():
    import os

    from dotenv import load_dotenv
    from google import genai
    load_dotenv(REPO / ".env")
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def _ask(client, model: str, prompt: str) -> tuple[dict, int, int]:
    from google.genai import types

    from pipeline import ratelimit, usage
    ratelimit.acquire("gemini", model)
    resp = client.models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0))
    units = usage.gemini_units(resp)
    usage.record("gemini", model, "character-attribution", **units)
    return json.loads(resp.text), units.get("input_tokens", 0), units.get("output_tokens", 0)


def run(book: Book, segs: list[Segment], chars: list[Character], cfg: RunConfig, out_dir: Path,
        verb_gender: dict[str, str | None], client=None, ask=_ask) -> dict:
    """Ask about the review lines. Returns a cost summary; updates segments in place."""
    chunks = plan(book, segs, chars, cfg)
    summary = {"mode": cfg.llm, "model": cfg.llm_model, "lines": sum(len(c.items) for c in chunks),
               "requests": len(chunks), "estimated_usd": round(sum(c.est_usd for c in chunks), 6),
               "estimated_input_tokens": sum(c.est_in for c in chunks),
               "estimated_output_tokens": sum(c.est_out for c in chunks),
               "calls_made": 0, "cache_hits": 0, "actual_usd": 0.0, "review": []}
    if cfg.llm != "on" or not chunks:
        return summary
    cache_dir = out_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    ledger = out_dir / "llm_spend.json"
    known = {c.id: c for c in chars}
    from pipeline import usage as usage_mod
    with usage_mod.recording(book.path, "characters"):
        for ch in chunks:
            path = _cache_path(cache_dir, cfg.llm_model, ch.prompt)
            if path.exists():
                answer = json.loads(path.read_text(encoding="utf-8"))["answer"]
                summary["cache_hits"] += 1
            else:
                if _spent(ledger) + ch.est_usd > cfg.budget_usd:
                    raise BudgetExceeded(f"next request ~${ch.est_usd:.4f} would pass the budget "
                                         f"${cfg.budget_usd:.2f} (spent ${_spent(ledger):.4f})")
                client = client or _default_client()
                answer, tin, tout = call_with_retry(lambda: ask(client, cfg.llm_model, ch.prompt))
                usd = _price(cfg.llm_model, tin, tout)
                _add_spend(ledger, usd, tin, tout)
                path.write_text(json.dumps({"model": cfg.llm_model, "answer": answer, "usd": usd},
                                           ensure_ascii=False, indent=1), encoding="utf-8")
                summary["calls_made"] += 1
                summary["actual_usd"] = round(summary["actual_usd"] + usd, 6)
            summary["review"] += apply_answers(ch, answer, known, cfg, verb_gender)
    return summary


def apply_answers(ch: Chunk, answer: dict, known: dict[str, Character], cfg: RunConfig,
                  verb_gender: dict[str, str | None]) -> list[ReviewItem]:
    review = []
    by_id = {it.seg.id: it.seg for it in ch.items}
    for a in answer.get("answers", []):
        s = by_id.get(a.get("id"))
        if s is None:
            continue
        who = a.get("speaker")
        reason = str(a.get("reason", ""))[:200]
        if who in ("narrator", "unknown"):
            s.evidence.append(Evidence(kind="llm", detail=f"LLM: {who} - {reason}"))
            continue
        if who not in known:
            s.evidence.append(Evidence(kind="llm-rejected", detail=f"LLM named unknown id {who!r}"))
            continue
        g = verb_gender.get(s.id)
        if g and known[who].gender != "unknown" and known[who].gender[0] != g:
            s.evidence.append(Evidence(kind="llm-rejected", detail=f"LLM: {who}, but the speech verb is {g}"))
            continue
        spoken = " ".join(str(a.get("spoken_text", "")).split())
        whole = spoken == " ".join(s.text.split())
        s.evidence.append(Evidence(kind="llm", detail=f"LLM: {known[who].name} - {reason}", weight=0.2))
        if who == s.candidate and whole and s.kind == SegmentKind.direct:
            s.status, s.char_id, s.candidate = SegmentStatus.accepted, who, None
            s.confidence = max(s.confidence, 0.85)
            s.method += "+llm"
        else:
            if s.candidate is None:
                s.candidate = who
            review.append(ReviewItem(
                kind="llm-suggestion", severity=Severity.info, page=s.page, segment_id=s.id, char_id=who,
                text=s.text[:120], message=f"LLM suggests {known[who].name}"
                + ("" if whole else f"; spoken part only: «{spoken[:80]}»"),
                suggestion="accept by hand if right (one method only: not applied automatically)"))
    return review
