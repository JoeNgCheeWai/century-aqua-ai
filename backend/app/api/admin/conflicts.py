"""
GET /api/admin/conflicts: the cross-agent conflicts the Chief of Staff's conflict detector found (app/orchestration/conflict_detector.py), read from the AdminAuditLog rows that
app/governance/conflict_audit.py writes (action ``epistemic_conflict_detected``).

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), exactly like every other GET /api/admin/* read: checked FIRST, before any parameter is looked at. 503 until the key is set on
the server, 401 for a missing or wrong key. No agent key opens it.

    GET /api/admin/conflicts?limit=20&offset=0&severity=high&agent=cmo&days=7
        {items: [{id, timestamp, severity, summary, conflict_count, agent_roles, conflicts: [...]}], total, limit, offset, severity_note}

``severity_note`` is always present and says: "Severity is approximate, based on LLM extraction confidence." Severity is computed by code from the two claims' stated confidences, which a model
extracts from each answer and which vary from run to run, so the same contradiction can be rated high one time and medium the next. The type of a conflict and which agents clash are steadier.

Filters: ``severity`` (low|medium|high: the row's highest severity), ``agent`` (a role that took part), ``days`` (only the last N days). ``total`` counts every matching row. It only
READS. A database problem is a genuine 503 (app.api.admin.common.unavailable), never an empty list: an empty list would tell the CEO the specialists never disagree, which may not be true.
The rows hold the claims the specialists made, not the CEO's question (only its length and a short hash).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, Query

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import admin_store, db
from app.governance.conflict_audit import AUDIT_ACTION
from app.models.conflict import SEVERITIES

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Conflict log"
MAX_LIMIT = 100
# Said in every response, because it is true and a reader should not have to find it in the code: severity is computed by code from the two claims' STATED CONFIDENCES, and those come from
# a model's extraction of each answer, which varies from run to run (measured: the same contradiction was rated high in 3 of 5 repeats and medium in 2). Treat it as a rough ordering, not a measurement.
SEVERITY_NOTE = "Severity is approximate, based on LLM extraction confidence."
ROLE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
SEVERITY = re.compile("^(" + "|".join(SEVERITIES) + ")$")


def _where(severity: str | None, agent: str | None, days: int | None) -> tuple[str, list[Any]]:
    clauses, params = ['"action" = %s'], [AUDIT_ACTION]
    if severity:
        clauses.append("\"details\"->>'severity' = %s")
        params.append(severity)
    if agent:
        clauses.append("\"details\"->'agent_roles' @> CAST(%s AS jsonb)")  # jsonb containment: the role is one of the listed agent_roles
        params.append(json.dumps([agent]))
    if days:
        clauses.append('"timestamp" >= %s')
        params.append(common.now_utc() - timedelta(days=days))
    return " WHERE " + " AND ".join(clauses), params


def _read_sync(severity: str | None, agent: str | None, days: int | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    where, params = _where(severity, agent, days)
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
    return {
        "id": str(row.get("id")), "timestamp": admin_store.iso_utc(row.get("timestamp")), "severity": details.get("severity"), "summary": details.get("summary"),
        "status": details.get("status"), "conflict_count": details.get("conflict_count"), "agent_roles": details.get("agent_roles") or [],
        "query_chars": details.get("query_chars"), "query_hash": details.get("query_hash"),
        "conflicts": details.get("conflicts") if isinstance(details.get("conflicts"), list) else [],
        "conflicts_omitted": details.get("conflicts_omitted", 0),
    }


@router.get("/conflicts")
async def list_conflicts(x_internal_admin_key: str | None = Header(default=None), limit: int = Query(20, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                         severity: str | None = Query(default=None), agent: str | None = Query(default=None), days: int | None = Query(default=None, ge=1, le=3650)):
    require_admin_key(x_internal_admin_key)  # before anything else
    severity = common.check_text(severity.lower() if severity else severity, SEVERITY, "severity")
    agent = common.check_text(agent.lower() if agent else agent, ROLE, "agent")
    common.require_database(WHAT)
    try:
        rows, total = await db.run(_read_sync, severity, agent, days, limit, offset)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    return {"items": [present(r) for r in rows], "total": total, "limit": limit, "offset": offset, "severity_note": SEVERITY_NOTE}
