"""
THE ORCHESTRATION COST LEDGER: what ONE orchestration run cost, call by call, across the hybrid model stack (Qwen, Claude Haiku, Claude Sonnet, Claude Opus).

    ledger = OrchestrationLedger()
    ledger.record_call("claude-haiku", "router", 120, 5)   one LLM call: model, phase, tokens in, tokens out -> that call's ESTIMATED dollars
    ledger.get_total_cost()                                the run's total, in dollars
    ledger.get_breakdown()                                 calls, tokens and dollars by phase and by model, and what could not be priced
    ledger.reset()                                         clear it for a new run

    with run_ledger() as ledger: ...                       bind a fresh ledger to THIS context; current_ledger() finds it from code further down without passing it through
    ledger.sync_to_governor(...)                           a NO-OP for now: the hook the next step fills in (see NOT HERE)

MODELS (record_call accepts exactly these, case and spaces ignored, plus the tier names haiku / sonnet / opus of app/agents/model_tiers.py):
    qwen           (tokens_in * INPUT_USD_PER_MILLION + tokens_out * OUTPUT_USD_PER_MILLION) / 1,000,000, both from app/governance/qwen_client.py (the routing screen's Qwen model)
    claude-haiku   ONE flat price per call, cost_governance.HAIKU_COST_PER_CHECK_USD, whatever the tokens
    claude-sonnet  (tokens_in + tokens_out) * SONNET_PER_TOKEN_USD, read from the environment on every call. There is NO default: the repo has no Sonnet price and none is invented here.
                   Not set (or not a number of dollars, 0 or more) means the call is recorded at 0.0 and marked UNPRICED, with one warning per ledger. ONE rate covers input and output.
    claude-opus    (tokens_in * rate_in + tokens_out * rate_out) / 1,000,000 with (rate_in, rate_out) = app/governance/tier4_classifier.OPUS_USD_PER_MILLION
No price is typed in this file: each is read from the module that owns it, at call time. A model that is not in the list (qwen4-max included) is not recorded.

PHASES: router (the Haiku or Qwen classifier), decomposer (the Sonnet task decomposer), specialist (a CAO, CMO, CTO or COO call), synthesizer (the synthesis call).

SAFE BY DESIGN. A ledger only does bookkeeping: no model, no database, no network. record_call NEVER RAISES: a call it cannot record (unknown model or phase, tokens that are not whole
numbers of 0 or more) is counted in ``rejected_calls``, logged (names only, never any text) and costs 0.0, so a bookkeeping mistake can never break an orchestration. In memory, never persisted.

ISOLATION. A ledger is an object, so two runs never share one. ``run_ledger()`` binds a ledger to a ContextVar: a separate asyncio task and a separate thread each have their own context, so two
concurrent runs never see each other's ledger through ``current_ledger()``. A thread started inside a run does NOT inherit it (it sees None unless it is handed the ledger or binds its own);
asyncio.to_thread and a task made inside a run DO inherit it. The calls of ONE run (parallel sub-tasks) may be recorded from several threads: one lock keeps each write whole.

NOT HERE, ON PURPOSE: syncing to cost_governance. Recording an orchestration run's Qwen or Haiku spend there would count against the immune screen's daily and monthly budgets (a busy day could
make production skip its Qwen and Claude screening tiers), and cost_governance has no slot for Sonnet. Which models to sync, if any, is the next step's decision: sync_to_governor is the placeholder.

WIRING (ENABLE_ORCHESTRATION_COST_TRACKING, default OFF, see cost_tracking_enabled): with it on, chief_of_staff.orchestrate_request binds a run_ledger() and its router, decomposer, the
synthesizer and (through llm_cache.create) every specialist call are recorded with record_response(model, phase, response), which reads the REAL token counts from ``response.usage``. With no
ledger bound (the switch off, or any call made outside a run) record_response does nothing and returns 0.0. NOT recorded: calls that do not go through those four places (the conflict detector,
the scenario modeller, the Conscious Layer, the immune screen) and a call that failed before a reply (a timed-out call may still have been billed).

HONEST LIMITS. Every figure is an ESTIMATE, not an invoice. The Qwen screen prices are placeholders (see qwen_client.py). Haiku's flat per-check figure fits a tiny classifier call and UNDERSTATES a
long Haiku answer. The single Sonnet rate ignores that input and output tokens are priced differently, and it is a price PER TOKEN (for example 0.000003), not per million. A thinking model's hidden
tokens count only if the caller includes them in tokens_out.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import uuid
from contextvars import ContextVar
from typing import Any, Iterator

from app.governance import cost_governance, qwen_client, tier4_classifier

logger = logging.getLogger(__name__)

QWEN, HAIKU, SONNET, OPUS = "qwen", "claude-haiku", "claude-sonnet", "claude-opus"
MODELS = (QWEN, HAIKU, SONNET, OPUS)
ALIASES = {"haiku": HAIKU, "sonnet": SONNET, "opus": OPUS}  # the tier names of app/agents/model_tiers.py
ROUTER, DECOMPOSER, SPECIALIST, SYNTHESIZER = "router", "decomposer", "specialist", "synthesizer"
PHASES = (ROUTER, DECOMPOSER, SPECIALIST, SYNTHESIZER)
SONNET_PRICE_ENV = "SONNET_PER_TOKEN_USD"
MILLION = 1_000_000
DECIMALS = cost_governance.DECIMALS
MAX_RUN_ID_CHARS = 64
PRICING_NOTE = "Estimates only: placeholder Qwen prices, a flat Haiku figure per call, one Sonnet rate for input and output (SONNET_PER_TOKEN_USD, unpriced when unset). Not an invoice."


def _canonical(model: Any) -> str | None:
    """The ledger's name for a model, or None when it is not one of the four."""
    name = model.strip().lower() if isinstance(model, str) else ""
    name = ALIASES.get(name, name)
    return name if name in MODELS else None


