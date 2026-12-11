"""
Ingest the five domain documents into the RAG index (Pinecone) with per-agent access tags.

    backend\\venv\\Scripts\\python.exe backend\\scripts\\ingest_documents.py              # find the five files, ingest, then verify
    backend\\venv\\Scripts\\python.exe backend\\scripts\\ingest_documents.py --dry-run    # parse and chunk only: no OpenAI or Pinecone call, no keys needed
    backend\\venv\\Scripts\\python.exe backend\\scripts\\ingest_documents.py --folder "D:\\docs"

FILES are looked for in: --folder (repeatable), $KNOWLEDGE_DOCS_DIR, the folder they were found in on this machine (~\\OneDrive\\Desktop\\Century Aquaculture\\Admin\\century-aqua website
development), <repo>\\docs, <repo>\\data, the repo root. Each file comes from the first folder that holds it.

WHAT IT DOES. PDF text comes from the library's own extractor (PyMuPDF, pdfplumber fallback); Word text from python-docx in document order, tables included. Chunks hold about 650 estimated
tokens (500 to 800; a document's last chunk can be shorter) with a 50-token overlap. Each is embedded with OpenAI text-embedding-3-small and upserted to the index named by PINECONE_INDEX
(century-aqua-rag) with this metadata: document_name, chunk_index (1-based), content_type, agent_access ("cto,cos"), text_preview (first 100 characters), plus what retrieval and citation need:
text, agent_access_list, chunk_count, section_heading, page_number (PDF only), source_file, document_type, document_id, date_ingested, collection, domain, source_type, reliability.
Token counts are ESTIMATES (0.75 words per token, as app/rag/document_processor does): no tokenizer is installed.

TWO ACCESS FIELDS, because Pinecone filters match whole values: no filter can ask whether the string "cto,cos" CONTAINS "cto". ``agent_access`` keeps the comma-separated string the brief asks for;
``agent_access_list`` holds the same agents as a LIST, which a filter can match: {"agent_access_list": {"$in": ["cto"]}}.

WHERE IT WRITES: its own namespace (default ``knowledge_base``), NOT the index's default namespace. The default namespace is the document library that the CAO, COO, CMO and CSO search with no
filter, so a tag there would not stop any of them reading a chunk. Nothing reads ``knowledge_base`` until an agent is wired to it, and that wiring must apply the agent_access filter: the tags
are labels, not enforcement. It is not ``platform_architecture`` either (the CTO's curated collection, scripts/ingest_architecture_docs.py).

RE-RUNNING IS SAFE: ids are kb-<file name slug>-<chunk number>, so a re-run overwrites in place and chunks left from a longer earlier version of the same file are deleted.
Needs in backend/.env: OPENAI_API_KEY, PINECONE_API_KEY, PINECONE_INDEX. Exit codes: 0 all five ingested and verified, 1 something failed, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.rag import embeddings, vector_db  # noqa: E402
from app.rag.document_processor import (  # noqa: E402
    MIN_CHUNK_CHARS, DocumentProcessingError, _document_id, _hard_split, _is_heading, _overlap_tail, _split_sentences, estimate_tokens, extract_text_from_pdf,
)

DEFAULT_NAMESPACE = "knowledge_base"
COLLECTION = "knowledge_base"
TARGET_TOKENS = 650  # a chunk is closed when the next sentence would take it past this
MAX_TOKENS = 800  # the most a chunk may hold (an overlap or a tail merge never pushes past it)
OVERLAP_TOKENS = 50
MIN_TAIL_TOKENS = 120  # a document's last chunk shorter than this is folded into the one before it, when that fits in MAX_TOKENS
PREVIEW_CHARS = 100
EMBED_BATCH = 20  # chunks embedded and upserted per step (also the progress granularity)
MAX_METADATA_BYTES = 38_000  # Pinecone allows 40 KB of metadata per vector
VERIFY_QUERY = "4-tier memory system"
VERIFY_AGENT = "cto"
KNOWN_DOCS_FOLDER = Path.home() / "OneDrive" / "Desktop" / "Century Aquaculture" / "Admin" / "century-aqua website development"
_NAMESPACE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # the library's own rule (vector_db): never "" or "__default__"


@dataclass(frozen=True)
class DocSpec:
    name: str
    content_type: str
    agents: tuple[str, ...]
    domain: str
    source_type: str


DOCUMENTS: tuple[DocSpec, ...] = (
    DocSpec("Marine Tilapia_Aquaculture Asia Pacific Nov-Dec 20_241123_155646.pdf", "market_analysis", ("cao", "cmo", "cso", "dr_aqua"), "aquaculture_industry", "industry_publication"),
    DocSpec("Century Aquaculture Intelligent Platform.docx", "architecture_doc", ("cto", "cos", "coo"), "platform_architecture", "internal_design_document"),
    DocSpec("AI Orchestration.docx", "architecture_doc", ("cto", "cos"), "platform_architecture", "internal_design_document"),
    DocSpec("AI Orchestration for Memories.docx", "architecture_doc", ("cto", "cos"), "platform_architecture", "internal_design_document"),
    DocSpec("Century Aqua AI -SaaS Development.docx", "architecture_doc", ("cto", "cmo", "cos"), "platform_architecture", "internal_design_document"),
)


@dataclass
class Unit:
    """One piece of text to pack: a sentence, a table row or a heading line, with the section heading in force and (PDF) the page."""

    heading: str
    text: str
    page: int | None = None


@dataclass
class Piece:
    sentences: list[str]
    carried: int  # how many leading sentences are overlap copied from the previous chunk
    heading: str
    page: int | None

    def text(self) -> str:
        return " ".join(self.sentences)


@dataclass
class Chunk:
    id: str
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


# ----------------------------------------------------------------------------------------------------------------------- reading
def _text_units(text: str, heading: str, page: int | None) -> tuple[list[Unit], str]:
    """Plain text (one PDF page) -> units. A heading line is kept as a unit of its own, so a search for a section's title can find it. Returns the units and the heading in force at the end."""
    units: list[Unit] = []
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            paragraph = " ".join(buffer)
            buffer.clear()
            units.extend(Unit(heading, sentence, page) for sentence in _split_sentences(paragraph))

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif _is_heading(line):
            flush()
            heading = line.rstrip(":").strip()
            units.append(Unit(heading, line, page))
        else:
            buffer.append(line)
    flush()
    return units, heading


