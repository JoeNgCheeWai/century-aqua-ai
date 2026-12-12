"""
The SUSTAINABLE FETCHER: the production-ready, twice-weekly successor to the 10-Day Scheduled Fetcher
(scheduled_10day_fetch.py, kept intact for historical reference and manual backfilling).

Runs the same three domain fetchers (fetch_microbiology.py / cso, fetch_operations_hydrology.py / coo,
fetch_sustainability_climate.py / cos+cao) through the same shared core (_fetch_common.py), inside a single
1-hour time budget, split across the three domains by the COO PRIORITIZER's coverage-gap weighting (see below;
an even split, exactly like one day of the 10-Day Scheduled Fetcher, is the fallback). The rate limit (3 PubMed
requests/second with no NCBI_API_KEY) is enforced by _fetch_common.RATE_LIMITER, shared process-wide and
untouched by prioritization (the same keyword searches go through the same limiter, just chosen and ordered
differently), so it holds here too with no change.

WHAT IS DIFFERENT FROM scheduled_10day_fetch.py:
  * One run per invocation, not a 10-day schedule: this is meant to be triggered by a cron (Render Cron Job,
    twice a week) or by hand (POST /api/admin/trigger-sustainable-fetch), not left running for days.
  * Every paper it ingests is logged to the ``IngestionAudit`` PostgreSQL table (app/governance/
    ingestion_audit_store.py), written by _fetch_common.run_fetch_domain itself -- this script does not write
    that table directly, so a standalone run of fetch_microbiology.py etc. is audited exactly the same way.
  * Logs to backend/logs/sustainable_fetch.log (its own file; the 10-day fetcher's log is untouched).
  * COO-PRIORITIZED: at the start of each run, scripts/coo_prioritizer.plan_run asks "which domains have the
    fewest recent papers, and which of each domain's queries are worth running first" (coverage gap, strategic
    relevance, source quality -- see that module). The plan's per-domain QUERIES replace each domain's default
    keyword list for this run (via _fetch_common.run_fetch_domain's ``keywords`` override) and its per-domain
    SECONDS replace the equal time split below, so an empty domain gets both more time AND its best queries
    first. Every paper ingested this way has its IngestionAudit row written with ``coo_prioritized=True``.

FALLBACK, ALWAYS: plan_run() itself never raises (a database or model problem degrades its own ranking, never
crashes it -- see coo_prioritizer.py), but run_once wraps the call in its own try/except anyway and, on ANY
failure (an import error, an unexpected exception), falls back to the ORIGINAL behaviour: every domain's full
default keyword list, an EQUAL time share, and coo_prioritized=False. A prioritizer problem can only ever make a
run less targeted, never stop it.

USAGE (from backend/):
    venv\\Scripts\\python.exe scripts\\sustainable_fetcher.py --once            # one hour-long run, then exit (the only mode today; --once is
                                                                                 accepted and is cron-friendly, but is also the default: running
                                                                                 with no flag does exactly the same thing)
    venv\\Scripts\\python.exe scripts\\sustainable_fetcher.py --once --hours 0.5 # a shorter run, e.g. for a manual smoke test

Exit codes: 0 nothing failed at the paper level; 1 at least one domain reported a paper-level failure (the run
still finished: this is a report, not a stop signal); 2 bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import coo_prioritizer  # noqa: E402
from _fetch_common import DomainRunResult, run_fetch_domain  # noqa: E402
from fetch_microbiology import MICROBIOLOGY  # noqa: E402
from fetch_operations_hydrology import OPERATIONS_HYDROLOGY  # noqa: E402
from fetch_sustainability_climate import SUSTAINABILITY_CLIMATE  # noqa: E402

DOMAINS = (MICROBIOLOGY, OPERATIONS_HYDROLOGY, SUSTAINABILITY_CLIMATE)
LOG_PATH = BACKEND_DIR / "logs" / "sustainable_fetch.log"
DEFAULT_HOURS = 1.0
PER_PAPER_LIMIT_PER_DOMAIN = 50  # a ceiling on papers per domain per run; the real limit in practice is the time budget
MIN_DOMAIN_SLICE_SECONDS = 30.0  # a prioritized slice is never shorter than this (enough for at least one search + one paper), however small its computed share


class _Logger:
    """Prints to stdout AND appends to LOG_PATH, one UTC-timestamped line at a time. Never raises: a log-file problem must not stop the fetch."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def __call__(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        line = f"[{stamp}] {message}"
        print(line, flush=True)
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            print(f"[{stamp}] ! could not write to {self.path}: {type(exc).__name__}", flush=True)


