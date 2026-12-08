"""
The FETCH ORCHESTRATOR: fills the knowledge domains on a schedule, emptiest domain first (Phase 2 of the fetcher orchestration).

    schedule_fetch_cycle()   reads the coverage, ranks the domains, and calls prioritize_domain for each one that needs documents (at most MAX_DOMAINS_PER_CYCLE).
    prioritize_domain(...)   puts a few of a domain's topics on the EXISTING fetch queue (app/governance/fetch_queue.py) as FetchRequest rows.
    execute_fetch_cycle()    takes the orchestrator's own PENDING requests, searches the domain's curated sources, and ingests every result through the EXISTING
                             web_ingest.ingest_to_rag with epistemic tags worked out by app/orchestration/epistemic_tagger.py.
    run_fetch_cycle()        schedule, then execute: what the daily endpoint calls. It feeds the four CORE domains.
    run_full_sweep()         the STRATEGIC sweep: geopolitics, climate_change and aqua_economics, which the 48-hour job (fetch_scheduler.py) calls. It queues topics for those
                             domains and runs them, with a pause between searches, and writes one ``fetch_sweep`` audit row and the line "Fetched X geopolitics, Y climate, Z
                             economics docs.". It uses the same switches, queue, ingest and tags as the daily cycle: only the domains, the pause and the log differ.

HOW IT USES THE EXISTING QUEUE. A FetchRequest has a query, a requester and a priority, and no URL column. The orchestrator marks its own requests with a query prefix,
``[orch:<domain>] <topic>``, and reads the domain back from it when the request is run. The executives' requests (no prefix) are never touched. The curated sources of
domain_registry.py do their work at run time: the search is LIMITED to the hosts of the domain's best sources (web_search ``include_domains``, which only the Tavily
backend honours) and every result is checked against the registry's hosts again before anything is ingested.

THE RULES, ALL IN CODE:
  * SWITCHED OFF BY DEFAULT. execute_fetch_cycle spends money (embeddings) and reads the web, so it needs the SAME switch as the COO's queue, KNOWLEDGE_INGEST=on
    (knowledge_queue.enabled). Scheduling writes queue rows only and needs just the database.
  * TAVILY ONLY. The keyless Wikipedia fallback cannot be limited to curated sources, so a cycle with no TAVILY_API_KEY refuses to run.
  * NEVER TWICE. ingest_to_rag claims the unique IngestedSource.urlKey before any embedding is paid for; a page already there is a ``duplicate``.
  * BOUNDED. At most MAX_DOMAINS_PER_CYCLE domains, 1 new topic each (2 for a HIGH domain), MAX_PENDING_PER_DOMAIN waiting at once, MAX_FETCHES_PER_CYCLE requests run per
    cycle (at most 5 pages each). It shares the queue's overall cap (fetch_queue.MAX_PENDING).
  * ROTATING. Topics are picked least-asked first, so a domain walks through all its topics instead of repeating one.
  * HONEST. When coverage cannot be counted nothing is scheduled (an unreadable count is not an empty one). Every request ends DONE or FAILED with a summary written from the
    counts, and every cycle writes one AdminAuditLog row (action ``fetch_cycle``).
  * ONE AT A TIME per process (a flag). Two processes are kept apart by fetch_queue.claim, which only one caller can win per request.
  * run_fetch_cycle schedules NOTHING while fetching is switched off, so requests that could not be run never pile up in the queue the executives share.
  * RATE LIMITED. Between two searches the cycle waits ``source_delay()`` seconds (FETCH_SOURCE_DELAY_SECONDS, default 5, never above 60). A search is the only call to an outside
    service a request makes: the page text comes back in the search result, so the pages themselves are not fetched by us. The pause is therefore between SEARCH calls.
  * THE DAILY CYCLE AND THE SWEEP DO NOT SHARE DOMAINS. schedule_fetch_cycle feeds the four core domains only (its ``domains`` default), because the three strategic ones start at
    zero documents and would otherwise always rank first and starve them. run_full_sweep feeds the strategic three and ignores coverage: news and prices age, so a count that has
    reached its target is not a reason to stop reading them. It is bounded instead (MAX_FETCHES_PER_SWEEP searches, at most 5 pages each).
Nothing here raises into its caller: a problem is a field in the result.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

from app.agents import knowledge_queue
from app.governance import db, fetch_queue
from app.orchestration import coverage_tracker, epistemic_tagger
from app.orchestration import domain_registry as registry
from app.rag import web_ingest, web_search

logger = logging.getLogger(__name__)

MARK = "[orch:"  # every orchestrator request starts with this
ACTOR_ID = "fetcher_orchestration"
MAX_DOMAINS_PER_CYCLE = 4
MAX_NEW_PER_DOMAIN = 1
MAX_NEW_PER_HIGH_DOMAIN = 2
MAX_PENDING_PER_DOMAIN = 3
MAX_FETCHES_PER_CYCLE = 3
MIN_RELIABILITY = 0.45  # a result whose class of source scores under this is not ingested: blogs (0.40) and an unclassified page (0.40) never get in
SOURCE_DELAY_ENV = "FETCH_SOURCE_DELAY_SECONDS"
DEFAULT_SOURCE_DELAY, MAX_SOURCE_DELAY = 5.0, 60.0
SWEEP_TOPICS_PER_DOMAIN = 2  # topics queued per strategic domain in one sweep
MAX_FETCHES_PER_SWEEP = 6  # searches one sweep may run (2 for each of the 3 strategic domains)
SWEEP_ACTION = "fetch_sweep"
SWEEP_LABELS = {registry.DOMAIN_GEOPOLITICS: "geopolitics", registry.DOMAIN_CLIMATE: "climate", registry.DOMAIN_ECONOMICS: "economics"}  # the words of the summary line
_MARK_RE = re.compile(r"^\[orch:([a-z][a-z0-9_]{0,39})\] (.+)$")

_running = False  # True while run_fetch_cycle is working in this process (a plain flag, not a Lock: a Lock made at import can bind to the wrong event loop)


def domain_prefix(domain: str) -> str:
    """The query prefix of one domain's requests, e.g. ``[orch:fish_health] ``."""
    return f"{MARK}{domain}] "


