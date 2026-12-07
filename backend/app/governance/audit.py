"""
AgentAuditLog and AgentState writes (Clause 6, ACCOUNTABILITY).

Every executive-agent response is recorded: who asked, the question, the answer,
an automatic constitutional score, the sources, and what the human decided (it
starts as 'Pending'; a person changes it later). Audit rows are NEVER deleted by
the kill switch: accountability must survive a reset.

Failure policy: recording must not take an answer away from the user, so
``record_response`` logs and swallows database errors and returns None. The
caller is told whether the entry was saved, and the response includes that fact.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.governance import db
from app.governance.scoring import REVIEW_THRESHOLD, Score, score_response

logger = logging.getLogger(__name__)

HUMAN_ACTIONS = ("Approved", "Modified", "Rejected", "Pending")
MAX_BUFFER = 20  # exchanges kept in AgentState.conversationHistory
MAX_FIELD_CHARS = 20000  # a stored query/response is cut at this length


def _clip(text: str) -> str:
    return text if len(text) <= MAX_FIELD_CHARS else text[:MAX_FIELD_CHARS] + " [truncated]"


def _record_sync(
    agent_id: str,
    user_id: str,
    query: str,
    response: str,
    sources: list[str],
    score: Score,
    now: datetime,
    reasoning_chain: list[str],
    scenarios: dict[str, Any] | None,
    pre_consultation_requests: dict[str, Any] | None,
    authorization_request: dict[str, Any] | None = None,
    execution_meta: dict[str, Any] | None = None,
) -> int:
    """One transaction: insert the audit row, update the agent's rolling buffer and violation count."""
    violation = 1 if score.needs_review else 0
    entry = {"at": now.isoformat(), "userId": user_id, "query": _clip(query)[:2000], "reply": _clip(response)[:4000]}

    columns = (
        '"agentId","userId","query","response","constitutionalScore","sourcesCited",'
        '"reasoningChain","scenarios","preConsultationRequests"'
    )
    placeholders = "%s,%s,%s,%s,%s,%s,CAST(%s AS text[]),CAST(%s AS jsonb),CAST(%s AS jsonb)"
    values: list[Any] = [
        agent_id,
        user_id,
        _clip(query),
        _clip(response),
        score.score,
        sources,
        # Written as a Postgres array literal: a Python [] has no element type for the driver to infer.
        db.text_array_param(reasoning_chain),
        # SQL NULL (not the JSON value null) when there are no scenarios.
        None if scenarios is None else db.json_param(scenarios),
        None if pre_consultation_requests is None else db.json_param(pre_consultation_requests),
    ]
    # The authorizationRequest column is named in the INSERT ONLY when there is a request (a CTO change
    # request). Every other row (all CAO and COO answers) is written exactly as before, so those agents keep
    # being audit-logged even if the backend is deployed before the database migration that adds this column.
    # Only a CTO change request needs the column to exist. The omitted column is SQL NULL by default.
    if authorization_request is not None:
        columns += ',"authorizationRequest"'
        placeholders += ",CAST(%s AS jsonb)"
        values.append(db.json_param(authorization_request))
    # The executionMeta column is named in the INSERT ONLY when the caller sends telemetry (today: the CTO), for the same deploy-order reason as above.
    # record_response retries without it if the column does not exist yet, so telemetry can never cost an answer its audit row.
    if execution_meta is not None:
        columns += ',"executionMeta"'
        placeholders += ",CAST(%s AS jsonb)"
        values.append(db.json_param(execution_meta))
    columns += ',"humanAction","timestamp"'
    placeholders += ',CAST(%s AS "HumanAction"),%s'
    values += ["Pending", db.naive_utc(now)]

    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'INSERT INTO "AgentAuditLog" ({columns}) VALUES ({placeholders}) RETURNING id', tuple(values))
        audit_id = cur.fetchone()[0]
        # Create the agent's state row on first use, then append to its bounded buffer.
        cur.execute(
            'INSERT INTO "AgentState" ("agentId","conversationHistory","resetEpoch","constitutionalViolations","updatedAt") '
            "VALUES (%s,CAST('[]' AS jsonb),0,0,%s) ON CONFLICT (\"agentId\") DO NOTHING",
            (agent_id, db.naive_utc(now)),
        )
        cur.execute(
            'UPDATE "AgentState" SET "conversationHistory" = '
            "(SELECT COALESCE(jsonb_agg(e ORDER BY n), CAST('[]' AS jsonb)) FROM ("
            '  SELECT e, n FROM jsonb_array_elements("conversationHistory" || CAST(%s AS jsonb)) WITH ORDINALITY AS t(e, n)'
            "  ORDER BY n DESC LIMIT %s) last_n), "
            '"constitutionalViolations" = "constitutionalViolations" + %s, "updatedAt" = %s WHERE "agentId" = %s',
            (db.json_param([entry]), MAX_BUFFER, violation, db.naive_utc(now), agent_id),
        )
        return int(audit_id)


