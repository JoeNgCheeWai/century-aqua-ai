"""
DeepAqua Studio, PHASE 1: the document planner.

One Sonnet call turns the boardroom report and the question into an OUTLINE (outline_schema: chapters with a title, a target length and key points; assets, each tied to a chapter; metadata). Code validates
whatever came back. If the call fails, is cut off, or returns something unusable, the planner returns the report type's STANDARD outline and says so (Law 4: the report is still written). NEVER RAISES.

Assets are described here but their NUMBERS are not invented here: a chart or table is built in phase 3 from figures that appear in the boardroom report, or it is skipped.
"""

from __future__ import annotations

import logging
from typing import Any

from app.studio import common, cost, llm, outline_schema, report_types

logger = logging.getLogger(__name__)


def fallback_outline(query: str, report_type: str, reason: str) -> dict[str, Any]:
    return {"title": outline_schema.text(query, 90) or report_types.label(report_type), "subtitle": report_types.label(report_type), "chapters": report_types.standard_outline(report_type),
            "assets": [], "fallback": True, "fallback_reason": reason}


async def plan_outline(query: str, source: str, report_type: str, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    The outline dict: title, subtitle, chapters, assets, metadata (title, author, date, tier, user_id, report_type) and ``fallback`` (True when the standard outline was used) with its reason.
    One model call, recorded on the ledger bound to this context. NEVER RAISES.
    """
    try:
        reply = await llm.ask(outline_schema.SYSTEM, outline_schema.build_prompt(query, source, report_type), max_tokens=cost.OUTLINE_MAX_TOKENS, phase=llm.OUTLINE_PHASE)
    except Exception as exc:  # only the type: the provider's text can carry request data
        logger.warning("studio: the planning call failed (%s); using the standard outline", type(exc).__name__)
        outline = fallback_outline(query, report_type, f"the planning call failed ({type(exc).__name__})")
    else:
        outline = None if reply.truncated or not reply.text.strip() else outline_schema.validate(outline_schema.parse_json(reply.text), report_type)
        if outline is None:
            outline = fallback_outline(query, report_type, "the planner's reply was cut off, empty or not a usable outline")
    outline["title"] = outline.get("title") or outline_schema.text(query, 90) or report_types.label(report_type)
    outline["metadata"] = {"author": common.AUTHOR, "date": common.now()[:10], "report_type": report_type, **(metadata or {}), "title": outline["title"]}
    return outline
