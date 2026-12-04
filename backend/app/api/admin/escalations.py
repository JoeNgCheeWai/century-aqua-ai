"""
GET /api/admin/escalations: everything waiting for the CEO, in one feed. Read-only. INTERNAL_ADMIN_KEY (see api/admin/common.py).

    kind        all (default) | notification | authorization | council | donation
    risk_level  low | medium | high | critical     agent_id   one agent (a Council session or a donation has no agent, so it is left out when this is set)
    limit (1-100, default 20), offset

Four sources, each read with ONE bounded query and merged newest first, tagged by ``kind``:
  notification   an open CeoNotification (a CRITICAL decision the COO escalated)
  authorization  an AgentAuditLog row with an authorization request still Pending. One that already has an open notification is not listed twice, but it is still in
                 counts_by_kind
  council        a Council session that ended ESCALATED_TO_CEO or NEEDS_CEO_INPUT and has no decision yet
  donation       a NegativeDonationStaging row with status pending_escalation

``decide_via`` only says which existing route decides it: this endpoint never decides anything. NO question, answer, memo or donor id is returned: a title is the
notification's title or the request's action summary, cut to 200 characters with secrets masked, and a Council session or donation has none. A database problem is a
503, never an empty feed. Returns {items, total, counts_by_kind, unread_notifications, limit, offset}.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from app.agents.execution_plan import redact_secrets
from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import admin_store

router = APIRouter()

WHAT = "Escalations"
KINDS = ("all", *admin_store.ESCALATION_KINDS)
MAX_LIMIT, DEFAULT_LIMIT, TITLE_CHARS = 100, 20, 200


def _title(value: Any) -> str | None:
    return redact_secrets(" ".join(value.split()))[:TITLE_CHARS] if isinstance(value, str) and value.strip() else None


def _decide_via(audit_id: Any) -> str | None:
    return f"POST /api/authorization/{int(audit_id)}/approve" if isinstance(audit_id, int) and not isinstance(audit_id, bool) else None


def _item(kind: str, row: dict[str, Any]) -> dict[str, Any]:
    if kind == "notification":
        return {"kind": kind, "id": f"ceo_notification:{row['id']}", "ref": {"notification_id": row["id"], "audit_id": row.get("auditId")},
                "agent_id": row.get("agentId"), "title": _title(row.get("title")), "risk_level": row.get("riskLevel"), "status": row["status"],
                "created_at": admin_store.iso_utc(row.get("createdAt")), "decide_via": _decide_via(row.get("auditId"))}
    if kind == "authorization":
        return {"kind": kind, "id": f"audit:{row['id']}", "ref": {"audit_id": row["id"]}, "agent_id": row["agentId"], "title": _title(row.get("title")),
                "risk_level": row.get("risk_level"), "status": "Pending", "created_at": admin_store.iso_utc(row.get("timestamp")),
                "decide_via": _decide_via(row["id"])}
    if kind == "council":
        return {"kind": kind, "id": f"council:{row['id']}", "ref": {"session_id": str(row["id"])}, "agent_id": None, "title": None, "risk_level": None,
                "status": row["status"], "created_at": admin_store.iso_utc(row.get("created")), "decide_via": None}
    return {"kind": kind, "id": f"donation:{row['signature']}", "ref": {"signature": row["signature"]}, "agent_id": None, "title": None,
            "risk_level": row.get("riskLevel"), "status": row["status"], "created_at": admin_store.iso_utc(row.get("createdAt")),
            "decide_via": f"PATCH /api/donations/negative/{row['signature']}/approve"}


@router.get("/escalations")
async def escalations(
    kind: str = Query(default="all", max_length=14),
    risk_level: str | None = Query(default=None, max_length=8),
    agent_id: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    if kind not in KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of {list(KINDS)}.")
    if risk_level is not None and risk_level not in common.RISK_LEVELS:
        raise HTTPException(status_code=422, detail=f"risk_level must be one of {list(common.RISK_LEVELS)}.")
    if agent_id is not None and not common.db.valid_agent_id(agent_id):
        raise HTTPException(status_code=422, detail="agent_id is not a valid agent id.")
    kinds = list(admin_store.ESCALATION_KINDS) if kind == "all" else [kind]
    common.require_database(WHAT)
    try:
        found = await admin_store.list_escalations(kinds=kinds, risk_level=risk_level, agent_id=agent_id, cap=offset + limit)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    merged = [(source, row) for source, rows in found["rows"].items() for row in rows]
    items = [_item(source, row) for source, row in merged]
    items.sort(key=lambda item: (item["created_at"] or "", item["id"]), reverse=True)
    return {
        "items": items[offset:offset + limit],
        "total": sum(found["listed"][name] for name in kinds),
        "counts_by_kind": found["counts"],
        "unread_notifications": found["unread"],
        "limit": limit, "offset": offset,
    }
