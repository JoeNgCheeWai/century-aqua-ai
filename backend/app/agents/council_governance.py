"""
Governance for the AI Executive Council: a TIER gate and a KILL-SWITCH gate before EVERY stage, and the audit trail, on existing tables only.

WHAT RUNS BEFORE EACH STAGE (gate_stage):
  1. TIER. An agent may act only if the session's tier reaches the agent's registry min_tier (the orchestrator's one tier ladder, not a copy). An
     unknown tier is 'free' and an unknown min_tier is unreachable, so everything fails closed. The default tier is 'internal', which reaches every
     agent: the Council is internal-only (its own key), so a plain session behaves exactly as it did before this gate existed.
  2. KILL SWITCH. The state is RE-READ for every stage (AgentState.killedAt), through llm_executor.killed_among: the same function, so the same
     rule. An unreadable state blocks every agent of the stage (fail closed). A call already in flight is allowed to finish and its output is kept,
     but no LATER stage uses that agent.

AUDIT, no migration and no new column:
  * AdminAuditLog, action ``council_governance``, ONE row per session (record_session): ids, statuses, counts and numbers, NEVER question or answer text.
    Best effort with the memory controller's pattern (2 s timeout, 60 s breaker), and it never raises. Whether the row was written is returned,
    because a consultation memo is not delivered without its row.
  * AgentAuditLog, through audit.record_execution (record_agent_run): one row per consultation model call, the same executionMeta as an executor run
    with the session id as ``orchestration_id``, plus the keys stage and domain. The closed status set (success | failed | blocked_by_kill_switch) holds.

MEMORY: nothing here, and nothing in the Council, reads or writes executive memory. The memory controller stays the only door to it (a test pins that no
council module imports memory_tools, strategy_store or vector_db).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from app.agents import registry
from app.governance import audit, db
from app.orchestration import llm_executor as executor
from app.orchestration.orchestrator_agent import TIER_HIERARCHY, normalize_tier

logger = logging.getLogger(__name__)

DEFAULT_TIER = "internal"
REASON_TIER = "tier"
LOG_ACTION = "council_governance"
LOG_ACTOR = "ai_council"
LOG_TARGET_TYPE = "CouncilSession"
LOG_TIMEOUT_SECONDS = 2.0
LOG_COOLDOWN_SECONDS = 60.0
AGENT_AUDIT_TIMEOUT_SECONDS = 5.0
_log_skip_until = 0.0  # time.monotonic() before which the AdminAuditLog write is skipped; 0 means the breaker is closed


def reset_log_breaker() -> None:
    global _log_skip_until
    _log_skip_until = 0.0


def resolve_tier(tier: Any) -> str:
    """The session's tier. None means the Council's own default (internal); anything unrecognised is 'free' (fail closed)."""
    return DEFAULT_TIER if tier is None else normalize_tier(tier)


def tier_allows(tier: str, agent_id: str) -> bool:
    """True when ``tier`` reaches this agent. Unknown agent or unknown min_tier: no."""
    if not registry.is_known(agent_id):
        return False
    needed = TIER_HIERARCHY.get(registry.spec(agent_id).min_tier, len(TIER_HIERARCHY))
    return TIER_HIERARCHY[normalize_tier(tier)] >= needed


def min_tier_of(agent_id: str) -> str:
    return registry.spec(agent_id).min_tier if registry.is_known(agent_id) else "unknown"


async def read_kill_state(agents: list[str]) -> dict[str, dict]:
    """{agent: {killed_at, reason}} for every agent that must not act. Fail closed. One function so a test can replace the read."""
    return await executor.killed_among(agents)


@dataclass
class StageDecision:
    stage: str
    allowed: list[str]
    blocked: dict[str, str]  # agent -> reason: tier | blocked_by_kill_switch | kill_switch_unreadable


async def gate_stage(stage: str, agents: list[str], *, tier: str, log: list[dict[str, Any]]) -> StageDecision:
    """The tier gate, then a FRESH kill-switch read, for the agents about to act in ``stage``. Records the decision in ``log``. Never raises."""
    agents = list(dict.fromkeys(agents))
    reachable = [a for a in agents if tier_allows(tier, a)]
    blocked: dict[str, str] = {a: REASON_TIER for a in agents if a not in reachable}
    killed = await read_kill_state(reachable) if reachable else {}
    for agent_id, info in killed.items():
        blocked[agent_id] = info.get("reason") or executor.BLOCKED_STATUS
    allowed = [a for a in reachable if a not in killed]
    log.append({"stage": stage, "allowed": list(allowed), "blocked": dict(blocked)})
    return StageDecision(stage, allowed, blocked)


def flat_cost(agent_id: str, calls: int = 1) -> float:
    """The registry's flat price per model call (the repo has no per-token price). 0 for an agent the registry does not know."""
    return round(calls * registry.spec(agent_id).cost_per_query_usd, 6) if registry.is_known(agent_id) else 0.0


