"""
DEEPAQUA STUDIO (Track 2A): the endpoints.

    POST /api/studio/generate-report            {query, boardroom_session_id, report_type?, user_tier, user_id}  ->  202 {report_id, status: "queued", estimated_cost_usd}
    GET  /api/studio/reports/{report_id}        the report's status, its chapters, and (once it ends) download links, the cost and what is missing
    GET  /api/studio/reports/{report_id}/download/{docx|pdf}    the file

WHAT IT DOES. A multi-pass generator (app/studio): outline, then one model call per chapter, then charts and tables, then a branded Word and PDF. The report is written FROM a boardroom report: the one the
caller names in boardroom_session_id. See app/studio/common.py for the switches and the honest limits.

WHO MAY CALL. Gated by INTERNAL_STUDIO_KEY (the platform's own server holds it; user_tier and user_id are THAT server's claims, as for the boardroom). Tier: ``consultation`` or ``internal`` only (403).
A report is readable and downloadable only by the user it was made for (X-User-Id), else 404. Off by default: with ENABLE_DEEPAQUA_STUDIO off every route answers 503 and nothing runs.

THE APPROVAL MODEL (the founder's directive). The studio adds NO approval step: no staff gate, no CEO gate. The user is their own CEO and judges the report. Two honest consequences, stated here so no one
is surprised: (1) the studio reads ONLY a boardroom report that the boardroom's own process has already released: status "delivered" (a subscriber's, once the COO gate passed) or "approved" (an internal
report, once the CEO released it). It does not read a draft, because that would route around the boardroom's gate. A boardroom WITHOUT the 1.22 fix never produces "delivered", so there only an approved report
can be used. (2) Nothing checks the chapters' facts: the prompts forbid invented figures and the
report carries an AI-generated notice, but a person has not reviewed it.

COST (Law 3). Before anything runs the report is ESTIMATED (app/studio/cost.py) and refused with 402 when the estimate is over STUDIO_MAX_COST (default $5.00); the run then stops writing chapters when the
ledger says the budget is spent. Every attempt writes a studio_cost_estimate audit row. The estimate is a planning figure, not an invoice.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api import boardroom, cos_gateway
from app.api.security import require_actor, require_studio_key
from app.studio import audit, common, cost, pipeline, report_delivery, report_storage, report_types
from app.studio import registry

router = APIRouter()
logger = logging.getLogger(__name__)

ALLOWED_TIERS = ("consultation", "internal")
RELEASED_STATUSES = ("approved", "delivered")  # the boardroom job states in which final_report exists: "delivered" (a subscriber's report, once the COO gate passed) and "approved" (an internal report, once the CEO released it). Plain strings on purpose: boardroom.DELIVERED belongs to the Track 1 fix, which may merge after this
MAX_ACTIVE_REPORTS = 2  # queued + running at once: each is up to ~15 model calls
MAX_QUERY_CHARS = 4000
SESSION_ID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_tasks: set[asyncio.Task] = set()  # a strong reference to every running report: the loop keeps only a weak one


class StudioRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_CHARS)
    boardroom_session_id: str = Field(..., pattern=SESSION_ID_PATTERN)
    report_type: str | None = Field(default=None, max_length=32)
    user_tier: str = Field(..., min_length=1, max_length=32)
    user_id: str = Field(..., pattern=r"^[A-Za-z0-9_.:@+\-]{1,100}$")


def _gate() -> None:
    """The master switch: off, the studio does not exist (503) and nothing else in app/studio runs."""
    if not common.studio_enabled():
        raise HTTPException(status_code=503, detail="DeepAqua Studio is not enabled.")


def boardroom_report_for(session_id: str, user_id: str) -> str:
    """
    The text of the boardroom report this user may build from: the boardroom job's FINAL report, which exists only once the boardroom's own process has released it. 404 when there is no such job or it
    belongs to someone else (the two look the same); 409 when it is not released yet or failed. NEVER the draft.
    """
    job = boardroom.boardroom_jobs.get(session_id)
    if job is None or job.user_id != user_id:
        raise HTTPException(status_code=404, detail="No such boardroom session for this user.")
    if job.status not in RELEASED_STATUSES or not (job.final_report or "").strip():
        raise HTTPException(status_code=409, detail=f"The boardroom session is {job.status}; a report can be built only from a session whose report has been released.")
    return job.final_report


def _owned(report_id: str, user_id: str) -> report_storage.ReportJob:
    job = registry.get_job(report_storage.ReportStore(), report_id) if common.valid_report_id(report_id) else None
    if job is None or job.user_id != user_id:  # another user's report looks exactly like one that does not exist
        raise HTTPException(status_code=404, detail="No such report.")
    return job


def _start(job: report_storage.ReportJob, source: str) -> None:
    registry.register(job)
    task = asyncio.create_task(pipeline.run_report(job, source))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@router.post("/api/studio/generate-report", status_code=202)
async def generate_report(request: StudioRequest, x_internal_studio_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Queue one report and answer AT ONCE with {report_id, status: "queued", estimated_cost_usd}. The report is built in the background; poll GET /api/studio/reports/{report_id}."""
    _gate()
    require_studio_key(x_internal_studio_key)  # before anything else that costs: no key, no report, no model call
    tier = request.user_tier.strip().lower()
    if tier not in ALLOWED_TIERS:
        raise HTTPException(status_code=403, detail="DeepAqua Studio is available to the consultation tier only.")
    report_type = (request.report_type or "").strip().lower() or common.default_report_type()
    if report_type not in common.REPORT_TYPES:
        raise HTTPException(status_code=422, detail=f"report_type must be one of: {', '.join(common.REPORT_TYPES)}.")
    query = request.query.strip()
    if not query:
        raise HTTPException(status_code=422, detail="query must not be blank.")
    # IMMUNE SYSTEM (Doctrine Part 5.2): the question goes into every prompt, so it is screened BEFORE a report is queued. A no-op while ENABLE_IMMUNE_SYSTEM is off.
    if await cos_gateway.immune_blocked(query, tier):
        raise HTTPException(status_code=400, detail=cos_gateway.IMMUNE_BLOCK_DETAIL)
    if registry.active_count() >= MAX_ACTIVE_REPORTS:
        raise HTTPException(status_code=429, detail="DeepAqua Studio is busy with other reports. Try again shortly.", headers={"Retry-After": "60"})
    source = boardroom_report_for(request.boardroom_session_id, request.user_id)
    report_id = common.new_report_id()
    estimate, budget = cost.estimate_report_cost(report_type, len(source)), common.max_cost_usd()
    allowed = estimate["estimated_cost_usd"] <= budget
    await audit.record(audit.COST_ESTIMATE, report_id, {"decision": "allowed" if allowed else "refused", "budget_usd": budget, "estimated_usd": estimate["estimated_cost_usd"], "report_type": report_type,
                                                        "chapters": estimate["chapters"], "model_calls": estimate["model_calls"], "tier": tier, "user_id": request.user_id,
                                                        "boardroom_session_id": request.boardroom_session_id, "query_chars": len(query), "query_hash": common.digest(query), "basis": estimate["basis"]})
    if not allowed:
        raise HTTPException(status_code=402, detail={"message": f"This report is estimated at ${estimate['estimated_cost_usd']:.2f}, over the ${budget:.2f} budget for one report. No model call was made.",
                                                     "estimated_cost_usd": estimate["estimated_cost_usd"], "budget_usd": budget, "estimate": estimate})
    job = report_storage.ReportJob(report_id=report_id, user_id=request.user_id, user_tier=tier, report_type=report_type, query=query, boardroom_session_id=request.boardroom_session_id,
                                   created_at=common.now(), estimate=estimate)
    _start(job, source)
    return {"report_id": report_id, "status": report_storage.QUEUED, "estimated_cost_usd": estimate["estimated_cost_usd"], "report_type": report_type, "poll": f"/api/studio/reports/{report_id}"}


