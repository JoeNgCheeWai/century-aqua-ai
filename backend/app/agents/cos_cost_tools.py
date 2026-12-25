"""
THE CHIEF OF STAFF'S COST TOOLS (COS ONLY): get_routing_cost_report(), adjust_routing_budget(model, new_daily_limit), disable_routing_tier(tier, reason, minutes). Step 4 of 4 of the hybrid cyber defense: they let the CoS
see what the Immune System's model tiers cost and steer them, through cost_governance.py (budgets, the off switch) and immune_threshold_tuner.py (thresholds). Every tool is async, NEVER RAISES and returns a dict.

    get_routing_cost_report()                         READ-ONLY: spend by model and period, what is left, the share of calls each model made today, and the optimizer's thresholds, statistics and adjustments.
    adjust_routing_budget(model, new_daily_limit)     qwen or claude only. 0 <= limit <= the all-models daily budget (DAILY_BUDGET_USD): the CoS can lower a tier or raise it up to that ceiling, never lift the ceiling.
    disable_routing_tier(tier, reason, minutes=60)    qwen or claude only. TEMPORARY: it switches itself back on after ``minutes`` (1 to 1440, default 60). Haiku, the fail-safe, cannot be disabled.

THE RULES, ALL IN CODE (the CoS is a model; it is never the only gate):
  * CoS ONLY. COS_TOOL_REGISTRY names the one agent that may use them; any other caller is refused, and the refusal is audited. The caller must also be in the live agent registry (app/agents/registry.py).
  * THE KILL SWITCH: a killed CoS changes nothing; an unreadable kill state refuses (fail closed). Reading the report needs only the CoS identity.
  * NO AUDIT, NO CHANGE. A change is applied, then its audit row is written (action ``cos_adjust_budget`` or ``cos_disable_routing_tier``, actor ``ai_cos``); if the row cannot be written (including: no database is
    configured) the change is UNDONE and the tool refuses. A refusal is audited too. The row holds the tier, the numbers and fixed words, and the reason (redacted and clipped): never a message.
  * BOUNDED: each call changes one tier; the numbers are validated; a model cannot name a tier or a model id the governor does not know.

WHAT THIS IS NOT. NOT WIRED INTO THE CoS'S MODEL: the CoS (cos_agent.get_cos_result) makes one plain model call with no tool loop, and its prompt says it has no tools, so no model can call these yet. They are
functions with tool specs (SPECS) and a dispatcher (handle) ready for that wiring. They are NOT added to orchestration/agent_registry.py: that table deliberately omits the CoS (it is the router, never one of
the routed) and four tests pin it. Budgets and switches are in memory, per process: a restart returns to the environment's limits.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from app.agents import execution_plan as plan_rules
from app.agents import registry
from app.governance import cost_governance, db, immune_threshold_tuner
from app.orchestration import orchestration_ledger

logger = logging.getLogger(__name__)

ROLE = "cos"
REPORT_TOOL, BUDGET_TOOL, DISABLE_TOOL = "get_routing_cost_report", "adjust_routing_budget", "disable_routing_tier"
TOOL_NAMES = (REPORT_TOOL, BUDGET_TOOL, DISABLE_TOOL)
COS_TOOL_REGISTRY: dict[str, tuple[str, ...]] = {ROLE: TOOL_NAMES}  # agent id -> the cost tools it may use: the CoS and nobody else
BUDGET_ACTION, DISABLE_ACTION = "cos_adjust_budget", "cos_disable_routing_tier"
AUDIT_ACTOR, AUDIT_TARGET, AUDIT_TIMEOUT_SECONDS = "ai_cos", "RoutingBudget", 5.0
MAX_REASON_CHARS = 300
DEFAULT_DISABLE_MINUTES, MAX_DISABLE_MINUTES_TOOL = 60.0, 1440.0

SPECS: list[dict[str, Any]] = [
    {"name": REPORT_TOOL, "description": "CoS ONLY. Read-only: what the Immune System's model tiers (Qwen, Claude, Haiku) have cost today and this month, the budgets and what is left, how many calls each made today, and the "
     "routing thresholds the optimizer has adjusted. The figures are estimates, not invoices.", "input_schema": {"type": "object", "properties": {}}},
    {"name": BUDGET_TOOL, "description": "CoS ONLY. Set the DAILY budget in dollars of ONE optional tier (qwen or claude). A tier that reaches its budget is skipped and the next tier decides. You can lower it or raise it up to the all-models "
     "daily budget, never above. Recorded in the audit log; in memory only (a restart restores the configured limit).", "input_schema": {"type": "object", "properties": {
         "model": {"type": "string", "enum": ["qwen", "claude"]}, "new_daily_limit": {"type": "number", "description": "Dollars per day, 0 or more."}}, "required": ["model", "new_daily_limit"]}},
    {"name": DISABLE_TOOL, "description": "CoS ONLY. Temporarily switch OFF one optional tier (qwen or claude), for example because its API is failing. It switches itself back on after `minutes` (default 60, at most 1440). "
     "Messages then go to the next tier; Haiku, the fail-safe, cannot be disabled. Give the reason: it is recorded in the audit log.", "input_schema": {"type": "object", "properties": {
         "tier": {"type": "string", "enum": ["qwen", "claude"]}, "reason": {"type": "string"}, "minutes": {"type": "number"}}, "required": ["tier", "reason"]}},
]


# THE PLANNING TOOLS (Doctrine 1.3 Law 3 and 6.1): two READ-ONLY tools that let the CoS price a plan and read a run's spend while it plans, to stay within a budget. They are a SEPARATE group from
# the three routing tools above (SPECS and TOOL_NAMES are unchanged and pinned by tests); cos_agent offers them beside get_routing_cost_report. Neither changes anything or writes an audit row.
ESTIMATE_TOOL, QUERY_COST_TOOL = "estimate_plan_cost", "get_query_cost"
PLANNING_TOOL_NAMES = (ESTIMATE_TOOL, QUERY_COST_TOOL)
COS_PLANNING_REGISTRY: dict[str, tuple[str, ...]] = {ROLE: PLANNING_TOOL_NAMES}
MAX_ESTIMATE_ITEMS = 20  # sub-tasks read from what a model sent; the estimate itself prices at most orchestration_ledger.ESTIMATE_MAX_SUB_TASKS

PLANNING_SPECS: list[dict[str, Any]] = [
    {"name": ESTIMATE_TOOL, "description": "CoS ONLY. Read-only: the ESTIMATED dollars of a PROPOSED plan before it runs. Give the sub-tasks (agent, optional max_output_tokens, optional depends_on list of sub-task numbers) and "
     "whether a synthesis follows. Optionally give budget_usd to learn whether the plan fits. An expected cost from provisional allowances, not a ceiling and not an invoice.", "input_schema": {"type": "object", "properties": {
         "sub_tasks": {"type": "array", "items": {"type": "object", "properties": {"agent": {"type": "string"}, "max_output_tokens": {"type": "integer"}, "depends_on": {"type": "array", "items": {"type": "integer"}}},
                                                  "required": ["agent"]}},
         "synthesize": {"type": "boolean"}, "budget_usd": {"type": "number", "description": "Dollars you want the plan to stay within."}}, "required": ["sub_tasks"]}},
    {"name": QUERY_COST_TOOL, "description": "CoS ONLY. Read-only: what the orchestration run in progress has spent so far (calls, tokens and dollars by phase and by sub-task, and the plan's estimate), and with budget_usd "
     "how much of that budget remains. Says so plainly when no run is in progress. Estimates, not invoices.", "input_schema": {"type": "object", "properties": {"budget_usd": {"type": "number"}}}},
]


def planning_tools_for(agent_id: Any) -> tuple[str, ...]:
    """The read-only planning tools an agent may use: the CoS's two, nothing for anyone else (an unknown or non-text id included)."""
    return COS_PLANNING_REGISTRY.get(agent_id, ()) if isinstance(agent_id, str) else ()


