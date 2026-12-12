"""
GET /api/admin/prediction-stats: the Predictive Memory Input Layer's (app/agents/prediction_tools.py, app/orchestration/memory_controller.py)
durable forecast tracking (table ``Prediction``, app/governance/prediction_store.py), as one admin read.

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), exactly like every other GET /api/admin/* read (app/api/admin/ingestion.py,
app/api/admin/token_ledger.py): checked FIRST, before any parameter is looked at. 503 until the key is set on the server, 401 for a missing or
wrong key. No agent key opens it.

    GET /api/admin/prediction-stats   {total, open, resolved_correct, resolved_incorrect, expired, accuracy_rate, by_agent}

``accuracy_rate`` is resolved_correct / (resolved_correct + resolved_incorrect), or null with nothing resolved yet (never a divide-by-zero
guess). ``by_agent`` is {agent_role: count of every prediction that agent has ever logged, any status}. A database problem is a genuine 503
(app.api.admin.common.unavailable), never an empty report: an all-zero body would tell the reader nothing has ever been predicted, which may
not be true.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import prediction_store

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Prediction stats"


@router.get("/prediction-stats")
async def prediction_stats(x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    common.require_database(WHAT)
    try:
        return await prediction_store.get_prediction_stats_async()
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
