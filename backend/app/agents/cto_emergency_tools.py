"""
THE EMERGENCY TRIAGE TOOL: emergency_fetch(data_type, time_range_hours, filters, max_results) -> dict (the CTO only; see SPEC). Step 1 of 3 of the Emergency Response Team artery.

WHY. During an incident the CTO has to see what the system is doing but must not get a database connection, SQL or a file reader. This tool is the narrow door: four fixed data types, each answered
by fixed, parameterised reads through the governance layer, summarised by code into a small readable dictionary.

THE FOUR DATA TYPES (anything else is refused; nothing is guessed):
  agent_audit    recent AgentAuditLog rows (who answered, the human decision, execution status, risk level). Filters: agent, action (Pending | Approved | Rejected | Modified)
  token_metrics  tokens and flat-priced cost by agent (admin_store.usage_summary, the reader behind GET /api/admin/token-ledger). Filter: agent
  error_logs     executions that FAILED (severity error) or were BLOCKED by the kill switch (severity warning), from AgentAuditLog.executionMeta. Filters: agent, severity
  system_health  the kill switch, each agent's runs and failures in the window, what the immune system blocked. No filters

WHAT COMES BACK. Never a raw row, never the text of a question or an answer (the audit tables hold both). Each item is a small dict of facts (ids, agent, time, status, an error CODE), plus a ``summary``
computed over the WHOLE window (exact even when the item list is cut) and ``returned`` / ``total_matching`` / ``truncated``. Anything key-shaped is redacted.

BOUNDS. time_range_hours 1..168 (default 2), max_results 1..200 (default 50): out of range is clamped and ``notes`` says so. Filter keys are allow-listed per data type and their values are checked
against fixed sets. Every value reaches SQL as a PARAMETER. One fetch has FETCH_TIMEOUT_SECONDS. At most MAX_PER_ANSWER calls per CTO answer.

THE AUDIT TRAIL. EVERY call writes ONE AdminAuditLog row, action ``cto_emergency_fetch`` (actor ai_cto): data_type, filters, window, limit, time of request, outcome (ok | refused | error), counts. A REFUSED
call is logged too. The tool FAILS CLOSED: if the row cannot be written the data is withheld ("no audit, no data"). It is written after the fetch so it can say what happened; the fetch has a timeout.

NEVER RAISES. Read only (the one write is the audit row). LIMITS: Render's stdout logs are not stored anywhere this tool can read, so ``error_logs`` shows recorded execution failures, not every
exception (an answer that raised before it was recorded is not in it). Token figures cover rows whose executionMeta carries token fields (orchestrated runs, council calls) at the registry's flat price per call.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.agents import execution_plan as plan_rules
from app.agents import registry
from app.governance import admin_store, db, immune_review, kill_switch

logger = logging.getLogger(__name__)

TOOL_NAME = "emergency_fetch"
DATA_TYPES = ("error_logs", "token_metrics", "agent_audit", "system_health")
ALLOWED_FILTERS: dict[str, tuple[str, ...]] = {"agent_audit": ("agent", "action"), "token_metrics": ("agent",), "error_logs": ("agent", "severity"), "system_health": ()}
SEVERITIES = ("error", "warning")  # error = an execution that failed; warning = one the kill switch blocked
SEVERITY_STATUS = {"error": "failed", "warning": "blocked_by_kill_switch"}
HUMAN_ACTIONS = ("Pending", "Approved", "Rejected", "Modified")
DEFAULT_HOURS, MAX_HOURS = 2, 168
DEFAULT_MAX_RESULTS, MAX_RESULTS_CEILING = 50, 200
MAX_PER_ANSWER = 3  # calls in ONE CTO answer: a model cannot sweep the audit tables in a loop
FETCH_TIMEOUT_SECONDS, AUDIT_TIMEOUT_SECONDS = 20.0, 5.0
MAX_GROUPS = 20  # distinct values listed in a summary breakdown
MAX_ERROR_CHARS = 120
AUDIT_ACTION, AUDIT_ACTOR, AUDIT_TARGET = "cto_emergency_fetch", "ai_cto", "EmergencyFetch"

SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Use this tool ONLY during incident diagnosis, to fetch bounded, curated system data: recent execution failures, token spend, what the agents did, and the system's health. "
        "Do NOT use it for routine code edits, plans, or any question that needs no live data. It only reads. It never returns raw database rows, the text of a question or an answer, or a secret, "
        "and it cannot run SQL or read files. Every call is recorded in the audit log (cto_emergency_fetch), and a call is capped (time_range_hours up to 168, max_results up to 200, at most "
        f"{MAX_PER_ANSWER} calls per answer). Start with system_health, then narrow down with filters. If a result says a source is empty or unavailable, say so plainly: never guess what the data would have been."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "data_type": {"type": "string", "enum": list(DATA_TYPES),
                          "description": "error_logs: failed or kill-switch-blocked executions. token_metrics: token and cost totals by agent. agent_audit: recent agent answers and human decisions. system_health: kill switch, per-agent activity and immune-system blocks."},
            "time_range_hours": {"type": "integer", "description": f"How far back to look, in hours (1 to {MAX_HOURS}, default {DEFAULT_HOURS})."},
            "filters": {"type": "object", "properties": {"agent": {"type": "string"}, "action": {"type": "string"}, "severity": {"type": "string"}},
                        "description": "Optional. agent (cao, coo, cto, cmo, cso, cos, dr_aqua) for agent_audit, token_metrics and error_logs; action (Pending, Approved, Rejected, Modified) for agent_audit; "
                                       "severity (error, warning) for error_logs. system_health takes no filters."},
            "max_results": {"type": "integer", "description": f"The most items to return (1 to {MAX_RESULTS_CEILING}, default {DEFAULT_MAX_RESULTS}). The summary always covers the whole window."},
        },
        "required": ["data_type"],
    },
}


class RequestError(ValueError):
    """A request the tool refuses. The message is plain text for the model and never holds more of the request than a clipped name."""


@dataclass(frozen=True)
class EmergencyRequest:
    """A VALIDATED request: only values the tool accepts, already clamped. ``notes`` says what was adjusted."""

    data_type: str
    hours: int
    max_results: int
    filters: dict[str, str] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


def _clip(value: Any, limit: int = 40) -> str:
    """A short, key-free string for a refusal message or an audit row: what the model sent is never echoed (or stored) whole, and a key-shaped value is masked FIRST, then clipped."""
    return plan_rules.redact_secrets(str(value))[:limit]


def _whole_number(value: Any, name: str, default: int) -> int:
    """A whole number from an int or a string of digits; ``default`` for None. Raises RequestError for anything else (a bool, a float, 'soon')."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise RequestError(f"{name} must be a whole number (got {_clip(value)!r}).")
    text = str(value).strip()
    if not text.lstrip("-").isdigit():
        raise RequestError(f"{name} must be a whole number (got {_clip(value)!r}).")
    return int(text)