def _count(value: Any) -> int | None:
    """A whole number of tokens, 0 or more (a bool is not one), else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _sonnet_rate() -> tuple[float | None, str]:
    """(dollars per token, "") when SONNET_PER_TOKEN_USD is a usable amount, else (None, why). Read on every call."""
    raw = os.getenv(SONNET_PRICE_ENV, "").strip()
    if not raw:
        return None, f"{SONNET_PRICE_ENV} is not set"
    try:
        rate = float(raw)
    except ValueError:
        return None, f"{SONNET_PRICE_ENV} is not a number"
    if not math.isfinite(rate) or rate < 0:
        return None, f"{SONNET_PRICE_ENV} is not an amount of dollars (0 or more)"
    return rate, ""


def price_call(model: str, tokens_in: int, tokens_out: int) -> tuple[float, bool]:
    """
    (the ESTIMATED dollars of one call, whether it could be priced). ``model`` is a ledger name (see MODELS) and the tokens are whole numbers: record_call has already checked both.
    A call that cannot be priced (Sonnet with no usable rate) is (0.0, False). Every price is read from the module that owns it, here, at call time.
    """
    if model == QWEN:
        return (tokens_in * qwen_client.INPUT_USD_PER_MILLION + tokens_out * qwen_client.OUTPUT_USD_PER_MILLION) / MILLION, True
    if model == HAIKU:
        return float(cost_governance.HAIKU_COST_PER_CHECK_USD), True
    if model == OPUS:
        rate_in, rate_out = tier4_classifier.OPUS_USD_PER_MILLION
        return (tokens_in * rate_in + tokens_out * rate_out) / MILLION, True
    if model == SONNET:
        rate, _ = _sonnet_rate()
        return ((tokens_in + tokens_out) * rate, True) if rate is not None else (0.0, False)
    return 0.0, False


def _roll(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"calls": len(rows), "tokens_in": sum(r["tokens_in"] for r in rows), "tokens_out": sum(r["tokens_out"] for r in rows),
            "cost_usd": round(math.fsum(r["cost_usd"] for r in rows), DECIMALS), "unpriced_calls": sum(1 for r in rows if not r["priced"])}


class OrchestrationLedger:
    """One orchestration run's calls and what they cost. In memory; see the module note for what it does and does not do."""

    def __init__(self, run_id: str | None = None) -> None:
        self._lock = threading.RLock()
        self.run_id = run_id.strip()[:MAX_RUN_ID_CHARS] if isinstance(run_id, str) and run_id.strip() else uuid.uuid4().hex
        self._calls: list[dict[str, Any]] = []
        self._rejected = 0
        self._warned: set[str] = set()

    def record_call(self, model: str, phase: str, tokens_in: int, tokens_out: int) -> float:
        """
        Record one LLM call and return its ESTIMATED dollars (0.0 for a call that is unpriced or was not recorded). ``model`` is one of MODELS, ``phase`` one of PHASES, the tokens are
        whole numbers of 0 or more. NEVER RAISES: a call that cannot be recorded is counted in ``rejected_calls`` and logged (model and phase names only, never any text).
        """
        name = _canonical(model)
        step = phase.strip().lower() if isinstance(phase, str) else ""
        tin, tout = _count(tokens_in), _count(tokens_out)
        if name is None or step not in PHASES or tin is None or tout is None:
            with self._lock:
                self._rejected += 1
            why = "unknown model" if name is None else "unknown phase" if step not in PHASES else "tokens are not whole numbers of 0 or more"
            logger.warning("orchestration_ledger: a call was not recorded (%s: model=%s, phase=%s)", why, str(model)[:40], str(phase)[:40])
            return 0.0
        cost, priced = price_call(name, tin, tout)
        warn = False
        with self._lock:
            self._calls.append({"model": name, "phase": step, "tokens_in": tin, "tokens_out": tout, "cost_usd": cost, "priced": priced})
            if not priced and name not in self._warned:
                self._warned.add(name)
                warn = True
        if warn:
            logger.warning("orchestration_ledger: %s calls are UNPRICED (%s): they are recorded at 0.0 and listed as unpriced in the breakdown", name, _sonnet_rate()[1])
        return round(cost, DECIMALS)

    def get_total_cost(self) -> float:
        """The run's total in dollars (an estimate). Unpriced calls add 0.0: see get_breakdown()['unpriced_models']."""
        with self._lock:
            return round(math.fsum(c["cost_usd"] for c in self._calls), DECIMALS)

    def get_breakdown(self) -> dict[str, Any]:
        """
        {run_id, calls, total_cost_usd, by_phase, by_model, by_phase_model, unpriced_models, rejected_calls, pricing_note}. ``by_phase`` and ``by_model`` always list every phase and every model
        ({calls, tokens_in, tokens_out, cost_usd, unpriced_calls}, zeros when unused); ``by_phase_model`` lists only the pairs that were used. A COPY: changing it changes nothing here.
        """
        with self._lock:
            calls = [dict(c) for c in self._calls]
            rejected = self._rejected
        by_phase_model: dict[str, Any] = {}
        for phase in PHASES:
            used = {c["model"] for c in calls if c["phase"] == phase}
            if used:
                by_phase_model[phase] = {m: _roll([c for c in calls if c["phase"] == phase and c["model"] == m]) for m in MODELS if m in used}
        return {
            "run_id": self.run_id,
            "calls": len(calls),
            "total_cost_usd": round(math.fsum(c["cost_usd"] for c in calls), DECIMALS),
            "by_phase": {p: _roll([c for c in calls if c["phase"] == p]) for p in PHASES},
            "by_model": {m: _roll([c for c in calls if c["model"] == m]) for m in MODELS},
            "by_phase_model": by_phase_model,
            "unpriced_models": sorted({c["model"] for c in calls if not c["priced"]}),
            "rejected_calls": rejected,
            "pricing_note": PRICING_NOTE,
        }

    def reset(self) -> None:
        """Clear every recorded call, the rejected count and the unpriced warnings, for a new run. The run id is kept."""
        with self._lock:
            self._calls.clear()
            self._rejected = 0
            self._warned.clear()

    def sync_to_governor(self, models_to_sync: list[str] | None = None) -> None:
        """
        PLACEHOLDER, a NO-OP: it does nothing and returns None, whatever it is given. The next step decides which models, if any, are synced to cost_governance (see NOT HERE in the module note).
        ``models_to_sync`` will be a list of governor model names (for example ["qwen4-max", "claude-opus"]); None will mean sync nothing.
        """
        return None


