"""
TIER 4 ROUTING: the switch that sends one Tier 4 consultation to qwen4-max or to Claude Opus (the choice of app/governance/tier4_classifier.py), or leaves it exactly as it was.

    route = await classify(query, context)             # None when ENABLE_TIER4_ROUTING is off: the classifier is NOT run, nothing is audited or metered
    with routed_to(route["model"] if route else None):  # every council.call_model inside the block goes to that model; None changes nothing
        ...

ENABLE_TIER4_ROUTING (default OFF; on/true/1/yes, read on every call). OFF: every consultation call uses council.COUNCIL_MODEL (claude-sonnet-5-5 unless COUNCIL_MODEL says otherwise) with the same
thinking setting, cache and cost as before this file existed. ON: the consultation is classified ONCE (one tier4_routing_decision audit row, written by the classifier) and all of its model calls
(the domain sub-tasks, the synthesis, the COO gate) go to the chosen model.
  * qwen4-max: qwen_client.qwen4_max_query through tier4_classifier.run_qwen4_max, which records the call's cost in the cost governor. A failed call (no key, breaker open, cap reached, a timeout,
    a cut-off reply) FAILS that stage like any other model failure (a gap): there is NO silent fallback to Sonnet, so a switched-on consultation never spends on a model nobody chose.
  * claude-opus: council's own Anthropic client with the "opus" tier model (OPUS_MODEL) and NO thinking parameter (none has been measured for Opus: llm_executor.THINKING_BY_TIER says a wrong
    value is an HTTP 400 on every call, so none is sent). The cost is recorded in the cost governor with tier4_classifier.tier4_cost.
  * a classifier failure is qwen4-max (the classifier's own fail-safe).
The scope is a ContextVar, so two consultations running at once never see each other's model, and asyncio.gather's child tasks inherit it. NOT TESTED against the real Qwen or Opus services.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
from typing import Any, Iterator, Optional

from app.governance import tier4_classifier as t4

logger = logging.getLogger(__name__)

FLAG_ENV, _ON = "ENABLE_TIER4_ROUTING", ("on", "true", "1", "yes")
QWEN4_MAX, CLAUDE_OPUS = t4.QWEN4_MAX, t4.CLAUDE_OPUS
REPORT_KEYS = ("model", "source", "complexity_score", "confidence", "threshold")

_route: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("tier4_route", default=None)


class RoutedCallFailed(Exception):
    """A call to the routed model failed. The message is a FIXED word from qwen_client (never the prompt or the answer)."""


def routing_enabled() -> bool:
    """ENABLE_TIER4_ROUTING is on/true/1/yes (default off). Read on every call."""
    return os.getenv(FLAG_ENV, "").strip().lower() in _ON


def _fallback() -> dict[str, Any]:
    return {"model": QWEN4_MAX, "reason": "classifier error, defaulted to the cheaper model", "confidence": 0.0, "complexity_score": 0.0, "source": "fallback", "threshold": t4.DEFAULT_THRESHOLD}


async def classify(query: str, context: Optional[dict] = None) -> Optional[dict[str, Any]]:
    """None when routing is off (the classifier does not run). Otherwise the classifier's decision ({model, reason, confidence, complexity_score, source, threshold}); anything that is not
    one of the two Tier 4 models, or any exception, is the fail-safe: qwen4-max, source "fallback" (only the error TYPE is logged). NEVER RAISES."""
    if not routing_enabled():
        return None
    try:
        decision = await t4.aclassify_tier4_complexity(query, context)
    except Exception as exc:  # the classifier never raises; this keeps that true for a consultation even if it ever did
        logger.warning("tier4_routing: the classifier could not run (%s); qwen4-max was chosen", type(exc).__name__)
        return _fallback()
    return decision if isinstance(decision, dict) and decision.get("model") in t4.TIER4_MODELS else _fallback()


@contextlib.contextmanager
def routed_to(model: Optional[str]) -> Iterator[None]:
    """Inside the block council.call_model sends its calls to ``model`` (qwen4-max or claude-opus). None, or any other value, changes nothing."""
    token = _route.set(model if model in t4.TIER4_MODELS else None)
    try:
        yield
    finally:
        _route.reset(token)


def current_model() -> Optional[str]:
    """The Tier 4 model the current consultation is routed to, or None (the default: COUNCIL_MODEL)."""
    return _route.get()


def model_id(route: Optional[str]) -> Optional[str]:
    """The real model id behind a routed label (QWEN4_MAX_MODEL, or the opus tier's OPUS_MODEL); None for no route."""
    return t4.model_id(route) if route in t4.TIER4_MODELS else None  # t4.model_id reads model_tiers.tier_model("opus") for claude-opus


def active_model(default: str) -> str:
    """The model id the current call goes to: the routed model's id, else ``default`` (council.COUNCIL_MODEL)."""
    return model_id(current_model()) or default


def run_qwen4_max(prompt: str, system: Optional[str], max_tokens: int) -> dict[str, Any]:
    """One qwen4-max call whose cost is already recorded in the cost governor (tier4_classifier.run_qwen4_max). Blocking: council runs it in a thread. NEVER RAISES."""
    return t4.run_qwen4_max(prompt, None, max_tokens, system=system)


def record_spend(route: Optional[str], input_tokens: Any, output_tokens: Any) -> None:
    """Record one Opus call's ESTIMATED cost in the cost governor. qwen4-max is recorded by run_qwen4_max; any other route (or none) records nothing. NEVER RAISES."""
    if route == CLAUDE_OPUS:
        t4.record_tier4_spend(CLAUDE_OPUS, t4.tier4_cost(CLAUDE_OPUS, input_tokens, output_tokens))


def report_view(route: dict[str, Any]) -> dict[str, Any]:
    """The decision as a consultation report carries it: numbers and fixed words only (never the query, and not the reason text)."""
    return {key: route.get(key) for key in REPORT_KEYS}
