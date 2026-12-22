"""V2-only safety gate between primary recognition and text publication."""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from time import monotonic
from typing import Any

from ai_engine.domain.errors import AiEngineError, AiInferenceError, FailureContext
from ai_engine.domain.tokens import Token
from ai_engine.observability import history
from ai_engine.ports.rate_budget import RateBudget


def uncertain() -> AiInferenceError:
    return AiInferenceError(
        "No text recognized on a page with possible content. Review the source.",
        context=FailureContext("OCR_FALSE_BLANK_SUSPECTED", stage="blank_check"),
    )


def check_words(tokens: Sequence[Token], extra: dict, quality: dict) -> list[str]:
    """Flag suspicions without changing reading order, letters, marks or IDs."""
    warnings = []
    if not any(c.isalnum() and c != "ـ" for token in tokens for c in token.text):
        raise AiInferenceError(
            "No readable words survived recognition.",
            context=FailureContext("OCR_TEXT_LOST", stage="ocr"),
        )
    if extra.get("repeated_lines") == "yes":
        warnings.append("REPEATED_LINES")
    if extra.get("cleanup_changed") == "yes":
        warnings.append("CLEANUP_CHANGE_PREVENTED")
    if any(not t.text or "\ufffd" in t.text or unicodedata.combining(t.text[0]) for t in tokens):
        warnings.append("MALFORMED_TEXT")
    if len(tokens) <= 2 and quality.get("contrastStdDev", 0) >= 15:
        warnings.append("SHORT_TEXT")
    return warnings


async def recognize_image(
    *,
    engine: Any,
    image: bytes,
    page: int,
    quality: dict,
    scratch: Path,
    enabled: bool,
    budget: RateBudget | None,
) -> tuple[Sequence[Token], dict]:
    tokens, provenance = await asyncio.to_thread(
        engine.extract_page, page_image=image, pdf_path=None, page_number=page
    )
    start = monotonic()
    result: dict = {}
    if not tokens:
        if getattr(provenance, "extra", {}).get("lines", "0") != "0":
            raise AiInferenceError(
                "OCR returned lines without usable tokens.", context=FailureContext("OCR_TEXT_LOST")
            )
        if quality.get("uniformLight") is True:
            await history.record(
                "blank_check",
                "succeeded",
                "Empty OCR on a uniform light page.",
                start,
                code="EMPTY_PAGE",
            )
            return [], {"blankCheck": "UNIFORM_LIGHT"}
        await history.record(
            "blank_check",
            "warning",
            "Empty OCR requires confirmation.",
            start,
            code="OCR_FALSE_BLANK_SUSPECTED",
        )
        verify = getattr(engine, "verify_empty", None)
        if not enabled or verify is None:
            raise uncertain()
        if budget:
            await budget.acquire(getattr(engine, "provider", "local"))
        # Claim the one paid check before dispatch, including across worker restarts.
        scratch.mkdir(parents=True, exist_ok=True)
        try:
            (scratch / "blank-verification.started").touch(exist_ok=False)
        except FileExistsError:
            raise uncertain() from None
        started = monotonic()
        async with history.stage("blank_verification", "Secondary inspection returned a decision."):
            try:
                tokens, provenance = await asyncio.to_thread(
                    verify, page_image=image, page_number=page
                )
            except AiEngineError as exc:
                context = exc.reason.context
                if context and context.cause in ("OCR_FALSE_BLANK_SUSPECTED", "OCR_TEXT_LOST"):
                    raise
                raise AiInferenceError(
                    "Secondary OCR inspection failed.",
                    context=FailureContext(
                        "OCR_VERIFICATION_FAILED",
                        context.status if context else None,
                        "blank_verification",
                    ),
                ) from exc
            if not tokens and getattr(provenance, "extra", {}).get("blank_confirmed") != "yes":
                raise uncertain()
        if not tokens:
            await history.record(
                "blank_check",
                "succeeded",
                "Secondary inspection confirmed no reading text.",
                started,
                code="EMPTY_PAGE",
            )
            return [], {"blankCheck": "CONFIRMED_NO_TEXT"}
        result["blankCheck"] = "OCR_RECOVERED"
        await history.record(
            "blank_check",
            "succeeded",
            "Recovered text from secondary inspection.",
            started,
            code="OCR_RECOVERED",
        )
    warnings = check_words(tokens, getattr(provenance, "extra", {}), quality)
    if warnings:
        result["ocrWarnings"] = warnings
        await history.record(
            "ocr_review", "warning", ", ".join(warnings), start, code="OCR_UNCERTAIN"
        )
    return tokens, result