def _undefined_column(exc: BaseException) -> bool:
    """Postgres 42703: a column the INSERT names does not exist (its migration has not been applied to this database yet)."""
    first = exc.args[0] if exc.args else None
    return isinstance(first, dict) and first.get("C") == "42703"


async def record_response(
    agent_id: str,
    user_id: str,
    query: str,
    response: str,
    sources: list[str],
    now: datetime | None = None,
    score: Score | None = None,
    reasoning_chain: list[str] | None = None,
    scenarios: dict[str, Any] | None = None,
    pre_consultation_requests: dict[str, Any] | None = None,
    authorization_request: dict[str, Any] | None = None,
    execution_meta: dict[str, Any] | None = None,
) -> tuple[int | None, Score]:
    """
    Score and record one response. Returns (audit_id or None, score).
    ``audit_id`` is None when the database was unavailable (logged, never raised).
    Pass ``score`` when the caller scored the model's raw text before adding its own notes.

    ``reasoning_chain``, ``scenarios`` and ``pre_consultation_requests`` are the CAO's
    Phase 1 structured output. All are optional so other agents can log without them:
    an absent chain is stored as an empty array and absent JSON as SQL NULL.

    ``authorization_request`` is the CTO's Authorization Workflow object (Phase 3), stored whole in
    AgentAuditLog.authorizationRequest so a human-approval view can read it. It is None for every
    answer that proposes no change, which stores SQL NULL (the column is then not even named in the INSERT).

    ``execution_meta`` is optional telemetry about how the answer was produced (the CTO sends tool rounds, duration, stop reason and format findings), stored
    in AgentAuditLog.executionMeta. None (every other caller) stores SQL NULL and does not name the column. If the column does not exist yet, the row is
    recorded again without it, so the answer is never left unrecorded because of its telemetry.
    """
    score = score or score_response(response)
    when = now or datetime.now(timezone.utc)
    if not db.is_configured():
        logger.warning("audit: governance database not configured; response for %s not recorded", agent_id)
        return None, score
    try:
        row = (
            agent_id,
            user_id or "unknown",
            query,
            response,
            sources,
            score,
            when,
            list(reasoning_chain or []),
            scenarios,
            pre_consultation_requests,
            authorization_request,
        )
        try:
            audit_id = await db.run(_record_sync, *row, execution_meta)
        except Exception as exc:
            if execution_meta is None or not _undefined_column(exc):
                raise
            logger.warning("audit: AgentAuditLog.executionMeta does not exist yet (apply the add_execution_meta_and_agent_kill_state migration); "
                           "recorded the %s response without its telemetry", agent_id)
            audit_id = await db.run(_record_sync, *row, None)
        if score.needs_review:
            logger.warning("audit: %s response scored %s (< %s): %s", agent_id, score.score, REVIEW_THRESHOLD, "; ".join(score.findings))
        if authorization_request is not None:
            await _log_plan_submitted(audit_id, agent_id, authorization_request)
        return audit_id, score
    except Exception as exc:
        logger.error("audit: could not record %s response (%s)", agent_id, type(exc).__name__)
        return None, score


async def _log_plan_submitted(audit_id: int, agent_id: str, request: dict[str, Any]) -> None:
    """The AUTOMATIC ``plan_submitted`` event (task_events): the executive's own audit log and the COO's. Never raises, never delays the answer for long."""
    try:
        from app.governance import task_events

        await task_events.record(audit_id, agent_id, "plan_submitted", risk=request.get("risk_level"), action=request.get("action_summary"),
                                 via=request.get("submitted_via") or "answer")
    except Exception as exc:
        logger.error("audit: could not log the plan_submitted event for #%s (%s)", audit_id, type(exc).__name__)


def _set_human_action_sync(audit_id: int, action: str) -> bool:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('UPDATE "AgentAuditLog" SET "humanAction" = CAST(%s AS "HumanAction") WHERE id = %s', (action, audit_id))
        return cur.rowcount == 1


async def set_human_action(audit_id: int, action: str) -> bool:
    """Record what the human decided. Returns False if the entry does not exist."""
    if action not in HUMAN_ACTIONS:
        raise ValueError(f"humanAction must be one of {HUMAN_ACTIONS}")
    return await db.run(_set_human_action_sync, audit_id, action)


def _epoch_sync(agent_id: str) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "resetEpoch" FROM "AgentState" WHERE "agentId" = %s', (agent_id,))
        row = cur.fetchone()
        return int(row[0]) if row else 0


async def current_epoch(agent_id: str) -> int | None:
    """The agent's reset epoch (0 if never used), or None if the database is unavailable."""
    if not db.is_configured():
        return None
    try:
        return await db.run(_epoch_sync, agent_id)
    except Exception as exc:
        logger.error("audit: could not read reset epoch for %s (%s)", agent_id, type(exc).__name__)
        return None