@router.get("/api/studio/reports/{report_id}")
async def report_status(report_id: str, x_internal_studio_key: str | None = Header(default=None), x_user_id: str | None = Header(default=None)) -> dict[str, Any]:
    """The report's status. Owner only (the studio key plus X-User-Id)."""
    _gate()
    require_studio_key(x_internal_studio_key)
    owner = require_actor(x_user_id, "X-User-Id", required=True)
    return report_delivery.view(_owned(report_id, owner))


@router.get("/api/studio/reports/{report_id}/download/{fmt}")
async def download_report(report_id: str, fmt: str, x_internal_studio_key: str | None = Header(default=None), x_user_id: str | None = Header(default=None)) -> FileResponse:
    """The finished file (docx or pdf). Owner only. 409 while the report is still being built or failed; 404 for a format that was not produced."""
    _gate()
    require_studio_key(x_internal_studio_key)
    owner = require_actor(x_user_id, "X-User-Id", required=True)
    job = _owned(report_id, owner)
    if job.status not in (report_storage.COMPLETED, report_storage.PARTIAL):
        raise HTTPException(status_code=409, detail=f"The report is {job.status}; there is nothing to download.")
    if fmt not in report_delivery.FORMATS or fmt not in job.files:
        raise HTTPException(status_code=404, detail="That format was not produced for this report.")
    relative, media_type = report_delivery.FORMATS[fmt]
    try:
        path = report_storage.ReportStore().path(report_id, relative)
    except ValueError:
        raise HTTPException(status_code=404, detail="That file is not available.") from None
    if not path.is_file():  # a restart or a redeploy can remove the files of a finished report
        raise HTTPException(status_code=410, detail="The file is no longer available (the server's storage is temporary). Generate the report again.")
    return FileResponse(path, media_type=media_type, filename=f"{report_storage.slugify(job.title or 'report')}.{fmt}")
