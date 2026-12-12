r"""
Removes the Pinecone vectors that ONE manual Sustainable Fetcher test run ingested, found from that run's own lines in backend/logs/sustainable_fetch.log.
A dry run is the DEFAULT: nothing is deleted unless --no-dry-run is given.

    backend\venv\Scripts\python.exe backend\scripts\cleanup_test_vectors.py                 (dry run: lists what it would delete)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_test_vectors.py --no-dry-run    (deletes them, then verifies)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_test_vectors.py --hours 0.01 --run-start "2026-12-12 01:18:02"

WHY THIS EXISTS. A manual `sustainable_fetcher.py --once --hours 0.01` run upserted papers to the knowledge_base namespace while the IngestionAudit database was
unreachable, so those vectors have no audit row. This removes exactly those vectors so the vector store and the audit trail agree again.

HOW THE VECTORS ARE FOUND. The log records each ingested paper's PMID and chunk count but NOT its vector id, so the id is rebuilt the way the fetcher builds it
(_fetch_common.paper_id_prefix: 'domkb-' + the first 24 hex characters of sha256 of 'doi:<doi>' else 'pmid:<pmid>', then '-NNNNN' per chunk). The DOI is not in the log,
so each PMID is looked up once in PubMed. The run is chosen by its ``hours=`` value (--hours, default 0.01); if more than one run matches, --run-start (UTC) picks one.

SAFETY. A vector is deleted only when ALL of these hold, checked against Pinecone itself: it exists in the namespace; its stored ``pmid`` is the PMID the log named; its
stored ``date_ingested`` falls inside that run's own time window (plus a small margin). Anything else is REPORTED AND LEFT ALONE. If any PMID cannot be resolved, nothing
is deleted at all (exit 1): a partial cleanup is never reported as a clean one. A vector that is already gone is reported as such, so re-running is harmless.

Pinecone is the one the backend uses: PINECONE_API_KEY and PINECONE_INDEX from the environment, else backend/.env. The first lines printed name the index and namespace.
What happened is also appended to backend/logs/cleanup_test_vectors.log.

Exit codes: 0 done (or a dry run that found everything it expected); 1 something could not be resolved, was refused or is still present; 2 bad arguments or no matching run.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import _fetch_common as fc  # noqa: E402  (also loads backend/.env)
from app.rag import vector_db  # noqa: E402

FETCH_LOG_PATH = BACKEND_DIR / "logs" / "sustainable_fetch.log"
CLEANUP_LOG_PATH = BACKEND_DIR / "logs" / "cleanup_test_vectors.log"
DEFAULT_HOURS = 0.01
WINDOW_MARGIN = timedelta(minutes=5)  # a vector's date_ingested is stamped a little before the log line that reports it
BATCH = 100  # ids per fetch / delete call (Pinecone's own practical ceiling per call)
VERIFY_ATTEMPTS, VERIFY_PAUSE_SECONDS = 6, 3.0  # a delete can take a moment to show

STAMP = r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC\]"
START_RE = re.compile(STAMP + r" Sustainable Fetcher starting \(hours=([0-9.]+)")
PAPER_RE = re.compile(STAMP + r"\s+\[(\d+)\] .*\(PMID (\d+), \d{4}\): (\d+) chunk\(s\), (\d+) upserted")
ANY_STAMP_RE = re.compile(STAMP)


@dataclass
class LoggedPaper:
    pmid: str
    chunks: int
    upserted: int


@dataclass
class LoggedRun:
    start: datetime
    end: datetime
    hours: float
    papers: list[LoggedPaper] = field(default_factory=list)


@dataclass
class Target:
    """One vector the log says this run wrote."""

    vector_id: str
    pmid: str


@dataclass
class Plan:
    run: LoggedRun
    confirmed: list[Target] = field(default_factory=list)  # exists, pmid matches, inside the run window: safe to delete
    missing: list[Target] = field(default_factory=list)  # not in Pinecone (already deleted, or never written)
    refused: list[tuple[Target, str]] = field(default_factory=list)  # in Pinecone but did not pass a check: left alone
    unresolved: list[str] = field(default_factory=list)  # PMIDs whose vector ids could not be rebuilt


def _utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Reading the fetcher's log
# --------------------------------------------------------------------------- #
def parse_runs(lines: list[str]) -> list[LoggedRun]:
    """Every run in the log: its start, its last timestamp, its ``hours=`` and the papers it ingested (PMID, chunks, upserted)."""
    runs: list[LoggedRun] = []
    for line in lines:
        started = START_RE.search(line)
        if started:
            moment = _utc(started.group(1))
            runs.append(LoggedRun(start=moment, end=moment, hours=float(started.group(2))))
            continue
        if not runs:
            continue
        stamped = ANY_STAMP_RE.search(line)
        if stamped:
            runs[-1].end = _utc(stamped.group(1))
        paper = PAPER_RE.search(line)
        if paper:
            runs[-1].papers.append(LoggedPaper(pmid=paper.group(3), chunks=int(paper.group(4)), upserted=int(paper.group(5))))
    return runs


def select_run(runs: list[LoggedRun], hours: float, run_start: datetime | None) -> LoggedRun:
    """The one run with this ``hours=`` value (and, when given, this start time). Raises ValueError when none or several match."""
    matches = [r for r in runs if abs(r.hours - hours) < 1e-9 and (run_start is None or r.start == run_start)]
    if not matches:
        found = ", ".join(f"{r.start:%Y-%m-%d %H:%M:%S} (hours={r.hours})" for r in runs) or "none"
        raise ValueError(f"no run with hours={hours} in the log; runs found: {found}")
    if len(matches) > 1:
        starts = ", ".join(f"{r.start:%Y-%m-%d %H:%M:%S}" for r in matches)
        raise ValueError(f"{len(matches)} runs have hours={hours} ({starts}); pick one with --run-start 'YYYY-MM-DD HH:MM:SS'")
    return matches[0]


# --------------------------------------------------------------------------- #
# Rebuilding the vector ids and checking them against Pinecone
# --------------------------------------------------------------------------- #
def resolve_prefixes(pmids: list[str], lookup: Callable[[list[str]], list[Any]] | None = None) -> dict[str, str]:
    """PMID -> the fetcher's vector-id prefix ('domkb-<24 hex>'), via the PubMed record (the DOI decides the hash). A PMID PubMed does not return is left out."""
    lookup = lookup or fc.fetch_pubmed_abstracts
    prefixes: dict[str, str] = {}
    for start in range(0, len(pmids), 100):
        for paper in lookup(pmids[start : start + 100]):
            prefixes[paper.pmid] = fc.paper_id_prefix(paper)
    return prefixes