# ---------------------------------------------------------------------------------------------------- the ledger of the current run
_CURRENT: ContextVar[OrchestrationLedger | None] = ContextVar("orchestration_ledger", default=None)


def current_ledger() -> OrchestrationLedger | None:
    """The ledger bound to this context by run_ledger(), or None when no run is bound here."""
    return _CURRENT.get()


@contextlib.contextmanager
def run_ledger(run_id: str | None = None) -> Iterator[OrchestrationLedger]:
    """Bind a fresh OrchestrationLedger to this context for the length of the ``with`` block, then restore whatever was bound before (so runs may nest)."""
    ledger = OrchestrationLedger(run_id)
    token = _CURRENT.set(ledger)
    try:
        yield ledger
    finally:
        _CURRENT.reset(token)


# ---------------------------------------------------------------------------------------------------- the switch
COST_TRACKING_ENV = "ENABLE_ORCHESTRATION_COST_TRACKING"
_ON = ("on", "true", "1", "yes")


def cost_tracking_enabled() -> bool:
    """True only when ENABLE_ORCHESTRATION_COST_TRACKING is on/true/1/yes (anything else, unset included, is OFF). Read on every call, so the Render dashboard switches it at once."""
    return os.getenv(COST_TRACKING_ENV, "").strip().lower() in _ON


