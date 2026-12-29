"""
The FETCHER DIAGNOSTIC for the CEO: one read-only summary of what the fetcher has accumulated and how often it failed.

    GET /api/diagnostics/fetcher-stats?days=14

Gated by INTERNAL_CEO_KEY (header X-Internal-CEO-Key), checked FIRST: 503 until it is set on the server, 401 for a missing or wrong key. No admin key and no agent key opens it. The
admin reads it summarises (GET /api/fetch-orchestration/coverage, GET /api/admin/ingestion-stats) stay on INTERNAL_ADMIN_KEY and are not touched: this is a separate, narrower read, so
holding the CEO key gives no admin power.

STRICTLY READ-ONLY. Every SQL statement is a SELECT inside a ``SET TRANSACTION READ ONLY`` transaction (the database itself refuses a write), Pinecone is read with describe_index_stats
only, nothing is written (not even an audit row), and nothing is changed or deleted. A test pins that every statement is a SELECT.

WHAT IT ANSWERS, in sections that fail independently (a section that cannot be read says so and the others are still returned; 503 only when neither Postgres nor Pinecone can be read):
    vectors     chunks per Pinecone namespace and in all (the namespace is where the library lives: ``knowledge_base``, the default one, ``tech_literature``, ...).
    documents   IngestedSource: documents and chunks in all and per domain, the last ingestion, documents per day and the newest titles. It covers the pages the web fetcher ingested;
                the PubMed papers of the manual scripts are not in this table (they are in the vector counts above and in ``audited``).
    requests    FetchRequest rows of the window by status, and what the FAILED ones were (the kind of failure and the error TYPE, never the text).
    cycles      the fetch_cycle and fetch_sweep audit rows of the window, added up: pages ingested, duplicates, rejected, failed, dropped before ingesting.
    audited     IngestionAudit (what the manual PubMed fetchers and the tech-literature run record): papers and chunks per domain, each domain labelled by its vocabulary: "registry"
                (a key of domain_registry), "tech_literature" (the tech-literature run's own six domains) or "unknown" (a private label that nothing counts), so a paper filed under
                a label the registry does not know shows up as unknown instead of vanishing.

NEVER IN THE ANSWER: a database or Pinecone address, any key, a request's summary text, an audit row's details, a URL. Titles are public page titles, cut to TITLE_CHARS. Failures are
reported as counts and as fixed labels; an error is named by its TYPE only (the text can carry a connection string).

The router has no prefix of its own: main.py mounts it as is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from app.api.security import require_ceo_key
from app.governance import admin_store, db
from app.models.ingestion_audit import TABLE_NAME as AUDIT_TABLE
from app.models.tech_literature import DOMAINS as TECH_DOMAINS
from app.orchestration import domain_registry
from app.rag import vector_db

logger = logging.getLogger(__name__)
router = APIRouter()

DEFAULT_DAYS, MAX_DAYS = 14, 90
MAX_AUDIT_ROWS = 200
MAX_FAILED_ROWS = 200
RECENT_TITLES = 5
TITLE_CHARS = 100
PINECONE_TIMEOUT_SECONDS = 15.0
AUDIT_ACTIONS = ("fetch_cycle", "fetch_sweep")
READ_ONLY = "SET TRANSACTION READ ONLY"
_ERROR_TYPE = re.compile(r"\b([A-Z][A-Za-z]{2,40}(?:Error|Exception))\b")
# What a FAILED request's summary says, as fixed labels (the first match wins). The summary text itself is never returned.
FAILURE_KINDS = (
    ("search_failed", "The search failed"),
    ("no_usable_pages", "found no usable pages"),
    ("not_an_orchestrator_request", "not one of the orchestrator's"),
    ("unexpected_error", "unexpected error"),
    ("every_page_rejected_or_failed", "Why:"),
)
REJECTION_REASONS = (
    ("too_little_text", "too little text"),
    ("no_title", "has no title"),
    ("no_usable_text", "no usable text"),
    ("database_not_configured", "database is not configured"),
    ("unsafe_or_invalid_url", "not a public website"),
)
COUNT_KEYS = ("ingested", "duplicates", "rejected", "failed", "off_source", "low_reliability")


def _unavailable(exc: BaseException) -> dict[str, Any]:
    """A section that could not be read: a fixed phrase and the error TYPE, never the error text (it can carry a connection string)."""
    return {"available": False, "reason": f"could not be read ({type(exc).__name__})"}


def _select(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """ONE read: a READ ONLY transaction, one SELECT. The database refuses anything that would write."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(READ_ONLY)
        cur.execute(sql, params)
        return db.fetch_all(cur)


