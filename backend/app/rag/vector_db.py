"""
Pinecone vector store for the AI_CAO RAG pipeline.

Reads PINECONE_API_KEY and PINECONE_INDEX from the environment. The index must
already exist and be created with dimension 1536 and the cosine metric (the
size of OpenAI text-embedding-3-small vectors); this module never creates it.

Pinecone's client is synchronous, so the async functions here run its calls in a
worker thread to keep the FastAPI event loop free. Every failure is raised as a
``VectorDBError`` carrying only the underlying exception type, so callers can
degrade gracefully (the retrieval layer does) without leaking details.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

from app.rag.embeddings import EMBEDDING_DIMENSIONS

logger = logging.getLogger(__name__)

UPSERT_BATCH_SIZE = 100


class VectorDBError(Exception):
    """Raised when Pinecone is not configured or a request fails."""


_index: Any = None


def is_configured() -> bool:
    """True if both PINECONE_API_KEY and PINECONE_INDEX are set."""
    return bool(os.getenv("PINECONE_API_KEY") and os.getenv("PINECONE_INDEX"))


# ---------------------------------------------------------------------------------------------- the executive-memory namespace
# The executives' memories live in their OWN namespace so a library search (which uses the index's DEFAULT namespace and has no metadata filter) never returns one.
# The name is a setting, PINECONE_NAMESPACE, so a second deployment (staging) can use its own namespace and never write into production's. Read at call time.
#
#   unset or blank  -> "executive_memory" (the default, and what production uses).
#   a usable name   -> that name, with surrounding spaces removed.
#   anything else   -> VectorDBError. NEVER a fallback: a misspelt staging value must stop memory, not quietly write into production's namespace. And never "" or
#                      "__default__" (Pinecone's name for the default namespace): that is where the document library lives.
# The pattern below is conservative and is OURS: the Pinecone pages read for this change say namespaces are created on first upsert and that "__default__" names the
# default namespace, but do not give a naming rule. So a name Pinecone would accept may be refused here; a refused name is reported, never guessed at.
MEMORY_NAMESPACE_ENV = "PINECONE_NAMESPACE"
DEFAULT_MEMORY_NAMESPACE = "executive_memory"
MAX_NAMESPACE_CHARS = 64
_NAMESPACE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # starts with a letter or digit, so "__default__" and any "__x" are refused too


def memory_namespace() -> str:
    """The Pinecone namespace for the executives' memories. See the note above. Raises VectorDBError when PINECONE_NAMESPACE is set to something unusable."""
    name = (os.getenv(MEMORY_NAMESPACE_ENV) or "").strip()
    if not name:
        return DEFAULT_MEMORY_NAMESPACE
    if len(name) > MAX_NAMESPACE_CHARS or not _NAMESPACE_OK.match(name):
        raise VectorDBError(
            f"{MEMORY_NAMESPACE_ENV} is not a usable namespace name ({name[:40]!r}): use 1 to {MAX_NAMESPACE_CHARS} letters, digits, '_', '-' or '.', "
            "starting with a letter or digit. Memory is switched off until it is fixed."
        )
    return name


def _create_client(api_key: str) -> Any:
    from pinecone import Pinecone  # lazy: keeps backend startup light

    return Pinecone(api_key=api_key)


def init_pinecone() -> Any:
    """
    Connect to the configured Pinecone index (cached after the first success).

    Verifies that the index exists and that its dimension matches the embedding
    model, so a wrong index fails here with a clear message instead of at upsert.

    Raises:
        VectorDBError: not configured, unreachable, index missing, wrong
            dimension, or invalid API key.
    """
    global _index
    if _index is not None:
        return _index

    api_key = os.getenv("PINECONE_API_KEY")
    index_name = os.getenv("PINECONE_INDEX")
    if not api_key or not index_name:
        raise VectorDBError("PINECONE_API_KEY and PINECONE_INDEX must both be set.")

    try:
        client = _create_client(api_key)
        description = client.describe_index(index_name)
        dimension = getattr(description, "dimension", None)
        if dimension is not None and dimension != EMBEDDING_DIMENSIONS:
            raise VectorDBError(
                f"Pinecone index {index_name!r} has dimension {dimension}, but "
                f"text-embedding-3-small needs {EMBEDDING_DIMENSIONS}."
            )
        index = client.Index(index_name)
    except VectorDBError:
        raise
    except Exception as exc:
        raise VectorDBError(
            f"Could not connect to Pinecone index {index_name!r}: {type(exc).__name__}"
        ) from exc

    _index = index
    return index


