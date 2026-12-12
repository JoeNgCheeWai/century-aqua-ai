r"""
Backfills IngestionAudit rows for the papers the OLD 10-Day Scheduled Fetcher (scheduled_10day_fetch.py) put into Pinecone before the IngestionAudit table existed.
A dry run is the DEFAULT: nothing is written unless --no-dry-run is given.

    backend\venv\Scripts\python.exe backend\scripts\backfill_10day_audits.py                                  (dry run: lists what it would create)
    backend\venv\Scripts\python.exe backend\scripts\backfill_10day_audits.py --expect-papers 150 --no-dry-run (writes the rows, then cross-checks)

WHAT IT READS. The ``knowledge_base`` namespace: every vector whose id starts 'domkb-' and whose ``date_ingested`` is inside the window (--start/--end, UTC; default
2026-12-11 08:55 to 09:00, the 10-day fetcher's one run). Chunks of one paper share the id prefix 'domkb-<24 hex>' and become ONE audit row, like the live fetcher's.

WHAT EACH ROW HOLDS (the same shape _fetch_common.run_fetch_domain writes, so a backfilled row looks like a live one apart from its ``fetchDate``):
  paperId            the vector-id prefix (= _fetch_common.paper_id_prefix). CHECKED: it is recomputed from the stored DOI / PMID; a paper that does not match is refused.
  title / domain / contentType / agentAccess   from the vector metadata (paper_title, domain, content_type, agent_access_list)
  source             "PubMed" (_fetch_common.SOURCE_NAME, what every live row says), after checking the metadata's source_api is pubmed
  fetchDate          the vector's own ``date_ingested`` (the earliest of the paper's chunks), not the time this script runs
  chunkCount         how many chunks of this paper are in Pinecone
  tokenCostEstimate  the fetcher's own estimate_tokens() over the stored chunk text (the live fetcher's formula); 800 per chunk only when no text is stored
  cooPrioritized     false: the 10-day fetcher never used the COO prioritizer

SAFETY. Duplicate check: a paperId that already has a row is skipped, so re-running is harmless. All inserts are ONE transaction (all or none). --expect-papers N aborts,
before writing anything, if the window does not hold exactly N papers. A paper with a missing field or a hash mismatch is reported and NOT written (exit 1), never guessed at.

THE DATABASE. The one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL), else backend/.env. The first line printed names it (host, port and name only). The D4 boot-guard
(app/governance/db.py) refuses a database that is not on this machine unless ALLOW_REMOTE_GOVERNANCE_DB=1 is set for that ONE command: that is how the same script is later
pointed at production. Locally, start the dev database first:  cd frontend; npx prisma dev start caip-local

Exit codes: 0 done (or a dry run with nothing wrong); 1 a paper was refused, the count was not as expected, or the cross-check failed; 2 bad arguments.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import _fetch_common as fc  # noqa: E402  (also loads backend/.env)
from app.governance import db  # noqa: E402
from app.models.ingestion_audit import TABLE_NAME, IngestionAudit  # noqa: E402
from app.rag import vector_db  # noqa: E402
from app.rag.document_processor import estimate_tokens  # noqa: E402

NAMESPACE = fc.KNOWLEDGE_NAMESPACE
ID_PREFIX = "domkb-"
DEFAULT_START, DEFAULT_END = "2026-12-11 08:55", "2026-12-11 09:00"
FALLBACK_TOKENS_PER_CHUNK = 800  # only when a vector has no stored text
BATCH = 100  # ids per Pinecone fetch call


@dataclass
class PaperPlan:
    paper_id: str
    entry: IngestionAudit | None = None
    problems: list[str] = field(default_factory=list)
    pmid: str = ""


def parse_when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Reading Pinecone
# --------------------------------------------------------------------------- #
def list_vector_ids(index: Any, namespace: str = NAMESPACE, prefix: str = ID_PREFIX) -> list[str]:
    """Every vector id with this prefix. Handles the SDK's page shapes (id strings, ListItem objects, or a response holding them)."""
    found: set[str] = set()
    for page in index.list(prefix=prefix, namespace=namespace):
        items = page if isinstance(page, (list, tuple)) else (getattr(page, "vectors", None) or [page])
        for item in items:
            vector_id = item if isinstance(item, str) else getattr(item, "id", None)
            if isinstance(vector_id, str) and vector_id:
                found.add(vector_id)
    return sorted(found)