def _clip(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _details(value: Any) -> dict[str, Any]:
    """An audit row's details as a dict (the driver gives a dict for jsonb; a string is parsed). Anything else is empty."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


# ------------------------------------------------------------------------------------------------------------------------ pure summaries (no database, no network)
def classify_failures(summaries: list[Any]) -> dict[str, Any]:
    """From the summaries of FAILED requests: how many of each KIND (fixed labels), which rejection reasons were named and which error TYPES (EmbeddingError, VectorDBError ...). Counts only."""
    kinds: Counter = Counter()
    reasons: Counter = Counter()
    types: Counter = Counter()
    for raw in summaries:
        text = str(raw or "")
        kinds[next((label for label, needle in FAILURE_KINDS if needle in text), "other")] += 1
        for label, needle in REJECTION_REASONS:
            if needle in text:
                reasons[label] += 1
        types.update(set(_ERROR_TYPE.findall(text)))
    return {"by_kind": dict(kinds.most_common()), "rejection_reasons": dict(reasons.most_common()), "error_types": dict(types.most_common())}


def sum_cycles(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The fetch_cycle and fetch_sweep audit rows added up. A cycle row lists its requests (each with its own counts); a sweep row carries totals. Only numbers are read from ``details``."""
    totals = {key: 0 for key in COUNT_KEYS}
    per_action: Counter = Counter()
    last_run = None
    for row in rows:
        per_action[str(row.get("action") or "")] += 1
        stamp = row.get("timestamp")
        if stamp is not None and (last_run is None or stamp > last_run):
            last_run = stamp
        details = _details(row.get("details"))
        requests = details.get("requests")
        if isinstance(requests, list):
            for request in requests:
                if isinstance(request, dict):
                    ingested = request.get("ingested")
                    totals["ingested"] += len(ingested) if isinstance(ingested, list) else _int(ingested)
                    for key in COUNT_KEYS[1:]:
                        totals[key] += _int(request.get(key))
        else:  # a sweep row: totals only
            totals["ingested"] += _int(details.get("new_documents"))
            totals["duplicates"] += _int(details.get("duplicates"))
    return {"available": True, "rows_read": len(rows), "row_limit": MAX_AUDIT_ROWS, "by_action": dict(per_action), "last_run": admin_store.iso_utc(last_run), "totals": totals}


def namespaces_from_stats(stats: Any) -> dict[str, Any]:
    """{total_chunks, dimension, namespaces: [{namespace, chunks}]} from Pinecone's describe_index_stats (an object or a mapping), biggest first. Pure."""
    def field(obj: Any, name: str, default: Any = None) -> Any:
        return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)

    raw = field(stats, "namespaces", {}) or {}
    rows = [{"namespace": str(name) or "__default__", "chunks": _int(field(entry, "vector_count", 0))} for name, entry in (raw.items() if hasattr(raw, "items") else [])]
    rows.sort(key=lambda r: (-r["chunks"], r["namespace"]))
    return {"available": True, "total_chunks": _int(field(stats, "total_vector_count", 0)), "dimension": _int(field(stats, "dimension", 0)), "namespaces": rows}


# ------------------------------------------------------------------------------------------------------------------------ the reads (each one is independent and never raises)
WINDOW = '"createdAt" >= NOW() - (%s * INTERVAL \'1 day\')'


