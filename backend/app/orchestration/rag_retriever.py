"""
CURATED ARCHITECTURE RAG: a small, high-priority collection of the platform's own design documents, kept apart from the aquaculture library.

    platform_architecture   a Pinecone NAMESPACE of the same index the library uses (the library is the default namespace, the executives' memory has its own). A search of the
                            library never returns these chunks, and a search here never returns library text, so the two cannot be confused.

WHAT IS IN IT. Only documents a person curated by hand (ARCHITECTURE_DOCUMENTS below), ingested by scripts/ingest_architecture_docs.py. Every chunk is tagged collection=platform_architecture,
priority=high, and document_type "other". Nothing is fetched from the web and nothing is ingested automatically.

WHEN THE CTO USES IT. ``is_architecture_query`` decides, from the message, whether it is about the platform's structure, conventions or past decisions. Only then does the CTO search this
collection first (cto_agent._build_system_prompt); the aquaculture library is searched only for aquaculture questions, as before.

``retrieve_architecture_context`` NEVER RAISES: with RAG unconfigured, a timeout or any failure it returns an empty result, so the CTO keeps answering without it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from app.rag import embeddings, vector_db
from app.rag.document_processor import MIN_CHUNK_CHARS, DocumentProcessingError, _chunk_with_headings, process_document
from app.rag.retrieval import RetrievalResult, _format_matches  # the same excerpt format the library uses

logger = logging.getLogger(__name__)

ARCHITECTURE_NAMESPACE = "platform_architecture"
COLLECTION_TAG = "platform_architecture"
PRIORITY_TAG = "high"
ARCHITECTURE_TOP_K = 4
ARCHITECTURE_MIN_SCORE = 0.25  # a weaker match is not served: an irrelevant excerpt is worse than none
ARCHITECTURE_TIMEOUT_SECONDS = 20.0

# The five documents the collection is made of (file names; the ingest script is given the folder that holds them).
ARCHITECTURE_DOCUMENTS = (
    "Century Aquaculture Intelligent Platform.docx",
    "AI Orchestration.docx",
    "AI Orchestration for Memories.docx",
    "Century Aqua AI -SaaS Development.docx",
    "Marine Tilapia_Aquaculture Asia Pacific Nov-Dec 20_241123_155646.pdf",
)

# A message is about the platform when it names its structure, conventions, design or past decisions. Whole words only; a false positive costs one extra search.
_ARCHITECTURE_TERMS = (
    "architecture", "architectural", "platform structure", "system design", "design decision", "past decision", "previous decision", "we decided", "convention", "conventions",
    "orchestration", "chief of staff", "shared context", "memory controller", "agent registry", "executive team", "saas", "multi-tenant", "tier", "tiers", "roadmap",
    "how is the platform", "how does the platform", "platform design", "intelligent platform", "mission control", "design doc", "design document",
)
_ARCHITECTURE_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(t) for t in _ARCHITECTURE_TERMS) + r")(?:s|es)?(?![A-Za-z0-9_])")


def is_architecture_query(query: Any) -> bool:
    """True if the message is about the platform's structure, conventions or past decisions (so the curated collection is searched first). Pure; a non-string is False."""
    return bool(isinstance(query, str) and _ARCHITECTURE_RE.search(query))


async def _search(query: str, top_k: int) -> list[dict[str, Any]]:
    embedding = await embeddings.generate_embedding(query)
    return await vector_db.query_vectors(embedding, top_k=top_k, namespace=ARCHITECTURE_NAMESPACE)


async def retrieve_architecture_context(query: str, top_k: int = ARCHITECTURE_TOP_K) -> RetrievalResult:
    """Excerpts from the curated platform_architecture collection for ``query``, in the library's own excerpt format. Empty on a blank query, no RAG, no match or any failure."""
    if not isinstance(query, str) or not query.strip():
        return RetrievalResult()
    if not (embeddings.is_configured() and vector_db.is_configured()):
        return RetrievalResult()
    try:
        matches = await asyncio.wait_for(_search(query, top_k), timeout=ARCHITECTURE_TIMEOUT_SECONDS)
    except Exception as exc:  # a timeout, embeddings, Pinecone, anything unexpected
        logger.warning("architecture RAG failed (%s); continuing without it.", type(exc).__name__)
        return RetrievalResult()
    return _format_matches([m for m in matches if float(m.get("score", 0.0)) >= ARCHITECTURE_MIN_SCORE])