def fetch_metadata(index: Any, ids: list[str], namespace: str = NAMESPACE) -> dict[str, dict[str, Any]]:
    """id -> stored metadata, for every id that exists."""
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), BATCH):
        response = index.fetch(ids=ids[start : start + BATCH], namespace=namespace)
        vectors = getattr(response, "vectors", None) or (response.get("vectors") if isinstance(response, dict) else {}) or {}
        for vector_id, vector in vectors.items():
            meta = getattr(vector, "metadata", None)
            if meta is None and isinstance(vector, dict):
                meta = vector.get("metadata")
            out[vector_id] = dict(meta or {})
    return out


def ingested_at(meta: dict[str, Any]) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(meta.get("date_ingested", "")))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def in_window(meta: dict[str, Any], start: datetime, end: datetime) -> bool:
    moment = ingested_at(meta)
    return moment is not None and start <= moment <= end


# --------------------------------------------------------------------------- #
# Turning a paper's chunks into one audit row
# --------------------------------------------------------------------------- #
def expected_prefix(meta: dict[str, Any]) -> str:
    """The vector-id prefix the fetcher would build for this paper (the same function it uses), from the stored DOI / PMID."""
    paper = fc.Paper(pmid=str(meta.get("pmid", "")), title="", abstract="", journal="", year=0, doi=str(meta.get("doi", "") or ""))
    return fc.paper_id_prefix(paper)


def token_estimate(chunks: list[dict[str, Any]]) -> int:
    texts = [str(c.get("text", "")) for c in chunks]
    if all(texts):
        return sum(estimate_tokens(t) for t in texts)
    return FALLBACK_TOKENS_PER_CHUNK * len(chunks)


def plan_paper(paper_id: str, chunks: dict[str, dict[str, Any]]) -> PaperPlan:
    """One PaperPlan from all of a paper's chunk metadata. Any missing or inconsistent field is a problem, and the paper gets no entry."""
    plan = PaperPlan(paper_id=paper_id)
    metas = [chunks[k] for k in sorted(chunks)]
    first = metas[0]
    plan.pmid = str(first.get("pmid", ""))
    for label, key in (("title", "paper_title"), ("domain", "domain"), ("content type", "content_type"), ("PMID", "pmid")):
        if not str(first.get(key, "")).strip():
            plan.problems.append(f"no {label} ({key}) in the metadata")
    agents = first.get("agent_access_list")
    if not isinstance(agents, list) or not agents or not all(isinstance(a, str) and a for a in agents):
        plan.problems.append("no usable agent_access_list in the metadata")
    if str(first.get("source_api", "")).lower() != "pubmed":
        plan.problems.append(f"source_api is {first.get('source_api')!r}, not pubmed")
    moments = [m for m in (ingested_at(c) for c in metas) if m is not None]
    if not moments:
        plan.problems.append("no readable date_ingested")
    if not plan.problems and expected_prefix(first) != paper_id:
        plan.problems.append(f"the DOI/PMID hash gives {expected_prefix(first)}, not {paper_id}")
    if plan.problems:
        return plan
    plan.entry = IngestionAudit(
        paper_id=paper_id, title=str(first["paper_title"])[:500], source=fc.SOURCE_NAME, content_type=str(first["content_type"]), domain=str(first["domain"]),
        chunk_count=len(metas), token_cost_estimate=token_estimate(metas), coo_prioritized=False, agent_access=list(agents),
        fetch_date=min(moments).astimezone(timezone.utc).replace(tzinfo=None),
    )
    return plan