def request_query(domain: str, topic: str) -> str:
    """The text stored as FetchRequest.query for a topic of a domain, cut to the queue's limit (the prefix always survives)."""
    return (domain_prefix(domain) + " ".join(str(topic).split()))[: fetch_queue.MAX_QUERY_CHARS]


def parse_request(query: str) -> tuple[str, str] | None:
    """(domain, topic) of an orchestrator request, or None for any other request (an executive's, or a domain the registry does not know)."""
    match = _MARK_RE.match(str(query or ""))
    if match is None or registry.get_domain(match.group(1)) is None:
        return None
    return match.group(1), match.group(2)


def pick_topics(config: registry.DomainConfig, asked: dict[str, int], pending: set[str], how_many: int) -> list[str]:
    """
    Up to ``how_many`` topics of a domain, least-asked first (the registry's order breaks ties), skipping any that is already waiting in the queue. ``asked`` maps a stored
    query to how many requests it has had. Pure.
    """
    ranked = sorted(enumerate(config.queries), key=lambda item: (asked.get(request_query(config.key, item[1]), 0), item[0]))
    return [topic for _, topic in ranked if request_query(config.key, topic) not in pending][: max(0, how_many)]


def curated_hosts(domain: str) -> set[str]:
    """Every host of every curated source of a domain (not just the first few the search is limited to): the hosts a result may come from."""
    config = registry.get_domain(domain)
    return {s.host for s in config.sources} if config is not None else set()


def host_allowed(url: str, hosts: set[str]) -> bool:
    """Is the URL on one of ``hosts`` (the host itself or a sub-domain)? A result from anywhere else is not ingested, whatever the search returned."""
    host = registry.split_url(url)[0]
    return bool(host) and any(host == h or host.endswith("." + h) for h in hosts)


@dataclass
class DomainQueueResult:
    domain: str
    priority: str
    added: list[int] = field(default_factory=list)  # FetchRequest ids
    topics: list[str] = field(default_factory=list)
    skipped: str = ""  # why nothing (more) was added

    def as_dict(self) -> dict:
        return {"domain": self.domain, "priority": self.priority, "added": self.added, "topics": self.topics, "skipped": self.skipped}


@dataclass
class ScheduleResult:
    ok: bool
    error: str = ""
    coverage: dict = field(default_factory=dict)
    domains: list[DomainQueueResult] = field(default_factory=list)

    @property
    def added(self) -> int:
        return sum(len(d.added) for d in self.domains)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "error": self.error, "added": self.added, "coverage": self.coverage, "domains": [d.as_dict() for d in self.domains]}