# ----------------------------------------------------------------------------------------------------------- ingestion (run by hand, fails loudly)
CURATED_METADATA = {"collection": COLLECTION_TAG, "priority": PRIORITY_TAG, "domain": "platform_architecture", "source_type": "internal_design_document", "reliability": "curated"}


def read_docx_text(path: Path) -> str:
    """The text of a Word file: paragraphs first (a heading style becomes its own line), then tables as ' | ' rows. Raises DocumentProcessingError for an unreadable or empty file."""
    try:
        import docx  # python-docx, already a requirement (app/api/documents.py uses it)

        document = docx.Document(str(path))
    except Exception as exc:
        raise DocumentProcessingError(f"{path.name} could not be read as a Word file ({type(exc).__name__}).") from exc
    lines = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                lines.append(" | ".join(cells))
    text = "\n".join(lines).strip()
    if not text:
        raise DocumentProcessingError(f"No text in {path.name}.")
    return text


def curated_chunks(file_path: str | Path) -> list[dict[str, Any]]:
    """
    Chunks of one curated document, each carrying CURATED_METADATA. A PDF goes through the library's own processor (so it keeps its page numbers); a Word file is chunked with the same
    structure-aware chunker (a Word file has no fixed pages, so page_number is left empty). The ids come from the file's bytes, so re-ingesting an unchanged file overwrites, never duplicates.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"document not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return process_document(path, "other", extra_metadata=CURATED_METADATA)
    if suffix != ".docx":
        raise ValueError(f"only .docx and .pdf files can be ingested here, not {suffix or 'a file with no extension'}")
    from datetime import datetime, timezone

    from app.rag.document_processor import DEFAULT_CHUNK_SIZE, DEFAULT_OVERLAP, _document_id

    pairs, _ = _chunk_with_headings(read_docx_text(path), DEFAULT_CHUNK_SIZE, DEFAULT_OVERLAP, "")
    document_id, stamp = _document_id(path), datetime.now(timezone.utc).isoformat(timespec="seconds")
    chunks = [
        {**CURATED_METADATA, "document_id": document_id, "chunk_id": f"arch-{document_id}-{i:05d}", "source_file": path.name, "page_number": None, "section_heading": heading,
         "date_ingested": stamp, "document_type": "other", "text": text}
        for i, (heading, text) in enumerate(p for p in pairs if len(p[1]) >= MIN_CHUNK_CHARS)
    ]
    if not chunks:
        raise DocumentProcessingError(f"No usable text chunks in {path.name}.")
    return chunks


async def ingest_architecture_document(file_path: str | Path, *, dry_run: bool = False, log=print) -> int:
    """Chunk, embed and upsert ONE curated document into the platform_architecture namespace. Returns the number of chunks (stored, or that would be on a dry run). Raises on failure."""
    path = Path(file_path)
    chunks = await asyncio.to_thread(curated_chunks, path)
    for chunk in chunks:  # a PDF's ids come from the library's processor: the namespace keeps them apart, but tag the id too so it can never collide with a library id
        if not str(chunk["chunk_id"]).startswith("arch-"):
            chunk["chunk_id"] = "arch-" + chunk["chunk_id"]
    log(f"  {path.name}: {len(chunks)} chunks")
    if dry_run:
        return len(chunks)
    if not embeddings.is_configured():
        raise embeddings.EmbeddingError("OPENAI_API_KEY is not configured.")
    if not vector_db.is_configured():
        raise vector_db.VectorDBError("PINECONE_API_KEY and PINECONE_INDEX must both be set.")
    vectors = await embeddings.generate_embeddings_batch([c["text"] for c in chunks])
    stored = await vector_db.upsert_chunks([{**c, "embedding": v} for c, v in zip(chunks, vectors)], namespace=ARCHITECTURE_NAMESPACE)
    log(f"  stored {stored} vectors in namespace {ARCHITECTURE_NAMESPACE!r}")
    return stored
