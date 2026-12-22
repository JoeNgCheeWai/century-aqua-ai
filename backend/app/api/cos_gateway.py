"""
The GATEWAY from the direct executive endpoints (POST /api/cao, /api/coo, /api/cmo, /api/cso, and POST /api/cos) to the Chief of Staff (app/orchestration/chief_of_staff.py): the "Great Wiring".
POST /api/cos also uses ``orchestrate`` (a FULL run, execute=True) when its plan was a decomposition; see api/cos.py.

    prepared = await cos_gateway.prepare("cao", request.message, request.user_tier, history, user_id)
    result = await get_cao_result(prepared.message, history, ..., user_tier=prepared.tier, **prepared.plan_kwargs)

  1. TIER. The request's optional ``user_tier`` is normalised (``effective_tier``); a missing or blank one is "pro", the backward-compatible default. It is the CALLER's claim: these
     endpoints are internal and key-gated, and the caller (the platform's own server) knows the account. It goes to the Chief of Staff AND to the agent (where it decides whether the
     record_prediction tool is offered), even with the Chief of Staff off. A default "pro" request changes nothing.
  2. THE SWITCH. The Chief of Staff is called only when BOTH ``ENABLE_CHIEF_OF_STAFF`` (the master kill switch the CTO pilot uses) AND this endpoint's own flag
     (``ENABLE_CHIEF_OF_STAFF_CAO`` / ``_COO`` / ``_CMO``) are on. Each is OFF unless exactly on/true/1/yes and is read on EVERY request. Off, nothing is imported or called.
  3. PLAN-ONLY. ``orchestrate_request(..., execute=False)``: classification, routing, limits, optimisation, memory gating and (Enterprise and Consultation) decomposition, but NO specialist
     is run, no whiteboard is created and nothing is synthesized: the endpoint answers with its own agent, so running the specialists too would double the cost for nothing.
  4. ASYNC AND TIME. The call is synchronous, so it runs in ``asyncio.to_thread`` inside ``asyncio.wait_for`` (COS_TIMEOUT_SECONDS, default 10 as in the CTO pilot). On a timeout or ANY
     error the endpoint carries on as if the Chief of Staff were off, and logs it, AND writes ONE AdminAuditLog row (action ``cos_degraded``: which agent, the error's type, whether it
     was a timeout) so the degradation is itself audited, not just a log line. The audit write has its own short timeout and never raises: a slow or unavailable database can
     only mean the row is missing, never that the fallback itself is slowed down or broken. LIMIT: a timed-out thread cannot be stopped; it finishes in the background and its result
     is dropped. The decomposer is a Sonnet call that is often slower than 10 s, so a decomposing tier may time out often until COS_TIMEOUT_SECONDS is raised.
  5. THE SLICE. When the plan is a decomposition and exactly ONE independent sub-task is assigned to THIS endpoint's agent, its description REPLACES the message the agent is asked.
     Otherwise the agent gets the user's own message. LIMIT: the other sub-tasks are NOT run, so an endpoint that took a slice answers only its part.
  6. THE PLAN reaches the agent as ``execution_plan``: it removes the tools the plan and the memory gate switched off, refuses a call to one, and the audit row records plan and effect.
  7. THE IMMUNE SCREEN (``immune_blocked``): every executive endpoint calls it BEFORE any model call and answers 400 when the Immune System's prompt-injection screen stops the message.
     A no-op while ENABLE_IMMUNE_SYSTEM is off; it fails OPEN if the screen itself fails. The screen writes its own audit row. LIMIT: it reads the query only, not the history or the context.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.governance import db
from app.orchestration.orchestrator_agent import normalize_tier

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "chief_of_staff", "cos_degraded", "Agent"  # the audit trail row a failed or timed-out CoS call leaves behind
AUDIT_TIMEOUT_SECONDS = 3.0  # the same bound boardroom.py uses for its own audit write: a slow database must never make the FALLBACK itself slow

MASTER_ENV = "ENABLE_CHIEF_OF_STAFF"  # the same kill switch as the CTO pilot (api/cto.py)
ENDPOINT_ENVS = {"cao": "ENABLE_CHIEF_OF_STAFF_CAO", "coo": "ENABLE_CHIEF_OF_STAFF_COO", "cmo": "ENABLE_CHIEF_OF_STAFF_CMO",
                 "cso": "ENABLE_CHIEF_OF_STAFF_CSO",  # the Chief Science Officer (POST /api/cso): the plan is plan-only and ONLY its telemetry is recorded (the CSO has no tools to remove)
                 "dr_aqua": "ENABLE_CHIEF_OF_STAFF_DR_AQUA",  # the public agent (POST /api/dr_aqua): same two-switch rule; its tier is resolved by the SERVER (see api/dr_aqua.py)
                 "cos": "ENABLE_CHIEF_OF_STAFF_COS"}  # the Chief of Staff's own conversation endpoint (POST /api/cos): same two-switch rule; it also escalates a decomposed plan to a full run (see api/cos.py)
TIMEOUT_ENV = "COS_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 10.0  # pinned equal to api/cto.COS_TIMEOUT_SECONDS by a test (importing it here would be circular)
MAX_TIMEOUT_SECONDS = 120.0
DEFAULT_TIER = "pro"
_ON = ("on", "true", "1", "yes")
IMMUNE_BLOCK_DETAIL = "Request blocked by safety guardrails."  # the 400 body every executive endpoint answers when the immune screen stops a message (see immune_blocked)


def _on(name: str) -> bool:
    return bool(name) and os.getenv(name, "").strip().lower() in _ON


def enabled(agent_id: str) -> bool:
    """True only when the master switch AND this endpoint's own flag are on. An agent that is not wired here (no flag) is never enabled."""
    return _on(MASTER_ENV) and _on(ENDPOINT_ENVS.get(agent_id, ""))


