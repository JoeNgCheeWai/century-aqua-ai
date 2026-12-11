"""
Reads and writes for the ``IngestionAudit`` table (see app/models/ingestion_audit.py): the Sustainable Fetcher's record of every paper that was
successfully chunked, embedded and upserted to Pinecone.

Plain SQL on the same helpers as the rest of the governance layer (app/governance/db.py). Two different failure policies, matching the two kinds of
caller:

  * ``record`` (called once per ingested paper, from _fetch_common.py, inside a fetch run that must never stop on a database hiccup) NEVER RAISES:
    a database problem is logged (exception type only) and returns None. Losing one audit row must not cost the paper its Pinecone upsert, which has
    already happened by the time this is called.
  * ``summary_by_domain`` / ``recent`` (read by the admin endpoints, app/api/admin/ingestion.py) RAISE on a database problem, like every other Mission
    Control read (app/governance/admin_store.py): the endpoint turns that into a 503, which is more honest than answering an empty report.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from app.governance import db
from app.models.ingestion_audit import TABLE_NAME, IngestionAudit, utc_now

logger = logging.getLogger(__name__)

_COLUMNS = '"id","paperId","title","source","fetchDate","agentAccess","contentType","chunkCount","tokenCostEstimate","cooPrioritized","domain"'
_INSERT = (
    f'INSERT INTO "{TABLE_NAME}" ("id","paperId","title","source","fetchDate","agentAccess","contentType","chunkCount","tokenCostEstimate","cooPrioritized","domain") '
    f'VALUES (%s,%s,%s,%s,%s,CAST(%s AS text[]),%s,%s,%s,%s,%s) RETURNING "id"'
)


def _row_to_model(row: dict[str, Any]) -> IngestionAudit:
    return IngestionAudit(
        id=row["id"], paper_id=row["paperId"], title=row["title"], source=row["source"], fetch_date=row.get("fetchDate"),
        agent_access=list(row.get("agentAccess") or []), content_type=row["contentType"], chunk_count=int(row.get("chunkCount") or 0),
        token_cost_estimate=int(row.get("tokenCostEstimate") or 0), coo_prioritized=bool(row.get("cooPrioritized")), domain=row["domain"],
    )


def _record_sync(entry: IngestionAudit, now: datetime) -> str:
    row_id = entry.id or str(uuid.uuid4())
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(_INSERT, (
            row_id, entry.paper_id, entry.title[:500], entry.source[:120], db.naive_utc(entry.fetch_date or now),
            db.text_array_param(entry.agent_access), entry.content_type[:60], entry.chunk_count, entry.token_cost_estimate,
            entry.coo_prioritized, entry.domain[:60],
        ))
        return db.fetch_all(cur)[0]["id"]


def record(entry: IngestionAudit) -> str | None:
    """Write one IngestionAudit row for a paper that was just upserted to Pinecone. Returns its id, or None (logged) on any database problem. Never raises."""
    if not db.is_configured():
        return None
    try:
        return _record_sync(entry, utc_now())
    except Exception as exc:
        logger.error("ingestion_audit: could not record %r (%s)", entry.paper_id[:40], type(exc).__name__)
        return None


async def record_async(entry: IngestionAudit) -> str | None:
    return await db.run(record, entry)


def _summary_by_domain_sync(start: datetime, end: datetime) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT "domain" AS domain, COUNT(*) AS papers, COALESCE(SUM("chunkCount"),0) AS chunks, '
            f'COALESCE(SUM("tokenCostEstimate"),0) AS token_cost_estimate, COUNT(*) FILTER (WHERE "cooPrioritized") AS coo_prioritized '
            f'FROM "{TABLE_NAME}" WHERE "fetchDate" >= %s AND "fetchDate" < %s GROUP BY "domain" ORDER BY papers DESC, domain',
            (start, end),
        )
        return db.fetch_all(cur)


async def summary_by_domain(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """{domain, papers, chunks, token_cost_estimate, coo_prioritized} for every domain with at least one row in the window. Raises on a database problem."""
    return await db.run(_summary_by_domain_sync, start, end)


def _recent_sync(limit: int) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_COLUMNS} FROM "{TABLE_NAME}" ORDER BY "fetchDate" DESC, "id" DESC LIMIT %s', (limit,))
        return db.fetch_all(cur)


async def recent(limit: int = 20) -> list[IngestionAudit]:
    """The most recently ingested papers, newest first. Raises on a database problem."""
    rows = await db.run(_recent_sync, max(1, min(200, int(limit))))
    return [_row_to_model(row) for row in rows]
