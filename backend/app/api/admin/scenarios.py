"""
GET /api/admin/scenarios: the what-if runs the Predictive Scenario Modeler made (app/orchestration/scenario_modeler.py), read from the AdminAuditLog rows that
app/governance/scenario_audit.py writes (action ``scenario_model_run``).

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), exactly like every other GET /api/admin/* read: checked FIRST, before any parameter is looked at. 503 until the key is set on
the server, 401 for a missing or wrong key. No agent key opens it.

    GET /api/admin/scenarios?limit=20&offset=0&status=modeled&source=chief_of_staff&days=7

Newest first. Each item carries the summary, the probability-weighted outcomes, every scenario with its likelihood and per-scenario probabilities, the assumptions and the seed and sample
count the run used. It does not carry the CEO's question (only its length and a short hash).

A database problem is a genuine 503 (app.api.admin.common.unavailable), never an empty list: an empty body would tell the reader no scenario was ever run, which may not be true.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, Query

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import admin_store, db
from app.governance.scenario_audit import AUDIT_ACTION
from app.models.scenario import REPORT_STATUSES, SOURCES

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Scenario log"
MAX_LIMIT = 100
# Said in every response, because it is true and a reader should not have to find it in the code: every number comes from code, but the ranges, likelihoods and thresholds it was given are a
# model's proposal, not measured farm data, and the sampling error covers the simulation only.
ASSUMPTIONS_NOTE = "Probabilities are computed by code from ranges, likelihoods and thresholds a model proposed (see each run's assumptions); they are estimates, not forecasts."
STATUS = re.compile("^(" + "|".join(REPORT_STATUSES) + ")$")
SOURCE = re.compile("^(" + "|".join(SOURCES) + ")$")


def _where(status: str | None, source: str | None, days: int | None) -> tuple[str, list[Any]]:
    clauses, params = ['"action" = %s'], [AUDIT_ACTION]
    if status:
        clauses.append("\"details\"->>'status' = %s")
        params.append(status)
    if source:
        clauses.append("\"details\"->>'source' = %s")
        params.append(source)
    if days:
        clauses.append('"timestamp" >= %s')
        params.append(common.now_utc() - timedelta(days=days))
    return " WHERE " + " AND ".join(clauses), params


def _read_sync(status: str | None, source: str | None, days: int | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    where, params = _where(status, source, days)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AdminAuditLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(f'SELECT "id","timestamp","details" FROM "AdminAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s OFFSET %s', [*params, limit, offset])
        return db.fetch_all(cur), total


def present(row: dict[str, Any]) -> dict[str, Any]:
    """One AdminAuditLog row as the response item. Tolerates details that arrive as text or with keys missing: an old or odd row is shown with what it has."""
    details = admin_store.parse_json(row.get("details"))
    details = details if isinstance(details, dict) else {}

    def listed(key: str) -> list[Any]:
        return details.get(key) if isinstance(details.get(key), list) else []

    return {
        "id": str(row.get("id")), "timestamp": admin_store.iso_utc(row.get("timestamp")), "status": details.get("status"), "source": details.get("source"), "summary": details.get("summary"),
        "reason": details.get("reason"), "top_event": details.get("top_event"), "scenario_count": details.get("scenario_count"), "samples": details.get("samples"), "seed": details.get("seed"),
        "llm_calls": details.get("llm_calls"), "variables": listed("variables"), "scenarios": listed("scenarios"), "weighted_outcomes": listed("weighted_outcomes"),
        "assumptions": listed("assumptions"), "related_predictions": listed("related_predictions"), "calibration": details.get("calibration"), "analysis": details.get("analysis") or "",
        "query_chars": details.get("query_chars"), "query_hash": details.get("query_hash"),
    }


@router.get("/scenarios")
async def list_scenarios(x_internal_admin_key: str | None = Header(default=None), limit: int = Query(20, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                         status: str | None = Query(default=None), source: str | None = Query(default=None), days: int | None = Query(default=None, ge=1, le=3650)):
    require_admin_key(x_internal_admin_key)  # before anything else
    status = common.check_text(status.lower() if status else status, STATUS, "status")
    source = common.check_text(source.lower() if source else source, SOURCE, "source")
    common.require_database(WHAT)
    try:
        rows, total = await db.run(_read_sync, status, source, days, limit, offset)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    return {"items": [present(r) for r in rows], "total": total, "limit": limit, "offset": offset, "assumptions_note": ASSUMPTIONS_NOTE}