def _agent_ids() -> set[str]:
    return {*registry.AGENTS, *registry.PUBLIC_AGENTS}


def _check_filter(key: str, raw: Any) -> str:
    """The cleaned value of one filter, or RequestError. Values are checked against fixed sets, so only a known value can ever reach SQL (and then only as a parameter)."""
    if not isinstance(raw, str) or not raw.strip():
        raise RequestError(f"filter {_clip(key)!r} must be a non-empty string.")
    value = raw.strip()
    if key == "agent":
        if value.lower() not in _agent_ids():
            raise RequestError(f"filter agent must be one of {', '.join(sorted(_agent_ids()))} (got {_clip(value)!r}).")
        return value.lower()
    if key == "action":
        if value.capitalize() not in HUMAN_ACTIONS:
            raise RequestError(f"filter action must be one of {', '.join(HUMAN_ACTIONS)} (got {_clip(value)!r}).")
        return value.capitalize()
    if value.lower() not in SEVERITIES:  # key == "severity"
        raise RequestError(f"filter severity must be one of {', '.join(SEVERITIES)} (got {_clip(value)!r}).")
    return value.lower()


def validate(data_type: Any, time_range_hours: Any = DEFAULT_HOURS, filters: Any = None, max_results: Any = DEFAULT_MAX_RESULTS) -> EmergencyRequest:
    """
    The request, validated and clamped. Raises RequestError with a plain message. Pure. data_type must be EXACTLY one of DATA_TYPES (no case folding, no guessing: a misspelling is a refusal that lists
    the four). A filter key not allowed for the data type is refused, not ignored, so a model that thinks a filter works is told it does not.
    """
    if not isinstance(data_type, str) or data_type not in DATA_TYPES:
        raise RequestError(f"data_type must be exactly one of: {', '.join(DATA_TYPES)} (got {_clip(data_type)!r}).")
    notes: list[str] = []
    hours = _whole_number(time_range_hours, "time_range_hours", DEFAULT_HOURS)
    if not 1 <= hours <= MAX_HOURS:
        notes.append(f"time_range_hours {hours} was outside 1 to {MAX_HOURS}, so it was set to {max(1, min(hours, MAX_HOURS))}")
        hours = max(1, min(hours, MAX_HOURS))
    limit = _whole_number(max_results, "max_results", DEFAULT_MAX_RESULTS)
    if not 1 <= limit <= MAX_RESULTS_CEILING:
        notes.append(f"max_results {limit} was outside 1 to {MAX_RESULTS_CEILING}, so it was set to {max(1, min(limit, MAX_RESULTS_CEILING))}")
        limit = max(1, min(limit, MAX_RESULTS_CEILING))
    if filters is not None and not isinstance(filters, dict):
        raise RequestError("filters must be an object such as {\"agent\": \"coo\"}.")
    clean: dict[str, str] = {}
    for key, raw in (filters or {}).items():
        if raw is None:
            continue
        if not isinstance(key, str) or key not in ALLOWED_FILTERS[data_type]:
            raise RequestError(f"filter {_clip(key)!r} is not allowed for {data_type}. Allowed filters: {', '.join(ALLOWED_FILTERS[data_type]) or 'none (it takes no filters)'}.")
        clean[key] = _check_filter(key, raw)
    return EmergencyRequest(data_type, hours, limit, clean, tuple(notes))


