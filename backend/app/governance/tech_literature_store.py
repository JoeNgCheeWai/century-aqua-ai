"""
Pinecone store for the TECH LITERATURE RESEARCH capability (Step 1 of 3: storage only).

HOW IT IS STORED. One vector per piece of literature (app/models/tech_literature.TechLiteratureVector) in its OWN namespace, ``tech_literature``, of the index the rest of
the backend already uses. The Pinecone client, the index name, the API key and the dimension check are the existing ones (app/rag/vector_db.init_pinecone, which reads
PINECONE_API_KEY and PINECONE_INDEX): nothing here opens its own connection or reads its own settings.

KEPT OUT OF THE OTHER LIBRARIES. The document library lives in the index's default namespace and the executives' memory in ``executive_memory`` (vector_db.memory_namespace).
Literature is in a third namespace, so a library or memory search never returns a paper and a literature search never returns a library page or a memory.

NAMESPACES. Pinecone creates a namespace on its first upsert, so ``ensure_namespace`` only makes one early when the SDK offers a call for it, and never fails because of it.

NOT HERE: fetching, summarising or embedding literature (the ingestion step), and any agent tool that reads it. The caller brings the embedding.

Pinecone's client is synchronous, so these functions are synchronous. Every failure is raised as the existing ``VectorDBError`` carrying only the underlying exception type.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, Optional

from app.models.tech_literature import DOMAINS, TechLiteratureVector
from app.rag import vector_db
from app.rag.embeddings import EMBEDDING_DIMENSIONS
from app.rag.vector_db import VectorDBError

logger = logging.getLogger(__name__)

NAMESPACE = "tech_literature"  # the Pinecone namespace of every literature vector
DEFAULT_TOP_K = 5
MAX_TOP_K = 100  # a bound, so one call cannot ask Pinecone for an unreasonable page

_ready_index: Any = None  # the index object the namespace was last ensured on (so ensure_namespace is not repeated on every call)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _index() -> Any:
    """The shared Pinecone index (the existing client), with the namespace ensured. Raises VectorDBError when Pinecone is not configured or unreachable."""
    index = vector_db.init_pinecone()
    ensure_namespace(index)
    return index


def _namespace_names(stats: Any) -> list[str]:
    namespaces = _field(stats, "namespaces", {}) or {}
    return list(namespaces.keys()) if isinstance(namespaces, Mapping) else []


def ensure_namespace(index: Any = None) -> bool:
    """
    Make sure the ``tech_literature`` namespace exists. Returns True when this call created it, False when it already existed (or is left to Pinecone to create on the
    first upsert, which it does on its own).

    Raises:
        VectorDBError: Pinecone is not configured or cannot be read.
    """
    global _ready_index
    index = index if index is not None else vector_db.init_pinecone()
    if _ready_index is index:
        return False
    try:
        existing = _namespace_names(index.describe_index_stats())
    except Exception as exc:
        raise VectorDBError(f"Pinecone namespace check failed: {type(exc).__name__}") from exc

    created = False
    if NAMESPACE not in existing:
        create = getattr(index, "create_namespace", None)
        if callable(create):
            try:
                create(name=NAMESPACE)
                created = True
            except Exception as exc:  # e.g. it was created a moment ago, or this index type cannot: the first upsert creates it either way
                logger.info("tech_literature namespace not created explicitly (%s); Pinecone creates it on the first upsert", type(exc).__name__)
    _ready_index = index
    return created


def _to_metadata(vector: TechLiteratureVector) -> dict[str, Any]:
    """Everything but the id and the embedding, as Pinecone metadata (the existing conversion: scalars and lists of strings, no nulls)."""
    record = asdict(vector)
    record.pop("id", None)
    return vector_db._to_metadata(record)  # drops "embedding" too


def upsert_vector(vector: TechLiteratureVector) -> None:
    """
    Store one literature vector in the ``tech_literature`` namespace. The id is the vector's ``id``, so upserting the same id again overwrites it.

    Raises:
        VectorDBError: no id, no embedding, an embedding of the wrong size, an unknown domain, or Pinecone fails.
    """
    if not vector.id:
        raise VectorDBError("A literature vector needs an 'id'.")
    if not vector.embedding:
        raise VectorDBError("A literature vector needs an 'embedding'.")
    if len(vector.embedding) != EMBEDDING_DIMENSIONS:
        raise VectorDBError(f"Embedding has {len(vector.embedding)} dimensions, but the index needs {EMBEDDING_DIMENSIONS}.")
    if vector.domain not in DOMAINS:
        raise VectorDBError(f"Unknown domain {vector.domain!r}: use one of {', '.join(DOMAINS)}.")

    index = _index()
    try:
        index.upsert(vectors=[{"id": vector.id, "values": list(vector.embedding), "metadata": _to_metadata(vector)}], namespace=NAMESPACE)
    except Exception as exc:
        raise VectorDBError(f"Pinecone upsert failed: {type(exc).__name__}") from exc


def query_vectors(embedding: list[float], domain_filter: Optional[str] = None, top_k: int = DEFAULT_TOP_K) -> list[dict[str, Any]]:
    """
    Find the ``top_k`` literature vectors most similar to ``embedding``, optionally only those of one ``domain_filter``.

    Returns:
        A list of ``{"id": str, "score": float, "metadata": dict}``, best first (the same shape as app.rag.vector_db.query_vectors).

    Raises:
        VectorDBError: an empty embedding, or Pinecone fails.
    """
    if not embedding:
        raise VectorDBError("Query embedding is empty.")
    top_k = min(max(1, int(top_k)), MAX_TOP_K)

    index = _index()
    extra: dict[str, Any] = {"filter": {"domain": {"$eq": domain_filter}}} if domain_filter else {}
    try:
        response = index.query(vector=list(embedding), top_k=top_k, include_metadata=True, namespace=NAMESPACE, **extra)
    except Exception as exc:
        raise VectorDBError(f"Pinecone query failed: {type(exc).__name__}") from exc

    results: list[dict[str, Any]] = []
    for match in _field(response, "matches", []) or []:
        results.append(
            {
                "id": _field(match, "id", ""),
                "score": float(_field(match, "score", 0.0) or 0.0),
                "metadata": dict(_field(match, "metadata", {}) or {}),
            }
        )
    return results


def count_vectors() -> int:
    """
    The number of vectors in the ``tech_literature`` namespace (0 when it holds none).

    Raises:
        VectorDBError: Pinecone is not configured, or fails.
    """
    index = _index()
    try:
        stats = index.describe_index_stats()
    except Exception as exc:
        raise VectorDBError(f"Pinecone stats failed: {type(exc).__name__}") from exc
    namespaces = _field(stats, "namespaces", {}) or {}
    entry = namespaces.get(NAMESPACE) if isinstance(namespaces, Mapping) else None
    return int(_field(entry, "vector_count", 0) or 0) if entry is not None else 0


def delete_vector(vector_id: str) -> None:
    """
    Delete one literature vector by id. Deleting an id that is not there is not an error (Pinecone's own behaviour).

    Raises:
        VectorDBError: a blank id, or Pinecone fails.
    """
    if not vector_id:
        raise VectorDBError("A vector id is needed to delete.")
    index = _index()
    try:
        index.delete(ids=[vector_id], namespace=NAMESPACE)
    except Exception as exc:
        raise VectorDBError(f"Pinecone delete failed: {type(exc).__name__}") from exc
