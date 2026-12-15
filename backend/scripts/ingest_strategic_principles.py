"""
Ingest the STRATEGIC PRINCIPLES corpus (backend/data/strategic_principles.json) into Pinecone, namespace ``strategic_principles``. Part 1 of 2 of the Strategic Thinking and Effective Communication layer.

    cd backend; python scripts/ingest_strategic_principles.py [--dry-run] [--file PATH] [--namespace NAME]

WHAT IS STORED. One vector per principle, id = the entry's ``id`` (so a re-run overwrites and never duplicates). The vector is the embedding of a short ADAPTED text (embedding_text: the core wisdom, its domains
and what it means for each role), NOT the ancient wording: the corpus is curated guidance in a fixed structure, and no raw classical text is embedded. The metadata holds principle, source, core_wisdom,
business_mapping, domain and communication_rule, plus ``roles`` (the roles the entry maps, a list of strings, so a query can filter by role) and ``type``. Pinecone metadata cannot hold a nested object, so
business_mapping is stored as JSON text (get_strategic_framework reads it back).

THE EXISTING STACK ONLY. OpenAI text-embedding-3-small through app.rag.embeddings (batched), the shared Pinecone index through app.rag.vector_db (init_pinecone checks the dimension; upsert_chunks writes in
batches into the namespace). No new client, no new setting beyond the two Pinecone ones and OPENAI_API_KEY the backend already uses.

--dry-run reads and VALIDATES the file and prints what would be written (ids, roles, the size of each vector's metadata). It makes NO embedding call (it is free), NO Pinecone call and writes nothing.

ERRORS. A file that is missing, is not JSON, is not a list or has an entry with a missing or empty field is reported with the entry's id and the field, and NOTHING is ingested (a half-valid corpus is not
written). A missing key or Pinecone setting, an embedding failure or a Pinecone failure is reported and nothing is half-written to the user's surprise: embedding happens for ALL entries before the first upsert.
Exit code: 0 ok, 1 an ingestion failure, 2 a bad file or missing setup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import strategic_framework as sf  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402

logger = logging.getLogger("ingest_strategic_principles")

DEFAULT_FILE = BACKEND_DIR / "data" / "strategic_principles.json"
NAMESPACE = sf.NAMESPACE
REQUIRED_TEXT = ("id", "principle", "source", "core_wisdom", "communication_rule")
MAX_METADATA_BYTES = 30_000  # Pinecone allows 40 KB of metadata per vector: a margin
_ID_OK = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,80}$")
_NAMESPACE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class CorpusError(ValueError):
    """The corpus file is not usable. The message names the entry and the field."""


# ------------------------------------------------------------------------------------------------ reading and checking the corpus
def load_corpus(path: Path) -> list[dict[str, Any]]:
    """The entries of the corpus file, checked. Raises CorpusError (never anything else) for a missing file, invalid JSON, a wrong shape or an entry with a bad field."""
    try:
        raw = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise CorpusError(f"the corpus file does not exist: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise CorpusError(f"the corpus file cannot be read ({type(exc).__name__}): {path}") from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise CorpusError(f"the corpus file is not valid JSON ({exc.msg} at line {getattr(exc, 'lineno', '?')})") from None
    if not isinstance(data, list) or not data:
        raise CorpusError("the corpus must be a non-empty JSON list of entries")
    seen: set[str] = set()
    for number, entry in enumerate(data, start=1):
        label = f"entry {number}" + (f" ({entry.get('id')})" if isinstance(entry, dict) and isinstance(entry.get("id"), str) else "")
        validate_entry(entry, label)
        if entry["id"] in seen:
            raise CorpusError(f"{label}: the id is used twice")
        seen.add(entry["id"])
    return data


def validate_entry(entry: Any, label: str) -> None:
    """Raises CorpusError when ``entry`` does not have the corpus structure."""
    if not isinstance(entry, dict):
        raise CorpusError(f"{label}: an entry must be an object")
    for name in REQUIRED_TEXT:
        if not isinstance(entry.get(name), str) or not entry[name].strip():
            raise CorpusError(f"{label}: '{name}' must be a non-empty string")
    if not _ID_OK.match(entry["id"]):
        raise CorpusError(f"{label}: the id must be lower-case letters, digits, '_', '-' or '.'")
    mapping = entry.get("business_mapping")
    if not isinstance(mapping, dict) or not mapping:
        raise CorpusError(f"{label}: 'business_mapping' must be a non-empty object of role -> text")
    for role, text in mapping.items():
        if role not in sf.CANONICAL_ROLES:
            raise CorpusError(f"{label}: business_mapping has the unknown role {str(role)[:20]!r} (use {', '.join(sf.CANONICAL_ROLES)})")
        if not isinstance(text, str) or not text.strip():
            raise CorpusError(f"{label}: business_mapping[{role}] must be a non-empty string")
    domain = entry.get("domain")
    if not isinstance(domain, list) or not domain or not all(isinstance(item, str) and item.strip() for item in domain):
        raise CorpusError(f"{label}: 'domain' must be a non-empty list of strings")


# ------------------------------------------------------------------------------------------------ what is embedded and what is stored
def embedding_text(entry: dict[str, Any]) -> str:
    """The ADAPTED text that is embedded: the core wisdom, the domains and what the principle means for each role. Never the classical wording (``principle``), which is stored as metadata only."""
    lines = [entry["core_wisdom"].strip(), "Areas: " + ", ".join(item.strip().replace("_", " ") for item in entry["domain"]) + "."]
    lines += [f"For the {role}: {text.strip()}" for role, text in entry["business_mapping"].items()]
    return "\n".join(lines)


def build_metadata(entry: dict[str, Any]) -> dict[str, Any]:
    """The Pinecone metadata of one entry: principle, source, core_wisdom, business_mapping (as JSON text: Pinecone cannot hold an object), domain, communication_rule, roles and type."""
    return {
        "type": sf.RECORD_TYPE,
        "principle": entry["principle"].strip(),
        "source": entry["source"].strip(),
        "core_wisdom": entry["core_wisdom"].strip(),
        "business_mapping": json.dumps({role: text.strip() for role, text in entry["business_mapping"].items()}, ensure_ascii=False),
        "domain": [item.strip() for item in entry["domain"]],
        "communication_rule": entry["communication_rule"].strip(),
        "roles": list(entry["business_mapping"]),
    }


def build_chunks(entries: list[dict[str, Any]], vectors: list[list[float]]) -> list[dict[str, Any]]:
    """The records vector_db.upsert_chunks takes: ``chunk_id`` (the entry id), ``embedding`` and the metadata. ``vectors`` is in the order of ``entries``."""
    chunks = []
    for entry, vector in zip(entries, vectors, strict=True):
        meta = build_metadata(entry)
        if len(json.dumps(meta, ensure_ascii=False).encode("utf-8")) > MAX_METADATA_BYTES:
            raise CorpusError(f"{entry['id']}: too large for Pinecone metadata")
        chunks.append({"chunk_id": entry["id"], "embedding": vector, **meta})
    return chunks


def resolve_namespace(value: str | None) -> str:
    """The namespace to write to: the given name, else strategic_principles. Never the default namespace (the document library) or one that belongs to something else."""
    name = (value or NAMESPACE).strip()
    if not _NAMESPACE_OK.match(name) or len(name) > vector_db.MAX_NAMESPACE_CHARS:
        raise ValueError(f"not a usable namespace name: {name[:40]!r}")
    if name in {vector_db.DEFAULT_MEMORY_NAMESPACE, "knowledge_base", "tech_literature", "platform_architecture"}:
        raise ValueError(f"namespace {name!r} belongs to something else; use another name")
    return name


# ------------------------------------------------------------------------------------------------ the run
def preview(entries: list[dict[str, Any]], namespace: str, log: Callable[[str], None] = print) -> None:
    """The dry run: what WOULD be written. No embedding, no Pinecone."""
    log(f"=== strategic principles ingestion (DRY RUN: nothing is embedded or written; namespace {namespace}) ===")
    for entry in entries:
        meta = build_metadata(entry)
        size = len(json.dumps(meta, ensure_ascii=False).encode("utf-8"))
        log(f"  would upsert {entry['id']}: roles {','.join(meta['roles'])}; domain {','.join(meta['domain'])}; {len(embedding_text(entry))} chars embedded; {size} bytes of metadata")
    log(f"  {len(entries)} principle(s) would be upserted. Run again without --dry-run to ingest.")


async def ingest(entries: list[dict[str, Any]], namespace: str, log: Callable[[str], None] = print) -> int:
    """Embed every entry, then upsert them all. RAISES embeddings.EmbeddingError or vector_db.VectorDBError (main reports it). Embedding of ALL entries comes first, so a failure there writes nothing."""
    log(f"=== strategic principles ingestion (live; namespace {namespace}) ===")
    log(f"  embedding {len(entries)} principle(s) with {embeddings.EMBEDDING_MODEL} ...")
    vectors = await embeddings.generate_embeddings_batch([embedding_text(entry) for entry in entries])
    chunks = build_chunks(entries, vectors)
    log(f"  upserting {len(chunks)} vector(s) ...")
    stored = await vector_db.upsert_chunks(chunks, namespace=namespace)
    for chunk in chunks:
        log(f"  + {chunk['chunk_id']}")
    log(f"  done: {stored} principle(s) stored in the '{namespace}' namespace (a re-run overwrites them by id).")
    return stored


def missing_setup() -> list[str]:
    missing = []
    if not embeddings.is_configured():
        missing.append("OPENAI_API_KEY")
    if not vector_db.is_configured():
        missing.append("PINECONE_API_KEY and PINECONE_INDEX")
    return missing


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Embed the strategic principles corpus and upsert it into the strategic_principles Pinecone namespace.")
    parser.add_argument("--dry-run", action="store_true", help="Read and validate the file and show what would be written. No embedding call, no Pinecone call, nothing written.")
    parser.add_argument("--file", type=Path, default=DEFAULT_FILE, help=f"The corpus file (default {DEFAULT_FILE.relative_to(BACKEND_DIR.parent).as_posix()}).")
    parser.add_argument("--namespace", default=None, help=f"The Pinecone namespace (default {NAMESPACE}).")
    return parser


def load_env() -> None:
    """Read backend/.env into the environment (values already set win, as in the other scripts). A missing python-dotenv only means the keys must already be in the environment."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(BACKEND_DIR / ".env")


def main(argv: list[str] | None = None, log: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    try:
        namespace = resolve_namespace(args.namespace)
        entries = load_corpus(args.file)
    except ValueError as exc:  # CorpusError is a ValueError
        log(f"Cannot ingest: {exc}. Nothing was written.")
        return 2
    log(f"  read {len(entries)} principle(s) from {args.file.name}: {', '.join(e['id'] for e in entries[:3])}{', ...' if len(entries) > 3 else ''}")
    if args.dry_run:
        preview(entries, namespace, log)
        return 0
    load_env()
    missing = missing_setup()
    if missing:
        log(f"Cannot ingest: not configured: {', '.join(missing)}. Nothing was written.")
        return 2
    try:
        asyncio.run(ingest(entries, namespace, log))
    except (embeddings.EmbeddingError, vector_db.VectorDBError, CorpusError) as exc:
        log(f"Ingestion FAILED ({type(exc).__name__}: {exc}). The corpus may be only partly stored; run it again (it overwrites by id).")
        return 1
    except Exception as exc:  # the last net: a script reports, it does not print a traceback at a person
        log(f"Ingestion FAILED unexpectedly ({type(exc).__name__}). Run it again.")
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
