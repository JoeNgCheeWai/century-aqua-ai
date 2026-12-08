"""
The 48-HOUR FETCH JOB: runs fetch_orchestrator.run_full_sweep (geopolitics, climate_change, aqua_economics) in the background for as long as the app is up.

    start_fetch_job()      called from the app's startup hook (app/main.py). Starts ``scheduled_fetch_job`` as an asyncio task, or does nothing when switched off.
    stop_fetch_job()       called from the shutdown hook. Cancels the task and waits for it.
    scheduled_fetch_job()  the loop: wait 48 hours, run one sweep, log it, repeat. A sweep that fails is logged and the loop carries on; only cancellation ends it.

THE SWITCH. ENABLE_SCHEDULED_FETCH, default ON. Off with false / off / 0 / no. An unrecognised value (a typo such as "of") is OFF with a warning, never on: this job spends embedding
money. ON IS NOT THE SAME AS FETCHING. A sweep still needs KNOWLEDGE_INGEST=on and TAVILY_API_KEY (fetch_orchestrator.blocked_reason), exactly like the daily cycle, so with the
default ON and no ingest switch the job wakes every 48 hours, says "skipped: fetching is switched OFF" and does nothing.

THE FIRST SWEEP comes 48 hours after the app starts, not at startup: a deploy or a restart must not trigger a burst of searches. LIMIT: the clock is in memory. Every restart
resets it, and a host that sleeps when idle (Render's free plan) or restarts more often than every 48 hours will never reach a sweep. For a guaranteed schedule call a sweep from
outside (a cron or GitHub workflow), or run the app on an instance that stays up.

ERRORS. Nothing a sweep does can stop the app or the loop: run_full_sweep never raises, and the loop still guards the call. Only the exception's TYPE is logged, never its text (it can
carry request data). Cancellation is re-raised, so shutdown is prompt.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from typing import Any, Callable

from app.orchestration import fetch_orchestrator

logger = logging.getLogger(__name__)

SWITCH_ENV = "ENABLE_SCHEDULED_FETCH"
FETCH_INTERVAL_SECONDS = 48 * 60 * 60  # 172,800
_TRUE = ("true", "on", "1", "yes")
_FALSE = ("false", "off", "0", "no")


def enabled() -> bool:
    """ENABLE_SCHEDULED_FETCH: unset or blank is ON (the default); true/on/1/yes ON; false/off/0/no OFF; anything else OFF (and a warning). Read on every call."""
    raw = os.getenv(SWITCH_ENV)
    if raw is None or not raw.strip():
        return True
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value not in _FALSE:
        logger.warning("fetch_scheduler: %s=%r is not understood, so the scheduled fetch is OFF (use true or false)", SWITCH_ENV, raw[:20])
    return False


def _report(result: Any) -> str:
    """The one console line for a finished sweep. Only counts and the code-written summary: never page text."""
    if not isinstance(result, dict):
        return "scheduled fetch: the sweep returned nothing usable"
    if not result.get("started"):
        return f"scheduled fetch: skipped: {str(result.get('reason') or 'no reason given')[:160]}"
    return f"scheduled fetch: {result.get('summary')} ({int(result.get('new_documents') or 0)} new, {int(result.get('duplicates') or 0)} already known)"



async def scheduled_fetch_job(interval_seconds: float = FETCH_INTERVAL_SECONDS, first_delay_seconds: float | None = None, max_cycles: int | None = None,
                              sweep: Callable[[], Any] | None = None, sleep: Callable[[float], Any] | None = None) -> int:
    """
    The background loop. Wait ``first_delay_seconds`` (default: the whole interval, 48 hours), run ONE sweep, print and keep its summary, wait the interval, repeat.
    Returns the number of sweeps attempted (only when ``max_cycles`` ends it; in production only cancellation does). ``sweep`` and ``sleep`` are for tests.
    A sweep that raises is logged (its type only) and counted; the loop carries on. Never raises except CancelledError.
    """
    run = sweep or fetch_orchestrator.run_full_sweep
    wait = sleep or asyncio.sleep
    first = interval_seconds if first_delay_seconds is None else first_delay_seconds
    cycles = 0
    try:
        await wait(first)
        while max_cycles is None or cycles < max_cycles:
            try:
                result = await run()
                print(_report(result), flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # run_full_sweep does not raise; this guards a bug in it or in a replacement
                logger.error("fetch_scheduler: a sweep failed (%s); the next one is in %s seconds", type(exc).__name__, int(interval_seconds))
                print(f"scheduled fetch: the sweep failed ({type(exc).__name__}); the job carries on", flush=True)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            await wait(interval_seconds)
    except asyncio.CancelledError:
        logger.info("fetch_scheduler: the scheduled fetch job was stopped after %d sweep(s)", cycles)
        raise
    return cycles


_job: asyncio.Task | None = None


def start_fetch_job() -> asyncio.Task | None:
    """Start the 48-hour job on the running event loop when ENABLE_SCHEDULED_FETCH allows it. One job per process (a second call returns the first). None when it is switched off
    or there is no running loop. Never raises."""
    global _job
    if not enabled():
        logger.info("fetch_scheduler: the scheduled fetch is switched off (%s)", SWITCH_ENV)
        return None
    if _job is not None and not _job.done():
        return _job
    try:
        _job = asyncio.get_running_loop().create_task(scheduled_fetch_job())
    except RuntimeError:
        return None
    print(f"scheduled fetch: the 48-hour job is scheduled (first sweep in {FETCH_INTERVAL_SECONDS // 3600} hours; it fetches only while KNOWLEDGE_INGEST is on)", flush=True)
    return _job


def is_running() -> bool:
    return _job is not None and not _job.done()


async def stop_fetch_job() -> None:
    """Cancel the job (the app is shutting down) and wait for it to finish."""
    global _job
    task, _job = _job, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
