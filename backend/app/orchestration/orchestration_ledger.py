"""
THE ORCHESTRATION COST LEDGER: what ONE orchestration run cost, call by call, across the hybrid model stack (Qwen, Claude Haiku, Claude Sonnet, Claude Opus).

    ledger = OrchestrationLedger()
    ledger.record_call("claude-haiku", "router", 120, 5)   one LLM call: model, phase, tokens in, tokens out -> that call's ESTIMATED dollars
    ledger.get_total_cost()                                the run's total, in dollars
    ledger.get_breakdown()                                 calls, tokens and dollars by phase and by model, and what could not be priced
    ledger.reset()                                         clear it for a new run

    with run_ledger() as ledger: ...                       bind a fresh ledger to THIS context; current_ledger() finds it from code further down without passing it through
    ledger.sync_to_governor(...)                           a NO-OP for now: the hook the next step fills in (see NOT HERE)

MODELS (record_call accepts exactly these, case and spaces ignored, plus the tier names haiku / sonnet / opus of app/agents/model_tiers.py). Every price is in the PRICING table below, in
dollars per million tokens, and a call costs (tokens_in * input_per_million + tokens_out * output_per_million) / 1,000,000:
    qwen           PRICING["qwen"]: 0.05 in / 0.40 out. A PLACEHOLDER (the same figure as qwen_client.py, which says it is not read from a price list). Nothing records a Qwen call yet.
    claude-haiku   PRICING["claude-haiku-5-5"]: 0.10 in / 0.50 out
    claude-sonnet  PRICING["claude-sonnet-5-5"]: 2.00 in / 10.00 out
    claude-opus    priced as MODEL_ALIASES["opus"], which is claude-sonnet-5-5 FOR NOW, so an Opus call is UNDERSTATED by half (app/governance/tier4_classifier.py lists Opus 5.5 at 4.0 / 20.0).
                   It is still filed under claude-opus, so its calls stay visible in the breakdown.
A model with no usable PRICING entry is recorded at 0.0 and marked UNPRICED, with one warning per ledger. A model that is not in the list (qwen4-max included) is not recorded.
Nothing is imported from cost_governance, qwen_client or tier4_classifier: the prices are this file's own, so the two ledgers can differ (see HONEST LIMITS).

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

PER SUB-TASK (Doctrine 1.3, Law 3). parallel_executor wraps each specialist's answer in ``sub_task_scope(sub_task_id, agent)``, so every call a sub-task makes (through llm_cache.create) is filed
under that sub-task as well as under its phase: ``get_breakdown()['by_sub_task']`` is {sub_task_id: {agent, calls, tokens_in, tokens_out, cost_usd, unpriced_calls}} for the tagged calls only (the
router, decomposer and synthesizer are not a sub-task's). It is the SAME ledger, so the parallel sub-tasks accumulate into one total whatever thread or task made the call.

THE PLAN'S ESTIMATE. ``estimate_plan_cost(sub_tasks)`` prices a PROPOSED plan before anything runs, from PROVISIONAL planning allowances (the ESTIMATE_* constants below: not measured). The Chief
of Staff stores it on the ledger (``set_plan_estimate``) when it writes the ``plan_created`` audit row (``set_plan_audit_id``), so the breakdown carries the estimate, the audit id and the
actuals together and the estimate can be checked against what the run really cost.

HONEST LIMITS. Every figure is an ESTIMATE, not an invoice. The prices in PRICING are typed by hand: no code checks them against a provider's price list, and they are by TIER, not by exact model id
(a HAIKU_MODEL or SONNET_MODEL override to another id is still priced as claude-haiku-5-5 / claude-sonnet-5-5). They are NOT the figures cost_governance (a flat per-check price for the immune screen's
Haiku) and qwen_client (the screen's Qwen) use, and those two are left alone, so the same call can be priced differently there. Cache reads are charged at the full input rate (an overstatement) and
cache writes get no write premium (an understatement, if the provider charges one). A thinking model's hidden tokens count only if the caller includes them in tokens_out.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import math
import os
import threading
import uuid
from contextvars import ContextVar
from typing import Any, Iterator

logger = logging.getLogger(__name__)

QWEN, HAIKU, SONNET, OPUS = "qwen", "claude-haiku", "claude-sonnet", "claude-opus"
MODELS = (QWEN, HAIKU, SONNET, OPUS)
ALIASES = {"haiku": HAIKU, "sonnet": SONNET, "opus": OPUS}  # the tier names of app/agents/model_tiers.py -> the ledger's model names
ROUTER, DECOMPOSER, SPECIALIST, SYNTHESIZER = "router", "decomposer", "specialist", "synthesizer"
PHASES = (ROUTER, DECOMPOSER, SPECIALIST, SYNTHESIZER)
MILLION = 1_000_000
DECIMALS = 8  # dollars are rounded to eight places, as cost_governance does
MAX_RUN_ID_CHARS = 64
MAX_TAG_CHARS = 32  # a sub-task id or an agent id kept on a recorded call

# Centralized pricing for current models (Dec 2026), US dollars per million tokens. Typed by hand from the owner's table of 2026-12-17: no code checks it against a provider's price list, so
# update it here when a price list changes. Qwen's figure is a PLACEHOLDER (the same as qwen_client.py's, which says it is not read from a price list).
PRICING: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input_per_million": 0.10, "output_per_million": 0.50},
    "claude-sonnet-5-5": {"input_per_million": 2.00, "output_per_million": 10.00},
    "qwen": {"input_per_million": 0.05, "output_per_million": 0.40},
}

# A tier name -> the PRICING key that prices it. Opus is mapped to Sonnet FOR NOW, which UNDERSTATES an Opus call by half. To fix it, add a "claude-opus-5-5" entry above and point "opus" at it.
MODEL_ALIASES: dict[str, str] = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-sonnet-5-5",
}
PRICE_KEYS = {QWEN: "qwen", HAIKU: MODEL_ALIASES["haiku"], SONNET: MODEL_ALIASES["sonnet"], OPUS: MODEL_ALIASES["opus"]}  # a ledger model -> its PRICING key
PRICING_NOTE = ("Estimates only: per-million-token prices typed in the ledger's PRICING table (Qwen's are placeholders), by tier not by exact model id, with Opus calls priced at Sonnet "
                "rates for now (understated). Not an invoice.")


def _canonical(model: Any) -> str | None:
    """The ledger's name for a model, or None when it is not one of the four."""
    name = model.strip().lower() if isinstance(model, str) else ""
    name = ALIASES.get(name, name)
    return name if name in MODELS else None


