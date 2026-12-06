"""
The CONSULTATION pipeline, an extension of the Council for a client-facing question (decompose, ask the domains in parallel, then synthesize one memo).

    result = await run_consultation("Evaluate 5-year market expansion viability for marine tilapia", "consultation")

IT REUSES THE COUNCIL, IT DOES NOT FORK IT: the model call (council.call_model, one place, capped in code), the Budget, the compact role cards, the turn
normalizer, the one tier ladder and the same kill-switch function. Nothing in council.py's protocol changes for the Council's own sessions.

FLOW (every stage that asks an AGENT is gated first, by council_governance.gate_stage: the tier, then a FRESH kill-switch read):
  1. plan      orchestrator.plan_orchestration, unchanged. Refused, blocked, not strategic, or a CEO-approval request: declined with its reason, ZERO model calls.
  2. decompose decomposer.decompose: one sub-task per reachable domain, a gap for every domain the tier cannot reach. Fewer than two: declined.
  3. gate      tier and kill switch for the sub-task stage. A killed agent is a gap (no call, no cost); an unreadable state blocks everyone.
  4. sub-tasks in parallel (asyncio.gather), each through council.call_model with the Council's own caps. One failing never stops the others.
  5. synthesize  consult_synthesis.synthesize_report(ctx, budget=<the SAME Budget the sub-tasks used>): one more model call (two if the first memo has the wrong format)
                 merges the domain answers into a memo. Only when at least MIN_COVERED domains answered: below that the consultation has already failed and there is nothing
                 to merge. It is not gated a second time here (the synthesizer is not an agent, and stage 3 already decided who may act), it never raises for an outcome, and
                 nothing here wraps it, so that contract survives.
  6. report    per-domain status, the gaps, the ledger (the synthesis call included), the memo, and the labelled join of the domain answers as the annex.

A FAILED SYNTHESIS IS NOT A FAILED CONSULTATION. The memo is advice; what was paid for is still delivered, loudly labelled: ``synthesis_banner`` says "Synthesis failed: <error>.
Domain answers below are unmerged.", ``response`` is that banner followed by the labelled domain answers, ``annex`` holds the answers, ``delivery`` stays "unsynthesised" and the
status is "partial" (the synthesis gap is a gap), never "failed". When synthesis was not attempted (declined, or too few domains answered) ``synthesis`` is None.

CAPS ARE NOT RAISED: TURN_MAX_TOKENS, the call and token ceilings and the per-call timeout are the Council's own. A stage that would exceed the budget is a gap.
COST: the registry's flat price per call, labelled as such. The repo has no per-token price and none is invented here.
SYNCHRONOUS: a consultation returns when it is done. Whether that is feasible is measured, not assumed (docs/task_decomposition_design.md, section 8).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from app.agents import consult_context as ctxmod
from app.agents import council
from app.agents import council_governance as governance
from app.agents import decomposer
from app.agents.consult_context import ConsultContext, LedgerEntry
from app.agents.consult_synthesis import SYNTHESIS_DOMAIN, synthesize_report
from app.orchestration import orchestrator_agent as oa
from app.prompts import consult_prompts

logger = logging.getLogger(__name__)

CONSULTATION_QUERY_TYPES = ("strategic",)
STAGE_SUBTASK = "subtask"
# How a consultation ended.
DONE, PARTIAL, FAILED, DECLINED = "completed", "partial", "failed", "declined"
DELIVERY_SYNTHESISED = "synthesised"  # the memo is the response; the labelled domain answers are the annex
DELIVERY_UNSYNTHESISED = "unsynthesised"  # no memo (the synthesis failed): the response is the banner plus the labelled join of the domain answers


def _decline(session_id: str, tier: str, reason: str, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"session_id": session_id, "status": DECLINED, "delivery": "declined", "reason": reason, "tier": tier, "model_calls": 0,
            "planned_agents": ((plan or {}).get("execution_plan") or {}).get("agents_in_order", []), "domains": [], "gaps": [],
            "response": "", "annex": "", "synthesis": None, "synthesis_banner": None,
            "totals": {"calls": 0, "input_tokens": 0, "output_tokens": 0, "flat_cost_usd": 0.0}, "executed": False,
            "requires_human_approval": True}


def _plan_problem(plan: dict[str, Any]) -> str | None:
    """Why this plan may not become a consultation, or None. Pure: no model, no database."""
    if plan.get("status") in ("refused", "blocked") or plan.get("refused"):
        return plan.get("reason") or plan.get("tier_notes") or "the plan was refused"
    kind = (plan.get("classification") or {}).get("query_type")
    if kind not in CONSULTATION_QUERY_TYPES:
        return f"a consultation is for strategic questions; this one was classified {kind!r}"
    if plan.get("required_approver") == "ceo":
        return "this request needs the CEO's approval and is not run on a consultation's say-so"
    return None


def _label(agent_id: str) -> str:
    return agent_id.upper()


def labelled_join(ctx: ConsultContext) -> str:
    """The domain answers, one labelled section each, then the gaps. A join, NOT a synthesis: it is the ANNEX of a memo, and the whole response when there is no memo.
    The synthesis's own gap is left out here: when it matters, ``synthesis_banner`` says so, above this text."""
    parts = []
    for task in ctx.subtasks:
        if task.status == ctxmod.COMPLETED and task.turn:
            turn = task.turn
            constraints = "; ".join(c["constraint"] for c in turn.get("hard_constraints") or []) or "none stated"
            parts.append(f"## {_label(task.agent_id)}: {task.domain}\nStance: {turn.get('stance')} | Confidence: {turn.get('confidence')}\n"
                         f"{turn.get('position')}\nHard constraints: {constraints}")
        else:
            parts.append(f"## {_label(task.agent_id)}: {task.domain}\nNo answer ({task.status}{': ' + task.error if task.error else ''}).")
    for gap in ctx.gaps:
        if ctx.subtask(gap.agent_id) is None and gap.domain != SYNTHESIS_DOMAIN:  # a domain that never became a sub-task (the tier cannot reach it)
            parts.append(f"## Not covered: {gap.domain}\nReason: {gap.reason}" + (f" ({gap.detail})" if gap.detail else ""))
    return "\n\n".join(parts)


