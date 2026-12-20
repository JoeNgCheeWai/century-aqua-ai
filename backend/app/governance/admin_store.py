"""
Mission Control queries (Phase 6): the audit-log browser, the authorization decision and the council session list.

Raw SQL through pg8000 like audit.py and council_store.py. Column names are camelCase quoted identifiers (Prisma).

READS USE SELECT *, so the audit log keeps working on a database that has not yet had the add_human_action_audit
migration (it adds AgentAuditLog.humanActionAt and humanActionBy). Only the DECISION writes those two columns, so
approve and reject answer 503 until the migration is applied, and nothing else is affected.

A DECISION IS A RECORD, NOT AN EXECUTION. decide_authorization only sets humanAction, humanActionAt and humanActionBy on
a row that carries an authorization request and is still Pending. Nothing in THIS module runs anything. (Phase 6.6: the
approve endpoint may afterwards hand an approved request that carries an execution_plan to the tool router, app/agents/
tools.py. This module only stores the outcome: claim_execution takes a once-only claim, record_execution stores the result
inside the same authorizationRequest JSON, so it shows in Mission Control.) AgentAuditLog.timestamp (when the agent
answered) is never touched.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from app.governance import council_store, db

# A real request object, not SQL NULL and not the JSON value null (the writers store SQL NULL when there is none).
_HAS_REQUEST = '"authorizationRequest" IS NOT NULL AND jsonb_typeof("authorizationRequest") = \'object\''
DECISIONS = {"approve": "Approved", "reject": "Rejected"}
COUNCIL_STATUSES = ("RUNNING", "RESOLVED", "ESCALATED_TO_CEO", "NEEDS_CEO_INPUT", "FAILED")


def parse_json(value: Any) -> Any:
    """A jsonb column comes back parsed from some drivers and as text from others."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def iso_utc(value: Any) -> str | None:
    """Prisma DateTime columns are naive UTC. Say so with a trailing Z so a browser does not read them as local time."""
    if not isinstance(value, datetime):
        return None
    naive = value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)
    return naive.isoformat() + "Z"