def vector_ids_for(index: Any, prefix: str, chunks: int, namespace: str) -> list[str]:
    """Every id of this paper in Pinecone. Lists by prefix (exact, whatever the chunk numbering); falls back to '-00001'..'-NNNNN' when listing is not available."""
    try:
        found: list[str] = []
        for page in index.list(prefix=f"{prefix}-", namespace=namespace):
            # Older SDKs yield pages of id strings, newer ones pages of ListItem objects (with an ``id``); a bare item is handled too.
            for item in (page if isinstance(page, (list, tuple)) else [page]):
                vector_id = item if isinstance(item, str) else getattr(item, "id", None) or (item.get("id") if isinstance(item, dict) else None)
                if isinstance(vector_id, str) and vector_id:
                    found.append(vector_id)
        if found:
            return sorted(set(found))
    except Exception:  # not a serverless index, or an SDK without list(): fall back to the numbering the fetcher uses
        pass
    return [f"{prefix}-{number:05d}" for number in range(1, max(chunks, 1) + 1)]


def _vectors_of(response: Any) -> dict[str, Any]:
    return getattr(response, "vectors", None) or (response.get("vectors") if isinstance(response, dict) else {}) or {}


def _metadata_of(vector: Any) -> dict[str, Any]:
    meta = getattr(vector, "metadata", None)
    if meta is None and isinstance(vector, dict):
        meta = vector.get("metadata")
    return dict(meta or {})


