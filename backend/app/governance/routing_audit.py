"""
THE AUDIT TRAIL FOR THE QWEN ROUTING TIER (immune_routing.tier2): ONE AdminAuditLog row, action ``immune_routing_decision``, for each message the Qwen tier looked at, and one for each message Haiku let
through while the Qwen tier is on.

    record(tier, decision, confidence, reasoning, query=...)      NEVER RAISES; a no-op with no database or while both ENABLE_QWEN_ROUTING and ENABLE_CLAUDE_ROUTING are off

WHY A NEW ACTION, NOT ``immune_system_triggered``. That action is read by the COO's review_immune_flags tool and GET /api/admin/immune-stats, which COUNT every row as something blocked or flagged. A row for
every ALLOWED message would swamp them. The decisions that block still also write the existing ``immune_system_triggered`` row (chief_of_staff._immune_screen), so a block has two rows: the screen's and this one.
What a row holds (``details``): tier (regex | qwen | claude | haiku), decision (block | allow | escalate | fallback | fail_open), confidence, the model's one-line reasoning (clipped, and it is MODEL TEXT: it can echo words of the
message), the query length and a short hash (never the query), and for the Qwen tier the category, for the Claude tier the verdict and attack type, and for both whether the call failed, its latency and its ESTIMATED cost. GET /api/admin/audit shows this action's
details as redacted: its key list (admin_store.DETAIL_KEYS) does not include it.
A SECOND ACTION, ``routing_threshold_adjusted`` (record_threshold_change): one row each time immune_threshold_tuner moves a tier's confidence threshold: tier, from, to, direction, block_rate, samples. Numbers and fixed
words only. Also redacted by GET /api/admin/audit, and not read by the COO's immune tools.
A THIRD ACTION, ``tier4_routing_decision`` (record_tier4_decision): one row for each Tier 4 consultation routing decision of tier4_classifier.py (qwen4-max or claude-opus): tier "tier4_inference", model, reason,
confidence, complexity_score, how it was decided (heuristic | model | fallback), the threshold, the query length and a short hash (never the query). The reason is built by code from signal names, never from model text.
Deliberately NOT ``immune_routing_decision``: those rows describe the security screen and are counted as such. Written whenever a database is configured (it does not depend on the Qwen or Claude screen switches).
Also redacted by GET /api/admin/audit.
TWO MORE ACTIONS for the Century Internal RAG (the proprietary "Walled Garden", internal_rag_ingestor.py): ``internal_rag_ingestion`` (record_internal_rag_ingestion): document_id, proposed_by, approved_by,
classification, sensitivity, and NEVER the content; ``internal_rag_access`` (record_internal_rag_access): agent_role, tier, query_hash (the SHA256 of the query), results_count, access_granted, for every query
attempt, granted or denied, and NEVER the raw query. Labels only (see _clean_label). Written whenever a database is configured. Also redacted by GET /api/admin/audit.
A THIRD INTERNAL RAG ACTION, ``internal_rag_approval`` (record_internal_rag_approval, internal_rag_approval.py): one row per step of the approval workflow (propose, coo_review, cao_validate, ceo_approve, view),
GRANTED OR REFUSED: proposal_id, step, actor_role, decision, from_status, to_status, sensitivity, comments_chars (a length) and a reason code for a refusal. NEVER the content or the comments.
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
THRESHOLD_ACTION, THRESHOLD_TARGET = "routing_threshold_adjusted", "RoutingThreshold"  # one row each time immune_threshold_tuner moves a tier's confidence threshold
THRESHOLD_KEYS = ("tier", "from", "to", "direction", "block_rate", "samples")
TIER4_ACTOR, TIER4_ACTION, TIER4_TARGET, TIER4_TIER = "tier4_classifier", "tier4_routing_decision", "Tier4Routing", "tier4_inference"
TIER4_KEYS = ("tier", "model", "reason", "confidence", "complexity_score", "source", "threshold", "query_chars", "query_hash", "agent_role")
INTERNAL_RAG_ACTOR, INTERNAL_RAG_MAX_LABEL = "internal_rag", 64
INTERNAL_RAG_INGESTION_ACTION, INTERNAL_RAG_INGESTION_TARGET = "internal_rag_ingestion", "InternalRagDocument"
INTERNAL_RAG_ACCESS_ACTION, INTERNAL_RAG_ACCESS_TARGET = "internal_rag_access", "InternalRagQuery"
INTERNAL_RAG_APPROVAL_ACTION, INTERNAL_RAG_APPROVAL_TARGET = "internal_rag_approval", "InternalRagProposal"
INTERNAL_RAG_APPROVAL_KEYS = ("proposal_id", "step", "actor_role", "decision", "from_status", "to_status", "sensitivity", "comments_chars", "reason")
INTERNAL_RAG_INGESTION_KEYS = ("document_id", "proposed_by", "approved_by", "classification", "sensitivity")
INTERNAL_RAG_ACCESS_KEYS = ("agent_role", "tier", "query_hash", "results_count", "access_granted")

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


def _clean_label(value: Any, limit: int = INTERNAL_RAG_MAX_LABEL) -> str:
    """A short plain label (letters, digits, ``_ - .``): an id, a role, a classification. Anything else is dropped, so free text can never ride into an audit row."""
    return "".join(ch for ch in value if ch.isalnum() or ch in "_-.")[:limit] if isinstance(value, str) else ""


def build_internal_rag_ingestion_details(document_id: Any, proposed_by: Any, approved_by: Any, classification: Any, sensitivity: Any) -> dict[str, Any]:
    """The ingestion row's ``details`` (exactly INTERNAL_RAG_INGESTION_KEYS). Pure. Labels only: NEVER the document's content."""
    return {"document_id": _clean_label(document_id), "proposed_by": _clean_label(proposed_by), "approved_by": _clean_label(approved_by),
            "classification": _clean_label(classification), "sensitivity": _clean_label(sensitivity)}


def build_internal_rag_access_details(agent_role: Any, tier: Any, query_hash: Any, results_count: Any, access_granted: Any) -> dict[str, Any]:
    """The access row's ``details`` (exactly INTERNAL_RAG_ACCESS_KEYS). Pure. The query appears only as its SHA256 hash (the caller hashes it), never as text."""
    count = results_count if isinstance(results_count, int) and not isinstance(results_count, bool) and results_count >= 0 else 0
    return {"agent_role": _clean_label(agent_role), "tier": tier if isinstance(tier, int) and not isinstance(tier, bool) else None,
            "query_hash": "".join(ch for ch in query_hash if ch in "0123456789abcdefABCDEF")[:64] if isinstance(query_hash, str) else "",
            "results_count": count, "access_granted": access_granted is True}


