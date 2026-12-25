"""
DeepAqua Studio, the audit trail (Doctrine Law 1): one AdminAuditLog row per step, written the way api/boardroom.py writes its own.

Actions: studio_cost_estimate (a launch attempt, allowed or refused), studio_outline, studio_chapter, studio_assets, studio_assembly, report_generated, report_failed.
Details carry ids, numbers and statuses, never the question or a word of the report (the question appears only as a length and a short hash).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.governance import db

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_TARGET, AUDIT_TIMEOUT_SECONDS = "ai_studio", "StudioReport", 3.0
COST_ESTIMATE, OUTLINE, CHAPTER, ASSETS, ASSEMBLY, GENERATED, FAILED = ("studio_cost_estimate", "studio_outline", "studio_chapter", "studio_assets", "studio_assembly", "report_generated", "report_failed")
ACTIONS = (COST_ESTIMATE, OUTLINE, CHAPTER, ASSETS, ASSEMBLY, GENERATED, FAILED)


def _insert_sync(action: str, report_id: str, details: dict[str, Any]) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING id',
                    (AUDIT_ACTOR, action, AUDIT_TARGET, report_id[:60], db.json_param(details)))
        return int(cur.fetchone()[0])


async def record(action: str, report_id: str, details: dict[str, Any]) -> int | None:
    """One AdminAuditLog row. The id, or None when there is no database or the write failed. NEVER RAISES and never waits more than AUDIT_TIMEOUT_SECONDS."""
    if not db.is_configured():
        logger.warning("studio: no database, so the %s row for %s was not written", action, report_id)
        return None
    try:
        return await asyncio.wait_for(db.run(_insert_sync, action, report_id, {"report_id": report_id, **details}), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.error("studio: the %s row for %s could not be written (%s)", action, report_id, type(exc).__name__)
        return None