@dataclass
class RequestOutcome:
    request_id: int
    domain: str
    topic: str
    status: str  # DONE | FAILED | SKIPPED
    summary: str = ""
    ingested: list[str] = field(default_factory=list)
    duplicates: int = 0
    rejected: int = 0
    failed: int = 0
    off_source: int = 0  # results dropped because their host is not one of the domain's curated sources
    low_reliability: int = 0  # results dropped because their class of source scored under MIN_RELIABILITY

    def as_dict(self) -> dict:
        return {"request_id": self.request_id, "domain": self.domain, "topic": self.topic, "status": self.status, "summary": self.summary, "ingested": self.ingested,
                "duplicates": self.duplicates, "rejected": self.rejected, "failed": self.failed, "off_source": self.off_source, "low_reliability": self.low_reliability}


@dataclass
class ExecuteResult:
    ran: bool
    reason: str = ""  # why it did not run, when ran is False
    outcomes: list[RequestOutcome] = field(default_factory=list)

    @property
    def ingested(self) -> int:
        return sum(len(o.ingested) for o in self.outcomes)

    def as_dict(self) -> dict:
        return {"ran": self.ran, "reason": self.reason, "ingested": self.ingested, "requests": [o.as_dict() for o in self.outcomes]}


# ------------------------------------------------------------------------------------------------------------------------ scheduling (writes queue rows only)
async def prioritize_domain(domain: str, config: registry.DomainConfig | None = None, *, priority: str = "MED", how_many: int = MAX_NEW_PER_DOMAIN) -> DomainQueueResult:
    """
    Put topics of ONE domain on the fetch queue at ``priority``. ``config`` defaults to the registry's entry for ``domain``.

    The queue stores a query, not a URL, so what is queued is a topic marked ``[orch:<domain>]``; the domain's curated source URLs are applied when the request is run
    (see execute_fetch_cycle). Topics are the domain's least-asked ones, never one that is already waiting, and no more than MAX_PENDING_PER_DOMAIN wait at once.
    Never raises: a refusal is ``skipped`` with a plain reason.
    """
    level = str(priority or "MED").strip().upper()
    result = DomainQueueResult(domain if isinstance(domain, str) else "", level if level in fetch_queue.PRIORITIES else "MED")
    config = config or registry.get_domain(domain)
    if config is None:
        result.skipped = "that is not one of the registered domains"
        return result
    if level not in fetch_queue.PRIORITIES:
        result.skipped = f"priority must be one of {', '.join(fetch_queue.PRIORITIES)}"
        return result
    result.domain = config.key
    try:
        prefix = domain_prefix(config.key)
        waiting = await db.run(fetch_queue.list_tagged, prefix, "PENDING", fetch_queue.MAX_PENDING)
        if waiting is None:
            result.skipped = "the fetch queue is not available"
            return result
        room = MAX_PENDING_PER_DOMAIN - len(waiting)
        if room <= 0:
            result.skipped = f"{len(waiting)} request(s) for this domain are already waiting"
            return result
        asked = await db.run(fetch_queue.query_counts, prefix) or {}
        for topic in pick_topics(config, asked, {r["query"] for r in waiting}, min(max(1, int(how_many)), room)):
            status, new_id = await db.run(fetch_queue.create_request, config.requester, request_query(config.key, topic), level)
            if status != "ok":
                result.skipped = {"queue_full": f"the queue is full ({fetch_queue.MAX_PENDING} pending)", "unavailable": "the fetch queue is not available"}.get(status, status)
                break
            result.added.append(new_id)
            result.topics.append(topic)
        if not result.added and not result.skipped:
            result.skipped = "every topic of this domain is already waiting"
    except Exception as exc:  # scheduling must never take the app down
        logger.error("fetch_orchestrator: could not prioritize %s (%s)", config.key, type(exc).__name__)
        result.skipped = f"could not queue ({type(exc).__name__})"
    return result


