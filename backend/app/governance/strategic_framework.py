"""
STRATEGIC FRAMEWORK QUERY, Part 1 of 2 of the Strategic Thinking and Effective Communication layer: get_strategic_framework(context, agent_role, top_k) -> list[dict].

WHAT IT GIVES AN AGENT. The curated Sun Tzu and Mohist principles in backend/data/strategic_principles.json (written to Pinecone by scripts/ingest_strategic_principles.py), looked up by MEANING: the agent
describes the situation ("reducing operational costs", "launching a new campaign", "preventing system failures") and gets back the few principles that fit best, each with its plain core_wisdom, what it means for
THAT agent's role (business_mapping[role]) and the communication_rule for explaining it to a user. The corpus is adapted guidance in a fixed structure, never raw ancient text.

ROLES. CTO, COO, CoS, CAO and CMO (the five the corpus maps). The role is matched without regard to case ("cto", " CTO "). Any other role (the CSO, Dr. Aqua, a typo) gets [] and no model call.

HOW IT READS. The existing stack only: app.rag.embeddings (OpenAI text-embedding-3-small, the async client) embeds the context, and app.rag.vector_db.query_vectors searches the ``strategic_principles`` namespace of
the index the rest of the backend uses, with the filter {"roles": {"$in": [role]}}. As a second lock, every match is checked again in code: its business_mapping must really hold text for the role, as
knowledge_retriever does for agent_access_list. A principle with no core_wisdom, no communication_rule or no text for the role is dropped, never half-returned.

RETURNS [{"id", "principle", "source", "core_wisdom", "business_mapping": {role: text}, "communication_rule", "domain", "score"}, ...], best first, at most top_k (default 2, at most MAX_TOP_K). Only the asked
role's mapping is in the result. ``principle`` is the original wording and ``source`` its book: for the agent's own reasoning and for citing. What a USER is told follows communication_rule.

NEVER RAISES. An unknown role, a blank context, an unconfigured stack, an embedding or Pinecone failure, a timeout and "nothing matched" all give [] and ONE log line, carrying only a reason or the exception
type: never the context (it may be sensitive).

NOTHING IS ADDED TO ANY PROMPT HERE. This module only answers the question; no agent calls it yet (wiring it into the agents is Part 2). It is read only and writes nothing.

LIMITS, stated plainly.
  * NEVER RUN AGAINST THE REAL OpenAI OR PINECONE (no keys were available when it was written): the tests use fakes at those two boundaries. How well the ranking fits real questions is unmeasured.
  * MIN_SCORE (env STRATEGIC_MIN_SCORE, default 0.2) drops a match that scores below it, so an unrelated question gets [] and not the least-bad principle. The default is a GUESS: the project's own note for
    this embedding model is that real matches score about 0.4 and unrelated text about 0.06 (knowledge_retriever.py). Tune it on real questions.
  * One vector holds a principle for ALL roles, so a match is scored against the principle as a whole, not against the role's own sentence.
  * Only a context in the embedding model's range works well; the context is clipped to MAX_CONTEXT_CHARS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from typing import Any

from app.rag import embeddings, vector_db

logger = logging.getLogger(__name__)

NAMESPACE = "strategic_principles"  # the Pinecone namespace of every principle (the library is the default namespace, memory is executive_memory, literature is tech_literature)
RECORD_TYPE = "strategic_principle"
ROLES: dict[str, str] = {"cto": "CTO", "coo": "COO", "cos": "CoS", "cao": "CAO", "cmo": "CMO"}  # lower-case input -> the name the corpus uses
CANONICAL_ROLES: tuple[str, ...] = tuple(ROLES.values())
DEFAULT_TOP_K, MAX_TOP_K = 2, 5
MAX_CONTEXT_CHARS = 2000
TIMEOUT_SECONDS = 15.0  # one limit each for the embedding and the search
MIN_SCORE_ENV, DEFAULT_MIN_SCORE = "STRATEGIC_MIN_SCORE", 0.2


def canonical_role(value: Any) -> str | None:
    """The corpus name of an agent role ("cto" -> "CTO", "COS" -> "CoS"), or None when it is not one of the five the corpus maps."""
    return ROLES.get(value.strip().lower()) if isinstance(value, str) else None


def _top_k(value: Any) -> int:
    """The number of principles to ask for: the default for anything that is not a positive whole number, never above MAX_TOP_K."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return DEFAULT_TOP_K
    return min(value, MAX_TOP_K)


