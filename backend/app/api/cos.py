"""
POST /api/cos: the AI_COS's (Chief of Staff) internal-only conversation endpoint (Phase 1: the founder talks to the CoS directly).

    body      {"query": str, "history": [{"role": "user"|"assistant", "content": str}], "context": {...} | null, "model": "haiku"|"sonnet"|"opus" | null, "user_tier": str | null}
    200       {response, reply, chat_reply, constitutional_score, needs_review, audit_id, sources, model, executionMeta}
    400       the immune system blocked the query (ENABLE_IMMUNE_SYSTEM on: the prompt-injection screen runs before any model call)
    401/503   a missing or wrong key / INTERNAL_COS_KEY not configured on the server, or set to a placeholder or anything but 64 hex characters (fails closed)
    422       a blank query, or a context object longer than 4000 characters as JSON
    429       more than 30 requests in 60 seconds (rate_limit.cos_limiter), with Retry-After
    502       the CoS could not answer (a solo answer failed, or an escalated full run produced no synthesis)

Never public and never reached from /api/chat or the Gatekeeper. It has its OWN key, INTERNAL_COS_KEY, sent in the X-Internal-Cos-Key header: no other agent's key opens it and
this key opens no other endpoint. The key is checked FIRST, so an unauthenticated caller can never cause a model call.

RATE LIMIT. ``rate_limit.cos_limiter``: a rolling window, one bucket for the endpoint (the key is the platform's own server, as for the founder console). It is taken only AFTER the key,
the body and the kill switch have passed, so a refused request never uses up a slot, and it is GIVEN BACK when the model fails (a 502 is not charged). In memory, per process.

WHAT IT CALLS. Normally ``get_cos_result``: the model tier is chosen by the executor's routing rules (Haiku simple, Sonnet complex) unless ``model`` names one; every answer is recorded in
AgentAuditLog as agent 'cos'. Phase 1 has no document search, no memory and no tools. The kill-switch check runs like the other executives', and 'cos' is in the agent registry
(with no answer function, so it can never be run as a specialist), so the admin kill endpoint can switch it off.

THE CHIEF OF STAFF'S ORCHESTRATION (app/api/cos_gateway.py; ships OFF). Only when BOTH ENABLE_CHIEF_OF_STAFF and ENABLE_CHIEF_OF_STAFF_COS are on (read on every request) does this endpoint ask the
Chief of Staff for a PLAN ONLY first (``cos_gateway.prepare``), waiting at most PLAN_TIMEOUT_DECOMPOSING_SECONDS (90) for an ENTERPRISE or CONSULTATION caller, the only tiers that are decomposed, and
PLAN_TIMEOUT_DEFAULT_SECONDS (10) for any other. The caller's tier is the optional body field ``user_tier``; left out it is "pro", so a request that does not state a tier is answered solo.
  * CONSULTATION (Tier 4): such a request is NOT run inline. It is handed to the boardroom (api/boardroom.launch_session) and answered 202 {job_id}: the same pre-launch cost check and COO quality gate as
    POST /api/boardroom, and then the report is the subscriber's: a consultation caller is their own CEO, so there is NO CEO approval step. Enterprise keeps the inline escalation below.
  * The plan is a decomposition (two or more sub-tasks) AND the tier is enterprise or consultation: the request is ESCALATED to a full run, ``orchestrate_request(..., execute=True)``, the call
    POST /api/boardroom makes: the specialists in parallel on a Shared Context, then the synthesis. The synthesis is the answer. It is recorded as ONE AgentAuditLog row for agent 'cos'
    (each specialist records its own too).
  * Anything else, the flags off, no plan (a timeout or an error: logged as a warning) or a plan that is not a decomposition: the CoS answers solo, exactly as before (``get_cos_result``).
  * A full run that FAILS (an error, a timeout, a plan that is not ready, no synthesis text) is a 502 and is not charged to the rate limit. A full run whose own decomposition came back as ONE task
    (the plan-only call and the full run each ask the decomposer, so they can differ) falls back to solo instead: there is nothing to orchestrate.
LIMITS. The plan-only call and the full run each decompose, so an escalated request pays for the decomposition twice. The solo path's model tier is still chosen by cos_agent's keyword classifier.
``model`` is ignored by an escalated run (each specialist uses its own model). The ``internal`` tier is never escalated: it is not a decomposing tier.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agents.chat_reply import strip_boilerplate, vetted_chat_reply
from app.agents.cos_agent import AGENT_ID, DEFAULT_FLAT_COST_USD, MAX_CONTEXT_CHARS, get_cos_result, question_with_context, render_context
from app.agents.model_tiers import ModelTier, tier_model
from app.api import boardroom as boardroom_api
from app.api import cos_gateway
from app.api.security import require_actor, require_agent_active, require_cos_key
from app.governance import audit
from app.governance.rate_limit import cos_limiter
from app.governance.scoring import extract_sources, score_response

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_QUERY_CHARS = 8000  # the same as the other executives' message limit (and the proxy's)
MAX_HISTORY = 40
RATE_LIMIT_BUCKET = "cos"
MAX_TIER_CHARS = 32  # the same bound as the other executives' user_tier

GOVERNED_TIER = "consultation"  # Tier 4: a question from this tier is NEVER answered inline. It is handed to the boardroom (api/boardroom.py), which has the pre-launch cost check and the COO quality gate (a subscriber's report is delivered when the gate passes: no CEO approval)
ESCALATION_TIERS = frozenset({"enterprise", "consultation"})  # the tiers that are decomposed (chief_of_staff.DECOMPOSE_TIERS) and synthesized (synthesizer.SYNTHESIS_TIERS)
MIN_SUB_TASKS = 2  # a plan with fewer is one job: nothing to orchestrate
PLAN_TIMEOUT_DECOMPOSING_SECONDS = 90.0  # the decomposer is a Sonnet call, often slower than the gateway's 10 s default (COS_TIMEOUT_SECONDS, which is not set in render.yaml)
PLAN_TIMEOUT_DEFAULT_SECONDS = 10.0
PLAN_GRACE_SECONDS = cos_gateway.AUDIT_TIMEOUT_SECONDS + 2.0  # the outer bound on prepare(): its own wait plus the degradation audit row it may write
RUN_TIMEOUT_SECONDS = 150.0  # a full run, under the console proxy's 170 s, so the caller gets this endpoint's 502 and not a dropped connection


class OrchestrationFailed(RuntimeError):
    """A full run that produced no usable synthesis. Only its TYPE reaches the caller: the message could carry request data."""


class COSMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=8000)


class COSRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_CHARS)
    history: list[COSMessage] = Field(default_factory=list, max_length=MAX_HISTORY)
    context: dict[str, Any] | None = None  # optional background for this question (not verified; audited)
    model: ModelTier | None = None  # a tier, never a model id (app/agents/model_tiers.py maps it from an allow-list)
    # Optional, like the other executives'. Left out (or blank) it is "pro" (cos_gateway.effective_tier), which is never escalated: the answer is the solo CoS answer, as before. Only "enterprise" and
    # "consultation" can be escalated to a full orchestrated run. It is the CALLER's claim (this endpoint is internal and key-gated); an unrecognised name counts as "free", never higher.
    # It does NOT change what the solo CoS is: get_cos_result is still given the internal tier below, a constant.
    user_tier: str | None = Field(default=None, max_length=MAX_TIER_CHARS)


class COSResponse(BaseModel):
    response: str  # the full answer (the audited text), the human-review line guaranteed
    reply: str  # same text as `response`, the name the other executives' endpoints also carry
    chat_reply: str | None = None  # the conversational form the console shows first (null if it was vetted out)
    constitutional_score: int | None = None  # 1-100, a surface check (app/governance/scoring.py)
    needs_review: bool | None = None
    audit_id: int | None = None  # None if the audit log was unavailable
    sources: list[str] = Field(default_factory=list)
    model: str | None = None
    executionMeta: dict[str, Any] = Field(default_factory=dict)  # how the answer was produced: model, tier, routing, tokens, duration


def _sub_task_count(plan: Any) -> int:
    """How many sub-tasks a plan-only plan holds: 0 for anything that is not a READY plan-only decomposition (a refused plan, a single-agent plan, garbage). Pure; never raises."""
    try:
        if not isinstance(plan, dict) or plan.get("status") != "ready" or plan.get("execution_mode") != "plan_only":
            return 0
        tasks = (plan.get("decomposition") or {}).get("sub_tasks")
        return len(tasks) if isinstance(tasks, list) else 0
    except Exception:
        return 0


def _should_escalate(prepared: cos_gateway.Prepared) -> bool:
    """True when the plan is a decomposition (two or more sub-tasks) AND the caller's tier is one the Chief of Staff decomposes and synthesizes for (enterprise or consultation)."""
    return prepared.tier in ESCALATION_TIERS and _sub_task_count(prepared.plan) >= MIN_SUB_TASKS