async def _run_subtask(ctx: ConsultContext, task: ctxmod.SubTask, budget: council.Budget) -> None:
    """One domain's model call, through the Council's own call_model (its caps, its timeout, its budget). Writes only into ``task`` and the ledger. Never raises."""
    user = consult_prompts.subtask_user(task.domain, task.brief, ctx.query)
    system = council.system_prompt_for(task.agent_id)
    started = time.monotonic()
    status, reply = "ok", None
    try:
        reply = await council.call_model(system, user, max_tokens=council.TURN_MAX_TOKENS, budget=budget, keep=0, timeout=council.TURN_TIMEOUT_SECONDS)
    except council.BudgetExceeded as exc:
        task.status, task.error, status = ctxmod.NOT_RUN, f"budget: {exc}", "blocked"
        ctx.add_gap(task.domain, task.agent_id, ctxmod.GAP_BUDGET, STAGE_SUBTASK, str(exc)[:200])
    except asyncio.TimeoutError:
        task.status, task.error, status = ctxmod.FAILED, "the call timed out", "timed_out"  # a timed-out call may still be billed: tokens are unknown, not zero
        ctx.add_gap(task.domain, task.agent_id, ctxmod.GAP_FAILED, STAGE_SUBTASK, "timed out")
    except Exception as exc:  # the provider's text is never kept, only the type
        task.status, task.error, status = ctxmod.FAILED, f"call failed ({type(exc).__name__})", "failed"
        ctx.add_gap(task.domain, task.agent_id, ctxmod.GAP_FAILED, STAGE_SUBTASK, type(exc).__name__)
    if reply is not None:
        turn = council.normalize_turn(task.agent_id, reply.text)
        task.input_tokens, task.output_tokens, task.thinking_tokens = reply.input_tokens, reply.output_tokens, reply.thinking_tokens
        task.cache_creation_input_tokens, task.cache_read_input_tokens = reply.cache_creation_input_tokens, reply.cache_read_input_tokens
        task.stop_reason = reply.stop_reason
        if turn["valid"] and not reply.truncated:
            task.status, task.turn = ctxmod.COMPLETED, turn
        else:  # a cut-off or unreadable reply is not an answer for this domain
            why = "cut off at the token cap" if reply.truncated else "refused by the model" if reply.stop_reason == "refusal" else "not a readable answer"
            task.status, task.error, status = ctxmod.FAILED, why, "failed"
            ctx.add_gap(task.domain, task.agent_id, ctxmod.GAP_FAILED, STAGE_SUBTASK, why)
    calls = 0 if status == "blocked" else 1
    ctx.record_call(LedgerEntry(STAGE_SUBTASK, task.agent_id, council.COUNCIL_MODEL, task.input_tokens, task.output_tokens, task.thinking_tokens,
                                governance.flat_cost(task.agent_id, calls), status, round(time.monotonic() - started, 2)))
    audit_status = "success" if task.status == ctxmod.COMPLETED else "failed"
    task.audit_id = await governance.record_agent_run(
        task.agent_id, session_id=ctx.orchestration_id, stage=STAGE_SUBTASK, domain=task.domain, status=audit_status, query=ctx.query,
        response=(reply.text if reply is not None else "") or "", input_tokens=task.input_tokens, output_tokens=task.output_tokens,
        thinking_tokens=task.thinking_tokens, tier=ctx.tier, model=council.COUNCIL_MODEL, error=task.error,
        cache_creation_input_tokens=task.cache_creation_input_tokens, cache_read_input_tokens=task.cache_read_input_tokens)