def timeout_seconds() -> float:
    """COS_TIMEOUT_SECONDS, default DEFAULT_TIMEOUT_SECONDS. A blank, non-numeric, non-finite or non-positive value is the default (never an unbounded wait); the most is MAX_TIMEOUT_SECONDS."""
    raw = os.getenv(TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return min(value, MAX_TIMEOUT_SECONDS) if math.isfinite(value) and value > 0 else DEFAULT_TIMEOUT_SECONDS


def _limit(timeout: Any) -> float:
    """The wait for one plan: the caller's own ``timeout`` when it is a positive finite number (never more than MAX_TIMEOUT_SECONDS), else COS_TIMEOUT_SECONDS (timeout_seconds)."""
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and math.isfinite(timeout) and timeout > 0:
        return min(float(timeout), MAX_TIMEOUT_SECONDS)
    return timeout_seconds()


def effective_tier(value: Any) -> str:
    """The tier to use: "pro" when none was given (blank counts as none), else the known tier name, with an unrecognised one failing closed to "free" (the registry's rule)."""
    return normalize_tier(value) if isinstance(value, str) and value.strip() else DEFAULT_TIER



def select_slice(plan: Any, agent_id: str) -> tuple[dict[str, Any] | None, str]:
    """
    (the sub-task for ``agent_id``, why) from a plan-only decomposition, or (None, why not). Only a "ready" plan whose execution_mode is "plan_only" has sub-tasks to pick from. EXACTLY one
    sub-task must be assigned to the agent (two would have to be merged, and guessing is worse than the baseline), and it must have no dependencies (it would presuppose another
    agent's findings, which a plan-only run never produced). Pure; NEVER RAISES.
    """
    try:
        if not isinstance(plan, dict) or plan.get("execution_mode") != "plan_only" or plan.get("status") != "ready":
            return None, "the plan is not a decomposition"
        tasks = ((plan.get("decomposition") or {}).get("sub_tasks")) or []
        mine = [t for t in tasks if isinstance(t, dict) and t.get("assigned_agent") == agent_id]
        if not mine:
            return None, f"no sub-task is assigned to {agent_id}"
        if len(mine) > 1:
            return None, f"{len(mine)} sub-tasks are assigned to {agent_id}; the whole request is used"
        task = mine[0]
        if task.get("dependencies"):
            return None, "the sub-task depends on another agent's findings, which a plan-only run does not produce"
        if not isinstance(task.get("description"), str) or not task["description"].strip():
            return None, "the sub-task has no description"
        return task, "one independent sub-task is assigned to this agent"
    except Exception as exc:
        logger.warning("cos_gateway: the sub-tasks could not be read (%s); the whole request is used", type(exc).__name__)
        return None, "the sub-tasks could not be read"


@dataclass
class Prepared:
    """What an endpoint needs after the gateway: the message to ask, the tier, the plan (or None) and why."""

    message: str
    tier: str
    plan: dict[str, Any] | None = None
    sub_task: dict[str, Any] | None = None
    note: str = ""
    plan_kwargs: dict[str, Any] = field(default_factory=dict)  # {"execution_plan": plan} only when there IS a plan, so with the switch off the agent call is what it always was


def _write_degradation_sync(agent_id: str, error_type: str, timed_out: bool, now: datetime) -> None:
    with db.transaction() as conn:
        details = {"agent": agent_id, "error_type": error_type, "timed_out": timed_out, "fallback": "answered without a plan, exactly as with the switch off"}
        conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s)',
                              (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, agent_id, db.json_param(details), db.naive_utc(now)))


