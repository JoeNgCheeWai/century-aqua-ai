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

STEP 2 (end of this module): ``propose_hotfix`` writes a patch and an incident report into backend/emergency_fixes/ and ``run_sandbox_tests`` tests the patch in a throw-away copy. They never touch the real
code and never use git; every call writes an audit row (cto_propose_hotfix, cto_run_sandbox_tests). The pure half is hotfix_support.py, the file and process half hotfix_io.py, the child sandbox_runner.py.

NEVER RAISES. Read only (the one write is the audit row). LIMITS: Render's stdout logs are not stored anywhere this tool can read, so ``error_logs`` shows recorded execution failures, not every
exception (an answer that raised before it was recorded is not in it). Token figures cover rows whose executionMeta carries token fields (orchestrated runs, council calls) at the registry's flat price per call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.agents import execution_plan as plan_rules
from app.agents import hotfix_io as hio
from app.agents import hotfix_support as hs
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

# STEP 2: HOTFIX GENERATION AND SANDBOX TESTING (see the section at the end of this module). Two more audit actions, both written by every call, refused ones included.
HOTFIX_TOOL_NAME, SANDBOX_TOOL_NAME = "propose_hotfix", "run_sandbox_tests"
HOTFIX_ACTION, SANDBOX_ACTION = "cto_propose_hotfix", "cto_run_sandbox_tests"
HOTFIX_TARGET, SANDBOX_TARGET = "HotfixProposal", "SandboxRun"
TEST_SCOPES = ("affected", "full")
INCIDENT_ACTIONS = ("cto_emergency_fetch",)  # an incident is opened by the CTO's own triage fetch (an alert row type can be added here when alerts are written to AdminAuditLog)
INCIDENT_MAX_AGE_HOURS = 72  # a hotfix must answer a RECENT incident, not a stale one
MAX_HOTFIX_PER_ANSWER, MAX_SANDBOX_PER_ANSWER = 2, 2

# STEP 3: THE GIT WORKFLOW (the section at the very end of this module). Two more tools, both audited on every call; git itself lives in hotfix_git.py.
PR_TOOL_NAME, ROLLBACK_TOOL_NAME = "create_emergency_pr", "rollback_hotfix"
PR_ACTION, ROLLBACK_ACTION, ROLLBACK_CONFIRMED_ACTION = "cto_create_emergency_pr", "cto_rollback_hotfix", "cto_rollback_hotfix_confirmed"
PR_TARGET, ROLLBACK_TARGET = "HotfixPullRequest", "HotfixRollback"
MAX_PR_PER_ANSWER, MAX_ROLLBACK_PER_ANSWER = 1, 1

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


def _write_audit_sync(details: dict[str, Any], target_id: str, action: str, target_type: str, actor: str = AUDIT_ACTOR) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING "id"',
                    (actor, action, target_type, _clip(target_id, 60), db.json_param(details)))
        return int(db.fetch_all(cur)[0]["id"])


async def _audit(details: dict[str, Any], target_id: str, action: str = AUDIT_ACTION, target_type: str = AUDIT_TARGET, actor: str = AUDIT_ACTOR) -> int | None:
    """Write one audit row (``cto_emergency_fetch`` by ai_cto unless another action or actor is given: the COO's approval uses ai_coo). Returns its id, or None when it could not be written (no database, a timeout, any error). NEVER RAISES; only the error TYPE is logged."""
    try:
        if not db.is_configured():
            return None
        return await asyncio.wait_for(db.run(_write_audit_sync, details, target_id, action, target_type, actor), timeout=AUDIT_TIMEOUT_SECONDS)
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


# ================================================================================================ STEP 2: hotfix generation and sandbox testing
HOTFIX_SPEC: dict[str, Any] = {
    "name": HOTFIX_TOOL_NAME,
    "description": (
        "Use this tool ONLY after emergency_fetch (triage) has shown you a real problem. It PROPOSES a hotfix: it writes your patch and an incident report into backend/emergency_fixes/ for review. "
        "It never changes the real code, never deploys and never uses git: a proposal is 'pending_review' until the COO approves it. incident_id is the audit_id that emergency_fetch returned. "
        "affected_files are existing .py files under backend/app/ or backend/scripts/ (never core infrastructure, tests, governance, config or secrets; at most "
        f"{hs.MAX_FILES}). patch_content is a UNIFIED DIFF that changes only those files (--- a/path, +++ b/path, @@ hunks); line numbers may be approximate, so give 3 lines of exact context around every change. "
        "No secret may appear anywhere in it: a patch with one is refused. Give root_cause (from the triage data), and optionally test_plan and rollback_plan. Read the file first (github_read_file): a patch "
        "that does not match the real code is refused. Do NOT use it for routine code edits."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "incident_id": {"type": "string", "description": "The audit_id returned by emergency_fetch, for example \"22820\"."},
            "fix_description": {"type": "string", "description": "What the fix changes and why, in a few sentences."},
            "affected_files": {"type": "array", "items": {"type": "string"}, "description": f"Repository paths the patch changes, for example backend/app/agents/cto_agent.py (at most {hs.MAX_FILES})."},
            "patch_content": {"type": "string", "description": "A unified diff of the change."},
            "root_cause": {"type": "string", "description": "Optional: the root cause, based on the triage data."},
            "test_plan": {"type": "string", "description": "Optional: what should be tested to verify the fix."},
            "rollback_plan": {"type": "string", "description": "Optional: how to undo the fix if it fails."},
        },
        "required": ["incident_id", "fix_description", "affected_files", "patch_content"],
    },
}
SANDBOX_SPEC: dict[str, Any] = {
    "name": SANDBOX_TOOL_NAME,
    "description": (
        "Test a proposed hotfix in a SANDBOX: the patch is applied to a throw-away COPY of the code (never the real files) and the tests run in a separate process with no network, no writes outside the copy "
        "and no secrets. incident_id is the one you gave propose_hotfix. test_scope 'affected' (default) runs the test files that cover the changed files: fast. 'full' runs the whole suite: slow (many minutes), "
        "use it once before recommending approval. It returns total, passed, failed, errors and a short summary of the output. A time limit applies, and the result says when it was hit. It cannot deploy anything."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "incident_id": {"type": "string", "description": "The incident id of a hotfix you proposed."},
            "test_scope": {"type": "string", "enum": list(TEST_SCOPES), "description": "affected (default, fast) or full (the whole suite, slow)."},
        },
        "required": ["incident_id"],
    },
}
STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED = "pending_review", "approved", "rejected"
STATUS_COMMITTED, STATUS_PR_OPENED, STATUS_ROLLED_BACK = "committed", "pr_created", "rolled_back"  # Step 3: after the COO's approval (see create_emergency_pr / rollback_hotfix below)