def synthesis_banner(ctx: ConsultContext) -> str | None:
    """The loud label for a consultation whose synthesis failed, or None (it worked, or it was never attempted). Only the error's own fixed wording: never provider text."""
    if not ctx.synthesis or ctx.synthesis.get("status") != "failed":
        return None
    return f"Synthesis failed: {ctx.synthesis.get('error') or 'unknown error'}. Domain answers below are unmerged."


def _report(ctx: ConsultContext, status: str, delivery: str, reason: str | None, started: float) -> dict[str, Any]:
    annex, banner = labelled_join(ctx), synthesis_banner(ctx)
    # The response: the memo when there is one; the banner above the unmerged answers when the synthesis failed; else the join alone (no synthesis was attempted).
    response = (ctx.synthesis or {}).get("text") if delivery == DELIVERY_SYNTHESISED else f"{banner}\n\n{annex}" if banner else annex
    domains = [{"agent_id": t.agent_id, "domain": t.domain, "status": t.status, "confidence": (t.turn or {}).get("confidence"),
                "stance": (t.turn or {}).get("stance"), "position": (t.turn or {}).get("position"), "audit_id": t.audit_id, "error": t.error}
               for t in ctx.subtasks]
    return {
        "session_id": ctx.orchestration_id, "status": status, "delivery": delivery, "reason": reason, "tier": ctx.tier,
        "planned_agents": (ctx.plan.get("agents") or []), "domains": domains,
        "gaps": [{"domain": g.domain, "agent_id": g.agent_id, "reason": g.reason, "stage": g.stage, "detail": g.detail} for g in ctx.gaps],
        "response": response, "annex": annex, "synthesis": ctx.synthesis, "synthesis_banner": banner, "model_calls": len(ctx.ledger), "totals": ctx.totals(), "by_agent": ctx.by_agent(),
        "elapsed_seconds": round(time.monotonic() - started, 1), "stage_gates": ctx.stage_log, "governance_audited": False,
        "executed": False, "requires_human_approval": True,  # a consultation advises; it never acts
    }


def governance_details(ctx: ConsultContext, status: str, delivery: str) -> dict[str, Any]:
    """The AdminAuditLog details for a consultation: the context snapshot (ids, statuses, counts, numbers, never text) plus the status."""
    return {**ctx.snapshot(), "status": status, "delivery": delivery, "kind": "consultation", "cost_basis": ctx.totals()["cost_basis"]}


def _record_actual(plan: dict[str, Any], ctx: ConsultContext, status: str) -> None:
    """Replace the planner's estimate with what the run used, in the orchestrator's own CostTracker. CostTracker's status is a closed set of seven, so a
    failed run is recorded as failed and a partial one as partial. Best effort: an unknown plan id (tests) is simply not recorded."""
    try:
        totals = ctx.totals()
        tracker_status = {DONE: "completed", PARTIAL: "partial", FAILED: "failed"}.get(status, "failed")
        oa.orchestrator.cost_tracker.record_actual(plan.get("orchestration_id") or "", input_tokens=totals["input_tokens"],
                                                   output_tokens=totals["output_tokens"], cost_usd=totals["flat_cost_usd"], status=tracker_status,
                                                   by_agent=ctx.by_agent())
    except Exception as exc:
        logger.error("consultation %s: could not record the actual cost (%s)", ctx.orchestration_id, type(exc).__name__)



