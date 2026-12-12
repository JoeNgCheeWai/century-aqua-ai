"""
IMMUNE SYSTEM OVERSIGHT, the READ side: what the immune system (immune_guardrails.py) has flagged, summarised for the COO's ``review_immune_flags`` tool (agents/coo_tools.py) and for
GET /api/admin/immune-stats (api/admin/immune.py). One reader for both, so they cannot disagree. READ-ONLY: it issues SELECTs only and is never on a live query's path.

    data = await summarize(days=7, guardrail="agent_output", agent="cao", severity="medium")   -> {total, by_guardrail, by_severity, by_agent, recent, ...}
    data = await recommendations(days=7)                                                       -> {total, recent: [the COO's immune_tuning_recommended rows]}

WHAT THE ROWS HOLD (immune_guardrails.log_event): guardrail (prompt_injection | agent_output | cost_anomaly), outcome, reason, query length and hash (never the question) and, for an
agent_output flag ONLY, the ``agent`` it was about. So ``agent`` filters and the by_agent breakdown can only ever describe output flags: an injection or a cost event has no agent.
SEVERITY is NOT stored. It is an ordering ASSIGNED BY CODE from the guardrail (SEVERITY_OF below), so ``min_severity`` is a filter on guardrail kinds, not a measurement of any one event.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.governance import admin_store, db
from app.governance import immune_guardrails

TRIGGER_ACTION, RECOMMEND_ACTION = immune_guardrails.AUDIT_ACTION, "immune_tuning_recommended"
GUARDRAILS = ("prompt_injection", "agent_output", "cost_anomaly")
SEVERITIES = ("low", "medium", "high")  # rising: SEVERITIES.index(x) compares two
SEVERITY_OF = {"agent_output": "low", "cost_anomaly": "medium", "prompt_injection": "high"}  # a blocked attack > a run stopped for spend > a flag a person should look at (the rules behind it are crude)
SEVERITY_NOTE = "Severity is assigned by code from the guardrail type (prompt_injection high, cost_anomaly medium, agent_output low). It is an ordering, not a measurement of the event."
DEFAULT_DAYS, MAX_DAYS, TOP_N, MAX_REASON_CHARS = 7, 365, 10, 300
ROLE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class FilterError(ValueError):
    """A filter value that is not allowed. The message is plain text for the caller and never holds request data beyond the field's name."""


def _text(value: Any) -> str | None:
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def check_filters(days: Any = None, guardrail: Any = None, agent: Any = None, severity: Any = None) -> tuple[int, str | None, str | None, str | None]:
    """(days, guardrail, agent, severity), validated. days is clamped to 1..MAX_DAYS (default DEFAULT_DAYS); the others must be a known value or are left out. Raises FilterError."""
    if days is None or isinstance(days, bool) or not isinstance(days, int):
        days = DEFAULT_DAYS
    guardrail, agent, severity = _text(guardrail), _text(agent), _text(severity)
    if guardrail is not None and guardrail not in GUARDRAILS:
        raise FilterError(f"guardrail_type must be one of {', '.join(GUARDRAILS)} (or left out).")
    if agent is not None and not ROLE.match(agent):
        raise FilterError("agent_role must be a short role id such as cao, coo, cmo, cso or cto (or left out).")
    if severity is not None and severity not in SEVERITIES:
        raise FilterError(f"min_severity must be one of {', '.join(SEVERITIES)} (or left out).")
    return max(1, min(days, MAX_DAYS)), guardrail, agent, severity


def kinds_for(guardrail: str | None, severity: str | None) -> list[str]:
    """The guardrail kinds a filter selects: the named one (if it meets min_severity), or every kind at or above min_severity. [] when nothing qualifies."""
    chosen = [guardrail] if guardrail else list(GUARDRAILS)
    floor = SEVERITIES.index(severity) if severity else 0
    return [g for g in chosen if SEVERITIES.index(SEVERITY_OF[g]) >= floor]


def _since(days: int) -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)


def _where(action: str, days: int, guardrail: str | None = None, agent: str | None = None, severity: str | None = None) -> tuple[str, list[Any]]:
    clauses, params = ['"action" = %s', '"timestamp" >= %s'], [action, _since(days)]
    if action == TRIGGER_ACTION:
        kinds = kinds_for(guardrail, severity)
        if not kinds:
            clauses.append("FALSE")  # a named guardrail below min_severity: nothing can match
        elif len(kinds) < len(GUARDRAILS):
            clauses.append("\"details\"->>'guardrail' IN (" + ", ".join(["%s"] * len(kinds)) + ")")
            params.extend(kinds)
        if agent:
            clauses.append("\"details\"->>'agent' = %s")
            params.append(agent)
    return " WHERE " + " AND ".join(clauses), params


