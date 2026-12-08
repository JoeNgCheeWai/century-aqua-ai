"""
Ingest the curated platform design documents into the high-priority `platform_architecture` collection (a Pinecone namespace of the library's index).

Usage (run from the backend folder):
    venv\\Scripts\\python.exe scripts\\ingest_architecture_docs.py "C:\\path\\to\\folder" --dry-run
    venv\\Scripts\\python.exe scripts\\ingest_architecture_docs.py "C:\\path\\to\\folder"

The folder must hold the five documents named in app/orchestration/rag_retriever.ARCHITECTURE_DOCUMENTS. A missing file is reported and skipped; the rest continue.
--dry-run extracts and chunks only: no OpenAI or Pinecone call, no keys needed.

Re-running is safe: ids come from each file's bytes, so an unchanged file overwrites its own vectors. (A CHANGED file gets new ids; its old vectors stay until deleted by hand.)

Requires in backend/.env (or the environment) for a real run: OPENAI_API_KEY, PINECONE_API_KEY, PINECONE_INDEX.
Exit codes: 0 all found files ingested, 1 at least one failed or none found, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.orchestration.rag_retriever import ARCHITECTURE_DOCUMENTS, ARCHITECTURE_NAMESPACE, ingest_architecture_document  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ingest the curated platform design documents into the platform_architecture collection.")
    parser.add_argument("directory", type=Path, help="Folder that holds the five curated documents.")
    parser.add_argument("--dry-run", action="store_true", help="Extract and chunk only; do not call OpenAI or Pinecone.")
    return parser


async def run(directory: Path, dry_run: bool) -> int:
    ok = failed = missing = 0
    total = 0
    for name in ARCHITECTURE_DOCUMENTS:
        path = directory / name
        if not path.is_file():
            print(f"MISSING: {name}", file=sys.stderr)
            missing += 1
            continue
        print(f"Ingesting {name}" + (" (dry run)" if dry_run else ""))
        try:
            total += await ingest_architecture_document(path, dry_run=dry_run)
            ok += 1
        except Exception as exc:
            print(f"FAILED: {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            failed += 1
    verb = "would store" if dry_run else "stored"
    print(f"\nSummary: {ok} ingested, {failed} failed, {missing} missing; {verb} {total} chunks in {ARCHITECTURE_NAMESPACE!r}.")
    return 0 if ok and not failed else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.directory.is_dir():
        print(f"error: not a folder: {args.directory}", file=sys.stderr)
        return 2
    return asyncio.run(run(args.directory, args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
