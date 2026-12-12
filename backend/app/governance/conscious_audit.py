"""
The audit trail for the CONSCIOUS LAYER: ONE AdminAuditLog row per event, three actions.

    sentiment_detected   a message was classified (sentiment, confidence, how it was decided)
    tone_adjusted        a tone profile was chosen for it (sentiment, format, word limit, whether the user's history shaped it)
    feedback_recorded    a feedback signal about the previous answer was recorded (positive or negative)

    audit_id = await log_event("sentiment_detected", {"sentiment": "frustrated", ...}, message, user_id)      -> the row's id as text, or None

PRIVACY. A row holds a message's LENGTH and a short HASH, never its text, and the user as a short hash, never the raw id (the id can be an email address). The sentiment's ``reasoning`` is the
classifier's few words and is clipped; the details never hold a quote of the message. Nothing the model writes can add a key: only the fields named in ALLOWED_DETAILS are kept.

Like the other audit writes (conflict_audit, immune_guardrails) it NEVER RAISES and never waits longer than AUDIT_TIMEOUT_SECONDS: a slow or missing database must not add latency or an error to the
answer it is recording. With no database configured it is a no-op.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from app.governance import db

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_TARGET, AUDIT_TIMEOUT_SECONDS = "conscious_layer", "ConsciousEvent", 3.0
SENTIMENT_ACTION, TONE_ACTION, FEEDBACK_ACTION = "sentiment_detected", "tone_adjusted", "feedback_recorded"
ACTIONS = (SENTIMENT_ACTION, TONE_ACTION, FEEDBACK_ACTION)
MAX_TEXT_CHARS = 120
ALLOWED_DETAILS = {  # action -> the only keys its row may carry
    SENTIMENT_ACTION: ("sentiment", "confidence", "reasoning", "source", "model_calls"),
    TONE_ACTION: ("sentiment", "format_preference", "max_word_count", "memory_used", "instructions_chars"),
    FEEDBACK_ACTION: ("signal", "context", "recorded_in_memory"),
}


def _hash(text: str, length: int) -> str | None:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length] if text else None


def build_details(action: str, fields: dict[str, Any], message: str = "", user_id: str = "") -> dict[str, Any]:
    """The JSON for the row's ``details``. Pure: no database, no model. Only the action's allowed keys, strings clipped, the message as a length and a short hash, the user as a short hash."""
    text = message if isinstance(message, str) else ""
    kept: dict[str, Any] = {}
    for key in ALLOWED_DETAILS.get(action, ()):
        value = fields.get(key)
        kept[key] = " ".join(value.split())[:MAX_TEXT_CHARS] if isinstance(value, str) else value if isinstance(value, (int, float, bool)) or value is None else str(value)[:MAX_TEXT_CHARS]
    return {**kept, "message_chars": len(text), "message_hash": _hash(text, 16), "user_hash": _hash(str(user_id).strip(), 12) if isinstance(user_id, str) and user_id.strip() else None}


def _write_sync(action: str, details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (AUDIT_ACTOR, action, AUDIT_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


async def log_event(action: str, fields: dict[str, Any], message: str = "", user_id: str = "") -> str | None:
    """Write one row and return its id as text, or None (an unknown action, no database, a timeout or any database error). NEVER RAISES."""
    try:
        if action not in ACTIONS or not db.is_configured():
            return None
        details = build_details(action, fields if isinstance(fields, dict) else {}, message, user_id)
        return await asyncio.wait_for(db.run(_write_sync, action, details, details["message_hash"] or action, datetime.now(timezone.utc)), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:  # includes asyncio.TimeoutError. Only the type: the text can carry request data.
        logger.error("conscious_audit: the %s row could not be written (%s)", action, type(exc).__name__)
        return None