# ---------------------------------------------------------------------------------------------------- recording from a model response
_INPUT_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def model_name_of(model: Any) -> str | None:
    """The ledger's name for a model ID or a tier name (claude-sonnet-5-5 -> claude-sonnet), or None for anything the ledger does not price. A Tier 4 qwen4-max id is NOT the screen's Qwen: None."""
    name = model.strip().lower() if isinstance(model, str) else ""
    if not name or name.startswith("qwen4"):
        return None
    for needle, ledger_name in (("haiku", HAIKU), ("sonnet", SONNET), ("opus", OPUS), ("qwen", QWEN)):
        if needle in name:
            return ledger_name
    return None


def _usage_tokens(usage: Any, name: str) -> int:
    value = getattr(usage, name, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def record_response(model: Any, phase: str, response: Any) -> float:
    """
    Record ONE model response on the ledger bound to this context (run_ledger) and return its estimated dollars. A no-op returning 0.0 when no ledger is bound (the normal case), so the call sites
    (the Chief of Staff's router and decomposer, the synthesizer, llm_cache.create for the specialists) cost nothing when cost tracking is off. Tokens come from ``response.usage``: input is the
    uncached input PLUS cache writes and cache reads (all at the full input rate: an overstatement for cache reads), output is ``output_tokens`` (hidden thinking included, as the API reports it).
    A response with no usage is recorded with 0 tokens: the call still counts. NEVER RAISES.
    """
    try:
        ledger = _CURRENT.get()
        if ledger is None:
            return 0.0
        usage = getattr(response, "usage", None)
        tokens_in = sum(_usage_tokens(usage, field) for field in _INPUT_FIELDS)
        name = model_name_of(model)
        return ledger.record_call(name if name is not None else str(model), phase, tokens_in, _usage_tokens(usage, "output_tokens"))
    except Exception as exc:  # bookkeeping must never break a model call; only the type is logged
        logger.error("orchestration_ledger: a response could not be recorded (%s)", type(exc).__name__)
        return 0.0