def pdf_units(path: Path) -> list[Unit]:
    units: list[Unit] = []
    heading = ""
    for page in extract_text_from_pdf(path):
        page_units, heading = _text_units(page["text"], heading, page["page_number"])
        units.extend(page_units)
    return units


def docx_units(path: Path) -> list[Unit]:
    """A Word file in document order: a heading-styled paragraph (or a heading-looking line) starts a section, a table row is one unit ' | '-joined, other paragraphs are split into sentences."""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = docx.Document(str(path))
    except Exception as exc:
        raise DocumentProcessingError(f"{path.name} could not be read as a Word file ({type(exc).__name__}).") from exc
    units: list[Unit] = []
    heading = ""
    for child in document.element.body.iterchildren():
        kind = child.tag.rsplit("}", 1)[-1]
        if kind == "p":
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            if len(text) <= 150 and (style.lower().startswith(("heading", "title")) or _is_heading(text)):
                heading = text.rstrip(":").strip()
                units.append(Unit(heading, text))
            else:
                units.extend(Unit(heading, sentence) for sentence in _split_sentences(text))
        elif kind == "tbl":
            for row in Table(child, document).rows:
                cells: list[str] = []
                for cell in row.cells:
                    value = cell.text.strip().replace("\n", " ")
                    if value and (not cells or cells[-1] != value):  # a merged cell repeats itself across the row
                        cells.append(value)
                if cells:
                    units.append(Unit(heading, " | ".join(cells)))
    if not units:
        raise DocumentProcessingError(f"No text in {path.name}.")
    return units



# ----------------------------------------------------------------------------------------------------------------------- chunking
def _fit(unit: Unit, limit: int) -> list[Unit]:
    """A unit longer than ``limit`` tokens (a table row, a run-on sentence) is cut into word windows that fit."""
    if estimate_tokens(unit.text) <= limit:
        return [unit]
    return [Unit(unit.heading, piece, unit.page) for piece in _hard_split(unit.text, limit)]


