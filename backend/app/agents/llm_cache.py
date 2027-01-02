"""
Anthropic's NATIVE prompt cache (the 5-minute ``cache_control: {"type": "ephemeral"}`` cache on Anthropic's servers; NOT an application cache).

WHAT IT DOES. ``cacheable(system, static_prefix)`` turns the system prompt string into two text blocks: the STATIC block (the Executive Constitution
plus the agent's role prompt, identical on every call) carrying the ``cache_control`` marker, then the DYNAMIC block (RAG excerpts, recalled
memory, operations facts: different on nearly every call) with none. The cache prefix is tools, then system, then messages, and a cache entry is
written only at the marker, so the marker must sit on text that does not change between calls. Dynamic text before it would silently defeat caching.

WHAT IT NEVER DOES. It never changes a word of the prompt (``text_of`` gives the text back), never touches the kill switch, authorization or audit
paths, and never changes the registry's flat prices. With ``PROMPT_CACHING=off``, an SDK older than 0.39.0, or after the API has refused
``cache_control`` once, ``cacheable`` returns the original string untouched, so behaviour is byte-identical to before this module existed.

TOKEN MEANING (one rule, everywhere). ``input_tokens`` is the TOTAL input the model processed: uncached + cache writes + cache reads. The API's own
``usage.input_tokens`` is only the uncached part, so every consumer that needs the total (the council's input ceiling, the audit rows, the token
ledger) goes through ``total_input``. ``cache_creation_input_tokens`` and ``cache_read_input_tokens`` are the breakdown, never added on top.
``effective_input_tokens`` weights them by what they bill at, which is how a "token reduction" is measured.
"""

from __future__ import annotations

import functools
import importlib.metadata
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

CACHE_CONTROL: dict[str, str] = {"type": "ephemeral"}  # the default 5-minute lifetime; the 1-hour TTL costs more and is not used
MIN_SDK = (0, 39, 0)  # the first anthropic release that knows cache_control
OFF_VALUES = frozenset({"off", "0", "false", "no", "disabled"})

# What a cached token bills at, as a multiple of the model's base input price (Anthropic's prompt-caching pricing table, read 2026-12-04). These are for
# MEASURING a token reduction only: the registry's flat cost_per_query_usd is untouched and is still what cost_usd records.
WRITE_MULTIPLIER = 1.25  # a 5-minute cache write, every model in use
READ_MULTIPLIER_DEFAULT = 0.1  # a cache read: the safe assumption for a model not listed below
READ_MULTIPLIER_BY_MODEL = {"claude-sonnet-5-5": 0.05, "claude-opus-5-5": 0.05, "claude-haiku-5-5": 0.1}

_rejected = False  # set once the API refuses cache_control: caching then stays off for the life of the process


@functools.lru_cache(maxsize=1)
def _sdk_version() -> tuple[int, ...]:
    try:
        parts = importlib.metadata.version("anthropic").split(".")
        return tuple(int("".join(ch for ch in part if ch.isdigit()) or 0) for part in parts[:3])
    except Exception:  # an unreadable version is treated as "does not support it"
        return ()


def sdk_supports_caching() -> bool:
    version = _sdk_version()
    return bool(version) and version >= MIN_SDK


def enabled() -> bool:
    """True when system prompts should carry a cache marker: not switched off, a new enough SDK, and the API has not refused it."""
    if _rejected:
        return False
    if os.getenv("PROMPT_CACHING", "on").strip().lower() in OFF_VALUES:
        return False
    return sdk_supports_caching()


def cacheable(system: Any, static_prefix: str | None = None) -> Any:
    """
    ``system`` as cache-marked blocks, or UNCHANGED when caching is off, ``system`` is not a string, or it cannot be split safely.

    ``static_prefix=None`` means the whole prompt is static (the executor's, the council's and Dr. Aqua's prompts never vary). Otherwise the prompt must
    START WITH ``static_prefix`` (an agent's BASE_SYSTEM_PROMPT): the rest is the dynamic block. A prompt that does not start with it is returned as a
    plain string, because marking text we cannot identify as stable would pay the cache-write premium on every call and never read it back.
    """
    if not isinstance(system, str) or not system.strip() or not enabled():
        return system
    if static_prefix is None:
        static, dynamic = system, ""
    elif static_prefix.strip() and system.startswith(static_prefix):
        static, dynamic = static_prefix, system[len(static_prefix):].strip()
    else:
        return system
    blocks: list[dict[str, Any]] = [{"type": "text", "text": static, "cache_control": dict(CACHE_CONTROL)}]
    if dynamic:
        blocks.append({"type": "text", "text": dynamic})
    return blocks