def present(row: dict[str, Any]) -> dict[str, Any]:
    """One immune_system_triggered row as an item: what was flagged, never the question. Tolerates details that arrive as text or with keys missing."""
    details = admin_store.parse_json(row.get("details"))
    details = details if isinstance(details, dict) else {}
    guardrail = details.get("guardrail")
    return {"id": str(row.get("id")), "timestamp": admin_store.iso_utc(row.get("timestamp")), "guardrail": guardrail, "outcome": details.get("outcome"),
            "severity": SEVERITY_OF.get(guardrail), "agent": details.get("agent"), "checked_by": details.get("checked_by"), "tier": details.get("tier"),
            "reason": " ".join(str(details.get("reason") or "").split())[:MAX_REASON_CHARS], "query_chars": details.get("query_chars"), "query_hash": details.get("query_hash")}


def _summary_sync(days: int, guardrail: str | None, agent: str | None, severity: str | None) -> dict[str, Any]:
    where, params = _where(TRIGGER_ACTION, days, guardrail, agent, severity)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AdminAuditLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(f"SELECT \"details\"->>'guardrail' AS k, COUNT(*) AS n FROM \"AdminAuditLog\"{where} GROUP BY 1 ORDER BY n DESC", params)
        by_guardrail = {str(r["k"]): int(r["n"]) for r in db.fetch_all(cur)}
        cur.execute(f"SELECT \"details\"->>'agent' AS k, COUNT(*) AS n FROM \"AdminAuditLog\"{where} AND \"details\"->>'agent' IS NOT NULL GROUP BY 1 ORDER BY n DESC", params)
        by_agent = {str(r["k"]): int(r["n"]) for r in db.fetch_all(cur)}
        cur.execute(f'SELECT "id","timestamp","details" FROM "AdminAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', [*params, TOP_N])
        return {"total": total, "by_guardrail": by_guardrail, "by_agent": by_agent, "recent": [present(r) for r in db.fetch_all(cur)]}


async def summarize(days: Any = None, guardrail: Any = None, agent: Any = None, severity: Any = None) -> dict[str, Any]:
    """
    The immune system's activity over the last ``days``: {window_days, filters, total, by_guardrail, by_severity, by_agent, recent (the newest TOP_N), severity_note, agent_note}.
    RAISES FilterError for a filter that is not allowed, and the database's own error on a read problem: the callers turn each into their own plain answer, so an outage is never shown as
    "nothing was flagged". Read-only.
    """
    days, guardrail, agent, severity = check_filters(days, guardrail, agent, severity)
    raw = await db.run(_summary_sync, days, guardrail, agent, severity)
    by_severity = {s: sum(n for g, n in raw["by_guardrail"].items() if SEVERITY_OF.get(g) == s) for s in reversed(SEVERITIES)}
    return {"window_days": days, "filters": {"guardrail_type": guardrail, "agent_role": agent, "min_severity": severity}, **raw, "by_severity": by_severity, "severity_note": SEVERITY_NOTE,
            "agent_note": "Only agent_output flags name an agent; a prompt_injection or cost_anomaly event has none, so by_agent and the agent_role filter describe output flags only."}


def _recommendations_sync(days: int, limit: int) -> dict[str, Any]:
    where, params = _where(RECOMMEND_ACTION, days)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AdminAuditLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(f'SELECT "id","timestamp","details" FROM "AdminAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', [*params, limit])
        rows = db.fetch_all(cur)
    items = []
    for row in rows:
        details = admin_store.parse_json(row.get("details"))
        details = details if isinstance(details, dict) else {}
        items.append({"id": str(row.get("id")), "timestamp": admin_store.iso_utc(row.get("timestamp")), "status": details.get("status"), "analysis": str(details.get("analysis") or "")})
    return {"total": total, "recent": items}


async def recommendations(days: Any = None, limit: int = TOP_N) -> dict[str, Any]:
    """The COO's recent tuning recommendations (immune_tuning_recommended rows), newest first: {window_days, total, recent: [{id, timestamp, status, analysis}]}. Read-only; raises on a read problem."""
    days = max(1, min(days if isinstance(days, int) and not isinstance(days, bool) else DEFAULT_DAYS, MAX_DAYS))
    return {"window_days": days, **await db.run(_recommendations_sync, days, max(1, min(int(limit), 50)))}
