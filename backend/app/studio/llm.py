"""
DeepAqua Studio, the ONE model call every pass uses: a Sonnet call, recorded on the orchestration ledger bound to the current context (orchestration_ledger.run_ledger), with the measured thinking setting.

The client is the synthesizer's pattern: ``_client`` is None until first use, tests replace it with a scripted fake, and the real one reads ANTHROPIC_API_KEY. A call RAISES on a timeout or an API error; the
callers (outline and chapters) turn that into a labelled failure or a placeholder, never a crash.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.agents.model_tiers import tier_model
from app.orchestration import orchestration_ledger

logger = logging.getLogger(__name__)

MODEL_TIER = "sonnet"
CALL_TIMEOUT_SECONDS = 120.0
OUTLINE_PHASE, CHAPTER_PHASE = "decomposer", "synthesizer"  # the ledger has four fixed phases and no "chapter" one: the outline is a planning call, a chapter a writing call (each chapter is also tagged by sub-task)

_client: Any = None  # tests replace this; None means "build the real one on first use"


@dataclass
class ModelReply:
    text: str
    stop_reason: str | None
    truncated: bool


def _get_client() -> Any:
    global _client
    if _client is None:
        import anthropic  # imported here so the module loads without the SDK being configured

        _client = anthropic.Anthropic(max_retries=1, timeout=CALL_TIMEOUT_SECONDS)  # reads ANTHROPIC_API_KEY
    return _client


def _create(system: str, user: str, max_tokens: int, phase: str) -> ModelReply:
    params: dict[str, Any] = {"model": tier_model(MODEL_TIER), "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": user}]}
    try:
        from app.orchestration.llm_executor import thinking_for  # the measured per-model thinking setting (a wrong value is a 400)

        thinking = thinking_for(MODEL_TIER)
        if thinking is not None:
            params["thinking"] = thinking
    except Exception as exc:
        logger.warning("studio: no thinking setting (%s); sending none", type(exc).__name__)
    response = _get_client().messages.create(**params)
    orchestration_ledger.record_response(params["model"], phase, response)  # a no-op unless a ledger is bound (it always is inside a studio run)
    text = "".join(block.text for block in response.content if getattr(block, "type", None) == "text")
    stop = getattr(response, "stop_reason", None)
    return ModelReply(text=text, stop_reason=stop, truncated=stop == "max_tokens")


async def ask(system: str, user: str, *, max_tokens: int, phase: str) -> ModelReply:
    """The blocking SDK call in a worker thread (the ledger and its sub-task tag travel with the context), bounded by CALL_TIMEOUT_SECONDS. RAISES on a timeout or an API error."""
    return await asyncio.wait_for(asyncio.to_thread(_create, system, user, max_tokens, phase), timeout=CALL_TIMEOUT_SECONDS + 5)