def planning_caller_may_use(caller: Any, tool: str) -> bool:
    """True only when COS_PLANNING_REGISTRY lists ``tool`` for ``caller`` AND the live agent registry knows the caller (fail closed, as caller_may_use does)."""
    return isinstance(caller, str) and tool in planning_tools_for(caller) and registry.is_known(caller)


def tools_for(agent_id: Any) -> tuple[str, ...]:
    """The cost tools an agent may use: the CoS's three, nothing for anyone else (an unknown or non-text id included)."""
    return COS_TOOL_REGISTRY.get(agent_id, ()) if isinstance(agent_id, str) else ()


def caller_may_use(caller: Any, tool: str) -> bool:
    """True only when the registry above lists ``tool`` for ``caller`` AND the live agent registry knows the caller. Anyone else is refused (fail closed)."""
    return isinstance(caller, str) and tool in tools_for(caller) and registry.is_known(caller)


# ------------------------------------------------------------------------------------------------ the audit trail
def _clean(value: Any, limit: int) -> str:
    """A short, key-free, one-line string for an audit row or a reply: what a model sent is never stored whole."""
    return plan_rules.redact_secrets(" ".join(str(value if value is not None else "").split()))[:limit]


def _write_audit_sync(details: dict[str, Any], target_id: str, action: str, actor: str) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING "id"',
                    (actor, action, AUDIT_TARGET, _clean(target_id, 60), db.json_param(details)))
        return int(db.fetch_all(cur)[0]["id"])


