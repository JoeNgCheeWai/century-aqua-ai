"""
DeepAqua Studio, PHASE 2: the chapter generator.

ONE Sonnet call PER chapter, so each is metered on its own (the ledger tags it ``chapter-NN``) and one failure costs one chapter. A chapter is markdown written from the boardroom report, the outline, and a
SHORT SUMMARY of each earlier chapter (never their full text: the context stays small and the cost per chapter flat). The prompt and helpers are in chapter_prompt.py.

Law 4, graceful degradation: a chapter whose call fails, is cut off at its token cap, comes back empty, or is not written because the budget is spent becomes a labelled PLACEHOLDER; the report still delivers.
A placeholder is honest: it says the chapter was not written and why. Code never writes chapter content itself.
"""

from __future__ import annotations

import logging
from typing import Any

from app.orchestration import orchestration_ledger
from app.studio import cost, llm, report_storage
from app.studio.chapter_prompt import OK, PLACEHOLDER, SYSTEM, Chapter, build_prompt, count_words, ensure_markers, placeholder

logger = logging.getLogger(__name__)

__all__ = ["Chapter", "OK", "PLACEHOLDER", "write_chapter"]


def _skipped(number: int, title: str, name: str, reason: str) -> Chapter:
    return Chapter(number, title, PLACEHOLDER, placeholder(reason), 0, reason, name)


async def write_chapter(outline: dict[str, Any], index: int, source: str, query: str, previous: list[Chapter], *, budget_usd: float, spent_usd: float) -> Chapter:
    """One chapter, one call. NEVER RAISES: any failure is a placeholder Chapter with the reason."""
    spec = outline["chapters"][index]
    number, title = index + 1, spec["title"]
    name = report_storage.chapter_filename(number, title)
    allowed, remaining = cost.chapter_allowance(budget_usd, spent_usd, len(source), spec["target_words"])
    if not allowed:
        return _skipped(number, title, name, f"the report's cost budget was reached (${remaining:.2f} left)")
    ids = [a["id"] for a in outline.get("assets", []) if a.get("chapter") == number]
    try:
        with orchestration_ledger.sub_task_scope(f"chapter-{number:02d}", "studio"):
            reply = await llm.ask(SYSTEM, build_prompt(outline, index, source, query, previous), max_tokens=cost.chapter_max_tokens(spec["target_words"]), phase=llm.CHAPTER_PHASE)
    except Exception as exc:  # only the type: the provider's text can carry request data
        logger.warning("studio: chapter %d failed (%s)", number, type(exc).__name__)
        return _skipped(number, title, name, f"the model call failed ({type(exc).__name__})")
    text = (reply.text or "").strip()
    if not text:
        return _skipped(number, title, name, "the model returned nothing")
    if reply.truncated:  # a half-written chapter would read as finished: it is not kept
        return _skipped(number, title, name, "the chapter was cut off at its length limit")
    body = ensure_markers(text, ids)
    return Chapter(number, title, OK, body, count_words(body), None, name)