def _to_metadata(chunk: Mapping[str, Any]) -> dict[str, Any]:
    """Pinecone metadata: scalars and lists of strings, no nulls, and never the vector itself."""
    metadata: dict[str, Any] = {}
    for key, value in chunk.items():
        if key == "embedding":
            continue
        if value is None:
            value = ""
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            # A list of strings is a real Pinecone metadata type, and the only kind that a filter such as {"$in": ["cto"]} can match item by item.
            # Stringifying it would store the text "['cto', 'cos']", which no such filter can match.
            metadata[key] = list(value)
            continue
        metadata[key] = value if isinstance(value, (str, int, float, bool)) else str(value)
    return metadata


async def upsert_chunks(chunks: list[dict[str, Any]], namespace: str = "") -> int:
    """
    Upsert embedded chunks into Pinecone.

    Each chunk must contain ``chunk_id`` and ``embedding`` (list of floats);
    every other field is stored as metadata (including ``text``). The vector id
    is the ``chunk_id``, so re-upserting the same chunk overwrites it.

    ``namespace`` (default: the index's default namespace, where the document library lives) keeps a separate kind of record, such as the
    executives' memory, out of the library's searches. It is only passed to Pinecone when set, so the default call is exactly as before.

    Returns:
        The number of vectors upserted.

    Raises:
        VectorDBError: a chunk is missing its id or embedding, or Pinecone fails.
    """
    if not chunks:
        return 0

    vectors: list[dict[str, Any]] = []
    for chunk in chunks:
        if not chunk.get("chunk_id") or not chunk.get("embedding"):
            raise VectorDBError("Every chunk needs 'chunk_id' and 'embedding'.")
        vectors.append(
            {
                "id": chunk["chunk_id"],
                "values": list(chunk["embedding"]),
                "metadata": _to_metadata(chunk),
            }
        )

    index = await asyncio.to_thread(init_pinecone)
    extra: dict[str, Any] = {"namespace": namespace} if namespace else {}
    try:
        for start in range(0, len(vectors), UPSERT_BATCH_SIZE):
            batch = vectors[start : start + UPSERT_BATCH_SIZE]
            await asyncio.to_thread(index.upsert, vectors=batch, **extra)
    except Exception as exc:
        raise VectorDBError(f"Pinecone upsert failed: {type(exc).__name__}") from exc
    return len(vectors)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


async def query_vectors(
    embedding: list[float], top_k: int = 5, *, namespace: str = "", metadata_filter: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """
    Find the ``top_k`` most similar chunks.

    ``namespace`` and ``metadata_filter`` (a Pinecone filter such as ``{"type": {"$eq": "executive_memory"}}``) are optional and only passed to
    Pinecone when given, so a plain call searches the default namespace with no filter, exactly as before.

    Returns:
        A list of ``{"id": str, "score": float, "metadata": dict}``, best first.

    Raises:
        VectorDBError: not configured, or Pinecone fails.
    """
    if not embedding:
        raise VectorDBError("Query embedding is empty.")
    top_k = max(1, int(top_k))

    index = await asyncio.to_thread(init_pinecone)
    extra: dict[str, Any] = {}
    if namespace:
        extra["namespace"] = namespace
    if metadata_filter:
        extra["filter"] = dict(metadata_filter)
    try:
        response = await asyncio.to_thread(
            index.query, vector=list(embedding), top_k=top_k, include_metadata=True, **extra
        )
    except Exception as exc:
        raise VectorDBError(f"Pinecone query failed: {type(exc).__name__}") from exc

    matches = _field(response, "matches", []) or []
    results: list[dict[str, Any]] = []
    for match in matches:
        metadata = _field(match, "metadata", {}) or {}
        results.append(
            {
                "id": _field(match, "id", ""),
                "score": float(_field(match, "score", 0.0) or 0.0),
                "metadata": dict(metadata),
            }
        )
    return results