def pack_units(units: list[Unit], target: int = TARGET_TOKENS, overlap: int = OVERLAP_TOKENS, hard_max: int = MAX_TOKENS, min_tail: int = MIN_TAIL_TOKENS) -> list[Piece]:
    """
    Pack units into chunks of about ``target`` tokens. A chunk closes when the next unit would take it past ``target``; the next one opens with the trailing whole sentences of the
    last (up to ``overlap`` tokens), unless that would push it past ``hard_max``. Section headings do NOT force a break, so short sections share a chunk (a break at every heading would
    make many chunks of 50 tokens). Each chunk's heading and page are those of its first NEW unit. A final chunk shorter than ``min_tail`` is folded into the one before it when the
    result still fits in ``hard_max``.
    """
    pieces: list[Piece] = []
    current: Piece | None = None
    tokens = 0
    for unit in units:
        for part in _fit(unit, target):
            size = estimate_tokens(part.text)
            if current is not None and len(current.sentences) > current.carried and tokens + size > target:
                pieces.append(current)
                carry = _overlap_tail(current.sentences, overlap)
                carry_tokens = estimate_tokens(" ".join(carry))
                if carry_tokens + size > hard_max:
                    carry, carry_tokens = [], 0
                current, tokens = Piece(list(carry), len(carry), part.heading, part.page), carry_tokens
            if current is None:
                current, tokens = Piece([], 0, part.heading, part.page), 0
            if len(current.sentences) == current.carried:  # the first NEW unit of this chunk: its heading and page describe the chunk
                current.heading, current.page = part.heading, part.page
            current.sentences.append(part.text)
            tokens += size
    if current is not None and len(current.sentences) > current.carried:
        pieces.append(current)
    if len(pieces) > 1:
        last = pieces[-1]
        fresh = last.sentences[last.carried :]
        if estimate_tokens(" ".join(fresh)) < min_tail and estimate_tokens(pieces[-2].text() + " " + " ".join(fresh)) <= hard_max:
            pieces[-2].sentences.extend(fresh)
            pieces.pop()
    return pieces


def slug(name: str) -> str:
    """A file name as a vector-id prefix: lower case, letters and digits, single hyphens. Deterministic, so a re-run overwrites its own vectors."""
    return re.sub(r"[^a-z0-9]+", "-", Path(name).stem.lower()).strip("-")[:60]


def build_chunks(spec: DocSpec, path: Path) -> list[Chunk]:
    """Read one file and return its chunks with the full metadata. Raises DocumentProcessingError when nothing usable is in it."""
    units = pdf_units(path) if path.suffix.lower() == ".pdf" else docx_units(path)
    pieces = [p for p in pack_units(units) if len(p.text()) >= MIN_CHUNK_CHARS]
    if not pieces:
        raise DocumentProcessingError(f"No usable text chunks in {path.name}.")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    agents = list(spec.agents)
    chunks: list[Chunk] = []
    for number, piece in enumerate(pieces, start=1):
        text = piece.text()
        metadata: dict[str, Any] = {
            "document_name": spec.name, "chunk_index": number, "content_type": spec.content_type, "agent_access": ",".join(agents), "text_preview": text[:PREVIEW_CHARS],
            "agent_access_list": agents, "chunk_count": len(pieces), "section_heading": piece.heading, "source_file": spec.name, "document_type": "other", "document_id": _document_id(path),
            "date_ingested": stamp, "collection": COLLECTION, "domain": spec.domain, "source_type": spec.source_type, "reliability": "curated", "text": text,
        }
        if piece.page is not None:
            metadata["page_number"] = piece.page
        if len(text.encode("utf-8")) > MAX_METADATA_BYTES:
            raise DocumentProcessingError(f"{path.name}: chunk {number} is too large for Pinecone metadata.")
        chunks.append(Chunk(f"kb-{slug(spec.name)}-{number:05d}", text, metadata))
    return chunks


# ----------------------------------------------------------------------------------------------------------------------- finding the files
def search_folders(extra: list[Path] | None = None) -> list[Path]:
    folders: list[Path] = list(extra or [])
    if os.getenv("KNOWLEDGE_DOCS_DIR"):
        folders.append(Path(os.environ["KNOWLEDGE_DOCS_DIR"]))
    folders += [KNOWN_DOCS_FOLDER, REPO_DIR / "docs", REPO_DIR / "data", REPO_DIR, BACKEND_DIR / "docs", BACKEND_DIR / "data"]
    seen: list[Path] = []
    for folder in folders:
        if folder not in seen:
            seen.append(folder)
    return seen


def locate(spec: DocSpec, folders: list[Path]) -> Path | None:
    for folder in folders:
        candidate = folder / spec.name
        if candidate.is_file():
            return candidate
    return None