async def run_consultation(query: str, tier: str, *, session_id: str | None = None, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Run one consultation to a terminal status and return its report. NEVER raises for an outcome: a declined plan, a gap, a failed domain and a budget stop are
    all reported. ``plan`` exists for tests; by default the real planner is asked.
    """
    started = time.monotonic()
    query = (query or "").strip()
    if not query or len(query) > council.MAX_QUERY_CHARS:
        raise ValueError(f"query must be 1-{council.MAX_QUERY_CHARS} characters")
    tier = governance.resolve_tier(tier)
    session_id = session_id or str(uuid.uuid4())
    plan = plan or oa.orchestrator.plan_orchestration(query, tier)
    problem = _plan_problem(plan)
    if problem:
        return _decline(session_id, tier, problem, plan)
    agents = list((plan.get("execution_plan") or {}).get("agents_in_order") or [])
    ctx = ConsultContext(session_id, tier, query, {"agents": agents, "risk": (plan.get("classification") or {}).get("risk_level"),
                                                   "required_approver": plan.get("required_approver"), "plan_id": plan.get("orchestration_id")})
    decomposition = decomposer.decompose(agents, tier)
    ctx.gaps.extend(decomposition.gaps)
    if not decomposition.viable:
        covered = ", ".join(t.agent_id.upper() for t in decomposition.subtasks) or "none"
        return _decline(session_id, tier, f"fewer than {decomposer.MIN_COVERED} domains are reachable at the {tier} tier ({covered})", plan)
    ctx.subtasks = decomposition.subtasks
    budget = council.Budget()
    # GATE: the tier, then a FRESH kill-switch read, immediately before the sub-task calls.
    decision = await governance.gate_stage(STAGE_SUBTASK, [t.agent_id for t in ctx.subtasks], tier=tier, log=ctx.stage_log)
    for task in ctx.subtasks:
        if task.agent_id in decision.blocked:
            reason = decision.blocked[task.agent_id]
            task.status, task.error = ctxmod.BLOCKED, reason
            ctx.add_gap(task.domain, task.agent_id, reason, STAGE_SUBTASK)
    runnable = [t for t in ctx.subtasks if t.agent_id in decision.allowed]
    try:
        budget.reserve(0, keep=len(runnable))  # all the sub-task calls must fit; a stage the budget cannot cover is a gap, not an overspend
    except council.BudgetExceeded as exc:
        for task in runnable:
            task.status, task.error = ctxmod.NOT_RUN, f"budget: {exc}"
            ctx.add_gap(task.domain, task.agent_id, ctxmod.GAP_BUDGET, STAGE_SUBTASK, str(exc)[:200])
        runnable = []
    await asyncio.gather(*(_run_subtask(ctx, t, budget) for t in runnable))
    covered = ctx.completed()
    if len(covered) < decomposer.MIN_COVERED:
        status, delivery = FAILED, "failed"
        reason = f"only {len(covered)} domain(s) answered (need {decomposer.MIN_COVERED})"
    else:
        # SYNTHESIS: the memo, in the SAME Budget the sub-tasks used. Not gated again (see the module docstring) and not wrapped: it never raises for an outcome, and a
        # try/except here would be a second place deciding what a failure means. A failure is in ctx.synthesis and in ctx.gaps; the consultation still delivers.
        await synthesize_report(ctx, budget=budget)
        # DONE only when every reachable domain answered AND nothing is a gap (a domain the tier left out, an empty answer, a failed synthesis); anything else is PARTIAL.
        status = DONE if len(covered) == len(ctx.subtasks) and not ctx.gaps else PARTIAL
        delivery = DELIVERY_SYNTHESISED if (ctx.synthesis or {}).get("status") == "ok" else DELIVERY_UNSYNTHESISED
        reason = None
    report = _report(ctx, status, delivery, reason, started)
    report["governance_audited"] = await governance.record_session(session_id, governance_details(ctx, status, delivery))
    _record_actual(plan, ctx, status)
    return report

