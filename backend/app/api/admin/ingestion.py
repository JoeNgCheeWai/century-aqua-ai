"""
Two admin endpoints for the Sustainable Fetcher (backend/scripts/sustainable_fetcher.py). Both gated by
INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), the same key every other GET /api/admin/* read and the
fetcher-orchestration trigger (app/api/fetch_orchestration.py) use: checked FIRST, before any parameter is
looked at. 503 until the key is set on the server, 401 for a missing or wrong key. No agent key opens them.

    POST /api/admin/trigger-sustainable-fetch   run the Sustainable Fetcher now, IN THE BACKGROUND, and wait
                                                 up to WAIT_SECONDS for it to finish (a run is meant to take
                                                 well under an hour with --hours below the default; a caller
                                                 that cannot wait that long should poll GET /ingestion-stats
                                                 instead, or trigger it with a shorter hours value).
                                                 200 {"started": true, "finished": true, "summary": {...}}      it ran to completion inside the wait
                                                 200 {"started": true, "finished": false, "note": "..."}        it is still running; see the log file
                                                     and GET /ingestion-stats, or /trigger-sustainable-fetch again once it is done
                                                 200 {"started": false, "reason": "..."}                        a cycle is already running in this
                                                     process (the single-run guarantee every cron tool documents)
    GET  /api/admin/ingestion-stats             papers ingested per domain over the last ``days`` (default 30),
                                                 from the IngestionAudit table (app/governance/ingestion_audit_store.py)

Like the daily fetch cycle's own endpoint, this only ASKS the Sustainable Fetcher to run; the governance
database being unavailable does not stop a run from happening (every ingested paper's own Pinecone upsert is
unaffected -- only its IngestionAudit row would be lost, which ingestion_audit_store.record already tolerates
by never raising). GET /ingestion-stats is a genuine read, so IT does need the database and answers 503 without one.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import admin_store, ingestion_audit_store

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Ingestion stats"
BACKEND_DIR = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
WAIT_SECONDS = 8.0  # how long the trigger endpoint waits for a (short, e.g. --hours 0.1) run before answering "still running"
DEFAULT_HOURS = 1.0
MAX_DAYS, DEFAULT_DAYS = 90, 30

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_task: asyncio.Task | None = None  # a strong reference: asyncio keeps only weak ones, and a collected task would vanish mid-run
_last_summary: dict[str, Any] | None = None


async def _run_in_background(hours: float) -> None:
    global _last_summary
    import sustainable_fetcher as sf  # lazy: keeps the router importable even if a script import fails for an unrelated reason

    def _log(message: str) -> None:
        print(message, flush=True)

    try:
        results = await sf.run_once(hours, _log)
        _last_summary = sf.summary_dict(results)
    except Exception as exc:  # sustainable_fetcher.run_once never raises in practice; this is the last line of defence for a task nobody awaits
        logger.error("admin ingestion: the background run failed (%s)", type(exc).__name__)
        _last_summary = {"error": f"the run failed ({type(exc).__name__})"}


@router.post("/trigger-sustainable-fetch")
async def trigger_sustainable_fetch(
    hours: float = Query(default=DEFAULT_HOURS, gt=0, le=4.0),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    global _task
    if _task is not None and not _task.done():
        return {"started": False, "reason": "a sustainable-fetch run is already in progress in this process"}
    _task = asyncio.create_task(_run_in_background(hours))
    try:
        await asyncio.wait_for(asyncio.shield(_task), timeout=WAIT_SECONDS)
    except asyncio.TimeoutError:
        return {"started": True, "finished": False,
                "note": f"still running after {WAIT_SECONDS:.0f}s; see backend/logs/sustainable_fetch.log and GET /api/admin/ingestion-stats"}
    except Exception as exc:  # _run_in_background already catches everything; this only guards a bug in the wiring above
        logger.error("admin ingestion: could not start the run (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not start the sustainable fetch run.") from exc
    return {"started": True, "finished": True, "summary": _last_summary}


@router.get("/ingestion-stats")
async def ingestion_stats(
    days: int = Query(default=DEFAULT_DAYS, ge=1, le=MAX_DAYS),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    common.require_database(WHAT)
    end = common.now_utc()
    start = end - timedelta(days=days)
    try:
        rows = await ingestion_audit_store.summary_by_domain(start, end)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    domains = [
        {"domain": row["domain"], "papers": int(row["papers"] or 0), "chunks": int(row["chunks"] or 0),
         "token_cost_estimate": int(row["token_cost_estimate"] or 0), "coo_prioritized": int(row["coo_prioritized"] or 0)}
        for row in rows
    ]
    return {
        "period": {"start": admin_store.iso_utc(start), "end": admin_store.iso_utc(end), "days": days},
        "totals": {
            "papers": sum(d["papers"] for d in domains), "chunks": sum(d["chunks"] for d in domains),
            "token_cost_estimate": sum(d["token_cost_estimate"] for d in domains), "coo_prioritized": sum(d["coo_prioritized"] for d in domains),
        },
        "domains": domains,
    }