def _like(text: str) -> str:
    """A substring pattern with the LIKE wildcards in the user's text made literal."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# ---------------------------------------------------------------- audit log

def _audit_where(
    agent_id: str | None, start: datetime | None, end: datetime | None, human_action: str | None,
    has_authorization: bool | None, search: str | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if agent_id:
        clauses.append('"agentId" = %s')
        params.append(agent_id)
    if start is not None:
        clauses.append('"timestamp" >= %s')
        params.append(start)
    if end is not None:
        clauses.append('"timestamp" < %s')  # end is exclusive: the API passes the start of the next day
        params.append(end)
    if human_action:
        clauses.append('"humanAction" = CAST(%s AS "HumanAction")')
        params.append(human_action)
    if has_authorization is True:
        clauses.append(f"({_HAS_REQUEST})")
    elif has_authorization is False:
        clauses.append(f"NOT ({_HAS_REQUEST})")
    if search:
        clauses.append('("query" ILIKE %s OR "response" ILIKE %s)')
        params += [_like(search), _like(search)]
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _list_audit_sync(
    agent_id: str | None, start: datetime | None, end: datetime | None, human_action: str | None,
    has_authorization: bool | None, search: str | None, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    where, params = _audit_where(agent_id, start, end, human_action, has_authorization, search)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AgentAuditLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(
            f'SELECT * FROM "AgentAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s OFFSET %s',
            [*params, limit, offset],
        )
        return db.fetch_all(cur), total


async def list_audit_logs(
    *, agent_id: str | None, start: datetime | None, end: datetime | None, human_action: str | None,
    has_authorization: bool | None, search: str | None, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    return await db.run(_list_audit_sync, agent_id, start, end, human_action, has_authorization, search, limit, offset)


# ---------------------------------------------------------------- authorization decisions

def _decide_sync(audit_id: int, human_action: str, actor: str) -> tuple[str, dict[str, Any] | None]:
    """
    One atomic UPDATE guarded by the rule itself (a request exists AND the row is still Pending), so two people
    clicking at once cannot both win. Returns ("ok", row) | ("not_found", None) | ("no_request", None) |
    ("already_decided", row).
    """
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentAuditLog" SET "humanAction"=CAST(%s AS "HumanAction"),"humanActionAt"=%s,"humanActionBy"=%s '
            f'WHERE "id"=%s AND "humanAction"=CAST(%s AS "HumanAction") AND {_HAS_REQUEST} '
            'RETURNING "id","agentId","humanAction","humanActionAt","humanActionBy"',
            (human_action, db.naive_utc(datetime.now(timezone.utc)), actor, audit_id, "Pending"),
        )
        rows = db.fetch_all(cur)
        if rows:
            return "ok", rows[0]
        cur.execute(
            f'SELECT "id","agentId","humanAction",({_HAS_REQUEST}) AS "hasRequest" FROM "AgentAuditLog" WHERE "id"=%s',
            (audit_id,),
        )
        found = db.fetch_all(cur)
        if not found:
            return "not_found", None
        if not found[0]["hasRequest"]:
            return "no_request", None
        return "already_decided", found[0]


async def decide_authorization(audit_id: int, action: str, actor: str) -> tuple[str, dict[str, Any] | None]:
    if action not in DECISIONS:
        raise ValueError(f"action must be one of {tuple(DECISIONS)}")
    return await db.run(_decide_sync, audit_id, DECISIONS[action], actor)


# ---------------------------------------------------------------- execution of an approved plan (Phase 6.6)

def _read_request_sync(audit_id: int) -> dict[str, Any] | None:
    """The stored authorization request of one audit row, parsed, or None."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "authorizationRequest" FROM "AgentAuditLog" WHERE "id"=%s', (audit_id,))
        rows = db.fetch_all(cur)
    value = parse_json(rows[0]["authorizationRequest"]) if rows else None
    return value if isinstance(value, dict) else None


async def read_authorization_request(audit_id: int) -> dict[str, Any] | None:
    return await db.run(_read_request_sync, audit_id)


# ---------------------------------------------------------------- why a request was rejected (the rejection feedback loop)

def _record_rejection_sync(audit_id: int, rejection: dict[str, Any]) -> bool:
    """
    Store WHY a request was rejected inside the same authorization request (``rejection``: {reason, by, at}), so the CTO can read it back. Only on a row
    that is Rejected and carries a request; one additive jsonb_set, no migration (the column is JSONB and already carries ``execution`` and ``coo_decisions``).
    """
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentAuditLog" SET "authorizationRequest" = jsonb_set("authorizationRequest", \'{rejection}\', CAST(%s AS jsonb)) '
            'WHERE "id"=%s AND "humanAction"=CAST(%s AS "HumanAction") AND ' + _HAS_REQUEST + ' RETURNING "id"',
            (db.json_param(rejection), audit_id, "Rejected"),
        )
        return bool(db.fetch_all(cur))