# ----------------------------------------------------------------------------------------------------------------------- embedding and upserting
def resolve_namespace(value: str | None) -> str:
    """The namespace to write to: the given name, else knowledge_base. Never the default namespace (the document library) and never the executives' memory or curated architecture ones."""
    name = (value or DEFAULT_NAMESPACE).strip()
    if not _NAMESPACE_OK.match(name) or len(name) > vector_db.MAX_NAMESPACE_CHARS:
        raise ValueError(f"not a usable namespace name: {name[:40]!r}")
    if name in {vector_db.DEFAULT_MEMORY_NAMESPACE, "platform_architecture"}:
        raise ValueError(f"namespace {name!r} belongs to something else; use another name")
    return name


async def delete_stale(prefix: str, keep: set[str], namespace: str, log=print) -> int:
    """Delete this document's vectors that are no longer produced (a file that got shorter). Only ids under its own prefix, only in our namespace."""
    index = await asyncio.to_thread(vector_db.init_pinecone)
    existing: list[str] = []
    for page in await asyncio.to_thread(lambda: list(index.list(prefix=prefix, namespace=namespace))):
        # Older SDKs yield pages of plain id strings; Pinecone SDK v10 yields pages of ListItem objects that carry the id in .id.
        existing.extend(item if isinstance(item, str) else item.id for item in page if isinstance(item, str) or getattr(item, "id", None))
    stale = [i for i in existing if i not in keep]
    if stale:
        await asyncio.to_thread(lambda: index.delete(ids=stale, namespace=namespace))
        log(f"  removed {len(stale)} stale chunk(s) left by an earlier, longer version")
    return len(stale)


async def ingest_one(spec: DocSpec, path: Path, namespace: str, *, dry_run: bool, number: int, total: int, log=print) -> dict[str, Any]:
    """Parse, chunk, embed and upsert one document, printing progress. Returns its counts. Raises on any failure (the caller reports it and carries on with the next document)."""
    log(f"[{number}/{total}] Processing {spec.name} ...")
    log(f"  source: {path}")
    chunks = await asyncio.to_thread(build_chunks, spec, path)
    sizes = [estimate_tokens(c.text) for c in chunks]
    log(f"  parsed and chunked: {len(chunks)} chunks, {sum(sizes)} est. tokens (chunk size min {min(sizes)} / avg {sum(sizes) // len(sizes)} / max {max(sizes)}), "
        f"content_type={spec.content_type}, agent_access={','.join(spec.agents)}")
    if dry_run:
        for chunk in chunks[:2]:
            log(f"    chunk {chunk.metadata['chunk_index']}: {chunk.metadata['text_preview']!r}")
        return {"name": spec.name, "chunks": len(chunks), "upserted": 0, "tokens": sum(sizes)}
    upserted = 0
    for start in range(0, len(chunks), EMBED_BATCH):
        batch = chunks[start : start + EMBED_BATCH]
        vectors = await embeddings.generate_embeddings_batch([c.text for c in batch])
        stored = await vector_db.upsert_chunks([{**c.metadata, "chunk_id": c.id, "embedding": v} for c, v in zip(batch, vectors)], namespace=namespace)
        upserted += stored
        log(f"  {spec.name}: Chunk {batch[-1].metadata['chunk_index']}/{len(chunks)} embedded. Upserted to Pinecone ({upserted}/{len(chunks)}).")
    await delete_stale(f"kb-{slug(spec.name)}-", {c.id for c in chunks}, namespace, log)
    return {"name": spec.name, "chunks": len(chunks), "upserted": upserted, "tokens": sum(sizes)}


# ----------------------------------------------------------------------------------------------------------------------- verification
async def verify(namespace: str, log=print, query: str = VERIFY_QUERY, agent: str = VERIFY_AGENT) -> bool:
    """Ask Pinecone for ``query`` as ``agent`` would: filtered to chunks whose agent_access_list contains it. Prints the top chunk and proves the filter by asking as an agent without access."""
    log(f"\nVerification: query {query!r} as agent {agent!r} (filter agent_access_list $in [{agent!r}], namespace {namespace!r})")
    vector = await embeddings.generate_embedding(query)
    for attempt in range(1, 7):  # a fresh upsert can take a few seconds to become searchable
        found = await vector_db.query_vectors(vector, top_k=3, namespace=namespace, metadata_filter={"agent_access_list": {"$in": [agent]}})
        if found:
            break
        log(f"  nothing visible yet (attempt {attempt}/6); waiting 5 s for the index ...")
        await asyncio.sleep(5)
    if not found:
        log("  VERIFICATION FAILED: the query returned no chunks.")
        return False
    top = found[0]
    meta = top["metadata"]
    log(f"  top result: score {top['score']:.3f} | {meta.get('document_name')} | chunk {meta.get('chunk_index')}/{meta.get('chunk_count')} | section: {meta.get('section_heading') or '-'}")
    log(f"  agent_access={meta.get('agent_access')!r} content_type={meta.get('content_type')!r}")
    log("  --- top chunk text ---")
    log("  " + str(meta.get("text", "")).strip().replace("\n", "\n  "))
    log("  --- end ---")
    allowed = all(agent in (m["metadata"].get("agent_access_list") or []) for m in found)
    log(f"  every returned chunk lists {agent!r} in its agent_access: {allowed}")
    denied = await vector_db.query_vectors(vector, top_k=3, namespace=namespace, metadata_filter={"agent_access_list": {"$in": ["no_such_agent"]}})
    log(f"  the same query as an agent with no access returns {len(denied)} chunks (expected 0)")
    return allowed and not denied