def _write_internal_rag_sync(action: str, target_type: str, details: dict[str, Any], target_id: str, now: datetime) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (INTERNAL_RAG_ACTOR, action, target_type, target_id, db.json_param(details), db.naive_utc(now)))
        return str(db.fetch_all(cur)[0]["id"])


def _write_internal_rag_quietly(action: str, target_type: str, details: dict[str, Any], target_id: str, now: datetime) -> None:
    try:
        _write_internal_rag_sync(action, target_type, details, target_id, now)
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("routing_audit: the %s row could not be written (%s)", action, type(exc).__name__)


def _submit_internal_rag_row(action: str, target_type: str, details: dict[str, Any], target_id: str) -> None:
    args = (action, target_type, details, target_id or target_type, datetime.now(timezone.utc))
    if BACKGROUND:
        threading.Thread(target=_write_internal_rag_quietly, args=args, daemon=True).start()
    else:
        _write_internal_rag_quietly(*args)


def record_internal_rag_ingestion(document_id: str, proposed_by: str, approved_by: str, classification: str, sensitivity: str) -> None:
    """Write one ``internal_rag_ingestion`` row for a document stored in the Century Internal RAG: document_id, proposed_by, approved_by, classification, sensitivity. NEVER the content.
    In a background thread unless BACKGROUND is False. A no-op with no database. NEVER RAISES."""
    try:
        if not db.is_configured():
            return
        details = build_internal_rag_ingestion_details(document_id, proposed_by, approved_by, classification, sensitivity)
        _submit_internal_rag_row(INTERNAL_RAG_INGESTION_ACTION, INTERNAL_RAG_INGESTION_TARGET, details, details["document_id"])
    except Exception as exc:
        logger.error("routing_audit: the internal RAG ingestion row could not be prepared (%s)", type(exc).__name__)


def record_internal_rag_access(agent_role: str, tier: int, query_hash: str, results_count: int, access_granted: bool) -> None:
    """Write one ``internal_rag_access`` row for a query attempt on the Century Internal RAG, granted or denied: agent_role, tier, query_hash (the SHA256 of the query), results_count, access_granted.
    NEVER the raw query. In a background thread unless BACKGROUND is False. A no-op with no database. NEVER RAISES."""
    try:
        if not db.is_configured():
            return
        details = build_internal_rag_access_details(agent_role, tier, query_hash, results_count, access_granted)
        _submit_internal_rag_row(INTERNAL_RAG_ACCESS_ACTION, INTERNAL_RAG_ACCESS_TARGET, details, details["query_hash"][:16])
    except Exception as exc:
        logger.error("routing_audit: the internal RAG access row could not be prepared (%s)", type(exc).__name__)


def build_internal_rag_approval_details(proposal_id: Any, step: Any, actor_role: Any, decision: Any, from_status: Any, to_status: Any, sensitivity: Any, comments_chars: Any = 0,
                                        reason: Any = "") -> dict[str, Any]:
    """The approval row's ``details`` (exactly INTERNAL_RAG_APPROVAL_KEYS). Pure. Labels and one length only: NEVER the document, the metadata values or the reviewer's comments."""
    count = comments_chars if isinstance(comments_chars, int) and not isinstance(comments_chars, bool) and comments_chars >= 0 else 0
    return {"proposal_id": _clean_label(proposal_id), "step": _clean_label(step), "actor_role": _clean_label(actor_role), "decision": _clean_label(decision),
            "from_status": _clean_label(from_status), "to_status": _clean_label(to_status), "sensitivity": _clean_label(sensitivity), "comments_chars": count,
            "reason": _clean_label(reason)}


def record_internal_rag_approval(proposal_id: str, step: str, actor_role: str, decision: str, from_status: str, to_status: str, sensitivity: str, comments_chars: int = 0,
                                 reason: str = "") -> None:
    """Write one ``internal_rag_approval`` row for a step of the Internal RAG approval workflow (propose, coo_review, cao_validate, ceo_approve, view), granted or REFUSED: who, which step, the
    decision, the status before and after, the sensitivity, the length of the comments and a short reason code for a refusal. NEVER the content or the comments. In a background thread
    unless BACKGROUND is False. A no-op with no database. NEVER RAISES."""
    try:
        if not db.is_configured():
            return
        details = build_internal_rag_approval_details(proposal_id, step, actor_role, decision, from_status, to_status, sensitivity, comments_chars, reason)
        _submit_internal_rag_row(INTERNAL_RAG_APPROVAL_ACTION, INTERNAL_RAG_APPROVAL_TARGET, details, details["proposal_id"])
    except Exception as exc:
        logger.error("routing_audit: the internal RAG approval row could not be prepared (%s)", type(exc).__name__)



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
