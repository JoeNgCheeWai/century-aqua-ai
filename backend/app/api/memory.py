"""
The memory review queue: GET /api/memory/held lists the executive memories the memory controller has put on PROBATION (saved, but not served to anyone), so a person
can read the list and give the COO's promote_memory tool a signature.

    200 {"items": [{signature, title, agent_name, created_at, salience_score, salience_band, review_by}], "total": N, "returned": M}
    401 bad or missing key | 503 INTERNAL_ADMIN_KEY unset on the server, the database not configured or unreadable, or the status migration not applied
    404 nothing is on probation (an empty queue is a 404 by design: a caller must treat it as "nothing held", not as a missing route; the body says so)

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), the same key as the kill-switch endpoints, checked FIRST. No agent key opens it. It only READS, so unlike the
kill switch it does not need X-Admin-Id. Oldest first, at most controller.HELD_LIMIT rows (``total`` says how many are held in all).

What it does NOT show: the memory's insight or context (only its title), and it does not log the read. ``signature`` is ExecutiveMemory.vectorId, the id promote_memory takes.
``salience_score`` is recomputed now, with the current policy: see controller.list_held. In SHADOW mode nothing is ever held, so this answers 404 until enforce mode has
held something. A missing status column is a 503, never a 404: "the migration is not applied" must not read as "nothing is held".

THE CEO'S REVIEW PATH (the same queue, for the person who decides). Both endpoints below are gated by INTERNAL_CEO_KEY (header X-Internal-CEO-Key), checked FIRST; no agent
key and not the admin key opens them (the COO's own key is an agent credential, and the COO's memories are the CEO's to review).

    GET  /api/memory/probation               200 {"items": [...], "total": N, "returned": M}, the SAME items as /held, but an empty queue is a 200 with an empty list, not a 404
                                             401 bad or missing key | 503 INTERNAL_CEO_KEY unset, database not configured or unreadable, or the status migration not applied
    POST /api/memory/{signature}/promote     probation -> active, one transaction with its audit row (memory_status_change, actor = X-Admin-Id, never the memory's text)
                                             200 {"signature", "status": "active", "changed": true}      promoted
                                             200 {"signature", "status": "active", "changed": false}     it was already active: nothing was done
                                             400 X-Admin-Id missing or malformed, or the signature is not mem- plus 32 lower-case hex characters (the database is not touched)
                                             401 bad key | 404 no such memory | 409 it is archived (an archive is a deliberate soft delete: restoring it is not this endpoint's job)
                                             503 key unset, database not configured or unreadable, or the status migration not applied

Nothing here deletes, and nothing here runs in shadow mode (there is nothing on probation to promote until enforce mode has held something).

The router has no prefix of its own: main.py mounts it as is.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException

from app.api.security import require_actor, require_admin_key, require_ceo_key
from app.governance import admin_store, db
from app.memory import controller

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/memory/held")
async def list_held_memories(x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Held memories unavailable: the governance database is not configured.")
    try:
        items, total = await controller.list_held()
    except controller.StatusColumnMissing as exc:
        raise HTTPException(
            status_code=503,
            detail="Held memories unavailable: ExecutiveMemory.status does not exist on this database. Apply the add_executive_memory_status migration to it. "
                   "This does not mean nothing is held.") from exc
    except Exception as exc:  # never the error text: it could carry a connection string
        logger.error("memory held list: could not read the database (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Held memories unavailable: could not read the database.") from exc
    if not items:
        raise HTTPException(status_code=404, detail="No memories are on probation.")
    logger.warning("memory held list: %d returned of %d held", len(items), total)
    return {"items": [{**item, "created_at": admin_store.iso_utc(item["created_at"])} for item in items], "total": total, "returned": len(items)}

# ------------------------------------------------------------------------------------------------ the CEO's review path
async def _read_queue(what: str) -> tuple[list[dict], int]:
    """The held memories, or the same 503s /held gives. ``what`` only words the message. Never shows the database's error text."""
    if not db.is_configured():
        raise HTTPException(status_code=503, detail=f"{what} unavailable: the governance database is not configured.")
    try:
        return await controller.list_held()
    except controller.StatusColumnMissing as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{what} unavailable: ExecutiveMemory.status does not exist on this database. Apply the add_executive_memory_status migration to it. "
                   "This does not mean nothing is held.") from exc
    except Exception as exc:  # never the error text: it could carry a connection string
        logger.error("memory review: could not read the database (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail=f"{what} unavailable: could not read the database.") from exc


@router.get("/api/memory/probation")
async def list_probation_memories(x_internal_ceo_key: str | None = Header(default=None)):
    """The memories on probation, for the CEO. Same items as /held; an empty queue is a plain 200 with no items (the CEO's screen needs no special case)."""
    require_ceo_key(x_internal_ceo_key)  # before anything else
    items, total = await _read_queue("The probation list")
    logger.warning("memory review: probation list read, %d returned of %d held", len(items), total)
    return {"items": [{**item, "created_at": admin_store.iso_utc(item["created_at"])} for item in items], "total": total, "returned": len(items)}


@router.post("/api/memory/{signature}/promote")
async def promote_probation_memory(signature: str, x_internal_ceo_key: str | None = Header(default=None), x_admin_id: str | None = Header(default=None)):
    """Release ONE memory from probation to active. The CEO's decision: it needs X-Admin-Id so the change is attributed, like every other state-changing admin call."""
    require_ceo_key(x_internal_ceo_key)  # before anything else, so an unauthenticated caller learns nothing about which signatures exist
    actor = require_actor(x_admin_id, "X-Admin-Id", required=True)
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Promotion unavailable: the governance database is not configured.")
    try:
        result = await controller.review_promote(signature, actor, "ceo_review")
    except controller.StatusColumnMissing as exc:
        raise HTTPException(status_code=503, detail="Promotion unavailable: ExecutiveMemory.status does not exist on this database. Apply the add_executive_memory_status migration to it.") from exc
    except Exception as exc:
        logger.error("memory review: could not promote a memory (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Promotion unavailable: could not read or write the database.") from exc
    if not result.get("ok"):
        reason = result.get("reason")
        if reason == "bad_signature":
            raise HTTPException(status_code=400, detail="The signature must be mem- followed by 32 lower-case hex characters, as listed by GET /api/memory/probation.")
        if reason == "not_found":
            raise HTTPException(status_code=404, detail="No memory has that signature.")
        if reason == "not_on_probation":
            raise HTTPException(status_code=409, detail=f"That memory is {result.get('status')}, not on probation. An archived memory is a deliberate soft delete: it is not restored here.")
        raise HTTPException(status_code=503, detail="Promotion unavailable.")
    logger.warning("memory review: %s promoted by %s (changed=%s)", signature, actor, result.get("changed"))
    return {"signature": signature, "status": result["status"], "changed": bool(result.get("changed"))}
