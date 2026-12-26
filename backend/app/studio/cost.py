"""
DeepAqua Studio, cost governance (Doctrine 1.3 Law 3).

BEFORE the run: ``estimate_report_cost`` prices the whole report with NO model call, from the orchestration ledger's own price table (orchestration_ledger.price_call) and the allowances below, so the
endpoint can refuse an over-budget request with HTTP 402. DURING the run: every model call is recorded on a ledger bound by pipeline.run_report, and ``chapter_allowance`` stops the run writing new
chapters once the ledger says the budget is spent (the remaining chapters become labelled placeholders, Law 4). AFTER the run: the ledger's breakdown is the report's cost record.

The allowances are PROVISIONAL, like the ledger's own: they are planning figures typed here, not measurements. The estimate is for the whole report as planned at the type's MAXIMUM chapter count,
so it is on the high side of a typical report. It is not a ceiling on its own: the run-time stop is what holds the line.
"""

from __future__ import annotations

import math
from typing import Any

from app.orchestration import orchestration_ledger as ledger
from app.studio import report_types

CHARS_PER_TOKEN = 4
TOKENS_PER_WORD = 2.0  # output tokens per target word: English is about 1.4, Vietnamese and other languages more; this leaves room
OVERHEAD_INPUT_TOKENS = 2500  # a call's own prompt: the rules, the outline, the summaries of the chapters before it
OUTLINE_OUTPUT_TOKENS = 3500
OUTLINE_MAX_TOKENS = 4000
CHAPTER_MIN_TOKENS, CHAPTER_MAX_TOKENS = 1500, 8000
BASIS = ("An EXPECTED cost from provisional planning allowances and the orchestration ledger's price table (Sonnet), not a measured price and not an invoice. Assets and assembly run on the server and "
         "are counted as $0. It assumes the type's maximum chapter count at the default length.")


def source_tokens(source_chars: int) -> int:
    from app.studio import common

    return min(max(0, int(source_chars)), common.MAX_SOURCE_CHARS) // CHARS_PER_TOKEN


def chapter_max_tokens(target_words: int) -> int:
    """The output cap of one chapter call: the target length in tokens, with a margin, inside [CHAPTER_MIN_TOKENS, CHAPTER_MAX_TOKENS]."""
    return max(CHAPTER_MIN_TOKENS, min(CHAPTER_MAX_TOKENS, int(target_words * TOKENS_PER_WORD) + 400))


def _price(tokens_in: int, tokens_out: int) -> float:
    return ledger.price_call(ledger.SONNET, tokens_in, tokens_out)[0]


def chapter_cost(source_chars: int, target_words: int = report_types.DEFAULT_WORDS) -> float:
    return _price(source_tokens(source_chars) + OVERHEAD_INPUT_TOKENS, chapter_max_tokens(target_words) - 400)


def estimate_report_cost(report_type: str, source_chars: int) -> dict[str, Any]:
    """{estimated_cost_usd, outline_usd, chapters_usd, per_chapter_usd, chapters, model_calls, basis}: the planned report priced before anything runs. Pure; never raises."""
    chapters = report_types.max_chapters(report_type)
    outline = _price(source_tokens(source_chars) + OVERHEAD_INPUT_TOKENS, OUTLINE_OUTPUT_TOKENS)
    each = chapter_cost(source_chars)
    total = round(outline + each * chapters, 4)
    return {"estimated_cost_usd": total, "outline_usd": round(outline, 4), "chapters_usd": round(each * chapters, 4), "per_chapter_usd": round(each, 4), "chapters": chapters,
            "model_calls": 1 + chapters, "report_type": report_type, "source_chars": min(max(0, int(source_chars)), 10**9), "basis": BASIS}


def chapter_allowance(budget_usd: float, spent_usd: float, source_chars: int, target_words: int) -> tuple[bool, float]:
    """(may the next chapter be written, the dollars left). A chapter is written only when what is left covers one chapter's estimate, so the run stops BEFORE it would overspend, not after."""
    remaining = round(max(0.0, float(budget_usd) - float(spent_usd)), 6) if math.isfinite(float(budget_usd)) else 0.0
    return remaining >= chapter_cost(source_chars, target_words), remaining
