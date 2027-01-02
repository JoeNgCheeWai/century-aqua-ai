"""
POST /api/coo: the AI_COO's internal-only endpoint (Phase 2 of the AI Executive Team).

Never public and never reached from /api/chat or the Gatekeeper. It has its OWN key:
INTERNAL_COO_KEY, sent in the X-Internal-COO-Key header. The CAO key does not open it and
the COO key does not open /api/cao. The key is checked before anything else, so an
unauthenticated caller can never cause a model call, and the endpoint answers 503 (closed)
if INTERNAL_COO_KEY is not configured on the server.

The response has EXACTLY the same shape as POST /api/cao, because the models below are the
CAO's own (imported, not copied), so the two cannot drift apart. That shared shape is what
the future Council Protocol will read:

    response, reply, reasoning_chain, scenarios, pre_consultation_requests,
    constitutional_score, needs_review, audit_id (+ reset_epoch, history_discarded, sources)

Every answer is recorded in AgentAuditLog as agent 'coo' (audit.record_response('coo', ...),
called by app/agents/coo_agent.py).
"""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException

from app.agents.coo_agent import AGENT_ID, get_coo_result
from app.api import cos_gateway
from app.api.cao import CAORecommendationResponse, ExecutiveRequest
from app.api.security import require_actor, require_agent_active, require_coo_key
from app.governance import audit
from app.orchestration import trajectory_run

router = APIRouter()

# Same request and response shapes as the CAO, under COO names for readability and for OpenAPI.
COORequest = ExecutiveRequest  # the CAO's request plus the optional user_tier (default "pro")
COOResponse = CAORecommendationResponse


@router.post("/api/coo", response_model=COOResponse)
async def coo(
    request: COORequest,
    x_internal_coo_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    # The key is checked before anything else, so unauthenticated callers can
    # never trigger a model call.
    require_coo_key(x_internal_coo_key)
    user_id = require_actor(x_user_id, "X-User-Id", required=False)
    # Kill switch: a switched-off COO answers nothing. Before the try below, which would turn this 503 into a 502.
    await require_agent_active("coo")
    # IMMUNE SYSTEM (Doctrine Part 5.2): the prompt-injection screen, before ANY model call and before the try below (a 400 raised inside it would become a 502).
    # A no-op while ENABLE_IMMUNE_SYSTEM is off (cos_gateway.immune_blocked).
    if await cos_gateway.immune_blocked(request.message, request.user_tier):
        raise HTTPException(status_code=400, detail=cos_gateway.IMMUNE_BLOCK_DETAIL)

    try:
        history_dicts = [{"role": m.role, "content": m.content} for m in request.history]

        # Kill switch (Clause 15): if the COO was reset after this caller's history was
        # built, that history is cancelled and must not reach the model.
        epoch = await audit.current_epoch(AGENT_ID)
        history_discarded = False
        if epoch is not None and request.reset_epoch is not None and request.reset_epoch < epoch:
            history_dicts, history_discarded = [], True

        # THE GREAT WIRING: the Chief of Staff's plan-only plan (both ENABLE_CHIEF_OF_STAFF and ENABLE_CHIEF_OF_STAFF_COO on, else nothing is called). Built from the history the COO will
        # really see. A failure or timeout is logged and the COO answers as before. ``plan_kwargs`` is empty with no plan, so the agent call then differs only by the tier.
        prepared = await cos_gateway.prepare(AGENT_ID, request.message, request.user_tier, history_dicts, user_id)
        with trajectory_run.collecting(trajectory_run.wanted(), capture_specialists=True) as run:  # TRAJECTORY EXPORT (default OFF): a collector copies this answer's thinking and usage; with the switch off there is none and this costs one environment read
            result = await get_coo_result(prepared.message, history_dicts, user_id=user_id, model_tier=request.model, user_tier=prepared.tier, **prepared.plan_kwargs)
        trajectory_run.offer_single(AGENT_ID, run, query=prepared.message, history=history_dicts, tier=prepared.tier, user_id=user_id, result=result)  # returns at once; never raises
        return COOResponse(
            response=result.reply,
            reply=result.reply,
            reasoning_chain=result.reasoning_chain,
            scenarios=result.scenarios,
            pre_consultation_requests=result.pre_consultation_requests,
            constitutional_score=result.constitutional_score,
            needs_review=result.needs_review,
            audit_id=result.audit_id,
            reset_epoch=epoch,
            history_discarded=history_discarded,
            sources=result.sources,
            chat_reply=result.chat_reply,
            model=result.model,
            authorization_request=result.authorization_request,
        )
    except Exception as exc:
        # Do not log message content: enterprise queries may be sensitive.
        print(f"ERROR IN AI_COO: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=502, detail=f"AI_COO unavailable: {type(exc).__name__}") from exc