async def schedule_fetch_cycle(domains: tuple[str, ...] | None = None) -> ScheduleResult:
    """
    Rank the domains by how far each is from its target (coverage_tracker) and queue topics for the emptiest ones: at most MAX_DOMAINS_PER_CYCLE domains, the
    furthest-behind first, each at the priority its coverage deserves (HIGH, MED or LOW). A covered domain gets nothing. When coverage cannot be counted NOTHING is queued
    and ``ok`` is False with the reason. ``domains`` limits which domains may be queued; it defaults to the CORE four (the strategic three belong to run_full_sweep). Never raises.
    """
    try:
        report = await coverage_tracker.get_coverage()
        if not report.ok:
            return ScheduleResult(False, report.error, report.as_dict())
        allowed = set(registry.CORE_DOMAINS if domains is None else domains)
        priorities = coverage_tracker.adjust_priorities(report.domains)
        results = []
        for item in [d for d in coverage_tracker.rank_domains(report.domains) if d.domain in allowed][:MAX_DOMAINS_PER_CYCLE]:
            how_many = MAX_NEW_PER_HIGH_DOMAIN if priorities[item.domain] == "HIGH" else MAX_NEW_PER_DOMAIN
            results.append(await prioritize_domain(item.domain, None, priority=priorities[item.domain], how_many=how_many))
        return ScheduleResult(True, coverage=report.as_dict(), domains=results)
    except Exception as exc:
        logger.error("fetch_orchestrator: could not schedule (%s)", type(exc).__name__)
        return ScheduleResult(False, f"could not schedule ({type(exc).__name__})")



# ------------------------------------------------------------------------------------------------------------------------ execution (reads the web, spends embeddings)
def blocked_reason() -> str:
    """Why a cycle may not fetch right now, or '' when it may."""
    if not knowledge_queue.enabled():
        return f"fetching is switched OFF ({knowledge_queue.ENV_SWITCH} is not on), so nothing was fetched or ingested"
    if web_search.backend_name() != "tavily":
        return ("curated-source fetching needs TAVILY_API_KEY (and SEARCH_BACKEND not off): the keyless fallback cannot be limited to the registry's sources, "
                "so nothing was fetched")
    return ""


def _screen(hits: list[web_search.Hit], domain: str, hosts: set[str], outcome: RequestOutcome) -> list[tuple[web_search.Hit, dict]]:
    """The hits worth ingesting, each with its epistemic tag: on a curated host, taggable, and from a class of source that scores at least MIN_RELIABILITY."""
    keep: list[tuple[web_search.Hit, dict]] = []
    for hit in hits:
        if not host_allowed(hit.url, hosts):
            outcome.off_source += 1
            continue
        tag = epistemic_tagger.tag_url(hit.url, domain)
        if tag is None:
            outcome.rejected += 1
        elif not epistemic_tagger.is_trusted_enough(tag, MIN_RELIABILITY):
            outcome.low_reliability += 1
        else:
            keep.append((hit, tag.as_metadata()))
    return keep


async def _run_request(request: dict[str, Any]) -> RequestOutcome:
    """Run ONE claimed (FETCHING) request to the end: search the domain's curated hosts, screen, ingest with tags, finish DONE or FAILED. Never raises."""
    request_id = request["id"]
    parsed = parse_request(request["query"])
    domain, topic = parsed if parsed is not None else ("", str(request.get("query") or ""))
    outcome = RequestOutcome(request_id, domain, topic, "FAILED")
    try:
        config = registry.get_domain(domain)
        if config is None:
            outcome.summary = "This request is not one of the orchestrator's (no registered domain in its query). Nothing was ingested."
        else:
            hosts = curated_hosts(domain)
            search = await asyncio.to_thread(web_search.web_search, topic, config.search_hosts())
            results: list[tuple[str, web_ingest.IngestOutcome]] = []
            if search.ok:
                kept = _screen(search.hits, domain, hosts, outcome)
                search = web_search.SearchResult(True, search.backend, [hit for hit, _ in kept])
                for hit, tags in kept:
                    results.append((hit.url, await web_ingest.ingest_to_rag(hit.title, hit.snippet, hit.url, fetch_request_id=request_id, epistemic=tags)))
            outcome.status, summary = knowledge_queue.summarise(topic, search, results)
            outcome.ingested = [u for u, o in results if o.status == "ingested"]
            outcome.duplicates = sum(1 for _, o in results if o.status == "duplicate")
            outcome.rejected += sum(1 for _, o in results if o.status == "rejected")
            outcome.failed = sum(1 for _, o in results if o.status == "failed")
            screened = (f" Dropped before ingesting: {outcome.off_source} not on a curated source, {outcome.low_reliability} below the reliability floor."
                        if outcome.off_source or outcome.low_reliability else "")
            outcome.summary = f"[{domain}] {summary}{screened}"
    except Exception as exc:
        logger.error("fetch_orchestrator: request #%s failed (%s)", request_id, type(exc).__name__)
        outcome.status, outcome.summary = "FAILED", f"The run stopped on an unexpected error ({type(exc).__name__}). Nothing more was ingested."
    if not await db.run(fetch_queue.finish, request_id, outcome.status, outcome.ingested, outcome.summary):
        outcome.summary += " (the queue row could not be marked finished)"
    return outcome


