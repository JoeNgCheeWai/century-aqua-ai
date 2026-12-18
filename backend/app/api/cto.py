"""
POST /api/cto: the AI_CTO's internal-only endpoint (Phase 3 of the AI Executive Team).

Never public and never reached from /api/chat or the Gatekeeper. It has its OWN key:
INTERNAL_CTO_KEY, sent in the X-Internal-CTO-Key header. The CAO and COO keys do not open it and
the CTO key does not open /api/cao or /api/coo. The key is checked before anything else, so an
unauthenticated caller can never cause a model call, and the endpoint answers 503 (closed) if
INTERNAL_CTO_KEY is not configured on the server.

The response is the CAO's and COO's response PLUS one field, ``authorization_request``. The model
below inherits from the CAO's CAOResponse (imported, not copied), so the shared fields cannot drift
apart. That shared shape is what the future Council Protocol will read:

    response, reply, reasoning_chain, scenarios, pre_consultation_requests,
    constitutional_score, needs_review, audit_id (+ reset_epoch, history_discarded, sources)
    + authorization_request

THE AUTHORIZATION WORKFLOW: this endpoint NEVER executes a change. ``authorization_request`` is a
proposal (action_summary, risk_level, impact, proposed_code_diff / proposed_commands, rollback_plan)
whose ``status`` is always "pending_human_approval" and whose ``executed`` is always false. There is
no approve endpoint in this phase: a human reads the request and acts outside the system.

Every answer is recorded in AgentAuditLog as agent 'cto' (audit.record_response('cto', ...), called by
app/agents/cto_agent.py).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.agents.cto_agent import AGENT_ID, get_cto_result
from app.api.cao import CAORequest, CAOResponse
from app.api.security import require_actor, require_agent_active, require_cto_key
from app.governance import audit

router = APIRouter()
logger = logging.getLogger(__name__)

# Same request shape as the CAO and COO, under a CTO name for readability and for OpenAPI.
CTORequest = CAORequest

# THE CHIEF OF STAFF PILOT. ENABLE_CHIEF_OF_STAFF is the kill switch: OFF unless it is exactly on/true/1/yes (case and spaces ignored), read on EVERY request so flipping it
# in Render takes effect without a restart. Off, the Chief of Staff is not even imported: the CTO answers exactly as before.
COS_ENV_SWITCH = "ENABLE_CHIEF_OF_STAFF"
COS_TIMEOUT_SECONDS = 10.0  # the router's own call is bounded at 8 s; this is the outer bound, past which the request carries on without a plan
# POST /api/cto has no user_tier field, and the CTO is internal-only (its registry gate is "internal"), so the CoS is given the internal tier. A person who can reach this
# endpoint with the CTO key is the platform's own staff. Deliberately a constant, not something a caller can send.
COS_PILOT_TIER = "internal"


def chief_of_staff_enabled() -> bool:
    return os.getenv(COS_ENV_SWITCH, "").strip().lower() in ("on", "true", "1", "yes")


async def _chief_of_staff_plan(query: str, history: list[dict[str, Any]]) -> dict[str, Any] | None:
    """
    The Chief of Staff's execution plan for this request, or None. None means "no constraints": the switch is off, or the CoS failed for ANY reason (an API error, a timeout,
    a bug). NEVER RAISES, so the CoS can never break the CTO. Runs in a worker thread because the router's model call is synchronous. A FAILURE (not the switch being off) also
    writes one AdminAuditLog row (app.api.cos_gateway._record_degradation, action ``cos_degraded``), so the fallback is itself audited, not just logged to stdout.
    """
    if not chief_of_staff_enabled():
        return None
    try:
        from app.orchestration.chief_of_staff import orchestrate_request  # imported only when the switch is on

        plan = await asyncio.wait_for(asyncio.to_thread(orchestrate_request, query, COS_PILOT_TIER, history), timeout=COS_TIMEOUT_SECONDS)
        if not isinstance(plan, dict):
            raise TypeError("the Chief of Staff returned something that is not a plan")
        logger.info("CoS plan: status=%s type=%s source=%s agents=%s rounds=%s", plan.get("status"), plan.get("query_type"), plan.get("classification_source"),
                    plan.get("selected_agents"), (plan.get("constraints") or {}).get("max_tool_rounds"))
        print(f"CoS plan: status={plan.get('status')} type={plan.get('query_type')} source={plan.get('classification_source')} agents={plan.get('selected_agents')}", flush=True)
        return plan
    except Exception as exc:  # includes asyncio.TimeoutError. The message is not logged: it can carry request text.
        from app.api.cos_gateway import _record_degradation  # imported here, like the Chief of Staff itself, only on the failure path

        logger.warning("CoS failed (%s); the CTO answers without constraints", type(exc).__name__)
        print(f"CoS failed ({type(exc).__name__}); the CTO answers without constraints", flush=True)
        await _record_degradation(AGENT_ID, type(exc).__name__, isinstance(exc, (asyncio.TimeoutError, TimeoutError)))  # never raises, never slows the fallback
        return None


RULES_TIER = "consultation"  # the internal tier is above consultation, so it may be shown what consultation may (the memory controller serves rules to enterprise and consultation only)
# The most the request waits for the distilled rules. They come from Postgres (the orchestration layer's PgParamStore, cached for 15 s), and a database that is down must cost the CTO's answer at
# most this long, never the 10 s connect timeout. Past it the CTO answers without them, exactly as it does when there are none.
RULES_TIMEOUT_SECONDS = 2.0


def _fetch_distilled_rules(query: str) -> list[dict[str, Any]]:
    """
    The memory controller's distilled rules for this question: the ones that match its words, else the newest. BLOCKING (the store may read Postgres), so it is only ever run in a worker
    thread, by _with_distilled_rules, and under a timeout.
    """
    from app.orchestration import memory_controller as mc

    controller = mc.get_controller()
    words = set(mc._WORD.findall(query.lower()))
    return controller.rules_for(RULES_TIER, query_words=words) or controller.rules_for(RULES_TIER)


async def _with_distilled_rules(plan: dict[str, Any], query: str) -> dict[str, Any]:
    """
    The plan with the memory controller's distilled rules added under ``distilled_rules``, for the CTO to show the Founder's request as context. Only for a "ready" plan at the internal
    tier. Rules the plan already carries are kept. NEVER RAISES; with no rules (or the controller off or failing) the SAME plan object comes back, so nothing changes.

    The lookup runs in a worker thread and is given RULES_TIMEOUT_SECONDS: a slow or unreachable database must not block the event loop or hold the request. On a timeout or ANY error the
    plan comes back unchanged and one warning says what happened: the exception's TYPE only, never its text (it can carry a connection string or the question). LIMIT: a thread cannot be
    cancelled, so a timed-out lookup keeps waiting on the database in the background until the driver gives up (at most its connect timeout); the store's own cooldown stops the next
    request from starting another while the database is known to be down.
    """
    try:
        if plan.get("status") != "ready" or plan.get("user_tier") != COS_PILOT_TIER or plan.get("distilled_rules"):
            return plan
        gate = plan.get("memory_gate")
        rules = list(gate.get("rules") or []) if isinstance(gate, dict) else []
        if not rules:
            rules = await asyncio.wait_for(asyncio.to_thread(_fetch_distilled_rules, query), timeout=RULES_TIMEOUT_SECONDS)
        return {**plan, "distilled_rules": rules} if rules else plan
    except Exception as exc:  # includes TimeoutError; asyncio.CancelledError is not an Exception, so a cancelled request is still cancelled
        logger.warning("CTO: the distilled rules could not be fetched (%s); the plan stands without them", type(exc).__name__)
        return plan


class PlainSummary(BaseModel):
    """Three short plain-language answers for a non-technical decision-maker. Built by app/agents/plain_summary.py."""

    purpose: str  # what this task is for
    problem: str  # what problem it solves
    risk: str  # what could go wrong and what protects us (never a rating: the risk level is computed in code)


class PlanFile(BaseModel):
    path: str
    content: str  # the COMPLETE new file text
    commit_message: str


class ExecutionPlan(BaseModel):
    """What approving would do (Phase 6.6): open a pull request from this branch. Built and checked by execution_plan.py."""

    branch_name: str  # always under agent/
    files_to_update: list[PlanFile]
    pr_title: str
    pr_body: str = ""


class AuthorizationRequest(BaseModel):
    """A proposed change that waits for a human. Built by app/agents/cto_authorization.py."""

    action_summary: str
    executive_summary: PlainSummary | None = None  # Phase 6.5: plain-language purpose / problem / risk; null on older rows
    risk_level: Literal["low", "medium", "high", "critical"]
    impact: str
    proposed_code_diff: str | None = None  # text for review, never applied by the CTO
    proposed_commands: list[str] = Field(default_factory=list)  # text for review, never run by the CTO
    rollback_plan: str | None = None
    execution_plan: ExecutionPlan | None = None  # Phase 6.6; null unless the agent sent a plan that passed validation
    # Forced by code in cto_authorization.py. The Literal types make the API contract refuse anything else.
    status: Literal["pending_human_approval"] = "pending_human_approval"
    requires_human_approval: Literal[True] = True
    executed: Literal[False] = False


class CTOResponse(CAOResponse):
    authorization_request: AuthorizationRequest | None = None  # null unless a change was requested


@router.post("/api/cto", response_model=CTOResponse)
async def cto(
    request: CTORequest,
    x_internal_cto_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    # The key is checked before anything else, so unauthenticated callers can
    # never trigger a model call.
    require_cto_key(x_internal_cto_key)
    user_id = require_actor(x_user_id, "X-User-Id", required=False)
    # Kill switch: a switched-off CTO answers nothing. Before the try below, so the 503 is not logged or rewritten as a chat failure.
    await require_agent_active("cto")

    try:
        history_dicts = [{"role": m.role, "content": m.content} for m in request.history]

        # Kill switch (Clause 15): if the CTO was reset after this caller's history was built,
        # that history is cancelled and must not reach the model.
        epoch = await audit.current_epoch(AGENT_ID)
        history_discarded = False
        if epoch is not None and request.reset_epoch is not None and request.reset_epoch < epoch:
            history_dicts, history_discarded = [], True

        # THE CHIEF OF STAFF PILOT: its plan (or None) is the CTO's constraints. The plan is built from the history the CTO will really see (after a reset discarded it).
        execution_plan = await _chief_of_staff_plan(request.message, history_dicts)
        # The keyword is passed only when there IS a plan, so with the switch off this call is byte-for-byte what it always was.
        extra: dict[str, Any] = {}
        if execution_plan is not None:
            execution_plan = await _with_distilled_rules(execution_plan, request.message)  # off the event loop and under a 2 s timeout: see RULES_TIMEOUT_SECONDS
            # One whiteboard for THIS request only (nothing else holds it: no other user or run can see it). The CTO reads architectural findings from it and writes to it only
            # because the plan says the caller is on the internal tier. Imported here, with the plan, so the Chief of Staff stays behind its switch.
            from app.orchestration.shared_context import SharedContext

            extra = {"execution_plan": execution_plan, "shared_context": SharedContext(user_id or "cto-user")}
        # The CTO is internal-only (its registry gate is "internal"), so its caller is on the internal tier (Tier 4): the Century Internal RAG query tool. Deliberately the same constant as the CoS pilot.
        result = await get_cto_result(request.message, history_dicts, user_id=user_id, model_tier=request.model, user_tier=COS_PILOT_TIER, **extra)
        return CTOResponse(
            response=result.reply,
            reply=result.reply,
            reasoning_chain=result.reasoning_chain,
            scenarios=result.scenarios,
            pre_consultation_requests=result.pre_consultation_requests,
            authorization_request=result.authorization_request,
            constitutional_score=result.constitutional_score,
            needs_review=result.needs_review,
            audit_id=result.audit_id,
            reset_epoch=epoch,
            history_discarded=history_discarded,
            sources=result.sources,
            chat_reply=result.chat_reply,
            model=result.model,
        )
    except HTTPException as exc:
        # An HTTP error raised inside the chat (a refusal from a dependency). It used to be swallowed into a generic 502 with no reason;
        # now the exact status and detail are logged and the same status goes back, so a 403 is never silent.
        logger.error("CTO chat failed with %s: %s", exc.status_code, exc.detail)
        print(f"ERROR IN AI_CTO: HTTP {exc.status_code}: {exc.detail}", flush=True)
        raise
    except Exception as exc:
        # Do not log message content: enterprise queries may be sensitive. The type, any HTTP status the model API gave (an Anthropic
        # permission error carries 403) and the message are logged, so the reason is in Render's logs instead of only "502".
        upstream = getattr(exc, "status_code", None)
        logger.error("CTO chat failed (%s%s): %s", type(exc).__name__, f", upstream status {upstream}" if upstream else "", exc)
        print(f"ERROR IN AI_CTO: {type(exc).__name__}{f' (upstream status {upstream})' if upstream else ''}: {exc}", flush=True)
        raise HTTPException(status_code=502, detail=f"AI_CTO unavailable: {type(exc).__name__}") from exc
