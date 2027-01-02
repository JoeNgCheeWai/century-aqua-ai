"""
The user-feedback store: table ``UserFeedback`` (frontend/prisma/migrations/20270102130000_add_user_feedback). One row per answer a user has rated; written by POST /api/feedback
(app/api/feedback.py), read by nothing yet (it is the record the learning loop and a later training-data step will use).

ONE STATEMENT DECIDES. ``record`` checks that the answer exists and belongs to the caller, then inserts with ``ON CONFLICT ("runId") DO NOTHING``, in one transaction. The unique index on
``runId`` is what makes "one piece of feedback per answer" true: two requests racing for the same answer cannot both insert, and the loser is told ``duplicate`` (the endpoint's 409).
There is no check-then-insert gap to get wrong.

``runId`` is the answer's ``AgentAuditLog.id`` (the ``audit_id`` every executive response carries) as text, canonical ("7", never "07"). An answer that does not exist and an answer that
belongs to someone else are the SAME result (``not_found``), so a caller cannot probe which ids exist or whose they are. Ownership is the audit row's own ``userId``.

NEVER returns a half answer: it returns a ``Recorded`` or raises ``FeedbackUnavailable`` with a short reason code (no text from the database, no secret) that the endpoint turns into a 503.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any

from app.governance import db

logger = logging.getLogger(__name__)

RATINGS = {"up": "UP", "down": "DOWN"}  # the API's words -> the FeedbackRating enum
TIMEOUT_SECONDS = 5.0
MAX_AUDIT_ID = 2_147_483_647  # AgentAuditLog.id is a 32-bit Int: a larger number cannot be an answer
_RUN_ID = re.compile(r"[0-9]{1,10}")
UNDEFINED_TABLE, UNDEFINED_OBJECT = "42P01", "42704"  # Postgres: the table (or the enum type) is not there, i.e. the migration is not applied


class FeedbackUnavailable(Exception):
    """Feedback cannot be stored right now. ``reason`` is one of: database_not_configured, migration_missing, timeout, database_error."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Recorded:
    status: str  # created | duplicate | not_found
    feedback_id: str = ""
    agent_id: str = ""


def _sqlstate(exc: BaseException) -> str:
    first = exc.args[0] if exc.args else None
    return str(first.get("C", "")) if isinstance(first, dict) else ""


def _record_sync(audit_id: int, rating: str, comment: str | None, user_id: str) -> Recorded:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "userId","agentId" FROM "AgentAuditLog" WHERE "id" = %s', (audit_id,))
        rows = db.fetch_all(cur)
        if not rows or rows[0]["userId"] != user_id:
            return Recorded("not_found")  # no such answer, or not this caller's: the same answer, on purpose
        cur.execute(
            'INSERT INTO "UserFeedback" ("id","runId","rating","comment","userId") VALUES (%s,%s,CAST(%s AS "FeedbackRating"),%s,%s) ON CONFLICT ("runId") DO NOTHING RETURNING "id"',
            (str(uuid.uuid4()), str(audit_id), rating, comment, user_id),
        )
        made = db.fetch_all(cur)
        if not made:
            return Recorded("duplicate")  # the unique runId already has its row
        return Recorded("created", str(made[0]["id"]), str(rows[0]["agentId"]))


async def record(run_id: str, rating: str, comment: str | None, user_id: str) -> Recorded:
    """
    Store ``user_id``'s ``rating`` ("up" or "down") and optional ``comment`` for the answer ``run_id`` (its audit id, as digits). Returns a Recorded, or raises FeedbackUnavailable.
    The comment is stored as given: the caller has already redacted it (api/feedback.clean_comment).
    """
    if rating not in RATINGS:
        raise ValueError("rating must be 'up' or 'down'")  # the API validates this first; reaching here is a bug in the caller
    if not db.is_configured():
        raise FeedbackUnavailable("database_not_configured")
    if not _RUN_ID.fullmatch(run_id or "") or int(run_id) > MAX_AUDIT_ID:
        return Recorded("not_found")  # not the id of any answer; never sent to the database
    try:
        return await asyncio.wait_for(db.run(_record_sync, int(run_id), RATINGS[rating], comment, user_id), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise FeedbackUnavailable("timeout") from exc
    except Exception as exc:
        state = _sqlstate(exc)
        logger.error("feedback store: could not record feedback (%s %s)", type(exc).__name__, state)
        raise FeedbackUnavailable("migration_missing" if state in (UNDEFINED_TABLE, UNDEFINED_OBJECT) else "database_error") from exc
