"""
THE CENTURY INTERNAL RAG: the isolated "Walled Garden" for Century Aquaculture's PROPRIETARY knowledge (sea tilapia research, farm protocols, harvest data, water treatment formulas).

    ingest_internal_document(content, metadata, proposed_by) -> {"document_id", "success", "error"}
    query_internal_rag(query, agent_role, tier, max_results=5) -> list[dict]

A "Century Epistemic" layer, apart from the user's episodic memory, the PUBLIC epistemic memory (the existing ``century-aqua-rag``, which nothing here reads or writes) and predictive memory.

WHERE IT LIVES. Its OWN Pinecone namespace (default ``century_internal_rag``; PINECONE_INTERNAL_INDEX overrides the name) inside the index the backend already uses. The embedding (app/rag/embeddings, OpenAI
text-embedding-3-small) and the Pinecone client (app/rag/vector_db, PINECONE_API_KEY and PINECONE_INDEX) are the existing ones, exactly as the memory controller uses them. An unusable namespace name is an error,
NEVER a fallback: the default namespace is where the public library lives, so a typo must stop this layer, not write proprietary text into the public one.

WHO. Reads: Tier 4 internal agents only (internal_rag_access.can_access_internal_rag), checked BEFORE anything is embedded or sent to Pinecone. Writes: the caller is responsible for the ownership workflow (CSO proposes,
COO curates, CAO validates, the CEO decides on high-value IP: wired in Part 2); this module only validates the record and requires the provenance fields.

AUDIT. Every successful ingestion writes ``internal_rag_ingestion`` (labels only); every query attempt, granted or denied, writes ``internal_rag_access`` (the SHA256 of the query, never the query). A failed
ingestion writes nothing.

PRIVACY. Neither the document text nor a query is ever logged or put in an error message: only exception TYPES are logged. The text IS stored, in Pinecone metadata (key ``text``), because retrieval returns it.

SWITCH. ENABLE_INTERNAL_RAG (default ON; false/off/0/no OFF; a typo is OFF), read on every call. Off: ingestion fails, every query returns [] (and is audited as not granted).
LIMITS. One vector per document (no chunking): content over MAX_CONTENT_CHARS is refused so the embedding and Pinecone's metadata size limit are never hit; split longer documents first.
NOT HERE: wiring into any agent prompt or workflow (Part 2).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any, Optional

from app.governance import internal_rag_access, routing_audit
from app.rag import embeddings, vector_db

logger = logging.getLogger(__name__)

SWITCH_ENV = "ENABLE_INTERNAL_RAG"
NAMESPACE_ENV = "PINECONE_INTERNAL_INDEX"
DEFAULT_NAMESPACE = "century_internal_rag"
MAX_NAMESPACE_CHARS = 64
_NAMESPACE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # starts with a letter or digit, so "__default__" is refused too
_TRUE = ("true", "on", "1", "yes")
_FALSE = ("false", "off", "0", "no")

REQUIRED_METADATA = ("source", "classification", "date_ingested", "proposed_by", "approved_by", "sensitivity")
SENSITIVITY_LEVELS = ("high", "medium", "low")
RESERVED_KEYS = ("text", "chunk_id", "embedding", "document_id", "type")  # set by this module; a caller's metadata can never override them
MAX_CONTENT_CHARS = 12000  # one vector per document: keeps the embedding input and Pinecone's per-vector metadata limit (40 KB) safe
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS = 20
DOCUMENT_TYPE = "century_internal"


def enabled() -> bool:
    """ENABLE_INTERNAL_RAG: unset or blank is ON (the default); true/on/1/yes ON; false/off/0/no OFF; anything else OFF (and a warning). Read on every call."""
    raw = os.getenv(SWITCH_ENV)
    if raw is None or not raw.strip():
        return True
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value not in _FALSE:
        logger.warning("internal_rag: %s=%r is not understood, so the internal RAG is OFF (use true or false)", SWITCH_ENV, raw[:20])
    return False


def internal_namespace() -> str:
    """The Pinecone namespace of the internal RAG: PINECONE_INTERNAL_INDEX, or century_internal_rag when unset or blank. Raises VectorDBError for an unusable name (never a fallback)."""
    name = (os.getenv(NAMESPACE_ENV) or "").strip()
    if not name:
        return DEFAULT_NAMESPACE
    if len(name) > MAX_NAMESPACE_CHARS or not _NAMESPACE_OK.match(name):
        raise vector_db.VectorDBError(f"{NAMESPACE_ENV} is not a usable namespace name: use 1 to {MAX_NAMESPACE_CHARS} letters, digits, '_', '-' or '.', starting with a letter or digit.")
    return name


def query_hash(query: Any) -> str:
    """The SHA256 (hex) of the query text: the only form in which a query is ever audited."""
    return hashlib.sha256((query if isinstance(query, str) else "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------------- ingestion
def validate_metadata(metadata: Any, proposed_by: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """
    Check the provenance of a document. Returns ``(clean_metadata, None)`` or ``(None, error)``. Pure. The error names fields, never values.

    Every field of REQUIRED_METADATA must be a non-blank string; ``sensitivity`` must be high, medium or low; ``date_ingested`` must be an ISO date or datetime; ``proposed_by`` must match the
    ``proposed_by`` argument (the provenance cannot be one thing in the record and another in the call). Extra keys are kept (scalars and lists of strings only); the reserved keys cannot be set.
    """
    if not isinstance(metadata, dict):
        return None, "metadata must be a dict."
    missing = [key for key in REQUIRED_METADATA if not isinstance(metadata.get(key), str) or not metadata[key].strip()]
    if missing:
        return None, f"Missing or empty required metadata field(s): {', '.join(missing)}."
    clean: dict[str, Any] = {key: metadata[key].strip() for key in REQUIRED_METADATA}
    clean["sensitivity"] = clean["sensitivity"].lower()
    if clean["sensitivity"] not in SENSITIVITY_LEVELS:
        return None, f"Invalid sensitivity: must be one of {', '.join(SENSITIVITY_LEVELS)}."
    try:
        datetime.fromisoformat(clean["date_ingested"])
    except ValueError:
        return None, "Invalid date_ingested: must be an ISO 8601 date or datetime."
    if not isinstance(proposed_by, str) or clean["proposed_by"].upper() != proposed_by.strip().upper():
        return None, "metadata proposed_by must match the proposed_by argument."
    for key, value in metadata.items():
        if key in REQUIRED_METADATA:
            continue
        if not isinstance(key, str) or key in RESERVED_KEYS:
            return None, f"Metadata key is not allowed: {key if isinstance(key, str) else type(key).__name__}."
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)) or (isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value)):
            clean[key] = list(value) if isinstance(value, (list, tuple)) else value
        else:
            return None, f"Metadata field {key} must be a string, number, boolean or list of strings."
    return clean, None


def _failure(error: str) -> dict[str, Any]:
    return {"document_id": "", "success": False, "error": error}


async def ingest_internal_document(content: str, metadata: dict, proposed_by: str) -> dict[str, Any]:
    """
    Store one proprietary document in the Century Internal RAG namespace.

    Order: switch -> content -> metadata -> embed -> upsert -> audit. Nothing is written to the audit trail unless the document was stored. NEVER RAISES.

    Returns ``{"document_id": str, "success": bool, "error": Optional[str]}``. On failure the document_id is "" and the error says what to fix (field names and error types only; never the content).
    """
    try:
        if not enabled():
            return _failure("The internal RAG is switched off (ENABLE_INTERNAL_RAG).")
        if not isinstance(content, str) or not content.strip():
            return _failure("content must be a non-empty string.")
        if len(content) > MAX_CONTENT_CHARS:
            return _failure(f"content is longer than {MAX_CONTENT_CHARS} characters: split the document first.")
        clean, error = validate_metadata(metadata, proposed_by)
        if clean is None:
            return _failure(error or "Invalid metadata.")

        namespace = internal_namespace()
        document_id = str(uuid.uuid4())
        vector = await embeddings.generate_embedding(content)
        chunk = {**clean, "chunk_id": document_id, "document_id": document_id, "embedding": vector, "text": content, "type": DOCUMENT_TYPE}
        await vector_db.upsert_chunks([chunk], namespace=namespace)
    except embeddings.EmbeddingError as exc:
        logger.error("internal_rag: ingestion failed at the embedding step (%s)", type(exc).__name__)
        return _failure("Embedding failed; the document was not stored.")
    except vector_db.VectorDBError as exc:
        logger.error("internal_rag: ingestion failed at the Pinecone step (%s)", type(exc).__name__)
        return _failure("The vector store is unavailable or misconfigured; the document was not stored.")
    except Exception as exc:  # only the TYPE: the text can carry the document
        logger.error("internal_rag: ingestion failed (%s)", type(exc).__name__)
        return _failure(f"Ingestion failed ({type(exc).__name__}); the document was not stored.")

    routing_audit.record_internal_rag_ingestion(document_id, clean["proposed_by"], clean["approved_by"], clean["classification"], clean["sensitivity"])  # never raises
    return {"document_id": document_id, "success": True, "error": None}



# ---------------------------------------------------------------------------------------------- query
def _audit_access(agent_role: Any, tier: Any, digest: str, results_count: int, granted: bool) -> None:
    try:
        routing_audit.record_internal_rag_access(agent_role, tier, digest, results_count, granted)
    except Exception as exc:  # record_* never raises; belt and braces, because a query must not fail on its audit
        logger.error("internal_rag: the access audit failed (%s)", type(exc).__name__)


def _to_document(match: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(match.get("metadata") or {})
    content = metadata.pop("text", "")
    metadata.pop("chunk_id", None)
    return {"document_id": metadata.get("document_id") or match.get("id", ""), "score": match.get("score", 0.0), "content": content, "metadata": metadata}


async def query_internal_rag(query: str, agent_role: str, tier: int, max_results: int = DEFAULT_MAX_RESULTS) -> list[dict]:
    """
    Search the Century Internal RAG. Access is checked FIRST (fail-fast): a caller that is not a Tier 4 internal role gets [] with no embedding and no Pinecone call.

    Every attempt, granted or denied, writes one ``internal_rag_access`` row (the SHA256 of the query, never the query). Returns a list of
    ``{"document_id", "score", "content", "metadata"}`` (the full metadata: source, classification, date_ingested, proposed_by, approved_by, sensitivity, ...), best first.
    Returns [] when access is denied, the module is off, the query is blank, or Embedding or Pinecone fails. NEVER RAISES.
    """
    digest = query_hash(query)
    if not internal_rag_access.can_access_internal_rag(agent_role, tier) or not enabled():
        _audit_access(agent_role, tier, digest, 0, False)
        return []

    results: list[dict] = []
    try:
        if isinstance(query, str) and query.strip():
            limit = max_results if isinstance(max_results, int) and not isinstance(max_results, bool) else DEFAULT_MAX_RESULTS
            limit = max(1, min(limit, MAX_RESULTS))
            namespace = internal_namespace()
            vector = await embeddings.generate_embedding(query)
            matches = await vector_db.query_vectors(vector, top_k=limit, namespace=namespace)
            results = [_to_document(match) for match in matches]
    except Exception as exc:  # EmbeddingError, VectorDBError or anything else: only the TYPE (the text can carry the query)
        logger.error("internal_rag: the query failed (%s)", type(exc).__name__)
        results = []
    _audit_access(agent_role, tier, digest, len(results), True)
    return results