def group_by_paper(meta: dict[str, dict[str, Any]], start: datetime, end: datetime) -> dict[str, dict[str, dict[str, Any]]]:
    """paper prefix -> {vector id -> metadata}, for vectors ingested inside the window. A paper's chunks are ALL taken (not only those inside the window)."""
    inside = {vid.rsplit("-", 1)[0] for vid, m in meta.items() if in_window(m, start, end)}
    papers: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for vid, m in meta.items():
        prefix = vid.rsplit("-", 1)[0]
        if prefix in inside:
            papers[prefix][vid] = m
    return dict(papers)



# --------------------------------------------------------------------------- #
# The database
# --------------------------------------------------------------------------- #
_INSERT = (
    f'INSERT INTO "{TABLE_NAME}" ("id","paperId","title","source","fetchDate","agentAccess","contentType","chunkCount","tokenCostEstimate","cooPrioritized","domain") '
    "VALUES (%s,%s,%s,%s,%s,CAST(%s AS text[]),%s,%s,%s,%s,%s)"
)


def existing_paper_ids(paper_ids: list[str]) -> set[str]:
    """The paperIds (of these) that already have an IngestionAudit row."""
    if not paper_ids:
        return set()
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT DISTINCT "paperId" FROM "{TABLE_NAME}" WHERE "paperId" = ANY(CAST(%s AS text[]))', (db.text_array_param(paper_ids),))
        return {row["paperId"] for row in db.fetch_all(cur)}


def insert_entries(entries: list[IngestionAudit]) -> int:
    """Insert every entry in ONE transaction (all or none), re-checking for duplicates inside it. Returns how many rows were written."""
    written = 0
    with db.transaction() as conn:
        cur = conn.cursor()
        for entry in entries:
            cur.execute(f'SELECT 1 FROM "{TABLE_NAME}" WHERE "paperId" = %s LIMIT 1', (entry.paper_id,))
            if cur.fetchall():
                continue
            cur.execute(_INSERT, (
                str(uuid.uuid4()), entry.paper_id, entry.title[:500], entry.source[:120], db.naive_utc(entry.fetch_date), db.text_array_param(entry.agent_access),
                entry.content_type[:60], entry.chunk_count, entry.token_cost_estimate, entry.coo_prioritized, entry.domain[:60],
            ))
            written += 1
    return written


def rows_for(paper_ids: list[str]) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT "paperId","title","source","fetchDate","agentAccess","contentType","chunkCount","tokenCostEstimate","cooPrioritized","domain" FROM "{TABLE_NAME}" '
            'WHERE "paperId" = ANY(CAST(%s AS text[])) ORDER BY "fetchDate", "paperId"', (db.text_array_param(paper_ids),))
        return db.fetch_all(cur)


