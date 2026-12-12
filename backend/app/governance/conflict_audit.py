"""
The audit trail for cross-agent conflicts (app/orchestration/conflict_detector.py): ONE AdminAuditLog row, action ``epistemic_conflict_detected``, for each run whose report found at
least one conflict.

    audit_id = await log_conflict(report, query, ["cao", "cmo"])       -> the row's id as text, or None

What a row holds (its ``details``): the report's summary, the highest severity, how many conflicts, the agent roles involved, and for each conflict its type, severity, the two roles, an
explanation and the two claims (clipped). It does NOT hold the CEO's question: only its length and a short hash, so a repeat of the same question can be seen without the text being kept
(the question can carry request data). The claims are what specialists said ABOUT the farm; they are kept because "which two statements clashed" is the point of the record.

Like the other audit writes (api/cos_gateway._record_degradation) it NEVER RAISES and never waits longer than AUDIT_TIMEOUT_SECONDS: a slow or missing database must not add latency or an
error to the answer it is recording. With no database configured it is a no-op. It writes only when there are conflicts (a clean run leaves no row: "nothing to report" is not an event).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from app.governance import db
from app.models.conflict import SEVERITIES, ConflictReport

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "chief_of_staff", "epistemic_conflict_detected", "ConflictReport"
AUDIT_TIMEOUT_SECONDS = 3.0  # the same bound cos_gateway and boardroom use for their audit writes
MAX_LOGGED_CONFLICTS = 20
MAX_LOGGED_TEXT = 300


def _short(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_LOGGED_TEXT]


def top_severity(report: ConflictReport) -> str | None:
    """The highest severity among the report's conflicts, or None when there are none."""
    if not report.conflicts:
        return None
    return max((c.severity for c in report.conflicts), key=lambda s: SEVERITIES.index(s) if s in SEVERITIES else -1)


def build_details(report: ConflictReport, query: str, agent_roles: list[str]) -> dict[str, Any]:
    """The JSON for the row's ``details``. Pure: no database, no model."""
    text = query if isinstance(query, str) else ""
    return {
        "summary": _short(report.summary), "status": report.status, "severity": top_severity(report), "conflict_count": len(report.conflicts),
        "agent_roles": [str(r) for r in (agent_roles or report.agent_roles)],
        "query_chars": len(text), "query_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None,
        "conflicts": [{"conflict_type": c.conflict_type, "severity": c.severity, "agents": [c.claim_a.agent_role, c.claim_b.agent_role], "explanation": _short(c.explanation),
                       "claim_a": {"type": c.claim_a.claim_type, "content": _short(c.claim_a.content), "confidence": c.claim_a.confidence},
                       "claim_b": {"type": c.claim_b.claim_type, "content": _short(c.claim_b.content), "confidence": c.claim_b.confidence}}
                      for c in report.conflicts[:MAX_LOGGED_CONFLICTS]],
        "conflicts_omitted": max(0, len(report.conflicts) - MAX_LOGGED_CONFLICTS),
    }


def _write_sync(details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


async def log_conflict(conflict_report: ConflictReport, query: str, agent_roles: list[str]) -> str | None:
    """
    Write the report to AdminAuditLog and return the row id as text (also set on ``conflict_report.audit_id``), or None: no conflicts, no database, a timeout or any database error.
    NEVER RAISES.
    """
    try:
        if not isinstance(conflict_report, ConflictReport) or not conflict_report.has_conflicts or not db.is_configured():
            return None
        details = build_details(conflict_report, query, agent_roles)
        target_id = (details["query_hash"] or "none")
        row_id = await asyncio.wait_for(db.run(_write_sync, details, target_id, datetime.now(timezone.utc)), timeout=AUDIT_TIMEOUT_SECONDS)
        conflict_report.audit_id = row_id
        return row_id
    except Exception as exc:  # includes asyncio.TimeoutError. Only the type: the text can carry request data.
        logger.error("conflict_audit: the conflict row could not be written (%s)", type(exc).__name__)
        return None
