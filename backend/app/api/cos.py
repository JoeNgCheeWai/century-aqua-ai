"""
POST /api/cos: the AI_COS's (Chief of Staff) internal-only conversation endpoint (Phase 1: the founder talks to the CoS directly).

    body      {"query": str, "history": [{"role": "user"|"assistant", "content": str}], "context": {...} | null, "model": "haiku"|"sonnet"|"opus" | null}
    200       {response, reply, chat_reply, constitutional_score, needs_review, audit_id, sources, model, executionMeta}
    401/503   a missing or wrong key / INTERNAL_COS_KEY not configured on the server, or set to a placeholder or anything but 64 hex characters (fails closed)
    422       a blank query, or a context object longer than 4000 characters as JSON
    429       more than 30 requests in 60 seconds (rate_limit.cos_limiter), with Retry-After
    502       the CoS could not answer

Never public and never reached from /api/chat or the Gatekeeper. It has its OWN key, INTERNAL_COS_KEY, sent in the X-Internal-Cos-Key header: no other agent's key opens it and
this key opens no other endpoint. The key is checked FIRST, so an unauthenticated caller can never cause a model call.

RATE LIMIT. ``rate_limit.cos_limiter``: a rolling window, one bucket for the endpoint (the key is the platform's own server, as for the founder console). It is taken only AFTER the key,
the body and the kill switch have passed, so a refused request never uses up a slot, and it is GIVEN BACK when the model fails (a 502 is not charged). In memory, per process.

WHAT IT CALLS. ``get_cos_result``: the model tier is chosen by the executor's routing rules (Haiku simple, Sonnet complex) unless ``model`` names one; every answer is recorded in
AgentAuditLog as agent 'cos'. Phase 1 has no document search, no memory and no tools. The kill-switch check runs like the other executives', and 'cos' is in the agent registry
(with no answer function, so it can never be run as a specialist), so the admin kill endpoint can switch it off.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.agents.cos_agent import AGENT_ID, MAX_CONTEXT_CHARS, get_cos_result, render_context
from app.agents.model_tiers import ModelTier
from app.api.security import require_actor, require_agent_active, require_cos_key
from app.governance.rate_limit import cos_limiter

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_QUERY_CHARS = 8000  # the same as the other executives' message limit (and the proxy's)
MAX_HISTORY = 40
RATE_LIMIT_BUCKET = "cos"


class COSMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=8000)


class COSRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_CHARS)
    history: list[COSMessage] = Field(default_factory=list, max_length=MAX_HISTORY)
    context: dict[str, Any] | None = None  # optional background for this question (not verified; audited)
    model: ModelTier | None = None  # a tier, never a model id (app/agents/model_tiers.py maps it from an allow-list)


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

    try:
        history = [{"role": m.role, "content": m.content} for m in request.history]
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
    except Exception as exc:
        cos_limiter.refund(RATE_LIMIT_BUCKET)  # no answer was given, so no slot is charged
        # Do not log message content: the founder's questions may be sensitive.
        logger.error("AI_COS failed: %s", type(exc).__name__)
        print(f"ERROR IN AI_COS: {type(exc).__name__}", flush=True)
        raise HTTPException(status_code=502, detail=f"AI_COS unavailable: {type(exc).__name__}") from exc