def fetch_existing(index: Any, ids: list[str], namespace: str) -> dict[str, dict[str, Any]]:
    """id -> stored metadata, for the ids that exist in the namespace."""
    existing: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), BATCH):
        for vector_id, vector in _vectors_of(index.fetch(ids=ids[start : start + BATCH], namespace=namespace)).items():
            existing[vector_id] = _metadata_of(vector)
    return existing


def check_target(target: Target, metadata: dict[str, Any], run: LoggedRun) -> str | None:
    """None when this stored vector is provably from this run; otherwise why it must be left alone."""
    stored_pmid = str(metadata.get("pmid", "")).strip()
    if stored_pmid != target.pmid:
        return f"stored pmid is {stored_pmid or 'missing'}, the log says {target.pmid}"
    try:
        ingested = datetime.fromisoformat(str(metadata.get("date_ingested", "")))
    except ValueError:
        return "no readable date_ingested"
    if ingested.tzinfo is None:
        ingested = ingested.replace(tzinfo=timezone.utc)
    if not (run.start - WINDOW_MARGIN <= ingested <= run.end + WINDOW_MARGIN):
        return f"date_ingested {ingested:%Y-%m-%d %H:%M:%S} is outside this run's window ({run.start:%H:%M:%S}-{run.end:%H:%M:%S})"
    return None



def build_plan(run: LoggedRun, index: Any, namespace: str, lookup: Callable[[list[str]], list[Any]] | None = None) -> Plan:
    plan = Plan(run=run)
    papers = [p for p in run.papers if p.upserted > 0]
    prefixes = resolve_prefixes([p.pmid for p in papers], lookup)
    targets: list[Target] = []
    for paper in papers:
        prefix = prefixes.get(paper.pmid)
        if prefix is None:
            plan.unresolved.append(paper.pmid)
            continue
        targets.extend(Target(vector_id=vid, pmid=paper.pmid) for vid in vector_ids_for(index, prefix, paper.chunks, namespace))
    existing = fetch_existing(index, [t.vector_id for t in targets], namespace)
    for target in targets:
        if target.vector_id not in existing:
            plan.missing.append(target)
            continue
        problem = check_target(target, existing[target.vector_id], run)
        if problem:
            plan.refused.append((target, problem))
        else:
            plan.confirmed.append(target)
    return plan


def delete_vectors(index: Any, targets: list[Target], namespace: str) -> None:
    ids = [t.vector_id for t in targets]
    for start in range(0, len(ids), BATCH):
        index.delete(ids=ids[start : start + BATCH], namespace=namespace)


def still_present(index: Any, targets: list[Target], namespace: str, attempts: int = VERIFY_ATTEMPTS, pause: float = VERIFY_PAUSE_SECONDS) -> list[str]:
    """The ids that can still be fetched, after letting the delete settle (retries while any remain)."""
    ids = [t.vector_id for t in targets]
    remaining: list[str] = ids
    for attempt in range(attempts):
        remaining = sorted(fetch_existing(index, ids, namespace))
        if not remaining:
            return []
        if attempt + 1 < attempts:
            time.sleep(pause)
    return remaining


def namespace_count(index: Any, namespace: str) -> int | None:
    """The vector count Pinecone reports for the namespace (None when the stats cannot be read)."""
    try:
        stats = index.describe_index_stats()
        namespaces = getattr(stats, "namespaces", None) or stats.get("namespaces", {})
        entry = namespaces.get(namespace)
        if entry is None:
            return 0
        return int(entry.vector_count if hasattr(entry, "vector_count") else entry["vector_count"])
    except Exception:
        return None