# ------------------------------------------------------------------------------------------------ the readers
# Each reader returns {"summary", "items", "total_matching", "source", "notes"?}. Fixed SQL text; every value is a PARAMETER; no question or answer text is ever selected.
_EXEC_META = '"executionMeta" IS NOT NULL AND jsonb_typeof("executionMeta") = \'object\''


def _num(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _text(value: Any) -> str | None:
    """A short, key-free string from a stored value (None stays None). Only a code or a name ever goes through here."""
    return None if value is None else plan_rules.redact_secrets(" ".join(str(value).split()))[:MAX_ERROR_CHARS]


def _counts(cur: Any, base: str, where: str, params: list[Any], column: str, extra: str = "") -> dict[str, int]:
    """{value: count} of ``column`` over the whole window (the summary is exact even when the item list is cut), top MAX_GROUPS."""
    cur.execute(f'SELECT {column} AS k, COUNT(*) AS n FROM "{base}"{where}{extra} GROUP BY 1 ORDER BY n DESC, k LIMIT {MAX_GROUPS}', params)
    return {_text(r["k"]): _num(r["n"]) for r in db.fetch_all(cur) if r["k"] is not None}  # the KEYS are stored values too (an error code): masked like every item field


def _audit_sync(req: EmergencyRequest, start: datetime, end: datetime) -> dict[str, Any]:
    clauses, params = ['"timestamp" >= %s', '"timestamp" < %s'], [start, end]
    if "agent" in req.filters:
        clauses.append('"agentId" = %s')
        params.append(req.filters["agent"])
    if "action" in req.filters:
        clauses.append('"humanAction" = CAST(%s AS "HumanAction")')
        params.append(req.filters["action"])
    where = " WHERE " + " AND ".join(clauses)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AgentAuditLog"{where}', params)
        total = _num(cur.fetchone()[0])
        cur.execute('SELECT "id","agentId","timestamp","humanAction","constitutionalScore","executionMeta"->>\'status\' AS exec_status,"authorizationRequest"->>\'risk_level\' AS risk_level, '
                    '("authorizationRequest" IS NOT NULL AND jsonb_typeof("authorizationRequest") = \'object\') AS has_request '
                    f'FROM "AgentAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', [*params, req.max_results])
        rows = db.fetch_all(cur)
        summary = {"by_agent": _counts(cur, "AgentAuditLog", where, params, '"agentId"'), "by_human_decision": _counts(cur, "AgentAuditLog", where, params, 'CAST("humanAction" AS text)'),
                   "by_execution_status": _counts(cur, "AgentAuditLog", where, params, '"executionMeta"->>\'status\'')}
    items = [{"audit_id": _num(r["id"]), "agent": r["agentId"], "at": admin_store.iso_utc(r["timestamp"]), "human_decision": str(r["humanAction"]), "constitutional_score": _num(r["constitutionalScore"]),
              "execution_status": r["exec_status"], "has_authorization_request": bool(r["has_request"]), "risk_level": _text(r["risk_level"])} for r in rows]
    return {"summary": {"total_entries": total, **summary}, "items": items, "total_matching": total, "source": "AgentAuditLog (ids, agents, decisions and statuses only: never a question or an answer)"}


def _errors_sync(req: EmergencyRequest, start: datetime, end: datetime) -> dict[str, Any]:
    severity = req.filters.get("severity")
    statuses = [SEVERITY_STATUS[severity]] if severity else list(SEVERITY_STATUS.values())
    clauses, params = ['"timestamp" >= %s', '"timestamp" < %s', _EXEC_META, '"executionMeta"->>\'status\' IN (' + ", ".join(["%s"] * len(statuses)) + ")"], [start, end, *statuses]
    if "agent" in req.filters:
        clauses.append('"agentId" = %s')
        params.append(req.filters["agent"])
    where = " WHERE " + " AND ".join(clauses)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AgentAuditLog"{where}', params)
        total = _num(cur.fetchone()[0])
        cur.execute('SELECT "id","agentId","timestamp","executionMeta"->>\'status\' AS st,"executionMeta"->>\'error\' AS err,"executionMeta"->>\'model\' AS model,'
                    '"executionMeta"->>\'attempts\' AS attempts,"executionMeta"->>\'orchestration_id\' AS orch '
                    f'FROM "AgentAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', [*params, req.max_results])
        rows = db.fetch_all(cur)
        by_status = _counts(cur, "AgentAuditLog", where, params, '"executionMeta"->>\'status\'')
        summary = {"by_agent": _counts(cur, "AgentAuditLog", where, params, '"agentId"'), "by_error_code": _counts(cur, "AgentAuditLog", where, params, '"executionMeta"->>\'error\'')}
    by_severity = {sev: by_status.get(status, 0) for sev, status in SEVERITY_STATUS.items() if status in by_status}
    items = [{"audit_id": _num(r["id"]), "agent": r["agentId"], "at": admin_store.iso_utc(r["timestamp"]), "severity": next((s for s, v in SEVERITY_STATUS.items() if v == r["st"]), "unknown"),
              "status": r["st"], "error_code": _text(r["err"]), "model": _text(r["model"]), "attempts": _num(r["attempts"]), "orchestration_id": _text(r["orch"])} for r in rows]
    return {"summary": {"total_errors": total, "by_severity": by_severity, **summary}, "items": items, "total_matching": total,
            "source": "AgentAuditLog.executionMeta (recorded execution failures and kill-switch blocks; not every exception: stdout logs are not stored here)"}


async def _tokens(req: EmergencyRequest, start: datetime, end: datetime) -> dict[str, Any]:
    """Tokens and flat-priced cost by agent, through admin_store.usage_summary (the reader behind GET /api/admin/token-ledger). No payouts: that is a different ledger."""
    totals, groups, _ = await admin_store.usage_summary(start=start, end=end, agent_id=req.filters.get("agent"), group_by="agent", include_payouts=False)
    rows = [{"agent": g["k"], "runs": _num(g["runs"]), "api_calls": _num(g["api_calls"]), "input_tokens": _num(g["input_tokens"]), "output_tokens": _num(g["output_tokens"]),
             "thinking_tokens": _num(g["thinking_tokens"]), "cost_usd": round(float(g["cost_usd"] or 0), 4), "failed": _num(g["failed"]), "blocked": _num(g["blocked"])} for g in groups]
    summary = {"runs": _num(totals["runs"]), "api_calls": _num(totals["api_calls"]), "input_tokens": _num(totals["input_tokens"]), "output_tokens": _num(totals["output_tokens"]),
               "thinking_tokens": _num(totals["thinking_tokens"]), "cost_usd": round(float(totals["cost_usd"] or 0), 4), "failed": _num(totals["failed"]), "blocked": _num(totals["blocked"]),
               "cache_read_input_tokens": _num(totals["cache_read_input_tokens"])}
    out = {"summary": summary, "items": rows[: req.max_results], "total_matching": len(rows),
           "source": "AgentAuditLog.executionMeta (orchestrated runs and council calls; cost is the registry's flat price per call, not token pricing)"}
    if not summary["runs"]:
        out["notes"] = ["No token usage was recorded in this window. A direct executive answer records no token counts, so quiet here does not mean nothing ran: check agent_audit."]
    return out


async def _health(req: EmergencyRequest, start: datetime, end: datetime) -> dict[str, Any]:
    """The kill switch, each agent's activity in the window, and the immune system's blocks. A part that cannot be read says so; it is never shown as healthy."""
    ids = sorted(registry.AGENTS)
    notes: list[str] = ["'runs', 'failed' and 'blocked' count ORCHESTRATED executions only (rows with executionMeta). A direct executive answer is not counted, so 0 runs does not mean the agent was idle: "
                        "use agent_audit to see its answers."]
    try:
        killed = await kill_switch.killed_agents(ids)
        kill_state: Any = {"readable": True, "killed": sorted(killed), "killed_detail": {a: {"killed_at": v.get("killed_at"), "killed_by": _text(v.get("killed_by"))} for a, v in killed.items()}}
    except kill_switch.KillSwitchUnavailable:
        killed, kill_state = {}, {"readable": False, "killed": None}
        notes.append("The kill switch state could not be read: do NOT assume any agent is running.")
    states, activity = await admin_store.agent_health(ids, start)
    agents = {a: {"state": ("killed" if a in killed else "running") if kill_state["readable"] else "unknown", "runs": _num((activity.get(a) or {}).get("runs")),
                  "failed": _num((activity.get(a) or {}).get("failed")), "blocked": _num((activity.get(a) or {}).get("blocked")),
                  "pending_authorizations": _num((activity.get(a) or {}).get("pending_authorizations")), "last_activity_at": admin_store.iso_utc((activity.get(a) or {}).get("last_activity")),
                  "constitutional_violations": _num((states.get(a) or {}).get("constitutionalViolations"))} for a in ids}
    try:
        flags = await immune_review.summarize(days=max(1, -(-req.hours // 24)))
        immune: Any = {"readable": True, "total_flags_last_days": flags["total"], "window_days": flags["window_days"], "by_guardrail": flags["by_guardrail"],
                       "note": "The immune window is whole days, so it can be wider than the hours asked for."}
    except Exception as exc:
        immune = {"readable": False, "error_code": type(exc).__name__}
        notes.append("The immune system's flags could not be read.")
    attention = [a for a, v in agents.items() if v["state"] != "running" or v["failed"] or v["blocked"]]
    summary = {"agents_total": len(ids), "agents_needing_attention": attention, "total_runs": sum(v["runs"] for v in agents.values()), "total_failed": sum(v["failed"] for v in agents.values()),
               "kill_switch": kill_state, "immune_system": immune}
    return {"summary": summary, "items": [{"agent": a, **v} for a, v in agents.items()][: req.max_results], "total_matching": len(agents),
            "source": "AgentState + AgentAuditLog (activity needs executionMeta, so direct executive answers are not counted as runs) + the kill switch + the immune system's audit rows",
            "notes": notes}


_READERS = {"agent_audit": lambda r, s, e: db.run(_audit_sync, r, s, e), "error_logs": lambda r, s, e: db.run(_errors_sync, r, s, e), "token_metrics": _tokens, "system_health": _health}


# ------------------------------------------------------------------------------------------------ the audit trail
def _loggable(filters: Any) -> Any:
    """The filters as the audit row records them: what was ASKED (clipped), so a refused request is as visible as an accepted one. Never raises."""
    if isinstance(filters, dict):
        return {_clip(k): _clip(v) for k, v in list(filters.items())[:10]}
    return None if filters is None else _clip(filters)


def _write_audit_sync(details: dict[str, Any], data_type: str) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING "id"',
                    (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, _clip(data_type, 60), db.json_param(details)))
        return int(db.fetch_all(cur)[0]["id"])


async def _audit(details: dict[str, Any], data_type: str) -> int | None:
    """Write the cto_emergency_fetch row. Returns its id, or None when it could not be written (no database, a timeout, any error). NEVER RAISES; only the error TYPE is logged."""
    try:
        if not db.is_configured():
            return None
        return await asyncio.wait_for(db.run(_write_audit_sync, details, data_type), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:  # includes asyncio.TimeoutError
        logger.error("cto_emergency_tools: the audit row could not be written (%s)", type(exc).__name__)
        return None


def _details(data_type: Any, filters: Any, hours: Any, limit: Any, requested_at: datetime, outcome: str, **extra: Any) -> dict[str, Any]:
    return {"data_type": _clip(data_type), "filters": _loggable(filters), "time_range_hours": hours if isinstance(hours, int) and not isinstance(hours, bool) else _clip(hours),
            "max_results": limit if isinstance(limit, int) and not isinstance(limit, bool) else _clip(limit), "requested_at": requested_at.isoformat(timespec="seconds"), "outcome": outcome, **extra}


def _failure(data_type: Any, message: str, audit_id: int | None, *, error: str) -> dict[str, Any]:
    """A refusal or a failure in the tool's own shape: ok False, no data, WHY, and the audit id (None says plainly that nothing was recorded)."""
    return {"ok": False, "data_type": data_type if data_type in DATA_TYPES else None, "error": error, "message": message, "audit_id": audit_id, "items": [], "summary": {}}


# ------------------------------------------------------------------------------------------------ the tool
async def emergency_fetch(data_type: str, time_range_hours: int = DEFAULT_HOURS, filters: Optional[dict] = None, max_results: int = DEFAULT_MAX_RESULTS, *, now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's emergency_fetch tool. RETURNS {ok, data_type, generated_at, window, filters, max_results, returned, total_matching, truncated, summary, items, source, notes, audit_id} on success, or
    {ok: False, error: invalid_request | unavailable | audit_unavailable | limit_reached, message, audit_id, items: [], summary: {}} when the request is refused or the data cannot be had. NEVER RAISES.

    ORDER: validate (a bad request is refused, and logged), fetch one data type within FETCH_TIMEOUT_SECONDS, write the audit row, and only THEN hand the data over: if the row cannot be written the data
    is WITHHELD (error ``audit_unavailable``). So no data ever leaves without a record. ``now`` is the clock, for tests.
    """
    requested_at = now or datetime.now(timezone.utc)
    try:
        try:
            req = validate(data_type, time_range_hours, filters, max_results)
        except RequestError as exc:
            audit_id = await _audit(_details(data_type, filters, time_range_hours, max_results, requested_at, "refused", reason=str(exc)[:300]), _clip(data_type))
            return _failure(data_type, str(exc), audit_id, error="invalid_request")
        if not db.is_configured():
            return _failure(req.data_type, "The governance database is not configured, so nothing was fetched and nothing could be audited (no audit, no data).", None, error="unavailable")
        end = requested_at.astimezone(timezone.utc).replace(tzinfo=None)
        start = end - timedelta(hours=req.hours)
        try:
            data = await asyncio.wait_for(_READERS[req.data_type](req, start, end), timeout=FETCH_TIMEOUT_SECONDS)
        except Exception as exc:  # includes asyncio.TimeoutError and any database error: only the TYPE is kept
            code = type(exc).__name__
            logger.error("cto_emergency_tools: the %s fetch failed (%s)", req.data_type, code)
            audit_id = await _audit(_details(req.data_type, req.filters, req.hours, req.max_results, requested_at, "error", error_code=code), req.data_type)
            return _failure(req.data_type, f"The {req.data_type} data could not be read just now ({code}). Say so plainly, and do not guess what it would have shown.", audit_id, error="unavailable")
        items = list(data.get("items") or [])
        total = int(data.get("total_matching") or len(items))
        returned = min(len(items), req.max_results)
        audit_id = await _audit(_details(req.data_type, req.filters, req.hours, req.max_results, requested_at, "ok", returned=returned, total_matching=total, notes=list(req.notes)), req.data_type)
        if audit_id is None:
            return _failure(req.data_type, "The audit row could not be written, so the data is withheld (no audit, no data). Try again in a moment, and tell the CEO the audit log is unavailable.", None, error="audit_unavailable")
        return {"ok": True, "data_type": req.data_type, "generated_at": requested_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "window": {"hours": req.hours, "start": admin_store.iso_utc(start), "end": admin_store.iso_utc(end)}, "filters": dict(req.filters), "max_results": req.max_results,
                "returned": returned, "total_matching": total, "truncated": total > returned, "summary": data.get("summary") or {}, "items": items[:returned], "source": data.get("source"),
                "notes": [*req.notes, *(data.get("notes") or [])], "audit_id": audit_id}
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_emergency_tools: unexpected failure (%s)", type(exc).__name__)
        return _failure(data_type, f"The emergency fetch failed unexpectedly ({type(exc).__name__}). Nothing was returned.", None, error="unavailable")


async def refuse_over_limit(args: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The answer to a call past MAX_PER_ANSWER. It fetches nothing, but it IS audited (every call is): the row says the per-answer limit refused it. NEVER RAISES."""
    args = args if isinstance(args, dict) else {}
    audit_id = await _audit(_details(args.get("data_type"), args.get("filters"), args.get("time_range_hours"), args.get("max_results"), now or datetime.now(timezone.utc), "refused",
                                     reason=f"per-answer limit of {MAX_PER_ANSWER} calls reached"), _clip(args.get("data_type")))
    return _failure(args.get("data_type"), f"Emergency fetch limit reached ({MAX_PER_ANSWER} per answer). Work with what you already have and say what is still unknown.", audit_id, error="limit_reached")


def fetch_args(args: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments for emergency_fetch from what the model sent (only the four known keys; anything else the model adds is dropped). Pure; bad values are left for validate to refuse."""
    args = args if isinstance(args, dict) else {}
    return {"data_type": args.get("data_type"), "time_range_hours": args.get("time_range_hours", DEFAULT_HOURS), "filters": args.get("filters"), "max_results": args.get("max_results", DEFAULT_MAX_RESULTS)}


def result_text(result: dict[str, Any]) -> str:
    """The tool result as the text the model is given: the result as JSON, with anything key-shaped redacted as a last line of defence."""
    return plan_rules.redact_secrets(json.dumps(result, ensure_ascii=False, default=str))
