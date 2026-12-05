"""
POST /api/orchestrate/consult: run the Tier 4 consultation pipeline (app/agents/consultation.run_consultation) for one question.

    body      {"query": str, "user_tier": str}
    returns   the consultation report as run_consultation built it: {session_id, status, delivery, reason, tier, model_calls, domains, gaps, totals, ...}

A consultation that cannot run (the tier cannot reach it, the question is not strategic, fewer than two domains are reachable) comes back 200 with status "declined" and
ZERO model calls: that is an outcome, not an error. This endpoint adds no logic of its own; the pipeline decides everything, including the tier and kill-switch gates.

Gated by its OWN key, INTERNAL_CONSULT_KEY (header X-Internal-Consult-Key). The key is the first thing the handler checks, before the pipeline is touched, so a caller
without it can never cause a model call: 401 for a missing or wrong key. Fail closed: until the key is set on the server the answer is 503 (the same rule as every other
internal endpoint, see app/api/security.require_internal_key). No other endpoint's key opens this one. (FastAPI validates the body before the handler runs, so a malformed
body is a 422 even without a key, as on the other internal endpoints.) The query and the answers are never logged.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.agents.consultation import run_consultation
from app.api.security import require_internal_key

logger = logging.getLogger(__name__)
router = APIRouter()

CONSULT_KEY_ENV = "INTERNAL_CONSULT_KEY"
CONSULT_KEY_HEADER = "X-Internal-Consult-Key"


class ConsultRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)  # 4000 = council.MAX_QUERY_CHARS, the pipeline's own limit
    user_tier: str = Field(..., min_length=1, max_length=32)


@router.post("/api/orchestrate/consult")
async def consult(request: ConsultRequest, x_internal_consult_key: str | None = Header(default=None)):
    require_internal_key(x_internal_consult_key, CONSULT_KEY_ENV, CONSULT_KEY_HEADER)  # before anything else
    try:
        result = await run_consultation(query=request.query, tier=request.user_tier)
    except ValueError as exc:  # the pipeline's own input check (for example a query of only spaces); never an outcome of a run
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    logger.info("consult: %s (tier %s, %s model call(s))", result.get("status"), result.get("tier"), result.get("model_calls"))
    return result