def _min_score() -> float:
    """STRATEGIC_MIN_SCORE (0 to 1), read on every call; DEFAULT_MIN_SCORE when it is unset or not a number in that range."""
    try:
        value = float(os.getenv(MIN_SCORE_ENV, ""))
    except ValueError:
        return DEFAULT_MIN_SCORE
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else DEFAULT_MIN_SCORE


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(metadata: dict[str, Any]) -> dict[str, str]:
    """The principle's business_mapping as {role: text}. Pinecone metadata cannot hold a nested object, so the ingestion stores it as JSON text; a dict is accepted too. {} when it is missing or unreadable."""
    raw = metadata.get("business_mapping")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(role): _text(text) for role, text in raw.items() if _text(text)}


def _domains(metadata: dict[str, Any]) -> list[str]:
    raw = metadata.get("domain")
    return [str(item) for item in raw] if isinstance(raw, (list, tuple)) else []


def _shape(match: dict[str, Any], role: str) -> dict[str, Any] | None:
    """One Pinecone match as the result an agent gets, or None when it must not be returned: no text for ``role``, no core_wisdom or no communication_rule (never half a principle)."""
    metadata = dict(match.get("metadata") or {})
    mapping = _mapping(metadata)
    wisdom, rule = _text(metadata.get("core_wisdom")), _text(metadata.get("communication_rule"))
    if role not in mapping or not wisdom or not rule:  # the second lock: never trust the filter alone
        return None
    return {"id": str(match.get("id") or ""), "principle": _text(metadata.get("principle")), "source": _text(metadata.get("source")), "core_wisdom": wisdom,
            "business_mapping": {role: mapping[role]}, "communication_rule": rule, "domain": _domains(metadata), "score": round(float(match.get("score") or 0.0), 4)}


async def get_strategic_framework(context: str, agent_role: str, top_k: int = DEFAULT_TOP_K) -> list[dict[str, Any]]:
    """
    The ``top_k`` strategic principles that best fit ``context`` for ``agent_role``: see the module docstring. ``context`` is a short description of the situation, such as "reducing operational costs".
    ``agent_role`` is cto, coo, cos, cao or cmo (any case). Returns [{id, principle, source, core_wisdom, business_mapping: {role: text}, communication_rule, domain, score}], best first.
    NEVER RAISES: anything that goes wrong gives [] and one warning that names the reason, never the context.
    """
    role = canonical_role(agent_role)
    if role is None:
        logger.warning("strategic_framework: %r is not a role the corpus maps (%s); no principles returned", str(agent_role)[:20], ", ".join(CANONICAL_ROLES))
        return []
    if not isinstance(context, str) or not context.strip():
        logger.warning("strategic_framework: the context is empty; no principles returned")
        return []
    if not (embeddings.is_configured() and vector_db.is_configured()):
        logger.warning("strategic_framework: OpenAI or Pinecone is not configured; no principles returned")
        return []
    wanted = _top_k(top_k)
    try:
        vector = await asyncio.wait_for(embeddings.generate_embedding(context.strip()[:MAX_CONTEXT_CHARS]), TIMEOUT_SECONDS)
        # ask for a few extra: a match without text for the role is dropped below, and a low score is cut, so the result can still reach top_k
        matches = await asyncio.wait_for(vector_db.query_vectors(vector, top_k=min(wanted * 3, MAX_TOP_K * 3), namespace=NAMESPACE, metadata_filter={"roles": {"$in": [role]}}), TIMEOUT_SECONDS)
    except Exception as exc:  # embedding, Pinecone, a timeout, anything unexpected: the type only (the message can carry request text)
        logger.warning("strategic_framework: the lookup failed (%s); no principles returned", type(exc).__name__)
        return []
    try:
        floor = _min_score()
        found = [item for match in matches if float(match.get("score") or 0.0) >= floor and (item := _shape(match, role)) is not None]
        found.sort(key=lambda item: item["score"], reverse=True)
    except Exception as exc:  # a match of an unexpected shape: the same promise as above, never a raise
        logger.warning("strategic_framework: the matches could not be read (%s); no principles returned", type(exc).__name__)
        return []
    if not found:
        logger.warning("strategic_framework: no principle matched this context for %s; none returned", role)
        return []
    return found[:wanted]