async def _plan(asked: str, tier: str, history: list[dict[str, Any]], user_id: str) -> cos_gateway.Prepared:
    """
    The plan-only plan (cos_gateway.prepare), or the no-plan result that means "answer solo". NEVER RAISES. The wait is longer for a decomposing tier (the decomposer is a Sonnet call) and the gateway
    enforces it itself (a timeout there is logged as a warning by the gateway and audited as ``cos_degraded``); the outer wait_for here is the second bound, for a gateway that does not return.
    """
    limit = PLAN_TIMEOUT_DECOMPOSING_SECONDS if tier in ESCALATION_TIERS else PLAN_TIMEOUT_DEFAULT_SECONDS
    try:
        return await asyncio.wait_for(cos_gateway.prepare(AGENT_ID, asked, tier, history, user_id, timeout=limit), timeout=limit + PLAN_GRACE_SECONDS)
    except Exception as exc:  # includes asyncio.TimeoutError: the request is still answered, solo. Only the type is logged: the message can carry request data.
        logger.warning("AI_COS: the Chief of Staff plan could not be made (%s); answering solo", type(exc).__name__)
        return cos_gateway.Prepared(message=asked, tier=tier)


async def _hand_to_boardroom(asked: str, user_id: str) -> JSONResponse:
    """
    Tier 4 GOVERNANCE (Doctrine 11.2): a consultation caller's decomposed question is not run inline. It is queued as a boardroom session (api/boardroom.launch_session: the same capacity limit and the
    pre-launch cost check as POST /api/boardroom), and the COO quality gate follows there. Answers 202 {status, job_id, ...}: there is NO report in this response. The caller polls
    GET /api/boardroom/{job_id} (the boardroom key and the same X-User-Id); the report is theirs as soon as the gate passes (status delivered). No CEO approval. RAISES HTTPException 422 (too long for a boardroom question), 429 or 402.
    """
    if len(asked) > boardroom_api.MAX_QUERY_CHARS:
        raise HTTPException(status_code=422, detail=f"A consultation question may be at most {boardroom_api.MAX_QUERY_CHARS} characters (the boardroom's limit), context included.")
    job = await boardroom_api.launch_session(asked, user_id)
    return JSONResponse(status_code=202, content={"status": job.status, "job_id": job.job_id, "governed_by": "boardroom", "poll": f"/api/boardroom/{job.job_id}",
                                                  "note": "Consultation questions run as a boardroom session: the COO checks the report, and it is yours as soon as it passes. Poll the link for it. This response carries no report."})


