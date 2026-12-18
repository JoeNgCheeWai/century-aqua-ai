"""
10-Day Scheduled Fetcher: runs the three domain fetchers (fetch_microbiology.py, fetch_operations_hydrology.py,
fetch_sustainability_climate.py) daily, for 1 hour, over 10 consecutive days, to populate the existing
``knowledge_base`` Pinecone namespace. No change to knowledge_retriever.py or any agent endpoint: each domain's
chunks carry the SAME ``agent_access_list`` metadata filter every agent already searches by, so new chunks are
answerable the moment they are upserted.

THREE WAYS TO RUN IT
    1. One single day, right now, blocking for up to the time budget (Day 1 of the 10):
           venv\\Scripts\\python.exe scripts\\scheduled_10day_fetch.py --once
    2. The full 10-day schedule in ONE long-running process (blocks between days; only useful if something is
       going to keep this process alive for 10 days, for example a persistent VM or a `screen`/`tmux` session):
           venv\\Scripts\\python.exe scripts\\scheduled_10day_fetch.py --days 10
    3. Via cron / Windows Task Scheduler, ONE DAY PER INVOCATION (the recommended way to actually get 10
       consecutive days: schedule this exact command once a day for 10 days; --once makes each invocation do
       one day's hour of work and exit; progress and the day count are read from the log, not kept in memory):
           venv\\Scripts\\python.exe scripts\\scheduled_10day_fetch.py --once --hours 1

EACH DAY'S RUN gives each of the three domains an equal share of the hour (20 minutes each, by default) as a
soft deadline: a domain already mid-paper when its slice ends finishes that one paper, then stops, so the
total run is close to --hours but can run slightly over, never under for an in-flight paper. One domain
raising an exception never stops the other two (see _fetch_common.run_fetch_domain, which itself never raises).

LOGGING. Every run appends to backend/logs/10day_fetch.log (created if missing): a UTC timestamp on every
line, a per-domain summary, and a final day summary with totals. The log is plain text, append-only, and safe
to tail while a run is in progress (see the "Monitor" section in the retired project-context file's task notes (git history at 4de48cb) / the README
printed by --help).

Exit codes: 0 the day (or the whole schedule) completed with no domain reporting a paper failure; 1 at least
one domain had a paper-level failure (the run still finished: this is a report, not a stop signal); 2 bad
arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fetch_common import DomainRunResult, run_fetch_domain  # noqa: E402
from fetch_microbiology import MICROBIOLOGY  # noqa: E402
from fetch_operations_hydrology import OPERATIONS_HYDROLOGY  # noqa: E402
from fetch_sustainability_climate import SUSTAINABILITY_CLIMATE  # noqa: E402

DOMAINS = (MICROBIOLOGY, OPERATIONS_HYDROLOGY, SUSTAINABILITY_CLIMATE)
LOG_PATH = BACKEND_DIR / "logs" / "10day_fetch.log"
DEFAULT_HOURS = 1.0
DEFAULT_DAYS = 10
PER_PAPER_LIMIT_PER_DOMAIN = 50  # a ceiling on papers per domain per day; the real limit in practice is the time budget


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


async def run_one_day(hours: float, log: Callable[[str], None], *, day_number: int | None = None) -> list[DomainRunResult]:
    """
    One day's hour-long run: all three domains, one after another, each given an equal slice of ``hours`` as a
    soft per-domain deadline (a domain already mid-paper when its slice ends finishes that paper, then stops).
    A domain that raises is caught here too, so one domain's bug can never cost the other two their slice.
    """
    label = f"Day {day_number}" if day_number else "Single run"
    log("=" * 78)
    log(f"{label}: starting a {hours:.2f}-hour run across {len(DOMAINS)} domain(s): {[d.name for d in DOMAINS]}")
    day_deadline = time.monotonic() + hours * 3600
    per_domain_seconds = (hours * 3600) / len(DOMAINS)
    results: list[DomainRunResult] = []
    for index, spec in enumerate(DOMAINS):
        slice_deadline = min(day_deadline, time.monotonic() + per_domain_seconds)
        try:
            result = await run_fetch_domain(spec, limit=PER_PAPER_LIMIT_PER_DOMAIN, log=log, deadline=slice_deadline)
        except Exception as exc:  # belt and braces: run_fetch_domain already never raises, but one domain's crash must never cost the others
            log(f"  ! {spec.name} crashed unexpectedly: {type(exc).__name__}: {exc}")
            result = DomainRunResult(domain=spec.name, failures=[f"crashed: {type(exc).__name__}: {exc}"])
        results.append(result)
        if time.monotonic() >= day_deadline and index < len(DOMAINS) - 1:
            log(f"  {hours:.2f}-hour budget exhausted; the remaining domain(s) are skipped for today and will run on the next scheduled day")
            for skipped in DOMAINS[index + 1 :]:
                results.append(DomainRunResult(domain=skipped.name, failures=["skipped: the day's time budget ran out before this domain's turn"]))
            break

    total_found = sum(r.papers_found for r in results)
    total_ingested = sum(r.papers_ingested for r in results)
    total_dup = sum(r.papers_duplicate for r in results)
    total_failed = sum(r.papers_failed for r in results)
    total_chunks = sum(r.chunks_upserted for r in results)
    log(f"{label} SUMMARY: {total_found} candidate(s) found, {total_ingested} paper(s) newly ingested, "
        f"{total_dup} duplicate(s) skipped, {total_failed} paper-level failure(s), {total_chunks} chunk(s) upserted.")
    for result in results:
        log(f"  {result.domain}: found={result.papers_found} new={result.papers_new} ingested={result.papers_ingested} "
            f"duplicate={result.papers_duplicate} failed={result.papers_failed} chunks={result.chunks_upserted}")
        for failure in result.failures:
            log(f"    issue: {failure}")
    log("=" * 78)
    return results


async def run_schedule(days: int, hours: float, log: Callable[[str], None]) -> int:
    """Blocking multi-day loop: Day 1 now, then sleep until the same time next day, for ``days`` consecutive days."""
    any_failed = False
    for day in range(1, days + 1):
        results = await run_one_day(hours, log, day_number=day)
        any_failed = any_failed or any(r.papers_failed for r in results)
        if day < days:
            next_run = datetime.now(timezone.utc) + timedelta(hours=24 - hours)
            log(f"Day {day} done. Sleeping until approximately {next_run.strftime('%Y-%m-%d %H:%M UTC')} (Day {day + 1}) ...")
            await asyncio.sleep((24 - hours) * 3600)
    log(f"10-Day Scheduled Fetcher: all {days} day(s) complete.")
    return 1 if any_failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the three domain fetchers (microbiology/CSO, operations_hydrology/COO, sustainability_climate/CoS+CAO) on a daily schedule.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run exactly one day's hour-long slice now, then exit (the recommended way to drive this from cron / Task Scheduler, once per day for 10 days).")
    mode.add_argument("--days", type=int, default=None, metavar="N", help=f"Run N consecutive days in ONE long-running process, sleeping between days (default when neither --once nor --days is given: {DEFAULT_DAYS}).")
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS, help=f"Hours to run per day (default {DEFAULT_HOURS}).")
    parser.add_argument("--log", type=Path, default=LOG_PATH, help=f"Log file path (default {LOG_PATH}).")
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
    log(f"10-Day Scheduled Fetcher starting (mode={'--once' if args.once else ('--days ' + str(args.days) if args.days else 'default --days ' + str(DEFAULT_DAYS))}, hours={args.hours}, log={args.log})")
    if args.once:
        results = asyncio.run(run_one_day(args.hours, log))
        return 1 if any(r.papers_failed for r in results) else 0
    return asyncio.run(run_schedule(args.days or DEFAULT_DAYS, args.hours, log))


if __name__ == "__main__":
    raise SystemExit(main())
