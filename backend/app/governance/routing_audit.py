"""
THE AUDIT TRAIL FOR THE QWEN ROUTING TIER (immune_routing.tier2): ONE AdminAuditLog row, action ``immune_routing_decision``, for each message the Qwen tier looked at, and one for each message Haiku let
through while the Qwen tier is on.

    record(tier, decision, confidence, reasoning, query=...)      NEVER RAISES; a no-op with no database or while both ENABLE_QWEN_ROUTING and ENABLE_CLAUDE_ROUTING are off

WHY A NEW ACTION, NOT ``immune_system_triggered``. That action is read by the COO's review_immune_flags tool and GET /api/admin/immune-stats, which COUNT every row as something blocked or flagged. A row for
every ALLOWED message would swamp them. The decisions that block still also write the existing ``immune_system_triggered`` row (chief_of_staff._immune_screen), so a block has two rows: the screen's and this one.
What a row holds (``details``): tier (regex | qwen | claude | haiku), decision (block | allow | escalate | fallback | fail_open), confidence, the model's one-line reasoning (clipped, and it is MODEL TEXT: it can echo words of the
message), the query length and a short hash (never the query), and for the Qwen tier the category, for the Claude tier the verdict and attack type, and for both whether the call failed, its latency and its ESTIMATED cost. GET /api/admin/audit shows this action's
details as redacted: its key list (admin_store.DETAIL_KEYS) does not include it.
A SECOND ACTION, ``routing_threshold_adjusted`` (record_threshold_change): one row each time routing_optimizer moves a tier's confidence threshold: tier, from, to, direction, block_rate, samples. Numbers and fixed
words only. Also redacted by GET /api/admin/audit, and not read by the COO's immune tools.
A THIRD ACTION, ``tier4_routing_decision`` (record_tier4_decision): one row for each Tier 4 consultation routing decision of tier4_classifier.py (qwen4-max or claude-opus): tier "tier4_inference", model, reason,
confidence, complexity_score, how it was decided (heuristic | model | fallback), the threshold, the query length and a short hash (never the query). The reason is built by code from signal names, never from model text.
Deliberately NOT ``immune_routing_decision``: those rows describe the security screen and are counted as such. Written whenever a database is configured (it does not depend on the Qwen or Claude screen switches).
Also redacted by GET /api/admin/audit.
THE WRITE IS A BACKGROUND THREAD, so a database that is slow adds nothing to the message's latency; a write that fails is logged (its error type only) and dropped. BACKGROUND is False in tests.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from datetime import datetime, timezone
from typing import Any

from app.governance import claude_client, db, qwen_client

logger = logging.getLogger(__name__)

AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "immune_system", "immune_routing_decision", "RoutingDecision"
THRESHOLD_ACTION, THRESHOLD_TARGET = "routing_threshold_adjusted", "RoutingThreshold"  # one row each time routing_optimizer moves a tier's confidence threshold
THRESHOLD_KEYS = ("tier", "from", "to", "direction", "block_rate", "samples")
TIER4_ACTOR, TIER4_ACTION, TIER4_TARGET, TIER4_TIER = "tier4_classifier", "tier4_routing_decision", "Tier4Routing", "tier4_inference"
TIER4_KEYS = ("tier", "model", "reason", "confidence", "complexity_score", "source", "threshold", "query_chars", "query_hash", "agent_role")
MAX_REASON_CHARS = 200
BACKGROUND = True


def build_details(tier: str, decision: str, confidence: Any, reasoning: Any, query: str = "", **extra: Any) -> dict[str, Any]:
    """The row's ``details``. Pure. The query is a length and a short hash only."""
    text = query if isinstance(query, str) else ""
    number = confidence if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else None
    return {"tier": tier, "decision": decision, "confidence": number, "reasoning": " ".join(str(reasoning or "").split())[:MAX_REASON_CHARS], "query_chars": len(text),
            "query_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None, **extra}


def _write_sync(details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


def _write_quietly(details: dict[str, Any], target_id: str, now: datetime) -> None:
    try:
        _write_sync(details, target_id, now)
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("routing_audit: the routing row could not be written (%s)", type(exc).__name__)


def _write_threshold_sync(details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (AUDIT_ACTOR, THRESHOLD_ACTION, THRESHOLD_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


def _write_threshold_quietly(details: dict[str, Any], target_id: str, now: datetime) -> None:
    try:
        _write_threshold_sync(details, target_id, now)
    except Exception as exc:  # only the TYPE
        logger.error("routing_audit: the threshold row could not be written (%s)", type(exc).__name__)


def record_threshold_change(change: Any) -> None:
    """
    Write one ``routing_threshold_adjusted`` row for a change the optimizer made: tier, from, to, direction (tightened | relaxed), block_rate and samples. Only numbers and those fixed words, never a message. In a
    background thread unless BACKGROUND is False. A no-op with no database. NEVER RAISES.
    """
    try:
        if not isinstance(change, dict) or not db.is_configured():
            return
        details = {key: change.get(key) for key in THRESHOLD_KEYS}
        args = (details, str(details["tier"] or THRESHOLD_TARGET), datetime.now(timezone.utc))
        if BACKGROUND:
            threading.Thread(target=_write_threshold_quietly, args=args, daemon=True).start()
        else:
            _write_threshold_quietly(*args)
    except Exception as exc:
        logger.error("routing_audit: the threshold row could not be prepared (%s)", type(exc).__name__)


def _number(value: Any) -> float | None:
    return round(float(value), 4) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf") else None


def build_tier4_details(decision: Any, query: Any = "", agent_role: Any = None) -> dict[str, Any]:
    """The Tier 4 row's ``details`` (exactly TIER4_KEYS). Pure. The query is a length and a short hash only; the role is a short plain label or None."""
    data = decision if isinstance(decision, dict) else {}
    text = query if isinstance(query, str) else ""
    role = "".join(ch for ch in agent_role if ch.isalnum() or ch in "_-")[:20] if isinstance(agent_role, str) else ""
    return {"tier": TIER4_TIER, "model": str(data.get("model") or "")[:40] or None, "reason": " ".join(str(data.get("reason") or "").split())[:MAX_REASON_CHARS],
            "confidence": _number(data.get("confidence")), "complexity_score": _number(data.get("complexity_score")), "source": str(data.get("source") or "")[:20] or None,
            "threshold": _number(data.get("threshold")), "query_chars": len(text), "query_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None, "agent_role": role or None}


def _write_tier4_sync(details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (TIER4_ACTOR, TIER4_ACTION, TIER4_TARGET, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


def _write_tier4_quietly(details: dict[str, Any], target_id: str, now: datetime) -> None:
    try:
        _write_tier4_sync(details, target_id, now)
    except Exception as exc:  # only the TYPE
        logger.error("routing_audit: the tier 4 routing row could not be written (%s)", type(exc).__name__)


def record_tier4_decision(decision: Any, *, query: Any = "", agent_role: Any = None) -> None:
    """Write one ``tier4_routing_decision`` row for a Tier 4 routing decision (the dict classify_tier4_complexity returns). In a background thread unless BACKGROUND is False. A no-op with no database. NEVER RAISES."""
    try:
        if not db.is_configured():
            return
        details = build_tier4_details(decision, query, agent_role)
        args = (details, details["query_hash"] or TIER4_TARGET, datetime.now(timezone.utc))
        if BACKGROUND:
            threading.Thread(target=_write_tier4_quietly, args=args, daemon=True).start()
        else:
            _write_tier4_quietly(*args)
    except Exception as exc:
        logger.error("routing_audit: the tier 4 routing row could not be prepared (%s)", type(exc).__name__)


def record(tier: str, decision: str, confidence: Any, reasoning: Any, *, query: str = "", **extra: Any) -> None:
    """Write one immune_routing_decision row (in a background thread unless BACKGROUND is False). Writes nothing without a database. NEVER RAISES."""
    try:
        if not (qwen_client.enabled() or claude_client.enabled()) or not db.is_configured():
            return
        details = build_details(tier, decision, confidence, reasoning, query, **extra)
        args = (details, details["query_hash"] or AUDIT_TARGET, datetime.now(timezone.utc))
        if BACKGROUND:
            threading.Thread(target=_write_quietly, args=args, daemon=True).start()
        else:
            _write_quietly(*args)
    except Exception as exc:
        logger.error("routing_audit: the routing row could not be prepared (%s)", type(exc).__name__)
