"""
The fetcher orchestration's endpoints (Phase 5): a daily trigger and a coverage read.

    POST /api/fetch-orchestration/run       start one fetch cycle (schedule the emptiest domains, then run the waiting requests). 202 {"started": true, ...}
    GET  /api/fetch-orchestration/coverage  how many documents each domain holds against its target, and which are under-served. 200 {...} | 503 when it cannot be counted

Both are gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), the key the kill switch and the memory review queue already use, checked FIRST: 503 until it is set on the
server, 401 for a missing or wrong key. No agent key opens them. They need no X-Admin-Id (a scheduler is not a person); the cycle's own log row names the actor
``fetcher_orchestration``.

POST /run answers at once and the cycle runs in the background (a cycle reads the web and can take a minute; a scheduler should not hold a connection open for it). What
happened is in the AdminAuditLog row (action ``fetch_cycle``) and in GET /coverage. Answers:
    202  {"started": true}                       the cycle was started.
    200  {"started": false, "reason": "..."}     nothing was started and it says why: fetching is switched off (KNOWLEDGE_INGEST), there is no TAVILY_API_KEY, or a cycle is
                                                 already running. A scheduler should treat this as "nothing to do", not as a failure.
The switch is the SAME one that guards the COO's queue (KNOWLEDGE_INGEST), so this endpoint cannot spend embedding money the owner has not allowed. See the orchestrator's
docstring for what a cycle does. The daily call itself is made by .github/workflows/daily-fetch.yml.

The router has no prefix of its own: main.py mounts it as is.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse

from app.api.security import require_admin_key
from app.governance import db
from app.orchestration import coverage_tracker, fetch_orchestrator

logger = logging.getLogger(__name__)
router = APIRouter()

# Strong references to running cycles: asyncio keeps only weak ones, and a collected task would vanish mid-cycle.
_tasks: set[asyncio.Task] = set()


async def _run_in_background() -> None:
    try:
        await fetch_orchestrator.run_fetch_cycle()
    except Exception as exc:  # run_fetch_cycle never raises; this is the last line of defence for a task nobody awaits
        logger.error("fetch orchestration: the background cycle failed (%s)", type(exc).__name__)


@router.post("/api/fetch-orchestration/run")
async def run_cycle(x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    reason = fetch_orchestrator.blocked_reason()
    if reason:
        return JSONResponse(status_code=200, content={"started": False, "reason": reason})
    if fetch_orchestrator.is_running():
        return JSONResponse(status_code=200, content={"started": False, "reason": "a fetch cycle is already running in this process"})
    task = asyncio.create_task(_run_in_background())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return JSONResponse(status_code=202, content={"started": True, "note": "the cycle is running in the background; see the fetch_cycle audit row and GET /api/fetch-orchestration/coverage"})


@router.get("/api/fetch-orchestration/coverage")
async def coverage(x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Coverage unavailable: the governance database is not configured.")
    report = await coverage_tracker.get_coverage()
    if not report.ok:
        raise HTTPException(status_code=503, detail=f"Coverage unavailable: {report.error}.")  # the reason is a fixed phrase from the tracker, never a database error text
    return {**report.as_dict(), "under_served": [d.domain for d in coverage_tracker.under_served(report.domains)]}
