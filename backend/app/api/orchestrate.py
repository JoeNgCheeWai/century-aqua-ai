"""
POST /api/orchestrate/execute: plan a query with the Orchestrator, then run the plan on the models.

    body      {"query": str, "user_tier": str}
    returns   the full execution result of app/orchestration/llm_executor.execute_plan, plus the plan itself:
              {plan, response, agents: [{name, status, response, input_tokens, output_tokens, cost_usd, ...}],
               total_input_tokens, total_output_tokens, total_cost_usd, status, ...}

A plan that is refused (the tier cannot reach the agent a strategic question needs) or blocked (Graphify egress) comes back 200 with that
status and ZERO model calls. A plan that is a data donation has no agent to run and likewise makes no model call. If EVERY agent failed the
answer is 502 (the body still carries the result and the tokens that were spent); if only some failed it is 200 with status "partial".

Gated by its OWN key, INTERNAL_ORCHESTRATION_KEY (header X-Internal-Orchestration-Key), failing closed (503) when unset. The key is the first thing
the handler checks, before the plan is made, so an unauthenticated caller can never cause a model call. (FastAPI validates the body before the
handler runs, so a malformed body is a 422 even without a key, as on the other internal endpoints.) No agent key opens it. The query and the
answers are never logged.
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.api.security import require_actor, require_orchestration_key
from app.orchestration import llm_executor
from app.orchestration import orchestrator_agent as oa

logger = logging.getLogger(__name__)
router = APIRouter()


class ExecuteRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    user_tier: str = Field(..., min_length=1, max_length=32)


@router.post("/api/orchestrate/execute")
async def execute(
    request: ExecuteRequest,
    x_internal_orchestration_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    require_orchestration_key(x_internal_orchestration_key)  # before anything else
    actor = require_actor(x_user_id, "X-User-Id", required=False)

    plan = oa.orchestrator.plan_orchestration(request.query, request.user_tier)
    agents = plan["execution_plan"]["agents_in_order"]
    runs_a_model = bool(agents) and plan["status"] not in ("refused", "blocked")
    if runs_a_model and not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="Execution unavailable: ANTHROPIC_API_KEY is not configured.")

    result = await llm_executor.execute_plan(plan, request.query, user_id=actor)
    logger.info("orchestrate: %s for %s (%s, %s agent(s))", result["status"], actor, plan["classification"]["query_type"], len(agents))
    body = {"plan": plan, **result}
    return JSONResponse(status_code=502 if result["status"] == "failed" else 200, content=body)
