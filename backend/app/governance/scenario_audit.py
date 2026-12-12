"""
The audit trail for predictive scenario runs (app/orchestration/scenario_modeler.py): ONE AdminAuditLog row, action ``scenario_model_run``, for each run that produced numbers.

    audit_id = await log_scenarios(report, query)       -> the row's id as text, or None

It uses the existing AdminAuditLog table (the same one conflict_audit writes), so it needs NO migration. What a row holds (its ``details``): the status, the one-line summary, who asked
(``source``), the variables, every scenario with its likelihood and ranges and each event's probability, the probability-WEIGHTED outcomes, the assumptions, the tracked predictions it was
shown, the sample count and the seed (so the run can be reproduced from the spec) and the written interpretation. It does NOT hold the CEO's question: only its length and a short hash, so a
repeat of the same question can be seen without the text being kept (the question can carry request data).

Like the other audit writes it NEVER RAISES and never waits longer than AUDIT_TIMEOUT_SECONDS: a slow or missing database must not add latency or an error to the answer it is recording. With no
database configured it is a no-op. It writes only when there are results ("modeled" or "partial"): a run that could not happen leaves no row, because "nothing happened" is not an event.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from app.governance import db
from app.models.scenario import ScenarioReport

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "chief_of_staff", "scenario_model_run", "ScenarioReport"
AUDIT_TIMEOUT_SECONDS = 3.0  # the same bound the conflict audit, cos_gateway and boardroom use for their audit writes


def top_event(report: ScenarioReport) -> dict[str, Any] | None:
    """The weighted outcome with the highest probability, as a small dict, or None when there is none."""
    if not report.weighted:
        return None
    best = max(report.weighted, key=lambda e: e.probability)
    return {"label": best.event.label, "variable": best.event.variable, "operator": best.event.operator, "threshold": best.event.threshold, "probability": best.probability}


def build_details(report: ScenarioReport, query: str) -> dict[str, Any]:
    """The JSON for the row's ``details``. Pure: no database, no model."""
    text = query if isinstance(query, str) else ""
    body = report.as_dict()
    body["related_predictions"] = [{"id": p.get("id"), "metric": p.get("metric"), "agent_role": p.get("agent_role")} for p in report.related_predictions]  # ids only: the claim text stays in its own table
    return {**body, "top_event": top_event(report), "scenario_count": len(report.results), "query_chars": len(text), "query_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None}


def _write_sync(details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


async def log_scenarios(report: ScenarioReport, query: str) -> str | None:
    """
    Write the report to AdminAuditLog and return the row id as text (also set on ``report.audit_id``), or None: no results, no database, a timeout or any database error. NEVER RAISES.
    """
    try:
        if not isinstance(report, ScenarioReport) or not report.has_results or not db.is_configured():
            return None
        details = build_details(report, query)
        row_id = await asyncio.wait_for(db.run(_write_sync, details, details["query_hash"] or "none", datetime.now(timezone.utc)), timeout=AUDIT_TIMEOUT_SECONDS)
        report.audit_id = row_id
        return row_id
    except Exception as exc:  # includes asyncio.TimeoutError. Only the type: the text can carry request data.
        logger.error("scenario_audit: the scenario row could not be written (%s)", type(exc).__name__)
        return None
