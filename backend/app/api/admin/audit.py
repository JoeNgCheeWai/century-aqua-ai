"""
GET /api/admin/audit: who changed what (AdminAuditLog), filtered and paged. Read-only. INTERNAL_ADMIN_KEY (see api/admin/common.py).

    actor_id, action, target_type, target_id   exact matches
    start_date, end_date                       a date (whole UTC day) or an ISO datetime, as in /api/audit-logs. WITHOUT a start_date the window is the last
                                               30 days (reported in ``period.defaulted``): ``action`` has no index, so a bare call never scans the table
    limit (1-200, default 50), offset          paging.  summary=true adds counts by action and by actor for the same filters

Returns {items, total, limit, offset, period, summary}. ``details`` only ever holds the keys admin_store.DETAIL_KEYS allows for that action; any other action is
``details: null`` with ``details_redacted: true``. The agents' questions and answers (AgentAuditLog) are NOT here: /api/audit-logs has those.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Header, HTTPException, Query

from app.api.admin import common
from app.api.audit_logs import parse_bound
from app.api.security import require_admin_key
from app.governance import admin_store, db

router = APIRouter()

WHAT = "Admin audit"
DEFAULT_LIMIT, MAX_LIMIT, DEFAULT_DAYS = 50, 200, 30


@router.get("/audit")
async def admin_audit(
    actor_id: str | None = Query(default=None, max_length=100),
    action: str | None = Query(default=None, max_length=64),
    target_type: str | None = Query(default=None, max_length=64),
    target_id: str | None = Query(default=None, max_length=100),
    start_date: str | None = Query(default=None, max_length=40),
    end_date: str | None = Query(default=None, max_length=40),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    summary: bool = Query(default=False),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    actor = common.check_text(actor_id, common.TARGET_ID, "actor_id")
    action_name = common.check_text(action, common.ACTION_NAME, "action")
    kind = common.check_text(target_type, common.ACTION_NAME, "target_type")
    target = common.check_text(target_id, common.TARGET_ID, "target_id")
    start = parse_bound(start_date, "start_date", end=False)
    end = parse_bound(end_date, "end_date", end=True)
    if start is not None and end is not None and start >= end:
        raise HTTPException(status_code=422, detail="start_date must be before end_date.")
    defaulted = start is None
    if defaulted:
        start = common.now_utc() - timedelta(days=DEFAULT_DAYS)
    common.require_database(WHAT)
    try:
        rows, total, grouped = await admin_store.list_admin_audit(
            actor_id=actor, action=action_name, target_type=kind, target_id=target, start=start, end=end, limit=limit, offset=offset, summary=summary)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    items = []
    for row in rows:
        details, redacted = admin_store.present_details(row["action"], row.get("details"))
        items.append({
            "id": row["id"], "actor_id": row["actorId"], "action": row["action"], "target_type": row.get("targetType"), "target_id": row.get("targetId"),
            "details": details, "details_redacted": redacted, "ip_address": row.get("ipAddress"), "timestamp": admin_store.iso_utc(row.get("timestamp")),
        })
    return {
        "items": items, "total": total, "limit": limit, "offset": offset,
        "period": {"start": admin_store.iso_utc(start), "end": admin_store.iso_utc(end), "defaulted": defaulted},
        "summary": grouped,
    }