def _read_vectors() -> dict[str, Any]:
    if not vector_db.is_configured():
        return {"available": False, "reason": "the vector database is not configured"}
    try:
        return namespaces_from_stats(vector_db.init_pinecone().describe_index_stats())  # the ONLY Pinecone call: counts, no vectors, no ids
    except Exception as exc:
        logger.error("diagnostics: the vector counts could not be read (%s)", type(exc).__name__)
        return _unavailable(exc)


def _read_documents(days: int) -> dict[str, Any]:
    try:
        totals = _select('SELECT COUNT(*) FILTER (WHERE "chunks" > 0) AS documents, COALESCE(SUM("chunks"), 0) AS chunks, COUNT(*) FILTER (WHERE "chunks" = 0) AS unfinished, '
                         'MAX("createdAt") AS last_ingested FROM "IngestedSource"')[0]
        by_day = _select(f'SELECT "createdAt"::date AS day, COUNT(*) AS documents FROM "IngestedSource" WHERE "chunks" > 0 AND {WINDOW} GROUP BY 1 ORDER BY 1 DESC', (days,))
        try:  # the domain column comes from a later migration: without it the totals still answer
            recent = _select('SELECT "createdAt", "title", "domain" FROM "IngestedSource" WHERE "chunks" > 0 ORDER BY "createdAt" DESC LIMIT %s', (RECENT_TITLES,))
            by_domain = _select('SELECT COALESCE("domain", \'untagged\') AS domain, COUNT(*) AS documents, COALESCE(SUM("chunks"), 0) AS chunks FROM "IngestedSource" '
                                'WHERE "chunks" > 0 GROUP BY 1 ORDER BY 2 DESC')
        except Exception as exc:
            logger.warning("diagnostics: per-domain counts unavailable (%s)", type(exc).__name__)
            by_domain = None
            recent = _select('SELECT "createdAt", "title" FROM "IngestedSource" WHERE "chunks" > 0 ORDER BY "createdAt" DESC LIMIT %s', (RECENT_TITLES,))
    except Exception as exc:
        logger.error("diagnostics: the document counts could not be read (%s)", type(exc).__name__)
        return _unavailable(exc)
    return {"available": True, "documents": _int(totals.get("documents")), "chunks": _int(totals.get("chunks")), "unfinished_rows": _int(totals.get("unfinished")),
            "last_ingested": admin_store.iso_utc(totals.get("last_ingested")), "window_days": days,
            "by_domain": None if by_domain is None else [{"domain": r["domain"], "documents": _int(r["documents"]), "chunks": _int(r["chunks"])} for r in by_domain],
            "by_day": [{"day": str(r["day"]), "documents": _int(r["documents"])} for r in by_day],
            "newest": [{"ingested_at": admin_store.iso_utc(r.get("createdAt")), "title": _clip(r.get("title"), TITLE_CHARS), "domain": r.get("domain")} for r in recent]}


def vocabulary_of(domain: str) -> str:
    """Which list a domain key belongs to: "registry" (domain_registry), "tech_literature" (app/models/tech_literature.DOMAINS) or "unknown". Pure."""
    if domain in domain_registry.REGISTRY:
        return "registry"
    return "tech_literature" if domain in TECH_DOMAINS else "unknown"