def window_count(start: datetime, end: datetime) -> int:
    """Rows whose fetchDate is inside the window (the cross-check query)."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) AS n FROM "{TABLE_NAME}" WHERE "fetchDate" >= %s AND "fetchDate" <= %s', (db.naive_utc(start), db.naive_utc(end)))
        return int(db.fetch_all(cur)[0]["n"])


# --------------------------------------------------------------------------- #
# The command line
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backfill IngestionAudit rows for the 10-day fetcher's papers, read from Pinecone. Dry run by default.")
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True,
                        help="Default ON: show what would be created and write nothing. Use --no-dry-run to really insert.")
    parser.add_argument("--start", default=DEFAULT_START, metavar="'YYYY-MM-DD HH:MM'", help=f"UTC start of the date_ingested window (default {DEFAULT_START}).")
    parser.add_argument("--end", default=DEFAULT_END, metavar="'YYYY-MM-DD HH:MM'", help=f"UTC end of the window (default {DEFAULT_END}).")
    parser.add_argument("--expect-papers", type=int, default=None, metavar="N", help="Stop, writing nothing, unless the window holds exactly N papers (the log's count).")
    parser.add_argument("--namespace", default=NAMESPACE, help=f"Pinecone namespace (default {NAMESPACE}).")
    parser.add_argument("--sample", type=int, default=5, help="How many written rows to print back (default 5).")
    return parser



def main(argv: list[str] | None = None, index: Any = None, say: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    try:
        start, end = parse_when(args.start), parse_when(args.end)
    except ValueError:
        print("--start and --end must look like '2026-12-11 08:55'", file=sys.stderr)
        return 2
    if end <= start:
        print("--end must be after --start", file=sys.stderr)
        return 2
    if not db.is_configured():
        print("GOVERNANCE_DATABASE_URL / DATABASE_URL is not configured", file=sys.stderr)
        return 2

    say(f"backfill_10day_audits: database={db.describe_target(db.parse_url(db.database_url()))} pinecone index={os.getenv('PINECONE_INDEX')!r} namespace={args.namespace!r} "
        f"mode={'DRY RUN (nothing will be written)' if args.dry_run else 'WRITE'}")
    say(f"window (date_ingested, UTC): {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M}")
    index = index or vector_db.init_pinecone()
    ids = list_vector_ids(index, args.namespace)
    meta = fetch_metadata(index, ids, args.namespace)
    papers = group_by_paper(meta, start, end)
    say(f"{len(ids)} '{ID_PREFIX}' vectors in the namespace; {sum(len(v) for v in papers.values())} vectors of {len(papers)} paper(s) were ingested in the window")
    if args.expect_papers is not None and len(papers) != args.expect_papers:
        say(f"STOP: expected exactly {args.expect_papers} paper(s) in the window but found {len(papers)}. Nothing was written.")
        return 1

    plans = [plan_paper(pid, chunks) for pid, chunks in sorted(papers.items())]
    refused = [p for p in plans if p.entry is None]
    ready = [p.entry for p in plans if p.entry is not None]
    already = existing_paper_ids([e.paper_id for e in ready])
    todo = [e for e in ready if e.paper_id not in already]
    for p in refused:
        say(f"  REFUSED  {p.paper_id} (PMID {p.pmid or '?'}): " + "; ".join(p.problems))
    say(f"{len(ready)} paper(s) ready, {len(already)} already have an audit row (skipped), {len(refused)} refused -> {len(todo)} row(s) to create")
    by_domain: dict[str, int] = defaultdict(int)
    for e in todo:
        by_domain[f"{e.domain} / {e.content_type} / {','.join(e.agent_access)}"] += 1
    for label, count in sorted(by_domain.items()):
        say(f"    {count:4d}  {label}")
    say(f"    chunks: {sum(e.chunk_count for e in todo)}   tokenCostEstimate total: {sum(e.token_cost_estimate for e in todo)}   cooPrioritized=true: {sum(e.coo_prioritized for e in todo)}")

    if args.dry_run:
        for e in todo[: args.sample]:
            say(f"  would create: {e.paper_id}  {e.fetch_date:%Y-%m-%d %H:%M:%S}  chunks={e.chunk_count}  tokens={e.token_cost_estimate}  {e.title[:60]!r}")
        say("DRY RUN: nothing was written.")
        return 1 if refused else 0
    if refused:
        say("NOT WRITING: some papers were refused, so the set is incomplete. Fix or exclude them first. Nothing was written.")
        return 1

    written = insert_entries(todo)
    say(f"WROTE {written} IngestionAudit row(s) (one transaction).")
    ids_all = [e.paper_id for e in ready]
    rows = rows_for(ids_all)
    covered = {r["paperId"] for r in rows}
    missing = sorted(set(ids_all) - covered)
    in_window_rows = window_count(start, end)
    say(f"CROSS-CHECK: {len(covered)} of {len(ids_all)} papers now have an audit row; rows with fetchDate in the window: {in_window_rows}")
    for r in rows[: args.sample]:
        say(f"  {dict(r)}")
    if missing:
        say(f"CROSS-CHECK FAILED: no row for {len(missing)} paper(s): {', '.join(missing[:10])}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