async def _record_degradation(agent_id: str, error_type: str, timed_out: bool) -> None:
    """
    ONE AdminAuditLog row for a Chief of Staff failure or timeout: action ``cos_degraded``, so the fallback to the pre-CoS behaviour is itself audited, not just logged to
    stdout. NEVER RAISES and never waits more than AUDIT_TIMEOUT_SECONDS: an unavailable or slow database must never add latency or an error to the degraded path it is
    recording. A no-op when the database is not configured (the request still degrades gracefully; there is simply no row to write).
    """
    if not db.is_configured():
        return
    try:
        await asyncio.wait_for(db.run(_write_degradation_sync, agent_id, error_type, timed_out, datetime.now(timezone.utc)), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.error("cos_gateway: the degradation row for %s could not be written (%s)", agent_id, type(exc).__name__)


async def _ask_chief_of_staff(agent_id: str, query: str, tier: str, history: list[dict[str, Any]], user_id: str, timeout: float | None = None) -> dict[str, Any] | None:
    """The plan-only plan, or None. NEVER RAISES. The Chief of Staff is imported only here, so with the switches off it is never imported.
    ``timeout`` (optional) overrides COS_TIMEOUT_SECONDS for THIS call only (see _limit); None, the default, is what every endpoint but POST /api/cos uses."""
    try:
        from app.orchestration.chief_of_staff import orchestrate_request

        plan = await asyncio.wait_for(asyncio.to_thread(orchestrate_request, query, tier, history, user_id, False), timeout=_limit(timeout))
        if not isinstance(plan, dict):
            raise TypeError("the Chief of Staff returned something that is not a plan")
        return plan
    except Exception as exc:  # includes asyncio.TimeoutError. The message is not logged: it can carry request text.
        timed_out = isinstance(exc, (asyncio.TimeoutError, TimeoutError))
        logger.warning("CoS failed for %s (%s); it answers without a plan", agent_id.upper(), type(exc).__name__)
        print(f"CoS failed for {agent_id.upper()} ({type(exc).__name__}); it answers without a plan", flush=True)
        await _record_degradation(agent_id, type(exc).__name__, timed_out)  # the audit trail, in addition to the log line above: never raises, never slows the fallback
        return None


async def orchestrate(query: str, tier: str, history: list[dict[str, Any]], user_id: str, timeout: float) -> dict[str, Any]:
    """
    A FULL run: ``orchestrate_request(query, tier, history=..., user_id=..., execute=True)``, the call POST /api/boardroom makes (api/boardroom.py ``_orchestrate``): classify, decompose, a Shared Context, the
    specialists in parallel, the synthesis. Used by POST /api/cos when its plan-only plan was a decomposition. Synchronous inside, so it runs in a worker thread under ``timeout`` seconds.
    UNLIKE prepare() IT RAISES (the Chief of Staff's own error, a TypeError for a result that is not a plan, or TimeoutError): the caller decides what a failed run means. LIMIT: a timed-out
    thread cannot be stopped; it finishes in the background and its result is dropped. Nothing is logged here: the query and the answers can carry request data.
    """
    from app.orchestration.chief_of_staff import orchestrate_request  # imported only here, like _ask_chief_of_staff

    run = functools.partial(orchestrate_request, query, tier, history=history, user_id=user_id, execute=True)
    plan = await asyncio.wait_for(asyncio.to_thread(run), timeout=timeout)
    if not isinstance(plan, dict):
        raise TypeError("the Chief of Staff returned something that is not a plan")
    return plan


async def immune_blocked(query: Any, user_tier: Any) -> bool:
    """
    True when the Immune System's prompt-injection screen (chief_of_staff._immune_screen: the strong regex rules, then the Qwen, Claude and Haiku tiers that are switched on) stops ``query``.
    The endpoint then answers 400 (IMMUNE_BLOCK_DETAIL) BEFORE any model call. The screen writes its own ``immune_system_triggered`` audit row, so the endpoint writes none. False when
    ENABLE_IMMUNE_SYSTEM is off (read on every request and checked FIRST, so with it off the Chief of Staff is not imported), when the query is clean, and when the check itself fails (the screen
    FAILS OPEN, exactly as inside a full run). The screen is synchronous (a blocking Haiku call, an audit write), so it runs in a worker thread and never stalls the event loop.
    NEVER RAISES. LIMIT: it reads the query only, not the history or the caller's context.
    """
    try:
        from app.governance import immune_guardrails

        if not immune_guardrails.enabled():
            return False
        from app.orchestration.chief_of_staff import _immune_screen  # imported only here, like _ask_chief_of_staff

        screened = await asyncio.to_thread(_immune_screen, query, effective_tier(user_tier))
        return isinstance(screened, dict) and bool((screened.get("immune") or {}).get("blocked"))
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("cos_gateway: the immune screen could not run (%s); the request goes on", type(exc).__name__)
        return False


async def prepare(agent_id: str, message: str, user_tier: Any, history: list[dict[str, Any]], user_id: str = "unknown", timeout: float | None = None) -> Prepared:
    """
    Everything the endpoint needs before it calls its agent. Switched off, or the Chief of Staff failed: the user's message, the tier, and no plan. Otherwise the plan, annotated with the slice
    when one was taken. NEVER RAISES. ``timeout`` (optional) is the wait for the plan, instead of COS_TIMEOUT_SECONDS: POST /api/cos gives a decomposing tier longer, because the decomposer is a
    Sonnet call that is often slower than the 10 s default. Every other caller leaves it out and is unchanged.
    """
    tier = effective_tier(user_tier)
    prepared = Prepared(message=message, tier=tier)
    try:
        if not enabled(agent_id):
            
            return prepared
        plan = await _ask_chief_of_staff(agent_id, message, tier, history, user_id, timeout)
        if plan is None:
            prepared.note = "the Chief of Staff failed or timed out: no plan"
            return prepared
        task, why = select_slice(plan, agent_id)
        if task is not None:
            plan = {**plan, "endpoint_sub_task": {"sub_task_id": task.get("sub_task_id"), "assigned_agent": agent_id, "constraints": dict(task.get("constraints") or {}),
                                                  "instruction_replaced": True, "original_query_chars": len(message)}}
            prepared.message, prepared.sub_task = task["description"].strip(), task
        prepared.plan, prepared.note = plan, why
        prepared.plan_kwargs = {"execution_plan": plan}
        sliced = task.get("sub_task_id") if task else None
        logger.info("CoS plan for %s: status=%s type=%s mode=%s agents=%s slice=%s", agent_id.upper(), plan.get("status"), plan.get("query_type"), plan.get("execution_mode"),
                    plan.get("selected_agents"), sliced)
        print(f"CoS plan for {agent_id.upper()}: status={plan.get('status')} type={plan.get('query_type')} mode={plan.get('execution_mode')} "
              f"agents={plan.get('selected_agents')} slice={sliced}", flush=True)
    except Exception as exc:  # the gateway must never break an endpoint
        logger.error("cos_gateway: could not prepare %s (%s); the endpoint answers as it did before", agent_id, type(exc).__name__)
        return Prepared(message=message, tier=tier)
    return prepared
