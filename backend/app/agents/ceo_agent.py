"""
THE CEO'S SEAT IN THE CENTURY INTERNAL RAG APPROVAL WORKFLOW (governance/internal_rag_approval.py).

The CEO (Joe) is a PERSON, not a model: there is no CEO prompt, no model call and no endpoint here. This module is the CEO's TOOL SURFACE, the same shape as the executives' tools, so that a console
the CEO signs in to (a later step) can offer him the one decision that is his alone: final approval of a HIGH-sensitivity proprietary document.

    SPEC / TOOL_NAME   approve_internal_document: list the proposals waiting for the CEO, read one, approve or reject it
    handle(args, user_tier, counts)   run ONE call as the CEO -> (text, ok). NEVER RAISES.

WHAT IT DOES NOT DO, ON PURPOSE
  * IT AUTHENTICATES NOBODY. ``handle`` fixes the actor as "ceo", so whoever can call it IS the CEO as far as the workflow is concerned. The only caller that may ever reach it is an endpoint that has
    already checked the CEO's own key (like the executives' INTERNAL_*_KEY endpoints). NOTHING CALLS IT YET: no route, no agent and no tool loop imports this module, and a test pins that, so no model
    can reach the CEO's approval. Wiring a CEO endpoint is Part 3, with its own key.
  * It adds no rule: the tier (internal only), the status (``pending_ceo_approval`` only), the role check, the audit row and the ingestion are all the approval module's and the tools module's.
"""

from __future__ import annotations

from typing import Any

from app.agents import internal_rag_tools

AGENT_ID = "ceo"
TOOL_NAME = internal_rag_tools.TOOL_APPROVE  # approve_internal_document
SPEC: dict[str, Any] = internal_rag_tools.SPECS[TOOL_NAME]


async def handle(args: Any, user_tier: Any, counts: Any = None) -> tuple[str, bool]:
    """Run ONE approve_internal_document call as the CEO. Returns (text, ok). The caller must already have authenticated the CEO. Refused unless ``user_tier`` is the internal tier. NEVER RAISES."""
    return await internal_rag_tools.handle(AGENT_ID, TOOL_NAME, args, user_tier, counts)
