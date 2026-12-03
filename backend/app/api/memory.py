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

The router has no prefix of its own: main.py mounts it as is.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException

from app.api.security import require_admin_key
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