def _equal_plan(hours: float) -> dict[str, dict]:
    """The original, non-prioritized plan: every domain gets its own full default keyword list and an equal time share. Pure; used as the fallback."""
    per_domain_seconds = (hours * 3600) / len(DOMAINS)
    return {spec.domain: {"queries": list(spec.keywords), "seconds": per_domain_seconds} for spec in DOMAINS}


async def _build_plan(hours: float, log: Callable[[str], None], *, use_coo_prioritizer: bool) -> tuple[dict[str, dict], bool]:
    """
    (plan, prioritized) for one run. ``plan`` is {domain: {"queries": [...], "seconds": float}} for every
    domain in DOMAINS. When ``use_coo_prioritizer`` is True this asks coo_prioritizer.plan_run for a
    gap-weighted plan; ANY problem getting one (an exception of any kind -- plan_run itself is documented never
    to raise, but this is the belt-and-braces boundary) logs a warning and falls back to _equal_plan, so a
    prioritizer failure degrades a run to its original behaviour instead of stopping it. ``prioritized`` is
    False whenever the fallback was used, including when ``use_coo_prioritizer`` is False.
    """
    if not use_coo_prioritizer:
        return _equal_plan(hours), False
    try:
        result = await coo_prioritizer.plan_run(total_hours=hours)
        plan = {domain: {"queries": list(info["queries"]), "seconds": max(MIN_DOMAIN_SLICE_SECONDS, float(info["seconds"]))}
                for domain, info in result["domains"].items()}
        if set(plan) != {spec.domain for spec in DOMAINS} or any(not info["queries"] for info in plan.values()):
            raise ValueError("coo_prioritizer returned an incomplete plan")
        log(f"  COO prioritizer: coo_reviewed={result['coo_reviewed']}, domain_gaps={result['domain_gaps']}")
        for spec in DOMAINS:
            info = plan[spec.domain]
            log(f"  COO plan for {spec.name}: {info['seconds']:.0f}s, queries={info['queries']}")
        return plan, True
    except Exception as exc:  # a database problem, a model problem, an import problem: a prioritized plan is an optimisation, never a requirement
        log(f"  ! COO prioritizer unavailable ({type(exc).__name__}: {exc}); falling back to the default keyword lists and an equal time share")
        return _equal_plan(hours), False