async def record_rejection_reason(audit_id: int, reason: str, actor: str) -> bool:
    """True if the reason was stored. RAISES on a database error (the caller decides whether that matters)."""
    entry = {"reason": reason, "by": actor, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return await db.run(_record_rejection_sync, audit_id, entry)


def _read_rejection_sync(audit_id: int) -> dict[str, Any] | None:
    """The columns that say whether and why one audit row was rejected, or None when there is no such row."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "id","humanAction","humanActionBy","authorizationRequest" FROM "AgentAuditLog" WHERE "id"=%s', (audit_id,))
        rows = db.fetch_all(cur)
    return rows[0] if rows else None


async def read_rejection_row(audit_id: int) -> dict[str, Any] | None:
    return await db.run(_read_rejection_sync, audit_id)


def _claim_execution_sync(audit_id: int) -> bool:
    """
    Claim the right to execute, ONCE. One atomic UPDATE that only succeeds while the row is Approved and its request has an
    execution_plan that has not been claimed yet, and that records the claim (``execution``: {"status": "running"}) in the
    same statement. Two simultaneous callers, or a retry after a crash, cannot both claim it, so one approval can open at
    most one pull request.
    """
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentAuditLog" SET "authorizationRequest" = jsonb_set("authorizationRequest", \'{execution}\', CAST(%s AS jsonb)) '
            'WHERE "id"=%s AND "humanAction"=CAST(%s AS "HumanAction") AND ' + _HAS_REQUEST + ' '
            "AND jsonb_typeof(\"authorizationRequest\"->'execution_plan') = 'object' AND NOT jsonb_exists(\"authorizationRequest\", 'execution') "
            'RETURNING "id"',
            (db.json_param({"status": "running"}), audit_id, "Approved"),
        )
        return bool(db.fetch_all(cur))


async def claim_execution(audit_id: int) -> bool:
    return await db.run(_claim_execution_sync, audit_id)


def _record_execution_sync(audit_id: int, execution: dict[str, Any]) -> bool:
    """Replace the claim with the final result (status, steps, pr_url, error) inside the same authorization request."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentAuditLog" SET "authorizationRequest" = jsonb_set("authorizationRequest", \'{execution}\', CAST(%s AS jsonb)) '
            'WHERE "id"=%s AND ' + _HAS_REQUEST + ' RETURNING "id"',
            (db.json_param(execution), audit_id),
        )
        return bool(db.fetch_all(cur))


async def record_execution(audit_id: int, execution: dict[str, Any]) -> bool:
    return await db.run(_record_execution_sync, audit_id, execution)


# ---------------------------------------------------------------- council sessions

def _list_sessions_sync(status: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    where, params = "", []
    if status:
        where, params = ' WHERE "status" = CAST(%s AS "CouncilStatus")', [status]
    now = db.naive_utc(datetime.now(timezone.utc))
    cutoff = now - timedelta(seconds=council_store.ORPHAN_AFTER_SECONDS)
    with db.transaction() as conn:
        cur = conn.cursor()
        # The same orphan rule the single-session GET applies lazily: a RUNNING row whose process is gone is FAILED.
        cur.execute(
            'UPDATE "CouncilSessionLog" SET "status"=CAST(%s AS "CouncilStatus"),"escalationReason"=%s,"completedAt"=%s '
            'WHERE "status"=CAST(%s AS "CouncilStatus") AND "startedAt" < %s',
            ("FAILED", council_store.ORPHAN_REASON, now, "RUNNING", cutoff),
        )
        cur.execute(f'SELECT COUNT(*) FROM "CouncilSessionLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(
            'SELECT "id","query","status","participatingAgents","startedAt","completedAt","modelCalls","totalTokens",'
            '"humanAction","escalationReason",'
            "CASE WHEN jsonb_typeof(\"caoSynthesizedOptions\") = 'array' "
            "THEN jsonb_array_length(\"caoSynthesizedOptions\") ELSE 0 END AS \"optionCount\" "
            f'FROM "CouncilSessionLog"{where} ORDER BY "startedAt" DESC, "id" DESC LIMIT %s OFFSET %s',
            [*params, limit, offset],
        )
        return db.fetch_all(cur), total


async def list_council_sessions(*, status: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    return await db.run(_list_sessions_sync, status, limit, offset)


# ================================================================ Mission Control ADMIN REPORTS (read-only)
# What GET /api/admin/audit, /token-ledger, /escalations and /agents/status read (backend/docs/mission_control_apis_design.md). SELECT statements only: nothing
# here writes, and nothing returns a question, an answer, a memo or a memory's text. Values are always bound parameters; the only strings put into SQL
# are the fixed fragments below.

# AdminAuditLog.details, key by key. Only these keys of a row's details leave the server, and only for these actions. Every other action (the COO's
# decision and promotion notes among them, whose details carry free text) comes back as ``details: null`` with ``details_redacted: true``.
DETAIL_KEYS: dict[str, tuple[str, ...]] = {
    "agent_reset": ("clearedEntries", "violationsBefore", "epochBefore", "epochAfter"),
    "agent_kill": ("killedAt",),
    "agent_restore": ("killedBy",),
    "memory_status_change": ("from", "to"),
    "memory_calibration": ("outcome", "from", "to", "audit_id"),
    "memory_consolidation": ("role", "merged", "archived", "episodes", "clusters", "applied"),
    "memory_decision": ("mode", "op", "store", "decision", "reasons", "would_block", "enforced", "blocked", "held_on_probation", "salience"),
    "cso_upload_outcome": ("batch", "received", "inserted", "duplicates", "payload_hash", "kinds"),  # numbers, ids and a hash: the farm names, values and notes are never in the row
    "council_governance": ("session_id", "status", "tier", "requested_agents", "seated_agents", "gaps", "stages_gated", "model_calls", "input_tokens",
                           "output_tokens", "logged_turns_by_agent", "flat_cost_usd", "cost_basis", "delivery", "gate"),
    "executive_queue": ("action", "request_id", "ok"),
    "executive_read": ("tool", "ok", "rows"),
    "executive_memory": ("tool", "outcome", "vector_id", "ok"),
    "task_event": ("event", "audit_id", "agent", "status", "risk"),
    "coo_oversight": ("event", "audit_id", "agent", "status", "risk"),
    # The Audited Documentation Automator, Part 1 (B-073). These rows hold DOCUMENTATION text and a PR's title: ``summary`` and ``reasoning`` are the CTO's own words and ``pr_title`` is the author's,
    # so they are cut to MAX_DETAIL_TEXT here, like every string. No diff, no draft body and no secret is ever in a row: the writer (orchestration/doc_automator.py) never puts one there.
    "doc_automator_triggered": ("pr_number", "pr_title", "commit_hash", "files_changed"),
    "cto_draft_doc_update": ("pr_number", "draft_id", "target_files", "summary", "reasoning"),
    "doc_automator_webhook_auth_failed": ("ip_address", "signature_header"),
    # Part 2 (B-073): the COO's decision on a documentation draft (agents/doc_review_tools.py). ``reasoning`` is the COO's own words about documentation (the second free-text pair, with
    # cto_draft_doc_update, that tests/test_mission_control_admin_api.py allows on purpose): refused by the writer if it holds a real key, cut to MAX_DETAIL_TEXT here. No diff and no draft body.
    "coo_approve_doc_update": ("pr_number", "draft_id", "reasoning"),
    "coo_reject_doc_update": ("pr_number", "draft_id", "reasoning"),
    # Part 3 (B-073): the documentation pull request was opened (orchestration/doc_automator.py::commit_draft). Identifiers and a link only: no free text, so no new guard exemption.
    "doc_update_committed": ("original_pr_number", "doc_pr_url", "commit_hash"),
}
MAX_DETAIL_TEXT = 200
OPEN_NOTIFICATIONS = "(\"status\" IN ('unread', 'read'))"
ESCALATION_KINDS = ("notification", "authorization", "council", "donation")
USAGE_GROUPS = {
    "agent": '"agentId"',
    "day": "to_char(\"timestamp\", 'YYYY-MM-DD')",
    "model": "COALESCE(\"executionMeta\"->>'model', 'unknown')",
    "tier": "COALESCE(\"executionMeta\"->>'user_tier', 'unknown')",
}


def _short(value: Any) -> Any:
    return value[:MAX_DETAIL_TEXT] if isinstance(value, str) else value


def present_details(action: Any, details: Any) -> tuple[dict[str, Any] | None, bool]:
    """(the allowed part of an AdminAuditLog details object or None, whether it was withheld). An action that is not on the list is withheld whole."""
    allowed = DETAIL_KEYS.get(action) if isinstance(action, str) else None
    if allowed is None:
        return None, True
    parsed = parse_json(details)
    if not isinstance(parsed, dict):
        return None, False
    return {key: _short(parsed[key]) for key in allowed if key in parsed}, False


# ---------------------------------------------------------------- GET /api/admin/audit
def _admin_audit_where(actor_id: str | None, action: str | None, target_type: str | None, target_id: str | None,
                       start: datetime | None, end: datetime | None) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (("actorId", actor_id), ("action", action), ("targetType", target_type), ("targetId", target_id)):
        if value:
            clauses.append(f'"{column}" = %s')
            params.append(value)
    if start is not None:
        clauses.append('"timestamp" >= %s')
        params.append(start)
    if end is not None:
        clauses.append('"timestamp" < %s')  # exclusive, like the agent audit log
        params.append(end)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _admin_audit_sync(actor_id: str | None, action: str | None, target_type: str | None, target_id: str | None, start: datetime | None,
                      end: datetime | None, limit: int, offset: int, summary: bool) -> tuple[list[dict[str, Any]], int, dict[str, Any] | None]:
    where, params = _admin_audit_where(actor_id, action, target_type, target_id, start, end)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "AdminAuditLog"{where}', params)
        total = int(cur.fetchone()[0])
        cur.execute(
            'SELECT "id","actorId","action","targetType","targetId","details","ipAddress","timestamp" '
            f'FROM "AdminAuditLog"{where} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s OFFSET %s', [*params, limit, offset])
        rows = db.fetch_all(cur)
        grouped: dict[str, Any] | None = None
        if summary:
            grouped = {}
            for name, column in (("by_action", "action"), ("by_actor", "actorId")):
                cur.execute(f'SELECT "{column}" AS k, COUNT(*) AS n FROM "AdminAuditLog"{where} GROUP BY "{column}" ORDER BY n DESC, k LIMIT 50', params)
                grouped[name] = {r["k"]: int(r["n"]) for r in db.fetch_all(cur)}
    return rows, total, grouped


async def list_admin_audit(*, actor_id: str | None, action: str | None, target_type: str | None, target_id: str | None, start: datetime | None,
                           end: datetime | None, limit: int, offset: int, summary: bool) -> tuple[list[dict[str, Any]], int, dict[str, Any] | None]:
    return await db.run(_admin_audit_sync, actor_id, action, target_type, target_id, start, end, limit, offset, summary)


# ---------------------------------------------------------------- GET /api/admin/token-ledger (LLM cost, from AgentAuditLog.executionMeta)
def _sum_meta(key: str) -> str:
    return "COALESCE(SUM((\"executionMeta\"->>'" + key + "')::numeric), 0)"


def _count_status(status: str) -> str:
    return "COUNT(*) FILTER (WHERE \"executionMeta\"->>'status' = '" + status + "')"


_USAGE_COLUMNS = ", ".join([
    "COUNT(*) AS runs", _sum_meta("attempts") + " AS api_calls", _sum_meta("input_tokens") + " AS input_tokens",
    _sum_meta("output_tokens") + " AS output_tokens", _sum_meta("thinking_tokens") + " AS thinking_tokens", _sum_meta("cost_usd") + " AS cost_usd",
    _sum_meta("cache_creation_input_tokens") + " AS cache_creation_input_tokens", _sum_meta("cache_read_input_tokens") + " AS cache_read_input_tokens",
    "COUNT(*) FILTER (WHERE \"executionMeta\"->>'cost_usd' IS NULL) AS rows_missing_cost",
    _count_status("success") + " AS success", _count_status("failed") + " AS failed", _count_status("blocked_by_kill_switch") + " AS blocked",
])


def _usage_sync(start: datetime, end: datetime, agent_id: str | None, group_by: str, include_payouts: bool
                ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    clauses = ['"executionMeta" IS NOT NULL', 'jsonb_typeof("executionMeta") = \'object\'', '"timestamp" >= %s', '"timestamp" < %s']
    params: list[Any] = [start, end]
    if agent_id:
        clauses.append('"agentId" = %s')
        params.append(agent_id)
    where = " WHERE " + " AND ".join(clauses)
    key = USAGE_GROUPS[group_by]
    order = "k" if group_by == "day" else "cost_usd DESC, k"
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_USAGE_COLUMNS} FROM "AgentAuditLog"{where}', params)
        totals = db.fetch_all(cur)[0]
        cur.execute(f'SELECT {key} AS k, {_USAGE_COLUMNS} FROM "AgentAuditLog"{where} GROUP BY {key} ORDER BY {order} LIMIT 100', params)
        groups = db.fetch_all(cur)
        payouts: dict[str, Any] | None = None
        if include_payouts:  # the donation payout ledger: a DIFFERENT thing from LLM cost, read separately and never added into the totals
            window = 'WHERE "createdAt" >= %s AND "createdAt" < %s'
            cur.execute(f'SELECT COUNT(*) AS n, COALESCE(SUM("amount"), 0) AS amount FROM "TokenLedger" {window}', [start, end])
            head = db.fetch_all(cur)[0]
            cur.execute(f'SELECT "kind" AS k, COALESCE(SUM("amount"), 0) AS amount FROM "TokenLedger" {window} GROUP BY "kind" ORDER BY "kind" LIMIT 50', [start, end])
            payouts = {"rows": int(head["n"]), "total_amount": int(head["amount"]), "by_kind": {r["k"]: int(r["amount"]) for r in db.fetch_all(cur)}}
    return totals, groups, payouts


async def usage_summary(*, start: datetime, end: datetime, agent_id: str | None, group_by: str, include_payouts: bool
                        ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    return await db.run(_usage_sync, start, end, agent_id, group_by, include_payouts)


# ---------------------------------------------------------------- GET /api/admin/agents/status (the database half; the kill state comes from kill_switch)
def _agent_health_sync(agent_ids: list[str], since: datetime) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    marks = ",".join(["%s"] * len(agent_ids))
    in_window = '"timestamp" >= %s AND "executionMeta" IS NOT NULL'
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT "agentId","resetEpoch","lastReset","constitutionalViolations" FROM "AgentState" WHERE "agentId" IN ({marks})', tuple(agent_ids))
        states = {r["agentId"]: r for r in db.fetch_all(cur)}
        cur.execute(
            'SELECT "agentId", MAX("timestamp") AS last_activity, '
            f'COUNT(*) FILTER (WHERE {in_window}) AS runs, '
            f"COUNT(*) FILTER (WHERE {in_window} AND \"executionMeta\"->>'status' = 'success') AS success, "
            f"COUNT(*) FILTER (WHERE {in_window} AND \"executionMeta\"->>'status' = 'failed') AS failed, "
            f"COUNT(*) FILTER (WHERE {in_window} AND \"executionMeta\"->>'status' = 'blocked_by_kill_switch') AS blocked, "
            f"COUNT(*) FILTER (WHERE \"humanAction\" = 'Pending' AND {_HAS_REQUEST}) AS pending_authorizations "
            f'FROM "AgentAuditLog" WHERE "agentId" IN ({marks}) GROUP BY "agentId"', tuple([since] * 4 + list(agent_ids)))
        activity = {r["agentId"]: r for r in db.fetch_all(cur)}
    return states, activity


async def agent_health(agent_ids: list[str], since: datetime) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    return await db.run(_agent_health_sync, list(agent_ids), since)


# ---------------------------------------------------------------- GET /api/admin/escalations (four sources, one bounded read each)
def _escalations_sync(kinds: list[str], risk_level: str | None, agent_id: str | None, cap: int) -> dict[str, Any]:
    rows: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = dict.fromkeys(ESCALATION_KINDS, 0)  # what is pending in each source (the filters apply)
    listed: dict[str, int] = dict.fromkeys(ESCALATION_KINDS, 0)  # what the feed can list (an authorization already under an open notification is not listed twice)
    with db.transaction() as conn:
        cur = conn.cursor()

        def one(statement: str, params: list[Any]) -> int:
            cur.execute(statement, params)
            return int(cur.fetchone()[0])

        # 1. the CEO's notifications (a CRITICAL decision the COO escalated)
        clauses, params = [OPEN_NOTIFICATIONS], []
        for column, value in (("riskLevel", risk_level), ("agentId", agent_id)):
            if value:
                clauses.append(f'"{column}" = %s')
                params.append(value)
        where = " WHERE " + " AND ".join(clauses)
        counts["notification"] = listed["notification"] = one(f'SELECT COUNT(*) FROM "CeoNotification"{where}', params)
        if "notification" in kinds and counts["notification"]:
            cur.execute('SELECT "id","auditId","agentId","title","riskLevel","status","createdAt" '
                        f'FROM "CeoNotification"{where} ORDER BY "createdAt" DESC, "id" DESC LIMIT %s', [*params, cap])
            rows["notification"] = db.fetch_all(cur)
        unread = one('SELECT COUNT(*) FROM "CeoNotification" WHERE "status" = %s', ["unread"])

        # 2. authorizations still waiting for a decision, minus those already shown through an open notification
        clauses, params = ['"humanAction" = \'Pending\'', _HAS_REQUEST], []
        if risk_level:
            clauses.append('"authorizationRequest"->>\'risk_level\' = %s')
            params.append(risk_level)
        if agent_id:
            clauses.append('"agentId" = %s')
            params.append(agent_id)
        not_notified = '"id" NOT IN (SELECT "auditId" FROM "CeoNotification" WHERE "auditId" IS NOT NULL AND ' + OPEN_NOTIFICATIONS + ")"
        where = " WHERE " + " AND ".join(clauses)
        counts["authorization"] = one(f'SELECT COUNT(*) FROM "AgentAuditLog"{where}', params)
        listed["authorization"] = one(f'SELECT COUNT(*) FROM "AgentAuditLog"{where} AND {not_notified}', params)
        if "authorization" in kinds and listed["authorization"]:
            cur.execute('SELECT "id","agentId","timestamp","authorizationRequest"->>\'action_summary\' AS title, "authorizationRequest"->>\'risk_level\' AS risk_level '
                        f'FROM "AgentAuditLog"{where} AND {not_notified} ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', [*params, cap])
            rows["authorization"] = db.fetch_all(cur)

        # 3. Council sessions that ended waiting for the CEO. A session has no agent and no risk level, so those filters leave none.
        if not risk_level and not agent_id:
            where = ' WHERE "status" IN (\'ESCALATED_TO_CEO\', \'NEEDS_CEO_INPUT\') AND "humanAction" = \'Pending\''
            counts["council"] = listed["council"] = one(f'SELECT COUNT(*) FROM "CouncilSessionLog"{where}', [])
            if "council" in kinds and counts["council"]:
                cur.execute('SELECT "id","status",COALESCE("completedAt","startedAt") AS created '
                            f'FROM "CouncilSessionLog"{where} ORDER BY "startedAt" DESC, "id" DESC LIMIT %s', [cap])
                rows["council"] = db.fetch_all(cur)

        # 4. escalated donations. A donation has no agent.
        if not agent_id:
            clauses, params = ['"status" = \'pending_escalation\''], []
            if risk_level:
                clauses.append('"riskLevel" = %s')
                params.append(risk_level)
            where = " WHERE " + " AND ".join(clauses)
            counts["donation"] = listed["donation"] = one(f'SELECT COUNT(*) FROM "NegativeDonationStaging"{where}', params)
            if "donation" in kinds and counts["donation"]:
                cur.execute('SELECT "signature","riskLevel","status","createdAt" '
                            f'FROM "NegativeDonationStaging"{where} ORDER BY "createdAt" DESC, "id" DESC LIMIT %s', [*params, cap])
                rows["donation"] = db.fetch_all(cur)
    return {"rows": rows, "counts": counts, "listed": listed, "unread": unread}


async def list_escalations(*, kinds: list[str], risk_level: str | None, agent_id: str | None, cap: int) -> dict[str, Any]:
    return await db.run(_escalations_sync, list(kinds), risk_level, agent_id, cap)

