"""
The record for one paper the Sustainable Fetcher (backend/scripts/sustainable_fetcher.py, via _fetch_common.py) successfully chunked, embedded and
upserted to Pinecone (table ``IngestionAudit``).

This is an AUDIT TRAIL, not the vector itself: the chunks live in Pinecone under an id derived from the same ``paper_id`` this row carries (see
_fetch_common.paper_id_prefix). One row is written per paper, after its Pinecone upsert succeeds -- a paper that fails or is skipped as an existing
duplicate gets no row, so COUNT(*) here is always "papers really added to the knowledge base", never "papers attempted".

The table is created by the Prisma migration under frontend/prisma/migrations (``..._add_ingestion_audit``); the backend has no ORM and writes
through the pg8000 helpers in app/governance/db.py (see app/governance/ingestion_audit_store.py, which matches the FetchRequest/fetch_queue.py and
NegativeDonationStaging/donation_store.py pattern: generic connection helpers stay in db.py, one table's reads and writes live in their own module).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

TABLE_NAME = "IngestionAudit"


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds") + "Z"


@dataclass(frozen=True)
class IngestionAudit:
    """One ingested paper. ``id`` and ``fetch_date`` are set by the writer (ingestion_audit_store.record) when they are not given."""

    paper_id: str
    title: str
    source: str
    content_type: str
    domain: str
    chunk_count: int = 0
    token_cost_estimate: int = 0
    coo_prioritized: bool = False
    agent_access: list[str] = field(default_factory=list)
    id: str | None = None
    fetch_date: datetime | None = None

    def as_response(self) -> dict[str, Any]:
        """A plain, JSON-ready view (GET /api/admin/ingestion-stats and similar reads)."""
        return {
            "id": self.id,
            "paper_id": self.paper_id,
            "title": self.title,
            "source": self.source,
            "fetch_date": iso_utc(self.fetch_date) if self.fetch_date else None,
            "agent_access": list(self.agent_access),
            "content_type": self.content_type,
            "chunk_count": self.chunk_count,
            "token_cost_estimate": self.token_cost_estimate,
            "coo_prioritized": self.coo_prioritized,
            "domain": self.domain,
        }