def snapshot_sync(agent_id: str) -> dict[str, Any] | None:
    """The agent's AgentState row as a dict (used by the kill-switch endpoint and tests)."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT "agentId","conversationHistory","resetEpoch","lastReset","constitutionalViolations" FROM "AgentState" WHERE "agentId" = %s',
            (agent_id,),
        )
        rows = db.fetch_all(cur)
        return rows[0] if rows else None


# ---------------------------------------------------------------------------------------- Orchestrator executions
# One AgentAuditLog row per agent the Orchestrator's LLM executor ran (or refused to run), with the facts of the run in the executionMeta
# column. These rows are written by record_execution, NOT record_response, on purpose: a failed or blocked run is not a constitutional
# violation and must not be counted as one, and an execution row must not push anything into the agent's AgentState conversation buffer.
EXECUTION_STATUSES = ("success", "failed", "blocked_by_kill_switch")
PREVIEW_CHARS = 50  # query_preview is the first 50 characters of the query
MAX_ERROR_CHARS = 200

_INSERT_EXECUTION = (
    'INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","sourcesCited","reasoningChain",'
    '"executionMeta","humanAction","timestamp") '
    'VALUES (%s,%s,%s,%s,%s,CAST(%s AS text[]),CAST(%s AS text[]),CAST(%s AS jsonb),CAST(%s AS "HumanAction"),%s) RETURNING id'
)


def execution_meta(
    *,
    orchestration_id: str | None,
    status: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    attempts: int,
    error: str | None,
    user_tier: str,
    query_preview: str,
    model: str | None = None,
    attempt_log: list[dict[str, Any]] | None = None,
    thinking_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> dict[str, Any]:
    """
    The executionMeta object. ``attempts`` is the number of API calls made; ``error`` is a short code, never raw provider text.

    ``thinking_tokens`` is the part of ``output_tokens`` the model spent on hidden thinking (usage.output_tokens_details.thinking_tokens), summed
    over every attempt. It is recorded because thinking counts against max_tokens: a model that thinks can use up a whole cap before it writes
    one visible word, and without this number that looks like "the answer was too long".

    ``cache_creation_input_tokens`` and ``cache_read_input_tokens`` are the parts of ``input_tokens`` that were written to and read from Anthropic's
    prompt cache (``input_tokens`` is the TOTAL input, so the uncached part is the difference). ``cache_hit`` is true when anything was read.
    They are 0 for a call that did not use the cache, and for every row written before prompt caching existed (those rows simply lack the keys).
    """
    if status not in EXECUTION_STATUSES:
        raise ValueError(f"execution status must be one of {EXECUTION_STATUSES}")
    return {
        "orchestration_id": orchestration_id,
        "status": status,
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "thinking_tokens": int(thinking_tokens or 0),
        "cache_creation_input_tokens": max(0, int(cache_creation_input_tokens or 0)),
        "cache_read_input_tokens": max(0, int(cache_read_input_tokens or 0)),
        "cache_hit": int(cache_read_input_tokens or 0) > 0,
        "cost_usd": round(float(cost_usd), 6),
        "attempts": int(attempts),
        "error": None if error is None else str(error)[:MAX_ERROR_CHARS],
        "user_tier": user_tier,
        "query_preview": (query_preview or "")[:PREVIEW_CHARS],
        "model": model,
        "attempt_log": list(attempt_log or []),
    }


def _record_execution_sync(agent_id: str, user_id: str, query: str, response: str, score: int, meta: dict[str, Any], now: datetime) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            _INSERT_EXECUTION,
            (agent_id, user_id, _clip(query), _clip(response), score, db.text_array_param([]), db.text_array_param([]),
             db.json_param(meta), "Pending", db.naive_utc(now)),
        )
        return int(db.fetch_all(cur)[0]["id"])


async def record_execution(
    agent_id: str, user_id: str, query: str, response: str, meta: dict[str, Any], now: datetime | None = None
) -> int | None:
    """
    Record one executor run. Returns the audit id, or None when the database is unavailable. NEVER RAISES: auditing is non-blocking, so a
    database problem is logged and the execution carries on (the caller is told whether the row was saved by the None).

    The constitutional score is the usual surface check for an answer that was produced ("success"). A failed or blocked run produced no
    answer to score, so it is stored as 0: that is an honest "nothing to score", and it makes those rows show up in the review list.
    """
    if not db.is_configured():
        logger.warning("audit: governance database not configured; the %s execution was not recorded", agent_id)
        return None
    try:
        score = score_response(response).score if meta.get("status") == "success" else 0
        return await db.run(_record_execution_sync, agent_id, user_id or "unknown", query, response, score, meta, now or datetime.now(timezone.utc))
    except Exception as exc:
        logger.error("audit: could not record the %s execution (%s)", agent_id, type(exc).__name__)
        return None