def text_of(system: Any) -> str:
    """The prompt as one string, whether ``system`` is a plain string or a list of text blocks. Tests and size logs use this."""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    return "\n\n".join(str(block.get("text", "")) for block in system if isinstance(block, dict))


def _has_cache_control(params: dict[str, Any]) -> bool:
    system = params.get("system")
    if isinstance(system, list) and any(isinstance(b, dict) and "cache_control" in b for b in system):
        return True
    tools = params.get("tools")
    return isinstance(tools, list) and any(isinstance(t, dict) and "cache_control" in t for t in tools)


def strip_cache_control(params: dict[str, Any]) -> dict[str, Any]:
    """A copy of the request parameters with every cache marker removed and ``system`` back to one string."""
    clean = dict(params)
    if isinstance(clean.get("system"), list):
        clean["system"] = text_of(clean["system"])
    if isinstance(clean.get("tools"), list):
        clean["tools"] = [{k: v for k, v in t.items() if k != "cache_control"} if isinstance(t, dict) else t for t in clean["tools"]]
    return clean


def _refused_cache_control(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 400 and "cache_control" in str(exc).lower()


async def create(client: Any, **params: Any) -> Any:
    """
    ``client.messages.create(**params)``, with one safety net: if the API answers HTTP 400 naming ``cache_control``, the call is repeated ONCE without
    any marker, a warning is logged, and caching stays off for the rest of the process. Any other error is raised exactly as before.
    """
    global _rejected
    from app.governance import immune_guardrails  # the per-query spend meter (a no-op unless the Chief of Staff started one for this query); imported here to keep this module free of cycles

    immune_guardrails.ensure_budget()  # raises CostAnomalyError once this query's metered spend passed 3x the tier's expectation: the NEXT specialist call is not made
    from app.orchestration import trajectory_run  # stdlib-only, so no cycle

    params = trajectory_run.for_capture(params, "specialist")  # only while the trajectory exporter bound a collector on a single-agent endpoint: between_tools -> adaptive + summarized, so there is thinking TEXT to export
    try:
        response = await client.messages.create(**params)
    except Exception as exc:
        if not _has_cache_control(params) or not _refused_cache_control(exc):
            raise
        _rejected = True
        logger.warning("llm_cache: the API refused cache_control (%s); retrying without it and leaving prompt caching off for this process", type(exc).__name__)
        response = await client.messages.create(**strip_cache_control(params))
    immune_guardrails.record_usage(response)
    from app.orchestration import orchestration_ledger  # the per-run cost ledger (a no-op unless the Chief of Staff bound one for this run); imported here to keep this module free of cycles

    orchestration_ledger.record_response(params.get("model"), "specialist", response)
    trajectory_run.note_response(params.get("model"), "specialist", response)
    return response


# ---------------------------------------------------------------------------------------------------- usage
def _count(usage: Any, name: str) -> int:
    value = getattr(usage, name, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def cache_usage_of(response: Any) -> tuple[int, int]:
    """(cache_creation_input_tokens, cache_read_input_tokens) of a response. (0, 0) when the fields are absent or None (an older SDK, a test double)."""
    usage = getattr(response, "usage", None)
    return _count(usage, "cache_creation_input_tokens"), _count(usage, "cache_read_input_tokens")


def total_input(uncached: int, cache_write: int = 0, cache_read: int = 0) -> int:
    """All the input the model processed: the API's ``input_tokens`` (uncached only) plus what was written to and read from the cache."""
    return max(0, int(uncached)) + max(0, int(cache_write)) + max(0, int(cache_read))


def read_multiplier(model: str | None) -> float:
    return READ_MULTIPLIER_BY_MODEL.get(str(model or ""), READ_MULTIPLIER_DEFAULT)


def effective_input_tokens(uncached: int, cache_write: int = 0, cache_read: int = 0, model: str | None = None) -> float:
    """The input weighted by what it bills at: uncached x1, a write x1.25, a read x0.05-0.1. Compare with ``total_input`` for the reduction."""
    return max(0, uncached) + max(0, cache_write) * WRITE_MULTIPLIER + max(0, cache_read) * read_multiplier(model)


def hit_rate(cache_read: int, total: int) -> float:
    """Share of the input that was served from the cache (0.0 when there was no input)."""
    return round(cache_read / total, 4) if total > 0 else 0.0