async def _orchestrated(query: str, asked: str, tier: str, history: list[dict[str, Any]], user_id: str, started: float, *, context_supplied: bool) -> COSResponse | None:
    """
    ESCALATION: a full orchestrated run (cos_gateway.orchestrate, the call POST /api/boardroom makes) and its synthesis as the answer, recorded as one AgentAuditLog row for agent 'cos'.
    Returns None when the full run's own decomposition was NOT a split (the caller then answers solo). RAISES (OrchestrationFailed, a timeout, the Chief of Staff's own error) when the run
    produced nothing usable: the caller turns that into a 502. A refused plan (for example one the immune system blocked) is a failure here, never a solo answer: solo would bypass that refusal.
    """
    plan = await cos_gateway.orchestrate(asked, tier, history, user_id, RUN_TIMEOUT_SECONDS)
    if plan.get("status") != "ready":
        raise OrchestrationFailed("the plan was not ready")
    parallel = plan.get("parallel_execution")
    if plan.get("execution_mode") != "parallel" or not isinstance(parallel, dict):
        logger.info("AI_COS: the full run was not decomposed (mode %s); answering solo", plan.get("execution_mode"))
        return None
    text = plan.get("final_response")
    if not isinstance(text, str) or not text.strip():
        raise OrchestrationFailed("no specialist produced an answer")

    synthesis = plan.get("synthesis") if isinstance(plan.get("synthesis"), dict) else {}
    synth_tier = synthesis.get("model") if synthesis.get("model") in ("haiku", "sonnet", "opus") else None
    model_id = tier_model(synth_tier) if synth_tier else None
    score = score_response(text)  # the synthesis already ends with the human-review line (the synthesizer guarantees it)
    sources = extract_sources(text, [])
    meta = audit.execution_meta(
        orchestration_id=parallel.get("orchestration_run_id"), status="success", input_tokens=0, output_tokens=0, cost_usd=DEFAULT_FLAT_COST_USD, attempts=1, error=None, user_tier=tier,
        query_preview=query[: audit.PREVIEW_CHARS], model=model_id,
    )  # tokens are 0 on purpose: the specialists record their own rows (audit=True in the executor), and the synthesizer's call is not metered. cost_usd is the repo's flat per-call price, not a measurement.
    meta.update(
        agent=AGENT_ID, mode="orchestrated", model_tier=synth_tier, routed_by="chief_of_staff", query_type=plan.get("query_type"), context_supplied=context_supplied, history_messages=len(history),
        duration_ms=int((time.monotonic() - started) * 1000),
        orchestration={"selected_agents": list(plan.get("selected_agents") or [])[:8], "sub_task_count": parallel.get("sub_task_count"), "completed_count": parallel.get("completed_count"),
                       "parallel_status": parallel.get("status"), "synthesis_status": synthesis.get("status"), "synthesis_llm_calls": synthesis.get("llm_calls"),
                       "contributing_agents": list(synthesis.get("contributing_agents") or [])[:8], "gaps": list(synthesis.get("gaps") or [])[:8]},
    )  # ids, statuses and counts, plus the 50-character query preview every audit row carries (the solo path stores the same): never the whole question or an answer
    audit_id, _ = await audit.record_response(AGENT_ID, user_id or "unknown", asked, text, sources, score=score, execution_meta=meta)
    return COSResponse(
        response=text, reply=text, chat_reply=vetted_chat_reply(strip_boilerplate(text) or text), constitutional_score=score.score, needs_review=score.needs_review,
        audit_id=audit_id, sources=sources, model=model_id, executionMeta=meta,
    )


