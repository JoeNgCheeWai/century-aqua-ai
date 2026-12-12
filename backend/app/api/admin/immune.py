"""
GET /api/admin/immune-stats: what the immune system (app/governance/immune_guardrails.py) has blocked or flagged, read from the AdminAuditLog rows it writes (action
``immune_system_triggered``), through the SAME reader the COO's review_immune_flags tool uses (app/governance/immune_review.py), so the two cannot disagree.

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), exactly like every other GET /api/admin/* read: checked FIRST, before any parameter is looked at. 503 until the key is set on the
server, 401 for a missing or wrong key. No agent key opens it.

    GET /api/admin/immune-stats?days=7&guardrail=agent_output&agent=cao&min_severity=medium

    {window_days, filters, total, by_guardrail, by_severity, by_agent, recent (the newest 10), recommendations {total, recent}, severity_note, agent_note}

``recommendations`` are the COO's immune_tuning_recommended notes (status pending_ceo_approval: they change nothing until a person acts). The CEO's question is never in a row (only its length and a
short hash). A database problem is a genuine 503 (app.api.admin.common.unavailable), never an all-zero body: that would read as "nothing was flagged", which may not be true.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Query

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import immune_review

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Immune stats"


@router.get("/immune-stats")
async def immune_stats(x_internal_admin_key: str | None = Header(default=None), days: int = Query(immune_review.DEFAULT_DAYS, ge=1, le=immune_review.MAX_DAYS),
                       guardrail: str | None = Query(default=None), agent: str | None = Query(default=None), min_severity: str | None = Query(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    try:
        immune_review.check_filters(days, guardrail, agent, min_severity)  # a bad filter is a 422 before the database is touched
    except immune_review.FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    common.require_database(WHAT)
    try:
        data = await immune_review.summarize(days, guardrail, agent, min_severity)
        data["recommendations"] = await immune_review.recommendations(days)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    return data