# ----------------------------------------------------------------------------------------------------------------------- the run
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ingest the five domain documents into the RAG index with per-agent access tags.")
    parser.add_argument("--folder", action="append", type=Path, default=[], help="A folder to look for the files in (repeatable; searched before the defaults).")
    parser.add_argument("--namespace", default=None, help=f"Pinecone namespace to write to (default {DEFAULT_NAMESPACE!r}).")
    parser.add_argument("--dry-run", action="store_true", help="Parse and chunk only: no OpenAI or Pinecone call, no keys needed.")
    parser.add_argument("--skip-verify", action="store_true", help="Do not run the verification query at the end.")
    return parser


async def run(args: argparse.Namespace, log=print) -> int:
    try:
        namespace = resolve_namespace(args.namespace)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    folders = search_folders(args.folder)
    found = {spec.name: locate(spec, folders) for spec in DOCUMENTS}
    log("Locating the documents:")
    for spec in DOCUMENTS:
        log(f"  {'FOUND  ' if found[spec.name] else 'MISSING'} {spec.name}" + (f"\n          {found[spec.name]}" if found[spec.name] else ""))
    if not args.dry_run:
        missing_keys = [n for n, ok in (("OPENAI_API_KEY", embeddings.is_configured()), ("PINECONE_API_KEY and PINECONE_INDEX", vector_db.is_configured())) if not ok]
        if missing_keys:
            print(f"error: {' and '.join(missing_keys)} must be set in backend/.env", file=sys.stderr)
            return 1
        log(f"\nWriting to index {os.environ['PINECONE_INDEX']!r}, namespace {namespace!r}, embedding with {embeddings.EMBEDDING_MODEL}.")
    else:
        log("\nDRY RUN: nothing is sent to OpenAI or Pinecone.")
    started = time.monotonic()
    results: list[dict[str, Any]] = []
    failed: list[str] = []
    for number, spec in enumerate(DOCUMENTS, start=1):
        path = found[spec.name]
        if path is None:
            failed.append(f"{spec.name} (file not found)")
            continue
        try:
            results.append(await ingest_one(spec, path, namespace, dry_run=args.dry_run, number=number, total=len(DOCUMENTS), log=log))
        except Exception as exc:  # report it and carry on: one bad file must not stop the other four
            log(f"  FAILED: {spec.name}: {type(exc).__name__}: {exc}")
            failed.append(f"{spec.name} ({type(exc).__name__})")
    chunks = sum(r["chunks"] for r in results)
    upserted = sum(r["upserted"] for r in results)
    log("\n" + "=" * 78)
    log(f"Documents processed: {len(results)}/{len(DOCUMENTS)}   Chunks created: {chunks}   Estimated tokens: {sum(r['tokens'] for r in results)}   "
        + (f"Upserted: {upserted}" if not args.dry_run else "Upserted: 0 (dry run)") + f"   Time: {time.monotonic() - started:.1f}s")
    for r in results:
        log(f"  {r['name']}: {r['chunks']} chunks" + (f", {r['upserted']} upserted" if not args.dry_run else ""))
    for item in failed:
        log(f"  FAILED: {item}")
    verified = True
    if not args.dry_run and not args.skip_verify and results:
        try:
            verified = await verify(namespace, log)
        except Exception as exc:
            log(f"  VERIFICATION FAILED: {type(exc).__name__}: {exc}")
            verified = False
        log(f"Verification: {'PASSED' if verified else 'FAILED'}")
    complete = not failed and (args.dry_run or upserted == chunks)
    return 0 if complete and verified else 1


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")  # a Windows console that cannot show a character must not crash the run
    except (AttributeError, ValueError):
        pass
    return asyncio.run(run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())