def _count(value: Any) -> int | None:
    """A whole number of tokens, 0 or more (a bool is not one), else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def price_call(model: str, tokens_in: int, tokens_out: int) -> tuple[float, bool]:
    """
    (the ESTIMATED dollars of one call, whether it could be priced). ``model`` is a ledger name (see MODELS) and the tokens are whole numbers: record_call has already checked both.
    The price is read from PRICING at call time. A model with no usable entry (missing, or a price that is not a number of dollars, 0 or more) is (0.0, False): it never raises.
    """
    try:
        entry = PRICING[PRICE_KEYS[model]]
        rate_in, rate_out = entry["input_per_million"], entry["output_per_million"]
    except (KeyError, TypeError):
        return 0.0, False
    if not all(isinstance(rate, (int, float)) and not isinstance(rate, bool) and math.isfinite(rate) and rate >= 0 for rate in (rate_in, rate_out)):
        return 0.0, False
    return (tokens_in * rate_in + tokens_out * rate_out) / MILLION, True


def _roll(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"calls": len(rows), "tokens_in": sum(r["tokens_in"] for r in rows), "tokens_out": sum(r["tokens_out"] for r in rows),
            "cost_usd": round(math.fsum(r["cost_usd"] for r in rows), DECIMALS), "unpriced_calls": sum(1 for r in rows if not r["priced"])}


def _tag(value: Any) -> str | None:
    """A sub-task id or an agent id kept on a call: text, trimmed and cut, or None."""
    text = value.strip()[:MAX_TAG_CHARS] if isinstance(value, str) else ""
    return text or None


# ---------------------------------------------------------------------------------------------------- the estimate of a PROPOSED plan
# PROVISIONAL planning allowances (not measured: tune them from the plan_created rows against the real cost of the same runs). A specialist is priced as Sonnet (every specialist's default
# model is claude-sonnet-5-5) except the ones listed in ESTIMATE_HAIKU_AGENTS; the estimate is an EXPECTED cost, not a ceiling (see estimate_plan_cost).
ESTIMATE_INPUT_TOKENS_PER_SUB_TASK = 4000  # the constitution (about 900 tokens), the role prompt, the instruction and the library excerpts of ONE specialist call
ESTIMATE_UPSTREAM_TOKENS = 1000  # one dependency's answer handed on (parallel_executor.MAX_UPSTREAM_CHARS is 4000 characters)
ESTIMATE_DEFAULT_OUTPUT_TOKENS = 2500  # a sub-task that names no output size (parallel_executor.DEFAULT_MAX_OUTPUT_TOKENS)
ESTIMATE_MAX_OUTPUT_TOKENS = 8000  # no sub-task is estimated above this, whatever a caller asked for
ESTIMATE_MAX_SUB_TASKS = 5  # the executor's limit (parallel_executor.MAX_SUB_TASKS): more are skipped, not priced
ESTIMATE_MAX_UPSTREAM = 4
ESTIMATE_SYNTH_OVERHEAD_TOKENS = 1500  # the synthesizer's own prompt and framing, on top of the answers it reads
ESTIMATE_SYNTH_OUTPUT_TOKENS = 4096  # synthesizer.SYNTH_MAX_TOKENS
ESTIMATE_SYNTH_MIN_SUB_TASKS = 2  # synthesizer.MIN_FINDINGS_TO_SYNTHESIZE
ESTIMATE_HAIKU_AGENTS = frozenset({"dr_aqua"})
ESTIMATE_BASIS = ("An EXPECTED cost from provisional planning allowances, not a measured price and not a ceiling: each specialist is priced at its sub-task's output size and a fixed input allowance. "
                  "The router and decomposer are already in spent_usd. Estimates only, not an invoice.")


def _whole(value: Any, low: int, high: int, default: int) -> int:
    """A whole number within [low, high]; the default for anything else (a bool, a float, text)."""
    return min(high, max(low, value)) if isinstance(value, int) and not isinstance(value, bool) else default


def _money(value: Any) -> float:
    return round(float(value), DECIMALS) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else 0.0


def _estimate_rows(sub_tasks: Any) -> tuple[list[dict[str, Any]], int]:
    """(one priced row per usable sub-task, how many were skipped). NEVER RAISES."""
    rows: list[dict[str, Any]] = []
    skipped = 0
    try:
        items = list(sub_tasks) if isinstance(sub_tasks, (list, tuple)) else []
        for index, item in enumerate(items, 1):
            agent = _tag((item.get("assigned_agent") or item.get("agent")) if isinstance(item, dict) else None)
            if agent is None or len(rows) >= ESTIMATE_MAX_SUB_TASKS:
                skipped += 1
                continue
            constraints = item.get("constraints") if isinstance(item.get("constraints"), dict) else {}
            out = _whole(constraints.get("max_output_tokens", item.get("max_output_tokens")), 1, ESTIMATE_MAX_OUTPUT_TOKENS, ESTIMATE_DEFAULT_OUTPUT_TOKENS)
            deps = item.get("dependencies", item.get("depends_on"))
            upstream = len(deps) if isinstance(deps, (list, tuple)) else 0
            tin = ESTIMATE_INPUT_TOKENS_PER_SUB_TASK + ESTIMATE_UPSTREAM_TOKENS * min(upstream, ESTIMATE_MAX_UPSTREAM)
            model = HAIKU if agent in ESTIMATE_HAIKU_AGENTS else SONNET
            cost, _ = price_call(model, tin, out)
            rows.append({"sub_task_id": _tag(item.get("sub_task_id")) or f"st-{index}", "agent": agent, "model": model, "tokens_in": tin, "tokens_out": out, "cost_usd": round(cost, DECIMALS)})
    except Exception as exc:  # a malformed plan costs the estimate its rows, never the caller an error; only the type is logged
        logger.error("orchestration_ledger: a plan could not be estimated (%s)", type(exc).__name__)
        return [], skipped + 1
    return rows, skipped


def estimate_plan_cost(sub_tasks: Any, *, synthesize: bool = False, spent_usd: Any = 0.0, tier: Any = None) -> dict[str, Any]:
    """
    The ESTIMATED dollars of a PROPOSED plan, priced from the ESTIMATE_* allowances above with the same PRICING table the ledger records real calls with. Pure: no model, no database, no
    ledger needed. ``sub_tasks`` is the plan's list (items with ``assigned_agent`` or ``agent``, optional ``constraints.max_output_tokens`` or ``max_output_tokens``, optional ``dependencies``);
    an item with no usable agent, and any past ESTIMATE_MAX_SUB_TASKS, is counted in ``skipped`` and priced at 0. ``synthesize`` adds one synthesis when there are two or more sub-tasks.
    ``spent_usd`` is what the run has already cost (the router and decomposer), so ``projected_run_usd`` is the whole run. NEVER RAISES.
    Returns {basis, tier, sub_tasks: [{sub_task_id, agent, model, tokens_in, tokens_out, cost_usd}], sub_task_count, skipped, synthesis, specialists_usd, synthesis_usd, total_usd, spent_usd,
    projected_run_usd, tokens_in, tokens_out, tokens_total, pricing_note}.
    """
    rows, skipped = _estimate_rows(sub_tasks)
    synthesis = None
    if synthesize is True and len(rows) >= ESTIMATE_SYNTH_MIN_SUB_TASKS:
        tin = ESTIMATE_SYNTH_OVERHEAD_TOKENS + sum(r["tokens_out"] for r in rows)
        cost, _ = price_call(SONNET, tin, ESTIMATE_SYNTH_OUTPUT_TOKENS)
        synthesis = {"model": SONNET, "tokens_in": tin, "tokens_out": ESTIMATE_SYNTH_OUTPUT_TOKENS, "cost_usd": round(cost, DECIMALS)}
    specialists = round(math.fsum(r["cost_usd"] for r in rows), DECIMALS)
    synth_usd = synthesis["cost_usd"] if synthesis else 0.0
    spent = _money(spent_usd)
    tokens_in = sum(r["tokens_in"] for r in rows) + (synthesis["tokens_in"] if synthesis else 0)
    tokens_out = sum(r["tokens_out"] for r in rows) + (synthesis["tokens_out"] if synthesis else 0)
    return {"basis": ESTIMATE_BASIS, "tier": tier.strip().lower() if isinstance(tier, str) and tier.strip() else None, "sub_tasks": rows, "sub_task_count": len(rows), "skipped": skipped,
            "synthesis": synthesis, "specialists_usd": specialists, "synthesis_usd": synth_usd, "total_usd": round(specialists + synth_usd, DECIMALS), "spent_usd": spent,
            "projected_run_usd": round(spent + specialists + synth_usd, DECIMALS), "tokens_in": tokens_in, "tokens_out": tokens_out, "tokens_total": tokens_in + tokens_out,
            "pricing_note": PRICING_NOTE}


class OrchestrationLedger:
    """One orchestration run's calls and what they cost. In memory; see the module note for what it does and does not do."""

    def __init__(self, run_id: str | None = None) -> None:
        self._lock = threading.RLock()
        self.run_id = run_id.strip()[:MAX_RUN_ID_CHARS] if isinstance(run_id, str) and run_id.strip() else uuid.uuid4().hex
        self._calls: list[dict[str, Any]] = []
        self._rejected = 0
        self._warned: set[str] = set()
        self._plan_estimate: dict[str, Any] | None = None  # the plan's estimate, set by the Chief of Staff when it writes the plan_created row
        self._plan_audit_id: str | None = None  # that row's id (None: no database, or the write failed)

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
        scope = _SUB_TASK.get()  # (sub_task_id, agent) when parallel_executor bound one for this sub-task, else None
        with self._lock:
            self._calls.append({"model": name, "phase": step, "tokens_in": tin, "tokens_out": tout, "cost_usd": cost, "priced": priced,
                                "sub_task": scope[0] if scope else None, "agent": scope[1] if scope else None})
            if not priced and name not in self._warned:
                self._warned.add(name)
                warn = True
        if warn:
            logger.warning("orchestration_ledger: %s calls are UNPRICED (no usable entry in PRICING): they are recorded at 0.0 and listed as unpriced in the breakdown", name)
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
        by_sub_task: dict[str, Any] = {}
        for sub_task in dict.fromkeys(c["sub_task"] for c in calls if c.get("sub_task")):
            rows = [c for c in calls if c.get("sub_task") == sub_task]
            by_sub_task[sub_task] = {"agent": rows[0].get("agent"), **_roll(rows)}
        with self._lock:
            estimate, audit_id = copy.deepcopy(self._plan_estimate), self._plan_audit_id
        return {
            "run_id": self.run_id,
            "calls": len(calls),
            "total_cost_usd": round(math.fsum(c["cost_usd"] for c in calls), DECIMALS),
            "by_phase": {p: _roll([c for c in calls if c["phase"] == p]) for p in PHASES},
            "by_model": {m: _roll([c for c in calls if c["model"] == m]) for m in MODELS},
            "by_phase_model": by_phase_model,
            "by_sub_task": by_sub_task,
            "plan_estimate": estimate,
            "plan_audit_id": audit_id,
            "unpriced_models": sorted({c["model"] for c in calls if not c["priced"]}),
            "rejected_calls": rejected,
            "pricing_note": PRICING_NOTE,
        }

    def set_plan_estimate(self, estimate: Any) -> None:
        """Keep the plan's estimate (see estimate_plan_cost) beside the actuals. Only a dict is kept. NEVER RAISES."""
        with self._lock:
            self._plan_estimate = copy.deepcopy(estimate) if isinstance(estimate, dict) else None

    def set_plan_audit_id(self, audit_id: Any) -> None:
        """Keep the id of the ``plan_created`` audit row, as text (None when it was not written). NEVER RAISES."""
        with self._lock:
            self._plan_audit_id = str(audit_id)[:MAX_RUN_ID_CHARS] if audit_id is not None and str(audit_id).strip() else None

    def get_remaining_budget(self, budget_usd: Any) -> float | None:
        """``budget_usd`` minus what this run has spent so far (never below 0.0), or None when the budget is not a number of dollars, 0 or more. NEVER RAISES."""
        if not (isinstance(budget_usd, (int, float)) and not isinstance(budget_usd, bool) and math.isfinite(budget_usd) and budget_usd >= 0):
            return None
        return round(max(0.0, budget_usd - self.get_total_cost()), DECIMALS)

    def reset(self) -> None:
        """Clear every recorded call, the rejected count and the unpriced warnings, for a new run. The run id is kept."""
        with self._lock:
            self._calls.clear()
            self._rejected = 0
            self._warned.clear()
            self._plan_estimate = None
            self._plan_audit_id = None

    def sync_to_governor(self, models_to_sync: list[str] | None = None) -> None:
        """
        PLACEHOLDER, a NO-OP: it does nothing and returns None, whatever it is given. The next step decides which models, if any, are synced to cost_governance (see NOT HERE in the module note).
        ``models_to_sync`` will be a list of governor model names (for example ["qwen4-max", "claude-opus"]); None will mean sync nothing.
        """
        return None


# ---------------------------------------------------------------------------------------------------- the ledger of the current run
_CURRENT: ContextVar[OrchestrationLedger | None] = ContextVar("orchestration_ledger", default=None)


_SUB_TASK: ContextVar[tuple[str, str | None] | None] = ContextVar("orchestration_sub_task", default=None)


@contextlib.contextmanager
def sub_task_scope(sub_task_id: Any, agent: Any = None) -> Iterator[None]:
    """Tag every call recorded inside the ``with`` block (in this context, so inside the asyncio task of ONE sub-task) with that sub-task's id and agent, then restore the previous tag. With no
    usable id it tags nothing. A pure label: it records nothing itself, so with no ledger bound it does nothing at all."""
    sid = _tag(sub_task_id)
    token = _SUB_TASK.set((sid, _tag(agent))) if sid else None
    try:
        yield
    finally:
        if token is not None:
            _SUB_TASK.reset(token)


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
