"""
The founder console's database reads (GET /api/agents/status, /api/system/pulse, /api/audit/recent; see app/api/founder_console.py).

SELECT statements only: nothing here writes, and nothing returns a question, an answer, a memo or a memory's text. Values are always bound parameters. Raw SQL through pg8000 like
admin_store.py; column names are camelCase quoted identifiers (Prisma). Every function is synchronous and short; the async wrappers run them with ``db.run``.

MINIMUM DATA. AdminAuditLog.details can hold free text (a boardroom row carries the question), so the audit read does not select ``details`` at all: it pulls the five keys the console
shows (status, tier and three token counts) straight out of the JSON with ``->>``. The rest of the document never leaves the database.

A database problem RAISES (the endpoint turns it into a 503). An empty answer would tell the founder that nothing is happening.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.governance import admin_store, council_store, db

RUNNING_WINDOW_SECONDS = council_store.ORPHAN_AFTER_SECONDS  # a RUNNING council row older than this is an orphan of a restart (council_store), not a session in progress
MAX_RUNNING_SESSIONS = 50  # the live cap is 3 (council.MAX_CONCURRENT_SESSIONS); this only bounds a read
_PENDING_REQUEST = '"humanAction" = \'Pending\' AND ' + admin_store._HAS_REQUEST  # an authorization request that is still waiting for a person


# ---------------------------------------------------------------- GET /api/agents/status
def _agent_snapshot_sync(agent_ids: list[str], now: datetime) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    marks = ",".join(["%s"] * len(agent_ids))
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT "agentId", MAX("timestamp") AS last_activity, '
            f'COUNT(*) FILTER (WHERE {_PENDING_REQUEST}) AS pending_authorizations '
            f'FROM "AgentAuditLog" WHERE "agentId" IN ({marks}) GROUP BY "agentId"', tuple(agent_ids))
        activity = {r["agentId"]: r for r in db.fetch_all(cur)}
        cur.execute(
            'SELECT "participatingAgents", "query", "startedAt" FROM "CouncilSessionLog" '
            'WHERE "status" = CAST(%s AS "CouncilStatus") AND "startedAt" >= %s ORDER BY "startedAt" DESC, "id" DESC LIMIT %s',
            ("RUNNING", now - timedelta(seconds=RUNNING_WINDOW_SECONDS), MAX_RUNNING_SESSIONS))
        running = db.fetch_all(cur)
    return activity, running


async def agent_snapshot(agent_ids: list[str], now: datetime) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """({agent id: {last_activity, pending_authorizations}}, the council sessions RUNNING now, newest first). Only agents that have an AgentAuditLog row are in the first dict."""
    return await db.run(_agent_snapshot_sync, list(agent_ids), now)


# ---------------------------------------------------------------- GET /api/system/pulse
def _pulse_numbers_sync(day_start: datetime, month_start: datetime) -> tuple[int, int, int]:
    # input_tokens and output_tokens are the executors' own totals (thinking tokens are inside output_tokens, cache reads and writes inside input_tokens), so their sum counts each token once.
    tokens = ("COALESCE((\"executionMeta\"->>'input_tokens')::numeric, 0) + COALESCE((\"executionMeta\"->>'output_tokens')::numeric, 0)")
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT COALESCE(SUM(t.n) FILTER (WHERE t."timestamp" >= %s), 0) AS today, COALESCE(SUM(t.n), 0) AS month '
            f'FROM (SELECT "timestamp", {tokens} AS n FROM "AgentAuditLog" '
            'WHERE "executionMeta" IS NOT NULL AND jsonb_typeof("executionMeta") = \'object\' AND "timestamp" >= %s) t', (day_start, month_start))
        row = db.fetch_all(cur)[0]
        cur.execute('SELECT COUNT(*) FROM "ExecutiveMemory" WHERE "status" = %s', ("active",))
        episodic = int(cur.fetchone()[0])
    return int(row["today"]), int(row["month"]), episodic


async def pulse_numbers(day_start: datetime, month_start: datetime) -> tuple[int, int, int]:
    """(tokens used since ``day_start``, tokens used since ``month_start``, active executive memories). The month figure is the calendar month to date, in UTC."""
    return await db.run(_pulse_numbers_sync, day_start, month_start)


# ---------------------------------------------------------------- GET /api/audit/recent
def _recent_events_sync(limit: int) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT "id","actorId","action","targetType","targetId","timestamp", '
            "\"details\"->>'status' AS d_status, \"details\"->>'tier' AS d_tier, \"details\"->>'final_token_count' AS d_final_tokens, "
            "\"details\"->>'input_tokens' AS d_input_tokens, \"details\"->>'output_tokens' AS d_output_tokens "
            'FROM "AdminAuditLog" ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', (limit,))
        return db.fetch_all(cur)


async def recent_events(limit: int) -> list[dict[str, Any]]:
    """The newest ``limit`` AdminAuditLog rows (newest first), with only the columns and JSON keys the console shows."""
    return await db.run(_recent_events_sync, limit)