def source_delay() -> float:
    """
    Seconds to wait between two searches (the calls to an outside service): FETCH_SOURCE_DELAY_SECONDS, default 5, at most MAX_SOURCE_DELAY. An unset, negative, non-numeric
    or non-finite value is the default, never a silent zero: a typo must not remove the rate limit. 0 is accepted when written on purpose (for a test or a paid plan).
    """
    raw = os.getenv(SOURCE_DELAY_ENV, "").strip()
    if not raw:
        return DEFAULT_SOURCE_DELAY
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SOURCE_DELAY
    if not math.isfinite(value) or value < 0:
        return DEFAULT_SOURCE_DELAY
    return min(value, MAX_SOURCE_DELAY)


async def _pause(seconds: float) -> None:
    """The wait between two searches. Its own function so a test can replace it and see how long the cycle WOULD have waited."""
    await asyncio.sleep(seconds)


async def execute_fetch_cycle(max_requests: int = MAX_FETCHES_PER_CYCLE, *, domains: tuple[str, ...] | None = None, cap: int = MAX_FETCHES_PER_CYCLE) -> ExecuteResult:
    """
    Run the orchestrator's own PENDING requests, highest priority first, at most ``max_requests`` (never more than ``cap``, which is MAX_FETCHES_PER_CYCLE unless the sweep raises
    it to its own bound). ``domains`` limits which domains' requests run (None: any registered domain). Each is claimed atomically (a request another process already took is
    skipped), searched on the domain's curated hosts, screened, and ingested through web_ingest with its epistemic tags. Between two searches it waits source_delay() seconds.
    Does nothing, and says why, when fetching is switched off or there is no Tavily key. Never raises.
    """
    try:
        reason = blocked_reason()
        if reason:
            return ExecuteResult(False, reason)
        if not db.is_configured():
            return ExecuteResult(False, "the database is not configured")
        await db.run(fetch_queue.reset_stale)
        pending = await db.run(fetch_queue.list_tagged, MARK, "PENDING", fetch_queue.MAX_PENDING)
        if pending is None:
            return ExecuteResult(False, "the fetch queue is not available")
        result = ExecuteResult(True)
        allowed = None if domains is None else set(domains)
        limit = max(0, min(int(max_requests), int(cap)))
        for request in pending:
            if len(result.outcomes) >= limit:
                break
            parsed = parse_request(request["query"])
            if parsed is None or (allowed is not None and parsed[0] not in allowed):
                continue
            if result.outcomes:
                await _pause(source_delay())  # the rate limit: one search, then a pause, then the next
            if not await db.run(fetch_queue.claim, request["id"]):
                continue  # another process won it
            result.outcomes.append(await _run_request(request))
        if not result.outcomes:
            result.reason = "no orchestrator requests were waiting"
        return result
    except Exception as exc:
        logger.error("fetch_orchestrator: could not execute (%s)", type(exc).__name__)
        return ExecuteResult(False, f"could not execute ({type(exc).__name__})")



# ------------------------------------------------------------------------------------------------------------------------ the whole cycle
def is_running() -> bool:
    """Is a cycle running in this process right now?"""
    return _running


def _log_sync(entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                              (ACTOR_ID, "fetch_cycle", "FetchRequest", "", db.json_param(entry)))


async def _log(entry: dict[str, Any]) -> None:
    print(f"fetch cycle: scheduled={entry['scheduled']} ran={entry['ran']} ingested={entry['ingested']} {entry.get('note', '')}", flush=True)
    if not db.is_configured():
        return
    try:
        await asyncio.wait_for(db.run(_log_sync, entry), timeout=4.0)
    except Exception as exc:  # best-effort: a cycle is never blocked by its log
        logger.error("fetch_orchestrator: could not log (%s)", type(exc).__name__)