def summarise_audited(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """IngestionAudit rows grouped by domain -> papers, chunks, last fetch and the vocabulary of each key. Pure."""
    by_domain = [{"domain": str(r.get("domain") or ""), "vocabulary": vocabulary_of(str(r.get("domain") or "")), "papers": _int(r.get("papers")), "chunks": _int(r.get("chunks")),
                  "last_fetched": admin_store.iso_utc(r.get("last_fetched"))} for r in rows]
    return {"available": True, "papers": sum(r["papers"] for r in by_domain), "chunks": sum(r["chunks"] for r in by_domain),
            "unknown_domain_papers": sum(r["papers"] for r in by_domain if r["vocabulary"] == "unknown"), "by_domain": by_domain}


def _read_audited() -> dict[str, Any]:
    try:
        rows = _select(f'SELECT "domain" AS domain, COUNT(*) AS papers, COALESCE(SUM("chunkCount"), 0) AS chunks, MAX("fetchDate") AS last_fetched FROM "{AUDIT_TABLE}" GROUP BY 1 ORDER BY 2 DESC')
    except Exception as exc:
        logger.error("diagnostics: the ingestion audit could not be read (%s)", type(exc).__name__)
        return _unavailable(exc)
    return summarise_audited(rows)


def _read_requests(days: int) -> dict[str, Any]:
    try:
        by_status = _select(f'SELECT "status"::text AS status, COUNT(*) AS n, MAX("processedAt") AS last_processed FROM "FetchRequest" WHERE {WINDOW} GROUP BY 1', (days,))
        failed = _select(f'SELECT "summaryText" FROM "FetchRequest" WHERE "status"::text = \'FAILED\' AND {WINDOW} ORDER BY "createdAt" DESC LIMIT %s', (days, MAX_FAILED_ROWS))
    except Exception as exc:
        logger.error("diagnostics: the fetch requests could not be read (%s)", type(exc).__name__)
        return _unavailable(exc)
    counts = {r["status"]: _int(r["n"]) for r in by_status}
    finished = counts.get("DONE", 0) + counts.get("FAILED", 0)
    return {"available": True, "window_days": days, "by_status": counts, "failure_rate": round(counts.get("FAILED", 0) / finished, 3) if finished else None,
            "last_processed": admin_store.iso_utc(max((r["last_processed"] for r in by_status if r.get("last_processed")), default=None)),
            "failed_analysed": len(failed), "failures": classify_failures([r.get("summaryText") for r in failed])}


def _read_cycles(days: int) -> dict[str, Any]:
    try:
        rows = _select('SELECT "action", "timestamp", "details" FROM "AdminAuditLog" WHERE "action" IN (%s, %s) AND "timestamp" >= NOW() - (%s * INTERVAL \'1 day\') '
                       'ORDER BY "timestamp" DESC LIMIT %s', (*AUDIT_ACTIONS, days, MAX_AUDIT_ROWS))
    except Exception as exc:
        logger.error("diagnostics: the fetch audit rows could not be read (%s)", type(exc).__name__)
        return _unavailable(exc)
    return {**sum_cycles(rows), "window_days": days}


# ------------------------------------------------------------------------------------------------------------------------ the endpoint
NOT_CONFIGURED = {"available": False, "reason": "the governance database is not configured"}


@router.get("/api/diagnostics/fetcher-stats")
async def fetcher_stats(days: int = Query(default=DEFAULT_DAYS, ge=1, le=MAX_DAYS), x_internal_ceo_key: str | None = Header(default=None)):
    require_ceo_key(x_internal_ceo_key)  # before anything else: an unauthenticated caller learns nothing, not even whether a database is configured
    postgres = db.is_configured()

    async def sql_section(read, *args):
        return await db.run(read, *args) if postgres else dict(NOT_CONFIGURED)

    vectors, documents, requests, cycles, audited = await asyncio.gather(
        asyncio.wait_for(asyncio.to_thread(_read_vectors), timeout=PINECONE_TIMEOUT_SECONDS),
        sql_section(_read_documents, days), sql_section(_read_requests, days), sql_section(_read_cycles, days), sql_section(_read_audited),
        return_exceptions=True,
    )
    sections = {"vectors": vectors, "documents": documents, "requests": requests, "cycles": cycles, "audited": audited}
    for name, value in list(sections.items()):  # a section that timed out or crashed becomes a plain "unavailable", never an error text
        if isinstance(value, BaseException):
            sections[name] = _unavailable(value)
    if not any(section.get("available") for section in sections.values()):
        raise HTTPException(status_code=503, detail="Fetcher diagnostics unavailable: neither the governance database nor the vector database could be read.")
    return {"read_only": True, "window_days": days, **sections,
            "note": "Counts only. The manual PubMed fetchers and the tech-literature run are in the vector counts and in `audited`, not in the document table, which covers the web fetcher's pages."}