def _incident_number(raw: Any) -> str:
    """The incident id as the digits it is (``"22820"``, ``" #22820 "``, 22820), or HotfixError. It becomes part of a FILE NAME, so it must be plain digits and nothing else."""
    if isinstance(raw, bool):
        raise hs.HotfixError("incident_id must be the audit_id that emergency_fetch returned, for example \"22820\"")
    text = str(raw).strip().lstrip("#").strip() if isinstance(raw, (str, int)) else ""
    if not text.isdigit() or not 0 < int(text) < 2**31:
        raise hs.HotfixError(f"incident_id must be the audit_id that emergency_fetch returned, for example \"22820\" (got {_clip(raw, 30)!r})")
    return str(int(text))


def _read_incident_sync(number: int) -> dict[str, Any] | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "id","actorId","action","targetType","targetId","details","timestamp" FROM "AdminAuditLog" WHERE "id" = %s', [number])
        rows = db.fetch_all(cur)
    return rows[0] if rows else None


def _naive_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)


async def _load_incident(incident: str, now: datetime) -> dict[str, Any]:
    """
    The AdminAuditLog row that opened ``incident``, or HotfixError. It must EXIST, be one of INCIDENT_ACTIONS and be RECENT (INCIDENT_MAX_AGE_HOURS). A made-up number, another kind of audit row (a
    kill-switch change, a memory write) and an old fetch are all refused. A database that cannot be read is also a refusal: an incident that cannot be verified is not one.
    """
    if not db.is_configured():
        raise hs.HotfixError("the governance database is not configured, so the incident cannot be verified (no audit, no hotfix)")
    try:
        row = await asyncio.wait_for(db.run(_read_incident_sync, int(incident)), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:  # includes asyncio.TimeoutError
        logger.error("cto_emergency_tools: the incident could not be read (%s)", type(exc).__name__)
        raise hs.HotfixError("the incident could not be verified just now (the audit log could not be read)") from None
    if row is None:
        raise hs.HotfixError(f"incident {incident} does not exist: use the audit_id that emergency_fetch returned")
    if row.get("action") not in INCIDENT_ACTIONS:
        raise hs.HotfixError(f"audit row {incident} is not an incident (it is a {_clip(row.get('action'), 40)} record): use the audit_id that emergency_fetch returned")
    when = row.get("timestamp")
    if isinstance(when, datetime):
        age = _naive_utc(now) - _naive_utc(when)
        if age > timedelta(hours=INCIDENT_MAX_AGE_HOURS):
            raise hs.HotfixError(f"incident {incident} is {int(age.total_seconds() // 3600)} hours old (the limit is {INCIDENT_MAX_AGE_HOURS}): run emergency_fetch again for a fresh incident")
    details = admin_store.parse_json(row.get("details"))
    return {**row, "timestamp": admin_store.iso_utc(when) if isinstance(when, datetime) else None, "details": details if isinstance(details, dict) else {}}


def _hotfix_refused(args: dict[str, Any], message: str, audit_id: int | None, error: str = "invalid_request") -> dict[str, Any]:
    return {"ok": False, "status": "refused", "incident_id": _clip(args.get("incident_id"), 30), "error": error, "message": message, "audit_id": audit_id}


def _patch_stats(sources: dict[str, str], patched: dict[str, str]) -> dict[str, tuple[int, int]]:
    """{path: (lines added, lines removed)} between the current text and the patched text."""
    import difflib

    stats = {}
    for path, text in patched.items():
        added = removed = 0
        for line in difflib.ndiff(sources[path].splitlines(), text.splitlines()):
            added += line.startswith("+ ")
            removed += line.startswith("- ")
        stats[path] = (added, removed)
    return stats


def _secret_fields(fields: dict[str, Any], affected_files: Any) -> list[str]:
    """The names of the request fields that hold something that looks like a secret (affected_files included). Pure."""
    found = [name for name, value in fields.items() if hs.contains_secret(value)]
    return found + (["affected_files"] if hs.contains_secret(json.dumps(affected_files, default=str)) else [])


def _check_text_fields(fields: dict[str, Any]) -> None:
    """Raises HotfixError for a text field that is not text, an empty description, or a patch that is too long."""
    for name, value in fields.items():
        if value is not None and not isinstance(value, str):
            raise hs.HotfixError(f"{name} must be text")
    if not isinstance(fields["fix_description"], str) or not fields["fix_description"].strip():
        raise hs.HotfixError("fix_description is empty: say what the fix changes and why")
    if len(fields["patch_content"] or "") > hs.MAX_PATCH_CHARS:
        raise hs.HotfixError(f"patch_content is longer than {hs.MAX_PATCH_CHARS} characters: split the fix into smaller steps")


async def propose_hotfix(incident_id: str, fix_description: str, affected_files: list[str], patch_content: str, root_cause: str = "", test_plan: str = "", rollback_plan: str = "", *,
                         now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's propose_hotfix tool. Writes ``emergency_fixes/<id>_patch.diff`` and ``<id>_report.md`` and returns {ok, incident_id, status: "pending_review", patch_path, report_path, affected_files, stats,
    diff_sha256, test_modules, audit_id, next_step}, or {ok: False, status: "refused", error, message, audit_id}. NEVER RAISES. It does not change the real code, run git or deploy.

    ORDER (everything is checked before anything is written): (1) the incident id is digits; (2) NO SECRET in the description, root cause, plans or patch: refused whole, and the audit row records only that
    (which fields, a hash, a length: never the text); (3) the incident EXISTS in AdminAuditLog, is a triage fetch and is recent; (4) affected_files are allowed paths (not core infrastructure); (5) the patch is
    parsed, touches exactly the declared files, MATCHES the real code, still compiles and ADDS no code that escapes the sandbox; (6) the files are written; (7) the audit row is written. If that row cannot
    be written the files are REMOVED again and the proposal is refused (no audit, no hotfix).
    """
    moment = now or datetime.now(timezone.utc)
    stamp = moment.isoformat(timespec="seconds")
    args = {"incident_id": incident_id}
    fields = {"fix_description": fix_description, "root_cause": root_cause, "test_plan": test_plan, "rollback_plan": rollback_plan, "patch_content": patch_content}
    try:
        try:
            number = _incident_number(incident_id)
            _check_text_fields(fields)
            leaked = _secret_fields(fields, affected_files)
            if leaked:
                audit_id = await _audit({"incident_id": number, "outcome": "refused", "reason": "secret_detected", "fields": leaked, "patch_sha": hs.sha16(patch_content or ""),
                                         "patch_chars": len(patch_content or ""), "requested_at": stamp}, number, HOTFIX_ACTION, HOTFIX_TARGET)
                return _hotfix_refused(args, f"REFUSED: {', '.join(leaked)} contains something that looks like a secret (a key, a token or a password). Remove it and send the proposal again. Nothing was written.",
                                       audit_id, "secret_detected")
            incident = await _load_incident(number, moment)
            existing = hio.hotfix_state(number)
            if existing and existing.get("status") not in (STATUS_PENDING, STATUS_REJECTED):  # an approved or committed hotfix is a governance record: it is never overwritten
                raise hs.HotfixError(f"incident {number} already has a hotfix with status {existing.get('status')}: it can no longer be replaced")
            affected = hs.clean_affected(affected_files)
            paths = [p for p, _ in affected]
            sources = hio.read_sources(paths)
            patched = hs.apply_patch(patch_content, sources, paths)
            added = hs.scan_added_code(patched, sources)
            if added:
                raise hs.HotfixError("the patch adds code that could reach outside the sandbox (" + "; ".join(added[:3]) + "): a hotfix may not add process, network, file-write or dynamic-import code")
        except hs.HotfixError as exc:
            audit_id = await _audit({"incident_id": _clip(incident_id, 30), "outcome": "refused", "reason": hs.redact(str(exc))[:300], "requested_at": stamp, "affected_files": _loggable(affected_files),
                                     "patch_sha": hs.sha16(patch_content) if isinstance(patch_content, str) else None}, _clip(incident_id, 30), HOTFIX_ACTION, HOTFIX_TARGET)
            return _hotfix_refused(args, hs.redact(str(exc)), audit_id)
        diff = hs.canonical_diff(sources, patched)
        sha = hs.sha16(diff)
        modules, capped = hs.test_modules_for(paths, *hio.list_tests())
        stats = _patch_stats(sources, patched)
        patch_file, report_file = hio.patch_path(number), hio.report_path(number)
        report = hs.build_report(incident, fix_description, affected, stats, root_cause=root_cause or "", test_plan=test_plan or "", rollback=rollback_plan or "", test_modules=modules,
                                 patch_path=hio.display(patch_file), diff_sha=sha, created=moment.strftime("%Y-%m-%d %H:%M UTC"))
        hio.write_text(patch_file, diff)
        hio.write_text(report_file, report)
        hio.write_status(number, {"incident_id": number, "status": STATUS_PENDING, "diff_sha": sha, "affected_files": paths, "created_at": stamp,
                                  "history": [{"status": STATUS_PENDING, "by": AUDIT_ACTOR, "at": stamp}]})
        audit_id = await _audit({"incident_id": number, "outcome": "ok", "status": STATUS_PENDING, "affected_files": paths, "patch_path": hio.display(patch_file), "report_path": hio.display(report_file),
                                 "diff_sha256": sha, "patch_chars": len(diff), "stats": {p: list(v) for p, v in stats.items()}, "requested_at": stamp}, number, HOTFIX_ACTION, HOTFIX_TARGET)
        if audit_id is None:
            hio.remove_files(patch_file, report_file, hio.status_path(number))  # no audit, no hotfix: the proposal is withdrawn
            return _hotfix_refused(args, "The audit row could not be written, so the proposal was withdrawn and nothing was kept (no audit, no hotfix). Try again in a moment.", None, "audit_unavailable")
        return {"ok": True, "incident_id": number, "status": STATUS_PENDING, "patch_path": hio.display(patch_file), "report_path": hio.display(report_file), "affected_files": paths,
                "stats": {p: list(v) for p, v in stats.items()}, "diff_sha256": sha, "test_modules": modules, "test_modules_capped": capped, "audit_id": audit_id,
                "next_step": f"Call run_sandbox_tests with incident_id \"{number}\" (test_scope affected, then full). The patch is NOT applied to the real code and nothing is deployed: it needs the COO's approval."}
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_emergency_tools: propose_hotfix failed unexpectedly (%s)", type(exc).__name__)
        return _hotfix_refused(args, f"The hotfix proposal failed unexpectedly ({type(exc).__name__}). Nothing was kept.", None, "unavailable")


def _sandbox_refused(args: dict[str, Any], message: str, audit_id: int | None, error: str = "invalid_request") -> dict[str, Any]:
    return {"ok": False, "incident_id": _clip(args.get("incident_id"), 30), "test_scope": _clip(args.get("test_scope"), 20), "error": error, "message": message, "audit_id": audit_id,
            "total": 0, "passed": 0, "failed": 0, "errors": 0, "output_summary": ""}


def _modules_from_patch(diff: str) -> list[str]:
    """The test modules for the files a STORED patch touches (re-read from disk, so a hand-edited patch is tested for what it now touches)."""
    paths = list(hs.parse_patch(diff))
    modules, _ = hs.test_modules_for(paths, *hio.list_tests())
    return modules


def _prepare_sandbox(number: str, diff: str):
    """(sandbox root, files, modules): a fresh copy of the CURRENT code with the stored patch applied by hotfix_support (never git). Raises HotfixError if the patch no longer fits the code."""
    touched = list(hs.parse_patch(diff))
    sources = hio.read_sources(touched)
    patched = hs.apply_patch(diff, sources, touched)
    added = hs.scan_added_code(patched, sources)
    if added:
        raise hs.HotfixError("the stored patch adds code that could reach outside the sandbox: " + "; ".join(added[:2]))
    return hio.make_sandbox(number, patched), touched, _modules_from_patch(diff)


def _summarise(parsed: dict[str, Any], child: dict[str, Any], scope: str, ran: list[str]) -> tuple[bool, str]:
    """(passed?, a one-line verdict in plain words). A run that timed out, crashed, was not parsed or ran zero tests is NEVER a pass."""
    if child["timed_out"]:
        return False, "TIMED OUT: the tests did not finish within the time limit and were stopped. This is not a pass."
    if child["exit_code"] == 3:
        return False, "SANDBOX NOT ENGAGED: the isolation self-check failed, so no test was run. This is not a pass."
    if not parsed["parsed"]:
        return False, "NO RESULT: the test process ended without a test summary (it crashed or was refused). This is not a pass."
    if parsed["total"] == 0:
        return False, "NO TESTS RAN: nothing in scope was found to run. This is not a pass."
    if parsed["failed"] or parsed["errors"]:
        return False, f"FAILED: {parsed['failed']} failure(s) and {parsed['errors']} error(s) out of {parsed['total']}."
    return True, f"PASSED: {parsed['passed']} of {parsed['total']} tests passed" + (f" ({parsed['skipped']} skipped)" if parsed["skipped"] else "") + "."


def _read_patch(number: str) -> str:
    """The stored patch for incident ``number``, or HotfixError (no patch, or unreadable)."""
    patch_file = hio.patch_path(number)
    if not patch_file.is_file():
        raise hs.HotfixError(f"there is no patch for incident {number}: call propose_hotfix first")
    try:
        return patch_file.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise hs.HotfixError(f"the patch for incident {number} could not be read ({type(exc).__name__})") from None


async def run_sandbox_tests(incident_id: str, test_scope: str = "affected", *, now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's run_sandbox_tests tool. RETURNS {ok, incident_id, test_scope, total, passed, failed, errors, skipped, passed_all, verdict, failing, tests_run, timed_out, seconds, output_summary (at most 2000
    characters, redacted), results_path, audit_id} when the tests ran, or {ok: False, error, message, audit_id, total: 0, ...} when it was refused or could not run. NEVER RAISES.

    FLOW. The incident id must be digits, the scope ``affected`` or ``full``, and a patch for it must exist in emergency_fixes/ (else REFUSED, and audited). The stored patch is re-read and applied by
    hotfix_support to a fresh COPY of the current code inside emergency_fixes/ (never the real files, never git), and the tests run in a SEPARATE process (hotfix_io.run_child -> sandbox_runner.py): no
    network, no writes outside the copy, no child processes, no secrets, a time limit (5 minutes affected, 25 minutes full). The copy is deleted afterwards. A timeout, a crash and an isolation failure
    are reported as what they are and are NEVER a pass. ``ok`` means the tests RAN; ``passed_all`` says whether they all passed. Every call writes a cto_run_sandbox_tests row.
    """
    moment = now or datetime.now(timezone.utc)
    stamp = moment.isoformat(timespec="seconds")
    args = {"incident_id": incident_id, "test_scope": test_scope}
    root = None
    try:
        try:
            number = _incident_number(incident_id)
            if test_scope not in TEST_SCOPES:
                raise hs.HotfixError(f"test_scope must be one of: {', '.join(TEST_SCOPES)} (got {_clip(test_scope, 20)!r})")
            scope = test_scope
            root, touched, modules = await asyncio.to_thread(_prepare_sandbox, number, _read_patch(number))
            if scope == "affected" and not modules:
                raise hs.HotfixError(f"no test file covers {', '.join(touched)[:150]}: nothing would run, which is not a pass. Use test_scope 'full' or add a test")
        except hs.HotfixError as exc:
            reason = hs.redact(str(exc))
            await asyncio.to_thread(hio.remove_sandbox, root)
            audit_id = await _audit({"incident_id": _clip(incident_id, 30), "test_scope": _clip(test_scope, 20), "outcome": "refused", "reason": reason[:300], "requested_at": stamp},
                                    _clip(incident_id, 30), SANDBOX_ACTION, SANDBOX_TARGET)
            return _sandbox_refused(args, reason, audit_id)
        timeout = hio.FULL_TIMEOUT_SECONDS if scope == "full" else hio.AFFECTED_TIMEOUT_SECONDS
        try:
            child = await asyncio.to_thread(hio.run_child, root, ["full"] if scope == "full" else ["affected", *modules], timeout)
        finally:
            await asyncio.to_thread(hio.remove_sandbox, root)
        return await _finish_run(number, scope, modules, child, stamp)
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_emergency_tools: run_sandbox_tests failed unexpectedly (%s)", type(exc).__name__)
        hio.remove_sandbox(root)
        return _sandbox_refused(args, f"The sandbox run failed unexpectedly ({type(exc).__name__}). Nothing was changed.", None, "unavailable")


async def _finish_run(number: str, scope: str, modules: list[str], child: dict[str, Any], stamp: str) -> dict[str, Any]:
    """Parse the child's output, save the results file, write the audit row and build the tool's answer."""
    parsed = hs.parse_test_output(child["output"])
    passed_all, verdict = _summarise(parsed, child, scope, modules)
    if not child["started"]:
        verdict, passed_all = "NOT STARTED: the test process could not be launched. This is not a pass.", False
    try:
        hio.write_text(hio.results_path(number), f"incident {number} | scope {scope} | {stamp}\nverdict: {verdict}\n\n{hs.summarise_output(child['output'], 20000)}\n")
        results_file: str | None = hio.display(hio.results_path(number))
    except (OSError, hs.HotfixError):
        results_file = None
    ran = modules if scope == "affected" else ["full suite"]
    hio.note_sandbox(number, {"scope": scope, "passed_all": bool(passed_all), "total": parsed["total"], "failed": parsed["failed"], "errors": parsed["errors"], "patch_sha": hio.patch_sha(number), "at": stamp})
    audit_id = await _audit({"incident_id": number, "test_scope": scope, "outcome": "ok" if child["started"] else "error", "verdict": verdict, "total": parsed["total"], "passed": parsed["passed"],
                             "failed": parsed["failed"], "errors": parsed["errors"], "timed_out": child["timed_out"], "exit_code": child["exit_code"], "seconds": child["seconds"], "tests_run": ran,
                             "requested_at": stamp}, number, SANDBOX_ACTION, SANDBOX_TARGET)
    return {"ok": child["started"], "incident_id": number, "test_scope": scope, "total": parsed["total"], "passed": parsed["passed"], "failed": parsed["failed"], "errors": parsed["errors"],
            "skipped": parsed["skipped"], "passed_all": passed_all, "verdict": verdict, "failing": parsed["failing"], "tests_run": ran, "timed_out": child["timed_out"], "seconds": child["seconds"],
            "output_summary": hs.summarise_output(child["output"]), "results_path": results_file, "audit_id": audit_id,
            **({"warning": "A full run takes many minutes."} if scope == "full" else {}), **({"note": "The audit row could not be written."} if audit_id is None else {})}


def hotfix_args(args: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments for propose_hotfix from what the model sent (only the known keys; extra keys are dropped). Pure; bad values are left for the tool to refuse."""
    args = args if isinstance(args, dict) else {}
    return {**{k: args.get(k) for k in ("incident_id", "fix_description", "affected_files", "patch_content")}, **{k: args.get(k) or "" for k in ("root_cause", "test_plan", "rollback_plan")}}


def sandbox_args(args: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments for run_sandbox_tests from what the model sent."""
    args = args if isinstance(args, dict) else {}
    return {"incident_id": args.get("incident_id"), "test_scope": args.get("test_scope") or "affected"}


async def refuse_hotfix_over_limit(tool: str, args: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The answer to a propose_hotfix or run_sandbox_tests call past its per-answer limit: nothing runs, but it IS audited. NEVER RAISES."""
    args = args if isinstance(args, dict) else {}
    hotfix = tool == HOTFIX_TOOL_NAME
    action, target, limit = (HOTFIX_ACTION, HOTFIX_TARGET, MAX_HOTFIX_PER_ANSWER) if hotfix else (SANDBOX_ACTION, SANDBOX_TARGET, MAX_SANDBOX_PER_ANSWER)
    audit_id = await _audit({"incident_id": _clip(args.get("incident_id"), 30), "outcome": "refused", "reason": f"per-answer limit of {limit} calls reached",
                             "requested_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}, _clip(args.get("incident_id"), 30), action, target)
    message = f"{tool} limit reached ({limit} per answer). Work with what you have and tell the CEO what is still untested."
    return (_hotfix_refused if hotfix else _sandbox_refused)(args, message, audit_id, "limit_reached")


# ================================================================================================ STEP 3: the git workflow (after the COO's approval)
PR_SPEC: dict[str, Any] = {
    "name": PR_TOOL_NAME,
    "description": (
        "Turn a hotfix the COO has APPROVED into a git branch (emergency/fix-<incident_id>), a commit and, when GitHub is configured, a pull request whose body is the incident report. "
        "Refused unless the hotfix status is 'approved' (the COO's decision: you cannot approve your own). It pushes only that branch, never merges and never deploys: a person reviews and merges "
        "the pull request. If the push or the pull request fails, the local commit is kept and the result says what to retry. incident_id is the one you gave propose_hotfix."
    ),
    "input_schema": {"type": "object", "properties": {"incident_id": {"type": "string", "description": "The incident id of an APPROVED hotfix."}}, "required": ["incident_id"]},
}
ROLLBACK_SPEC: dict[str, Any] = {
    "name": ROLLBACK_TOOL_NAME,
    "description": (
        "HIGH RISK. Undo a hotfix that is DEPLOYED (its commit is merged into main): it makes a revert commit on a new branch emergency/rollback-<incident_id>, pushes that branch and writes TWO audit rows "
        "(the request and its confirmation). Refused for a hotfix that was never merged (nothing is deployed: close the pull request instead). The revert is a proposal too: a person merges it. "
        "Use it only when a deployed hotfix is making things worse, and say why to the CEO."
    ),
    "input_schema": {"type": "object", "properties": {"incident_id": {"type": "string", "description": "The incident id of a deployed hotfix."}}, "required": ["incident_id"]},
}


def _git_refused(tool: str, args: dict[str, Any], message: str, audit_id: int | None, error: str = "refused") -> dict[str, Any]:
    return {"ok": False, "incident_id": _clip(args.get("incident_id"), 30), "status": "refused", "error": error, "message": message, "audit_id": audit_id, "tool": tool}


async def _git_gate(number: str, wanted: tuple[str, ...], what: str) -> dict[str, Any]:
    """The hotfix's status record if it is in one of ``wanted``, else HotfixError saying why not. Also refuses a patch changed since it was proposed, and a kill-switched CTO."""
    off = await memory_tools_switched_off("cto")
    if off:
        raise hs.HotfixError(f"the CTO is switched off or its state cannot be read ({off[:120]}), so {what} is refused")
    state = hio.hotfix_state(number)
    if state is None:
        raise hs.HotfixError(f"there is no hotfix for incident {number} in emergency_fixes/: call propose_hotfix first")
    if state.get("status") not in wanted:
        raise hs.HotfixError(f"the hotfix for incident {number} is {state.get('status')}; {what} needs it to be {' or '.join(wanted)}" + (" (the COO decides: call coo_approve_hotfix)" if STATUS_APPROVED in wanted else ""))
    if state.get("patch_changed"):
        raise hs.HotfixError("the patch file was changed after the CTO proposed it: it is not the patch the COO approved")
    return state


async def memory_tools_switched_off(role: str) -> str | None:
    """The kill-switch check, the same one memory_tools uses (None = the agent is on). Imported lazily: memory_tools is heavy and this module stays light."""
    from app.agents import memory_tools

    return await memory_tools.switched_off(role)


def _read_report(number: str) -> str:
    try:
        return hio.report_path(number).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise hs.HotfixError(f"the incident report for incident {number} could not be read") from None


async def _commit_step(number: str, state: dict[str, Any], report: str, stamp: str) -> dict[str, Any]:
    """The branch and commit for an APPROVED hotfix (or, for a retry of a hotfix already ``committed``, the record of the commit it has). Raises HotfixError or GitError."""
    from app.agents import hotfix_git as hg

    if state.get("status") == STATUS_COMMITTED and state.get("commit_hash"):
        return {"branch": state.get("branch"), "commit_hash": state.get("commit_hash"), "reused": True}
    subject = hg.subject_for(number, hs.fix_description_from_report(report))
    body = f"Approved by {state.get('decided_by') or 'the COO'} at {state.get('decided_at') or 'unknown time'}.\nComments: {state.get('comments') or 'none'}\nPatch sha256: {state.get('diff_sha')}\nReport: backend/emergency_fixes/{number}_report.md"
    made = await asyncio.to_thread(hg.commit_patch, number, hio.patch_path(number), subject, body)
    hio.advance_status(number, STATUS_COMMITTED, AUDIT_ACTOR, stamp, branch=made["branch"], commit_hash=made["commit_hash"], base_commit=made["base_commit"], subject=subject)
    return made


async def _publish_step(number: str, branch: str, report: str, stamp: str) -> dict[str, Any]:
    """Push the branch, then open the PR. Each step's outcome is a plain dict; a failure is reported, never raised, and the local commit is NEVER reverted (the CTO or a person can retry)."""
    from app.agents import hotfix_git as hg

    out: dict[str, Any] = {"pushed": False, "push_error": None, "pr_url": None, "pr_number": None, "pr_error": None}
    pushed = await asyncio.to_thread(hg.push_branch, branch)
    out["pushed"], out["push_error"] = pushed.ok, None if pushed.ok else (pushed.err or pushed.out or "the push failed")[:300]
    if not pushed.ok:
        out["pr_error"] = "not attempted: the branch is not on the remote"
        return out
    try:
        pr = await asyncio.to_thread(hg.open_pr, branch, f"[EMERGENCY] Fix for Incident #{number}", report)
        out["pr_url"], out["pr_number"] = pr["pr_url"], pr["pr_number"]
        hio.advance_status(number, STATUS_PR_OPENED, AUDIT_ACTOR, stamp, pr_url=pr["pr_url"], pr_number=pr["pr_number"])
    except hg.GitError as exc:
        out["pr_error"] = hs.redact(str(exc))[:300]
    return out


async def create_emergency_pr(incident_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's create_emergency_pr tool. For a hotfix the COO APPROVED: branch ``emergency/fix-<id>``, apply the stored patch, commit ``[EMERGENCY] Incident #<id>: <fix description>``, push that one
    branch, open a pull request (title ``[EMERGENCY] Fix for Incident #<id>``, body the incident report). Returns {ok, incident_id, status, branch, commit_hash, pushed, pr_url, pr_error, push_error,
    audit_id, message}. NEVER RAISES. Refused (and audited) unless the status is ``approved`` (or ``committed``, a retry after a failed push or PR).

    SAFETY: a failed push or PR is LOGGED and reported but the local commit is NOT reverted; the next call retries from the commit. Nothing is merged or deployed. The patch is applied in a throw-away
    worktree, never to the checkout the server runs from. The audit row (action cto_create_emergency_pr) records the branch, the commit, what was pushed and the PR URL.
    """
    moment = now or datetime.now(timezone.utc)
    stamp, args = moment.isoformat(timespec="seconds"), {"incident_id": incident_id}
    number: str = _clip(incident_id, 30)
    try:
        try:
            number = _incident_number(incident_id)
            state = await _git_gate(number, (STATUS_APPROVED, STATUS_COMMITTED), "opening a pull request")
            report = _read_report(number)
            made = await _commit_step(number, state, report, stamp)
        except hs.HotfixError as exc:
            audit_id = await _audit({"incident_id": number, "outcome": "refused", "reason": hs.redact(str(exc))[:300], "requested_at": stamp}, number, PR_ACTION, PR_TARGET)
            return _git_refused(PR_TOOL_NAME, args, hs.redact(str(exc)), audit_id)
        except Exception as exc:  # GitError (imported lazily, so it is matched by name) and anything unexpected
            if type(exc).__name__ != "GitError":
                raise
            reason = hs.redact(str(exc))[:300]
            audit_id = await _audit({"incident_id": number, "outcome": "error", "stage": "commit", "reason": reason, "requested_at": stamp}, number, PR_ACTION, PR_TARGET)
            return _git_refused(PR_TOOL_NAME, args, f"The commit could not be made: {reason}. Nothing was pushed.", audit_id, "git_failed")
        published = await _publish_step(number, made["branch"], report, stamp)
        details = {"incident_id": number, "outcome": "ok" if published["pushed"] and published["pr_url"] else "partial", "branch": made["branch"], "commit_hash": made["commit_hash"],
                   "pushed": published["pushed"], "pr_url": published["pr_url"], "pr_number": published["pr_number"], "push_error": published["push_error"], "pr_error": published["pr_error"],
                   "commit_reused": bool(made.get("reused")), "requested_at": stamp}
        audit_id = await _audit(details, number, PR_ACTION, PR_TARGET)
        done = published["pushed"] and published["pr_url"]
        message = ("The branch is pushed and the pull request is open: a person reviews and merges it. Nothing is deployed." if done else
                   "The commit is made and kept locally, but the push or the pull request did not complete (see push_error and pr_error). Call create_emergency_pr again to retry, or push by hand.")
        return {"ok": True, "incident_id": number, "status": hio.hotfix_state(number).get("status") if hio.hotfix_state(number) else STATUS_COMMITTED, "branch": made["branch"], "commit_hash": made["commit_hash"],
                "pushed": published["pushed"], "pr_url": published["pr_url"], "pr_number": published["pr_number"], "push_error": published["push_error"], "pr_error": published["pr_error"],
                "audit_id": audit_id, "message": message, **({"note": "The audit row could not be written."} if audit_id is None else {})}
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_emergency_tools: create_emergency_pr failed unexpectedly (%s)", type(exc).__name__)
        return _git_refused(PR_TOOL_NAME, args, f"The pull request step failed unexpectedly ({type(exc).__name__}). Nothing was deployed; the local branch, if any, is kept.", None, "unavailable")


async def _rollback_refuse(args: dict[str, Any], number: str, message: str, stamp: str, error: str = "refused", stage: str = "check") -> dict[str, Any]:
    audit_id = await _audit({"incident_id": number, "outcome": "refused" if error == "refused" else "error", "stage": stage, "reason": hs.redact(message)[:300], "requested_at": stamp}, number, ROLLBACK_ACTION, ROLLBACK_TARGET)
    return _git_refused(ROLLBACK_TOOL_NAME, args, hs.redact(message), audit_id, error)


async def _rollback_check(number: str) -> str:
    """The hotfix commit hash if it can be rolled back (a COMMITTED or PR-opened hotfix whose commit is in git's log AND in the default branch's history), else HotfixError saying why not."""
    from app.agents import hotfix_git as hg

    state = await _git_gate(number, (STATUS_COMMITTED, STATUS_PR_OPENED), "a rollback")
    commit = str(state.get("commit_hash") or "")
    if not await asyncio.to_thread(hg.commit_exists, commit):
        raise hs.HotfixError(f"the hotfix commit for incident {number} is not in this repository's git log: there is nothing to revert")
    if not await asyncio.to_thread(hg.is_deployed, commit):
        raise hs.HotfixError(f"the hotfix for incident {number} is not deployed: its commit {commit[:10]} is not in the history of the default branch (the pull request was not merged). Nothing to roll back; close the pull request instead")
    return commit


async def rollback_hotfix(incident_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's rollback_hotfix tool (HIGH RISK). Undo a hotfix that is DEPLOYED: its commit is in the history of the default branch (asked of git, not trusted from a file). Returns {ok, incident_id,
    status: "rolled_back", branch, revert_commit_hash, pushed, push_error, audit_id, confirmation_audit_id, message}, or a refusal. NEVER RAISES.

    TWO AUDIT ROWS, in this order, and the second is a GATE: (1) ``cto_rollback_hotfix`` is written BEFORE anything changes (the request; no row, no rollback); (2) the revert is made on a new branch
    ``emergency/rollback-<id>`` in a throw-away worktree; (3) ``cto_rollback_hotfix_confirmed`` is written with the revert commit's hash. Only then is the branch PUSHED. If the second row cannot be
    written the revert branch is deleted again and nothing is pushed. A hotfix whose commit is not in the default branch is refused as not deployed. The revert is a proposal a person merges.
    """
    from app.agents import hotfix_git as hg

    moment = now or datetime.now(timezone.utc)
    stamp, args = moment.isoformat(timespec="seconds"), {"incident_id": incident_id}
    number: str = _clip(incident_id, 30)
    try:
        try:
            number = _incident_number(incident_id)
            commit = await _rollback_check(number)
        except hs.HotfixError as exc:
            return await _rollback_refuse(args, number, str(exc), stamp)
        first = await _audit({"incident_id": number, "outcome": "requested", "commit_hash": commit, "requested_at": stamp}, number, ROLLBACK_ACTION, ROLLBACK_TARGET)
        if first is None:
            return _git_refused(ROLLBACK_TOOL_NAME, args, "The audit row for the rollback request could not be written, so nothing was changed (no audit, no rollback).", None, "audit_unavailable")
        try:
            made = await asyncio.to_thread(hg.revert_commit, number, commit, f"[EMERGENCY] Rollback of Incident #{number}: revert {commit[:10]}")
        except hg.GitError as exc:
            return await _rollback_refuse(args, number, f"The revert failed: {exc}. Nothing was pushed.", stamp, "git_failed", "revert")
        confirmed = await _audit({"incident_id": number, "outcome": "confirmed", "commit_hash": commit, "revert_commit_hash": made["revert_commit_hash"], "branch": made["branch"],
                                  "request_audit_id": first, "intentional": True, "requested_at": stamp}, number, ROLLBACK_CONFIRMED_ACTION, ROLLBACK_TARGET)
        if confirmed is None:
            await asyncio.to_thread(hg.git, ["branch", "-D", made["branch"]], hg.root())  # no confirmation, no rollback: the revert is discarded and nothing is pushed
            return _git_refused(ROLLBACK_TOOL_NAME, args, "The confirmation audit row could not be written, so the revert was discarded and nothing was pushed (a rollback needs both rows).", first, "audit_unavailable")
        pushed = await asyncio.to_thread(hg.push_branch, made["branch"])
        push_error = None if pushed.ok else (pushed.err or pushed.out or "the push failed")[:300]
        hio.advance_status(number, STATUS_ROLLED_BACK, AUDIT_ACTOR, stamp, rollback_branch=made["branch"], revert_commit_hash=made["revert_commit_hash"], rollback_pushed=pushed.ok)
        message = ("The revert is on its own branch and pushed: a person merges it to complete the rollback." if pushed.ok else
                   "The revert is made and kept locally, but the push failed (see push_error). Push the branch by hand or ask for a retry.")
        return {"ok": True, "incident_id": number, "status": STATUS_ROLLED_BACK, "branch": made["branch"], "revert_commit_hash": made["revert_commit_hash"], "pushed": pushed.ok,
                "push_error": push_error, "audit_id": first, "confirmation_audit_id": confirmed, "message": message}
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_emergency_tools: rollback_hotfix failed unexpectedly (%s)", type(exc).__name__)
        return _git_refused(ROLLBACK_TOOL_NAME, args, f"The rollback failed unexpectedly ({type(exc).__name__}). Check the audit log and the repository.", None, "unavailable")


def git_args(args: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments for create_emergency_pr or rollback_hotfix from what the model sent (only incident_id)."""
    return {"incident_id": args.get("incident_id") if isinstance(args, dict) else None}


async def refuse_git_over_limit(tool: str, args: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The answer to a create_emergency_pr or rollback_hotfix call past its per-answer limit: nothing runs, but it IS audited. NEVER RAISES."""
    args = args if isinstance(args, dict) else {}
    pr = tool == PR_TOOL_NAME
    action, target, limit = (PR_ACTION, PR_TARGET, MAX_PR_PER_ANSWER) if pr else (ROLLBACK_ACTION, ROLLBACK_TARGET, MAX_ROLLBACK_PER_ANSWER)
    audit_id = await _audit({"incident_id": _clip(args.get("incident_id"), 30), "outcome": "refused", "reason": f"per-answer limit of {limit} call reached",
                             "requested_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}, _clip(args.get("incident_id"), 30), action, target)
    return _git_refused(tool, args, f"{tool} limit reached ({limit} per answer). Tell the CEO what is still outstanding.", audit_id, "limit_reached")