async def run_fetch_cycle() -> dict[str, Any]:
    """
    One whole daily cycle: schedule, then execute. While fetching is switched off (or there is no Tavily key) it does NOT even schedule, so requests that could not run
    never pile up in the queue the executives share. A second call while one is running in this process returns at once with ``started`` False. Never raises.
    """
    global _running
    if _running:
        return {"started": False, "reason": "a fetch cycle is already running in this process"}
    _running = True
    try:
        reason = blocked_reason()
        if reason:
            return {"started": False, "reason": reason}
        schedule = await schedule_fetch_cycle()
        execute = await execute_fetch_cycle(domains=registry.CORE_DOMAINS)  # the strategic three belong to run_full_sweep
        await _log({"scheduled": schedule.added, "ran": len(execute.outcomes), "ingested": execute.ingested, "schedule_ok": schedule.ok,
                    "note": "" if schedule.ok else schedule.error[:120], "requests": [o.as_dict() for o in execute.outcomes]})
        return {"started": True, "schedule": schedule.as_dict(), "execute": execute.as_dict()}
    except Exception as exc:
        logger.error("fetch_orchestrator: cycle failed (%s)", type(exc).__name__)
        return {"started": False, "reason": f"the cycle failed ({type(exc).__name__})"}
    finally:
        _running = False



# ------------------------------------------------------------------------------------------------------------------------ the strategic sweep (every 48 hours)
def sweep_summary(counts: dict[str, int]) -> str:
    """The one line every sweep logs: "Fetched X geopolitics, Y climate, Z economics docs." Counts are NEW documents only (a duplicate is not one). Pure."""
    return "Fetched " + ", ".join(f"{int(counts.get(key, 0))} {label}" for key, label in SWEEP_LABELS.items()) + " docs."


def _sweep_log_sync(entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                              (ACTOR_ID, SWEEP_ACTION, "FetchRequest", "", db.json_param(entry)))


async def _log_sweep(entry: dict[str, Any]) -> None:
    print(f"fetch sweep: {entry['summary']} (new={entry['new_documents']} duplicates={entry['duplicates']} ran={entry['ran']} {entry.get('note', '')})", flush=True)
    if not db.is_configured():
        return
    try:
        await asyncio.wait_for(db.run(_sweep_log_sync, entry), timeout=4.0)
    except Exception as exc:  # best-effort: a sweep is never blocked by its log
        logger.error("fetch_orchestrator: could not log the sweep (%s)", type(exc).__name__)


async def run_full_sweep() -> dict[str, Any]:
    """
    One STRATEGIC sweep: queue topics for geopolitics, climate_change and aqua_economics, run them (a pause of source_delay() seconds between searches), ingest every result through
    web_ingest with its epistemic tags, and log "Fetched X geopolitics, Y climate, Z economics docs." to the console and to the audit trail (action ``fetch_sweep``).
    Same gates as the daily cycle: nothing happens (and nothing is queued) while KNOWLEDGE_INGEST is off or there is no Tavily key. A page already in the knowledge base is a duplicate
    and is not counted. Shares the one-at-a-time flag with run_fetch_cycle. Never raises. Returns {started, reason, counts, new_documents, duplicates, ran, summary, schedule_ok}.
    """
    global _running
    empty = {key: 0 for key in SWEEP_LABELS}
    if _running:
        return {"started": False, "reason": "a fetch cycle is already running in this process", "counts": empty, "new_documents": 0}
    _running = True
    try:
        reason = blocked_reason()
        if reason:
            return {"started": False, "reason": reason, "counts": empty, "new_documents": 0}
        queued = [await prioritize_domain(key, None, priority="MED", how_many=SWEEP_TOPICS_PER_DOMAIN) for key in registry.STRATEGIC_DOMAINS]
        execute = await execute_fetch_cycle(MAX_FETCHES_PER_SWEEP, domains=registry.STRATEGIC_DOMAINS, cap=MAX_FETCHES_PER_SWEEP)
        counts = {key: sum(len(o.ingested) for o in execute.outcomes if o.domain == key) for key in SWEEP_LABELS}
        duplicates = sum(o.duplicates for o in execute.outcomes)
        schedule_ok = not any(q.skipped.startswith("could not") or "not available" in q.skipped for q in queued)
        entry = {"summary": sweep_summary(counts), "counts": counts, "new_documents": sum(counts.values()), "duplicates": duplicates, "ran": len(execute.outcomes),
                 "queued": sum(len(q.added) for q in queued), "schedule_ok": schedule_ok, "note": "" if execute.ran else execute.reason[:120],
                 "requests": [o.as_dict() for o in execute.outcomes]}
        await _log_sweep(entry)
        return {"started": True, "reason": execute.reason, **{k: entry[k] for k in ("counts", "new_documents", "duplicates", "ran", "summary", "schedule_ok")}}
    except Exception as exc:
        logger.error("fetch_orchestrator: the sweep failed (%s)", type(exc).__name__)
        return {"started": False, "reason": f"the sweep failed ({type(exc).__name__})", "counts": empty, "new_documents": 0}
    finally:
        _running = False