@router.post("/api/cos", response_model=COSResponse)
async def cos(
    request: COSRequest,
    x_internal_cos_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    require_cos_key(x_internal_cos_key)  # before anything else, so an unauthenticated caller can never trigger a model call
    user_id = require_actor(x_user_id, "X-User-Id", required=False)
    query = request.query.strip()
    if not query:
        raise HTTPException(status_code=422, detail="query must not be blank.")
    if len(render_context(request.context)) > MAX_CONTEXT_CHARS:
        raise HTTPException(status_code=422, detail=f"context is too large (at most {MAX_CONTEXT_CHARS} characters as JSON).")
    # Kill switch: a switched-off CoS answers nothing. Before the try below, which would turn this 503 into a 502.
    await require_agent_active(AGENT_ID)
    wait = cos_limiter.acquire(RATE_LIMIT_BUCKET)
    if wait > 0:
        retry = max(1, int(wait + 0.999))
        raise HTTPException(status_code=429, detail=f"Rate limit exceeded: at most {cos_limiter.max_calls} requests per {int(cos_limiter.window)} seconds. Retry in {retry}s.",
                            headers={"Retry-After": str(retry)})
    # The slot taken above is NOT given back for a blocked request: refunding it would let a probing caller test the screen without limit.
    # IMMUNE SYSTEM (Doctrine Part 5.2): the prompt-injection screen, before ANY model call and before the try below (a 400 raised inside it would become a 502).
    # A no-op while ENABLE_IMMUNE_SYSTEM is off (cos_gateway.immune_blocked).
    if await cos_gateway.immune_blocked(query, request.user_tier):
        raise HTTPException(status_code=400, detail=cos_gateway.IMMUNE_BLOCK_DETAIL)

    started = time.monotonic()
    try:
        history = [{"role": m.role, "content": m.content} for m in request.history]
        context_text = render_context(request.context)
        asked = question_with_context(query, context_text)
        # THE CHIEF OF STAFF'S ORCHESTRATION (both ENABLE_CHIEF_OF_STAFF and ENABLE_CHIEF_OF_STAFF_COS on, else nothing is called): a plan-only plan first. A failure or a timeout is logged as a warning and
        # the CoS answers solo, as before. The plan is made from the question as the CoS will be asked it (with the caller's context block, when there is one) and the whole history sent.
        prepared = await _plan(asked, cos_gateway.effective_tier(request.user_tier), history, user_id)
        if _should_escalate(prepared):
            if prepared.tier == GOVERNED_TIER:  # Tier 4: governed like POST /api/boardroom, never answered inline
                return await _hand_to_boardroom(asked, user_id)
            orchestrated = await _orchestrated(query, asked, prepared.tier, history, user_id, started, context_supplied=bool(context_text))
            if orchestrated is not None:
                return orchestrated
        # The CoS is the founder's own advisor behind INTERNAL_COS_KEY, so its caller is on the internal tier (Tier 4): the Century Internal RAG query tool. A constant, never from the request.
        result = await get_cos_result(query, history, request.context, audit=True, user_id=user_id, model_tier=request.model, user_tier="internal")
        return COSResponse(
            response=result.reply,
            reply=result.reply,
            chat_reply=result.chat_reply,
            constitutional_score=result.constitutional_score,
            needs_review=result.needs_review,
            audit_id=result.audit_id,
            sources=result.sources,
            model=result.model,
            executionMeta=result.execution_meta,
        )
    except HTTPException:  # the boardroom's own refusals (402 over budget, 429 busy) and the 422 above reach the caller as they are, not as a 502
        cos_limiter.refund(RATE_LIMIT_BUCKET)  # nothing ran, so no slot is charged
        raise
    except Exception as exc:
        cos_limiter.refund(RATE_LIMIT_BUCKET)  # no answer was given, so no slot is charged
        # Do not log message content: the founder's questions may be sensitive.
        logger.error("AI_COS failed: %s", type(exc).__name__)
        print(f"ERROR IN AI_COS: {type(exc).__name__}", flush=True)
        raise HTTPException(status_code=502, detail=f"AI_COS unavailable: {type(exc).__name__}") from exc