# --------------------------------------------------------------------------- #
# Logging and the command line
# --------------------------------------------------------------------------- #
def make_logger(path: Path) -> Callable[[str], None]:
    path.parent.mkdir(parents=True, exist_ok=True)

    def log(message: str) -> None:
        line = f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC] {message}"
        print(line, flush=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    return log


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Delete the Pinecone vectors one manual Sustainable Fetcher test run ingested (found from its log lines). Dry run by default.")
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True,
                        help="Default ON: show what would be deleted and delete nothing. Use --no-dry-run to really delete.")
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS, help=f"Pick the run whose 'hours=' is this (default {DEFAULT_HOURS}).")
    parser.add_argument("--run-start", default=None, metavar="'YYYY-MM-DD HH:MM:SS'", help="UTC start of the run, to pick one when several share --hours.")
    parser.add_argument("--fetch-log", type=Path, default=FETCH_LOG_PATH, help=f"The fetcher's log to read (default {FETCH_LOG_PATH}).")
    parser.add_argument("--log", type=Path, default=CLEANUP_LOG_PATH, help=f"Where this script's own record is appended (default {CLEANUP_LOG_PATH}).")
    parser.add_argument("--namespace", default=fc.KNOWLEDGE_NAMESPACE, help=f"Pinecone namespace (default {fc.KNOWLEDGE_NAMESPACE}).")
    return parser


def report(plan: Plan, log: Callable[[str], None]) -> None:
    run = plan.run
    log(f"run {run.start:%Y-%m-%d %H:%M:%S}-{run.end:%H:%M:%S} UTC (hours={run.hours}): the log names {len(run.papers)} paper(s) ingested")
    for target in plan.confirmed:
        log(f"  OK       {target.vector_id}  (PMID {target.pmid}: exists, pmid matches, ingested inside the run)")
    for target in plan.missing:
        log(f"  MISSING  {target.vector_id}  (PMID {target.pmid}: not in Pinecone; nothing to delete)")
    for target, why in plan.refused:
        log(f"  REFUSED  {target.vector_id}  (PMID {target.pmid}: {why}); left alone")
    for pmid in plan.unresolved:
        log(f"  UNRESOLVED PMID {pmid}: PubMed did not return it, so its vector id could not be rebuilt")



def main(argv: list[str] | None = None, index: Any = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        run_start = _utc(args.run_start) if args.run_start else None
    except ValueError:
        print("--run-start must look like 2026-12-12 01:18:02", file=sys.stderr)
        return 2
    if not args.fetch_log.exists():
        print(f"the fetcher log {args.fetch_log} does not exist", file=sys.stderr)
        return 2
    try:
        run = select_run(parse_runs(args.fetch_log.read_text(encoding="utf-8").splitlines()), args.hours, run_start)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    log = make_logger(args.log)
    index = index or vector_db.init_pinecone()
    mode = "DRY RUN (nothing will be deleted)" if args.dry_run else "DELETE"
    log(f"cleanup_test_vectors: index={os.getenv('PINECONE_INDEX')!r} namespace={args.namespace!r} mode={mode}")
    before = namespace_count(index, args.namespace)
    log(f"namespace vector count before: {before}")
    plan = build_plan(run, index, args.namespace)
    report(plan, log)
    problems = bool(plan.unresolved or plan.refused)

    if args.dry_run:
        log(f"DRY RUN: {len(plan.confirmed)} vector(s) would be deleted, {len(plan.missing)} already missing, {len(plan.refused)} refused, "
            f"{len(plan.unresolved)} unresolved. Nothing was changed.")
        return 1 if problems else 0
    if plan.unresolved:
        log("NOT DELETING: some PMIDs could not be resolved, so the target list is incomplete. Nothing was changed.")
        return 1
    if not plan.confirmed:
        log("nothing to delete: no confirmed vector is present.")
        return 1 if problems else 0

    delete_vectors(index, plan.confirmed, args.namespace)
    log(f"DELETED {len(plan.confirmed)} vector(s) from namespace {args.namespace!r}: " + ", ".join(t.vector_id for t in plan.confirmed))
    left = still_present(index, plan.confirmed, args.namespace)
    after = namespace_count(index, args.namespace)
    log(f"namespace vector count after: {after} (before: {before})")
    if left:
        log(f"VERIFY FAILED: {len(left)} vector(s) can still be fetched: {', '.join(left)}")
        return 1
    log(f"VERIFIED: none of the {len(plan.confirmed)} deleted ids can be fetched any more.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