async def _audit(details: dict[str, Any], target_id: str, action: str, actor: str = AUDIT_ACTOR) -> int | None:
    """Write one AdminAuditLog row; its id, or None when it could not be written (no database, a timeout, any error). NEVER RAISES; only the error TYPE is logged."""
    try:
        if not db.is_configured():
            return None
        return await asyncio.wait_for(db.run(_write_audit_sync, details, target_id, action, actor), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:  # includes asyncio.TimeoutError
        logger.error("cos_cost_tools: the audit row could not be written (%s)", type(exc).__name__)
        return None


def _answer(ok: bool, message: str, audit_id: int | None = None, error: str | None = None, **fields: Any) -> dict[str, Any]:
    out = {"ok": ok, **fields, "message": message, "audit_id": audit_id}
    return out if ok else {**out, "error": error or "refused"}


async def _refuse(caller: Any, tool: str, action: str, why: str, error: str, now: datetime, **detail: Any) -> dict[str, Any]:
    """A refusal is audited too (every action is). The reply says whether the row was written."""
    audit_id = await _audit({"tool": tool, "outcome": "refused", "error": error, "reason": _clean(why, 300), "caller": _clean(caller, 20), "requested_at": now.isoformat(timespec="seconds"), **detail},
                            _clean(detail.get("model") or detail.get("tier") or tool, 30), action, actor=_actor(caller))
    return _answer(False, why, audit_id, error)


def _actor(caller: Any) -> str:
    return "ai_" + "".join(c for c in str(caller).lower() if c.isalnum() or c == "_")[:20] if isinstance(caller, str) and caller else "unknown"


async def _gates(caller: Any, tool: str, action: str, now: datetime, *, needs_kill_check: bool, **detail: Any) -> dict[str, Any] | None:
    """None when every gate is open, else the audited refusal: the caller must be the CoS; a changing tool also needs the CoS not to be killed (an unreadable kill state refuses)."""
    if not caller_may_use(caller, tool):
        return await _refuse(caller, tool, action, f"{_clean(caller, 20)} may not use {tool}: only the Chief of Staff can. Nothing was changed.", "not_authorized", now, **detail)
    if needs_kill_check:
        from app.agents import memory_tools  # lazy: the kill-switch reader lives here, and importing it at load time pulls in the memory stack

        off = await memory_tools.switched_off(ROLE)
        if off:
            return await _refuse(caller, tool, action, f"the Chief of Staff is switched off or its state cannot be read ({off[:120]}). Nothing was changed.", "kill_switch", now, **detail)
    return None


# ------------------------------------------------------------------------------------------------ 1. the report (read-only)
async def get_routing_cost_report(*, caller: str = ROLE) -> dict[str, Any]:
    """
    READ-ONLY. {ok, generated_at, spend: cost_governance.get_spend_report(), call_share_today: {model: share of today's calls}, tier_distribution: the optimizer's decisions per tier, optimizer: immune_threshold_tuner.get_stats(),
    thresholds_adjusted: how many times, message}. Or ok False (not_authorized). NEVER RAISES. It writes no audit row: it changes nothing.
    """
    try:
        if not caller_may_use(caller, REPORT_TOOL):
            return _answer(False, f"{_clean(caller, 20)} may not use {REPORT_TOOL}: only the Chief of Staff can.", None, "not_authorized")
        report = cost_governance.get_cost_governor().get_spend_report()
        stats = immune_threshold_tuner.get_optimizer().get_stats()
        calls = {name: entry["calls_today"] for name, entry in report["models"].items()}
        total_calls = sum(calls.values())
        share = {name: (round(count / total_calls, 4) if total_calls else 0.0) for name, count in calls.items()}
        distribution = {tier: {"decisions": s["decisions"], "blocked": s["blocked"], "verdicts": s["verdicts"], "mean_confidence": s["mean_confidence"]} for tier, s in stats["tiers"].items()}
        over = report["over_budget"]
        note = "Everything is within budget." if not over else f"Over budget: {', '.join(over)}."
        return _answer(True, note + " All dollar figures are estimates, not invoices; the ledger is in memory and starts again at a restart.", None, generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       spend=report, call_share_today=share, tier_distribution=distribution, optimizer=stats, thresholds_adjusted=len(stats["adjustments"]))
    except Exception as exc:  # a tool must never take the app down
        logger.error("cos_cost_tools: get_routing_cost_report failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, f"The report failed unexpectedly ({type(exc).__name__}).", None, "unavailable")



# ------------------------------------------------------------------------------------------------ 1b. the planning tools (read-only)
def _budget_of(value: Any) -> float | None:
    """A budget in dollars (a number, 0 or more), or None when none was given or it is not one."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and value not in (float("inf"), float("-inf")) and value >= 0 else None


def _planned_sub_tasks(raw: Any) -> list[dict[str, Any]]:
    """The sub-tasks a model sent, as the estimate reads them: only agent, max_output_tokens and the number of dependencies are taken, at most MAX_ESTIMATE_ITEMS. Never raises."""
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw[:MAX_ESTIMATE_ITEMS] if isinstance(raw, list) else [], 1):
        agent = _clean(item.get("agent"), 20).lower() if isinstance(item, dict) and isinstance(item.get("agent"), str) else ""
        if not agent:  # an item with no agent cannot be priced: it is left out, so a plan with none priceable is refused rather than estimated at $0
            continue
        deps = item.get("depends_on")
        out.append({"sub_task_id": f"st-{index}", "agent": agent, "max_output_tokens": item.get("max_output_tokens"), "dependencies": [str(d) for d in deps[:5]] if isinstance(deps, list) else []})
    return out


async def estimate_plan_cost(sub_tasks: Any, synthesize: Any = False, budget_usd: Any = None, *, caller: str = ROLE) -> dict[str, Any]:
    """
    READ-ONLY. The ESTIMATED cost of a PROPOSED plan (orchestration_ledger.estimate_plan_cost), so the CoS can plan within a budget. With ``budget_usd`` it also says whether the plan fits, counting what the
    run in progress (if any) has already spent. {ok, estimate, budget_usd, fits_budget, remaining_after_plan_usd, message}. Or ok False: not_authorized | invalid_request | unavailable. NEVER RAISES. No audit row.
    """
    try:
        if not planning_caller_may_use(caller, ESTIMATE_TOOL):
            return _answer(False, f"{_clean(caller, 20)} may not use {ESTIMATE_TOOL}: only the Chief of Staff can.", None, "not_authorized")
        planned = _planned_sub_tasks(sub_tasks)
        if not planned:
            return _answer(False, "sub_tasks must be a list of at least one object with an agent. Nothing was estimated.", None, "invalid_request")
        ledger = orchestration_ledger.current_ledger()
        spent = ledger.get_total_cost() if ledger is not None else 0.0
        estimate = orchestration_ledger.estimate_plan_cost(planned, synthesize=synthesize is True, spent_usd=spent)
        budget = _budget_of(budget_usd)
        fits = None if budget is None else estimate["projected_run_usd"] <= budget
        note = f"The plan is estimated at ${estimate['total_usd']:.4f} ({estimate['sub_task_count']} sub-task(s)" + (", plus a synthesis" if estimate["synthesis"] else "") + "). "
        if budget is not None:
            note += (f"With ${estimate['spent_usd']:.4f} already spent the run is projected at ${estimate['projected_run_usd']:.4f}, which " + ("fits within" if fits else "is OVER") + f" the ${budget:.4f} budget. ")
        return _answer(True, note + "An expected cost from provisional allowances, not a ceiling and not an invoice.", None, estimate=estimate, budget_usd=budget, fits_budget=fits,
                       remaining_after_plan_usd=None if budget is None else round(budget - estimate["projected_run_usd"], 8))
    except Exception as exc:  # a tool must never take the app down
        logger.error("cos_cost_tools: estimate_plan_cost failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, f"The estimate failed unexpectedly ({type(exc).__name__}).", None, "unavailable")


async def get_query_cost(budget_usd: Any = None, *, caller: str = ROLE) -> dict[str, Any]:
    """
    READ-ONLY. What the orchestration run IN PROGRESS has spent so far, from the run's ledger (orchestration_ledger.current_ledger): {ok, run_in_progress, breakdown, budget_usd, remaining_usd, message}. With no
    run bound (a plain conversation with the CoS, or cost tracking off) it says so and returns no breakdown: the ledger is in memory and a finished run's is gone (its totals are in its AdminAuditLog
    row). NEVER RAISES. No audit row.
    """
    try:
        if not planning_caller_may_use(caller, QUERY_COST_TOOL):
            return _answer(False, f"{_clean(caller, 20)} may not use {QUERY_COST_TOOL}: only the Chief of Staff can.", None, "not_authorized")
        ledger = orchestration_ledger.current_ledger()
        budget = _budget_of(budget_usd)
        if ledger is None:
            return _answer(True, "No orchestration run is in progress, so there is no run cost to read. Use estimate_plan_cost to price a plan before it runs.", None, run_in_progress=False,
                           breakdown=None, budget_usd=budget, remaining_usd=None)
        breakdown = ledger.get_breakdown()
        remaining = ledger.get_remaining_budget(budget) if budget is not None else None
        note = f"This run has made {breakdown['calls']} model call(s) costing ${breakdown['total_cost_usd']:.4f} so far." + (f" ${remaining:.4f} of the ${budget:.4f} budget remains." if remaining is not None else "")
        return _answer(True, note + " Estimates, not invoices.", None, run_in_progress=True, breakdown=breakdown, budget_usd=budget, remaining_usd=remaining)
    except Exception as exc:  # a tool must never take the app down
        logger.error("cos_cost_tools: get_query_cost failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, f"The cost read failed unexpectedly ({type(exc).__name__}).", None, "unavailable")


# ------------------------------------------------------------------------------------------------ 2. adjust a budget
async def adjust_routing_budget(model: str, new_daily_limit: float, *, caller: str = ROLE, now: datetime | None = None) -> dict[str, Any]:
    """
    Set ONE optional tier's daily budget (qwen or claude), 0 up to the all-models daily budget. Applied, then audited (``cos_adjust_budget``); no audit row, no change (it is put back). Returns {ok, model, old_daily_limit,
    new_daily_limit, message, audit_id}, or ok False with an error: not_authorized | kill_switch | invalid_request | audit_unavailable | unavailable. NEVER RAISES. ``now`` is the clock, for tests.
    """
    moment = now or datetime.now(timezone.utc)
    name = model.strip().lower() if isinstance(model, str) else ""
    asked = new_daily_limit if isinstance(new_daily_limit, (int, float)) and not isinstance(new_daily_limit, bool) else _clean(new_daily_limit, 20)
    try:
        refusal = await _gates(caller, BUDGET_TOOL, BUDGET_ACTION, moment, needs_kill_check=True, model=_clean(model, 20), requested_limit=asked)
        if refusal is not None:
            return refusal
        governor = cost_governance.get_cost_governor()
        ceiling = governor.get_spend_report()["total"]["daily_limit"]
        if name not in cost_governance.GATED_MODELS:
            return await _refuse(caller, BUDGET_TOOL, BUDGET_ACTION, f"{_clean(model, 20) or 'that'} has no budget of its own: only {', '.join(cost_governance.GATED_MODELS)} can be limited (Haiku is the fail-safe tier). Nothing was changed.",
                                 "invalid_request", moment, model=_clean(model, 20))
        if not cost_governance._amount(new_daily_limit):
            return await _refuse(caller, BUDGET_TOOL, BUDGET_ACTION, "new_daily_limit must be an amount of dollars: a number, 0 or more. Nothing was changed.", "invalid_request", moment, model=name)
        if new_daily_limit > ceiling:
            return await _refuse(caller, BUDGET_TOOL, BUDGET_ACTION, f"${new_daily_limit:g} is more than the all-models daily budget (${ceiling:g}). Nothing was changed; the ceiling itself is not the CoS's to lift.", "invalid_request", moment, model=name)
        change = governor.set_daily_limit(name, new_daily_limit)
        audit_id = await _audit({"tool": BUDGET_TOOL, "outcome": "ok", "model": name, "old_daily_limit": change["old_daily_limit"], "new_daily_limit": change["new_daily_limit"], "caller": _clean(caller, 20),
                                 "requested_at": moment.isoformat(timespec="seconds")}, name, BUDGET_ACTION, actor=_actor(caller))
        if audit_id is None:
            governor.set_daily_limit(name, change["old_daily_limit"])  # no audit, no change
            return _answer(False, "The audit row could not be written, so the change was not kept (no audit, no change). Try again in a moment.", None, "audit_unavailable", model=name)
        return _answer(True, f"The {name} daily budget is now ${change['new_daily_limit']:g} (was ${change['old_daily_limit']:g}). This lasts until the server restarts.", audit_id, model=name,
                       old_daily_limit=change["old_daily_limit"], new_daily_limit=change["new_daily_limit"])
    except Exception as exc:  # a tool must never take the app down
        logger.error("cos_cost_tools: adjust_routing_budget failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, f"The change failed unexpectedly ({type(exc).__name__}). Nothing was changed.", None, "unavailable")



# ------------------------------------------------------------------------------------------------ 3. disable a tier
async def disable_routing_tier(tier: str, reason: str, minutes: float | None = None, *, caller: str = ROLE, now: datetime | None = None) -> dict[str, Any]:
    """
    TEMPORARILY switch one optional tier (qwen or claude) off, for ``minutes`` (default 60, 1 to 1440). Applied, then audited (``cos_disable_routing_tier``); no audit row, no change (it is switched back on). Returns {ok, tier,
    disabled, until, reason, message, audit_id}, or ok False with an error: not_authorized | kill_switch | invalid_request | audit_unavailable | unavailable. NEVER RAISES. ``now`` is the clock, for tests.
    """
    moment = now or datetime.now(timezone.utc)
    name = tier.strip().lower() if isinstance(tier, str) else ""
    note = _clean(reason, MAX_REASON_CHARS) if isinstance(reason, str) else ""  # a reason is TEXT: a number or a list is no reason (it would only be stringified)
    span = DEFAULT_DISABLE_MINUTES if minutes is None else minutes
    try:
        refusal = await _gates(caller, DISABLE_TOOL, DISABLE_ACTION, moment, needs_kill_check=True, tier=_clean(tier, 20), reason_given=bool(note))
        if refusal is not None:
            return refusal
        if name not in cost_governance.GATED_MODELS:
            return await _refuse(caller, DISABLE_TOOL, DISABLE_ACTION, f"{_clean(tier, 20) or 'that'} cannot be disabled: only {', '.join(cost_governance.GATED_MODELS)} can (Haiku is the fail-safe tier that decides what they could not). Nothing was changed.",
                                 "invalid_request", moment, tier=_clean(tier, 20))
        if not note:
            return await _refuse(caller, DISABLE_TOOL, DISABLE_ACTION, "Give a reason: it is recorded in the audit log. Nothing was changed.", "invalid_request", moment, tier=name)
        if not cost_governance._amount(span) or not 1 <= span <= MAX_DISABLE_MINUTES_TOOL:
            return await _refuse(caller, DISABLE_TOOL, DISABLE_ACTION, f"minutes must be a number from 1 to {MAX_DISABLE_MINUTES_TOOL:g}. Nothing was changed.", "invalid_request", moment, tier=name)
        governor = cost_governance.get_cost_governor()
        was_off = governor.is_disabled(name)
        result = governor.disable_model(name, note, span)
        audit_id = await _audit({"tool": DISABLE_TOOL, "outcome": "ok", "tier": name, "minutes": span, "until": result["until"], "reason": note, "was_already_disabled": was_off, "caller": _clean(caller, 20),
                                 "requested_at": moment.isoformat(timespec="seconds")}, name, DISABLE_ACTION, actor=_actor(caller))
        if audit_id is None:
            if not was_off:
                governor.enable_model(name)  # no audit, no change
            return _answer(False, "The audit row could not be written, so the change was not kept (no audit, no change). Try again in a moment.", None, "audit_unavailable", tier=name)
        return _answer(True, f"The {name} tier is switched off for {span:g} minutes ({note}). Messages go to the next tier; it switches itself back on.", audit_id, tier=name, disabled=True, until=result["until"], reason=note)
    except Exception as exc:  # a tool must never take the app down
        logger.error("cos_cost_tools: disable_routing_tier failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, f"The change failed unexpectedly ({type(exc).__name__}). Nothing was changed.", None, "unavailable")


# ------------------------------------------------------------------------------------------------ the dispatcher
async def handle(name: str, args: Any, *, caller: str = ROLE) -> dict[str, Any]:
    """Run one tool by name with what a model sent (only the known keys are read). An unknown name is refused. NEVER RAISES."""
    args = args if isinstance(args, dict) else {}
    if name == REPORT_TOOL:
        return await get_routing_cost_report(caller=caller)
    if name == ESTIMATE_TOOL:
        return await estimate_plan_cost(args.get("sub_tasks"), args.get("synthesize"), args.get("budget_usd"), caller=caller)
    if name == QUERY_COST_TOOL:
        return await get_query_cost(args.get("budget_usd"), caller=caller)
    if name == BUDGET_TOOL:
        return await adjust_routing_budget(args.get("model"), args.get("new_daily_limit"), caller=caller)
    if name == DISABLE_TOOL:
        return await disable_routing_tier(args.get("tier"), args.get("reason"), args.get("minutes"), caller=caller)
    return _answer(False, f"Unknown tool. Only {', '.join((*TOOL_NAMES, *PLANNING_TOOL_NAMES))} exist here.", None, "unknown_tool")