async def run_once(hours: float, log: Callable[[str], None], *, coo_prioritized: bool | None = None, use_coo_prioritizer: bool = True) -> list[DomainRunResult]:
    """
    One run: all three domains, one after another, each given a time slice (a soft per-domain deadline: a
    domain already mid-paper when its slice ends finishes that paper, then stops) and a query list. Both come
    from the COO prioritizer by default (_build_plan; see the module docstring's COO-PRIORITIZED section and
    its FALLBACK guarantee). A domain that raises is caught here too, so one domain's bug can never cost the
    other two their slice.

    ``coo_prioritized``, when explicitly given (True or False), OVERRIDES whether ingested papers' audit rows
    are labelled prioritized, for a caller (a test, or a future manual override) that wants to force the label
    independently of whether a plan was actually obtained. Left at its default (None) the label follows
    ``_build_plan``'s own outcome, which is the correct behaviour for every real run.
    """
    log("=" * 78)
    log(f"Sustainable Fetcher: starting a {hours:.2f}-hour run across {len(DOMAINS)} domain(s): {[d.name for d in DOMAINS]}")
    plan, prioritized = await _build_plan(hours, log, use_coo_prioritizer=use_coo_prioritizer)
    label_prioritized = prioritized if coo_prioritized is None else coo_prioritized
    run_deadline = time.monotonic() + hours * 3600
    results: list[DomainRunResult] = []
    for index, spec in enumerate(DOMAINS):
        domain_plan = plan[spec.domain]
        slice_deadline = min(run_deadline, time.monotonic() + domain_plan["seconds"])
        try:
            result = await run_fetch_domain(spec, limit=PER_PAPER_LIMIT_PER_DOMAIN, log=log, deadline=slice_deadline,
                                             coo_prioritized=label_prioritized, keywords=tuple(domain_plan["queries"]))
        except Exception as exc:  # belt and braces: run_fetch_domain already never raises, but one domain's crash must never cost the others
            log(f"  ! {spec.name} crashed unexpectedly: {type(exc).__name__}: {exc}")
            result = DomainRunResult(domain=spec.name, failures=[f"crashed: {type(exc).__name__}: {exc}"])
        results.append(result)
        if time.monotonic() >= run_deadline and index < len(DOMAINS) - 1:
            log(f"  {hours:.2f}-hour budget exhausted; the remaining domain(s) are skipped for this run")
            for skipped in DOMAINS[index + 1 :]:
                results.append(DomainRunResult(domain=skipped.name, failures=["skipped: the run's time budget ran out before this domain's turn"]))
            break

    total_found = sum(r.papers_found for r in results)
    total_ingested = sum(r.papers_ingested for r in results)
    total_dup = sum(r.papers_duplicate for r in results)
    total_failed = sum(r.papers_failed for r in results)
    total_chunks = sum(r.chunks_upserted for r in results)
    log(f"Sustainable Fetcher SUMMARY: {total_found} candidate(s) found, {total_ingested} paper(s) newly ingested, "
        f"{total_dup} duplicate(s) skipped, {total_failed} paper-level failure(s), {total_chunks} chunk(s) upserted.")
    for result in results:
        log(f"  {result.domain}: found={result.papers_found} new={result.papers_new} ingested={result.papers_ingested} "
            f"duplicate={result.papers_duplicate} failed={result.papers_failed} chunks={result.chunks_upserted}")
        for failure in result.failures:
            log(f"    issue: {failure}")
    log("=" * 78)
    return results


def summary_dict(results: list[DomainRunResult]) -> dict:
    """A plain, JSON-ready summary of a run (POST /api/admin/trigger-sustainable-fetch returns this)."""
    return {
        "domains": [
            {"domain": r.domain, "papers_found": r.papers_found, "papers_new": r.papers_new, "papers_ingested": r.papers_ingested,
             "papers_duplicate": r.papers_duplicate, "papers_failed": r.papers_failed, "chunks_upserted": r.chunks_upserted, "failures": r.failures}
            for r in results
        ],
        "totals": {
            "papers_found": sum(r.papers_found for r in results), "papers_ingested": sum(r.papers_ingested for r in results),
            "papers_duplicate": sum(r.papers_duplicate for r in results), "papers_failed": sum(r.papers_failed for r in results),
            "chunks_upserted": sum(r.chunks_upserted for r in results),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the three domain fetchers (microbiology/CSO, operations_hydrology/COO, sustainability_climate/CoS+CAO) once, for a bounded time.")
    parser.add_argument("--once", action="store_true", help="Run one hour-long slice now, then exit. This is also the default: the flag exists for a cron command line to say so explicitly.")
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS, help=f"Hours to run (default {DEFAULT_HOURS}).")
    parser.add_argument("--log", type=Path, default=LOG_PATH, help=f"Log file path (default {LOG_PATH}).")
    parser.add_argument("--no-coo-prioritizer", action="store_true",
                         help="Skip scripts/coo_prioritizer.py entirely: every domain gets its full default keyword list and an equal time share, and coo_prioritized=False (the original behaviour).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.hours <= 0:
        print("error: --hours must be positive.", file=sys.stderr)
        return 2
    try:
        sys.stdout.reconfigure(errors="replace")  # a Windows console that cannot show a character must not crash a long-running job
    except (AttributeError, ValueError):
        pass
    log = _Logger(args.log)
    log(f"Sustainable Fetcher starting (hours={args.hours}, log={args.log}, coo_prioritizer={'off' if args.no_coo_prioritizer else 'on'})")
    results = asyncio.run(run_once(args.hours, log, use_coo_prioritizer=not args.no_coo_prioritizer))
    return 1 if any(r.papers_failed for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