def _log_sync(session_id: str, details: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            (LOG_ACTOR, LOG_ACTION, LOG_TARGET_TYPE, str(session_id)[:60], db.json_param(details)),
        )


async def record_session(session_id: str, details: dict[str, Any]) -> bool:
    """One AdminAuditLog row for the session. True only if it was written. NEVER RAISES; the console line is always printed."""
    global _log_skip_until
    print(f"COUNCIL governance: session={session_id} status={details.get('status')} delivery={details.get('delivery')} tier={details.get('tier')}", flush=True)
    if not db.is_configured() or time.monotonic() < _log_skip_until:
        return False
    try:
        await asyncio.wait_for(db.run(_log_sync, session_id, details), timeout=LOG_TIMEOUT_SECONDS)
        return True
    except Exception as exc:
        _log_skip_until = time.monotonic() + LOG_COOLDOWN_SECONDS
        logger.error("council governance: could not write the audit row (%s); skipping it for %.0f s", type(exc).__name__, LOG_COOLDOWN_SECONDS)
        return False


async def record_agent_run(agent_id: str, *, session_id: str, stage: str, domain: str | None, status: str, query: str, response: str,
                           input_tokens: int, output_tokens: int, thinking_tokens: int, tier: str, model: str, error: str | None = None,
                           cache_creation_input_tokens: int = 0, cache_read_input_tokens: int = 0) -> int | None:
    """One AgentAuditLog row for one consultation model call, shaped like an executor run. Returns the audit id, or None. NEVER RAISES."""
    try:
        meta = audit.execution_meta(
            orchestration_id=session_id, status=status, input_tokens=input_tokens, output_tokens=output_tokens, thinking_tokens=thinking_tokens,
            cost_usd=flat_cost(agent_id) if status == "success" or status == "failed" else 0.0, attempts=0 if status == executor.BLOCKED_STATUS else 1,
            error=error, user_tier=tier, query_preview=query[: audit.PREVIEW_CHARS], model=model, attempt_log=[],
            cache_creation_input_tokens=cache_creation_input_tokens, cache_read_input_tokens=cache_read_input_tokens,
        )
        meta["stage"], meta["domain"] = stage, domain
        return await asyncio.wait_for(audit.record_execution(agent_id, "council", query, response, meta), timeout=AGENT_AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:  # includes a timeout: auditing a stage never stops the session
        logger.error("council governance: the audit of %s (%s) failed (%s); the session carries on", agent_id, stage, type(exc).__name__)
        return None



def session_details(result: dict[str, Any]) -> dict[str, Any]:
    """
    The AdminAuditLog ``details`` for one session, from a council result: ids, statuses, counts and numbers ONLY. The question, the positions, the options
    and every model reply are deliberately absent (the full texts live in CouncilSessionLog and CouncilTurnLog, as they always have).
    """
    calls_by_agent: dict[str, int] = {}
    for turn in result.get("turns") or []:
        calls_by_agent[turn["agent_id"]] = calls_by_agent.get(turn["agent_id"], 0) + 1
    details: dict[str, Any] = {
        "session_id": result.get("session_id"),
        "status": result.get("status"),
        "tier": result.get("tier"),
        "requested_agents": list(result.get("requested_agents") or []),
        "seated_agents": list(result.get("participating_agents") or []),
        "gaps": [{"agent_id": g["agent_id"], "stage": g["stage"], "reason": g["reason"]} for g in result.get("governance_gaps") or []],
        "stages_gated": [{"stage": g["stage"], "allowed": g["allowed"], "blocked": sorted(g["blocked"])} for g in result.get("stage_gates") or []],
        "model_calls": result.get("model_calls"),
        "input_tokens": result.get("input_tokens"),
        "output_tokens": result.get("output_tokens"),
        "logged_turns_by_agent": calls_by_agent,
        "flat_cost_usd": round(sum(governance_flat(a, n) for a, n in calls_by_agent.items()), 6),
        "cost_basis": "registry cost_per_query_usd per logged turn (not token pricing)",
        "reason": (result.get("escalation_reason") or "")[:300] or None,
    }
    for key in ("delivery", "gate"):  # set by the consultation memo path; absent for a plain session
        if key in result:
            details[key] = result[key]
    return details


def governance_flat(agent_id: str, calls: int) -> float:
    return flat_cost(agent_id, calls)

