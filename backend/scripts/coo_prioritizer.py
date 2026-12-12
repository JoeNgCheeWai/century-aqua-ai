"""
The COO PRIORITIZATION ENGINE: picks the 3-5 PubMed search queries the Sustainable Fetcher should run next, out
of the three domain fetchers' existing keyword pools (fetch_microbiology.MICROBIOLOGY, fetch_operations_
hydrology.OPERATIONS_HYDROLOGY, fetch_sustainability_climate.SUSTAINABILITY_CLIMATE), weighted by:

  * RECENCY / COVERAGE GAP   how few papers a domain has gained in the last ``--window-days`` (default 180,
    i.e. 6 months) in the ``IngestionAudit`` table (app/governance/ingestion_audit_store.py). A domain with
    nothing recent scores the highest; one already at or above TARGET_PAPERS_PER_DOMAIN scores 0 for this part.
  * STRATEGIC RELEVANCE      a keyword that names a Century Aqua priority (marine tilapia, RAS, biofloc,
    Singapore/ASEAN markets: STRATEGIC_TERMS) scores higher than a generic one.
  * SOURCE QUALITY           constant here: every query these fetchers run goes to PubMed, i.e. peer_reviewed
    (app/orchestration/domain_registry.SOURCE_TYPES), the highest class on the project's own source-quality
    ladder, so this component already reflects "peer-reviewed > industry report" without extra code. It is kept
    as its own scored component (not folded into a constant) so a future non-PubMed source only needs one new
    number here, not a rewrite of the scoring.

NOTHING HERE FETCHES OR INGESTS. This module only ranks EXISTING queries (it invents no new search strings),
allocates a given time budget across domains by the SAME coverage gap it scores queries with, and returns plain,
JSON-ready results; running the queries is scripts/sustainable_fetcher.py's job (see ``plan_run``, its entry
point: one call gets both the per-domain query lists and the per-domain time slice for a run).

LIGHTWEIGHT, ON PURPOSE: the gap analysis is ONE grouped SQL read (ingestion_audit_store.summary_by_domain); the
scoring is pure Python; the optional COO review below is ONE small Haiku call with a 20-token reply, exactly
like the Chief of Staff's routing call (app/orchestration/chief_of_staff.py). NEVER RAISES: an unreadable
database makes every domain's gap "unknown" (treated as the worst case, every domain equally overdue, never as
"covered" -- an unreadable count must not look like nothing is needed), and a failed or disabled COO review
silently keeps the code-ranked order. Both are logged (exception type only), never printed as an error to a
caller that only wants a list of queries.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import os  # noqa: E402

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.agents.model_tiers import tier_model  # noqa: E402
from app.governance import ingestion_audit_store  # noqa: E402
from fetch_microbiology import MICROBIOLOGY  # noqa: E402
from fetch_operations_hydrology import OPERATIONS_HYDROLOGY  # noqa: E402
from fetch_sustainability_climate import SUSTAINABILITY_CLIMATE  # noqa: E402

logger = logging.getLogger(__name__)

DOMAINS = (MICROBIOLOGY, OPERATIONS_HYDROLOGY, SUSTAINABILITY_CLIMATE)
DEFAULT_WINDOW_DAYS = 180  # "the last 6-12 months": 180 days is the middle of that range, a plain constant like the other provisional numbers in this project
TARGET_PAPERS_PER_DOMAIN = 20  # provisional: a domain at or above this many papers in the window scores 0 on the recency/gap component
DEFAULT_LIMIT = 5  # "a prioritized list of 3-5 specific search queries"
MIN_LIMIT, MAX_LIMIT = 3, 5

# Keyword substrings (lower-case) that name a Century Aqua strategic priority: marine tilapia, RAS, biofloc, Singapore/ASEAN markets.
STRATEGIC_TERMS: tuple[str, ...] = ("tilapia", "shrimp", "marine", "recirculating aquaculture", "biofloc", "singapore", "sfa", "asean")

RECENCY_WEIGHT = 0.50
STRATEGIC_WEIGHT = 0.35
SOURCE_WEIGHT = 0.15  # constant today (every query here goes to PubMed, peer_reviewed): see the module docstring
SOURCE_QUALITY_SCORE = 1.0  # peer_reviewed is the top of domain_registry.SOURCE_TYPES' trust ladder

REVIEW_TIER = "haiku"  # the COO's review always runs on the cheap tier, like the Chief of Staff's router (model_tiers may override via HAIKU_MODEL)
REVIEW_MAX_TOKENS = 200  # a short JSON object naming the kept queries and a one-line reason; not a free-form essay
REVIEW_TIMEOUT_SECONDS = 8.0  # the same bound chief_of_staff.py's router uses; past it the code-ranked order is kept unchanged
_REVIEW_SYSTEM = (
    "You are the COO of an aquaculture company, reviewing a candidate list of PubMed search queries a fetcher is about to run to grow the knowledge base. "
    "You will be given up to 8 candidates, each with a domain, a strategic-relevance flag and a coverage-gap score. Pick exactly the queries worth running "
    "this cycle (at least 3, at most 5), in the order you would run them. Reply with ONLY a JSON object: "
    '{"keep": ["<query text>", ...], "reason": "<one short sentence>"}. Every query in "keep" MUST be copied EXACTLY from the candidate list. No other text.'
)


@dataclass(frozen=True)
class Candidate:
    """One scored (domain, query) pair, before or after the optional COO review."""

    domain: str
    query: str
    recency_score: float  # 0..1: how under-served this domain is in the window (1.0 = nothing recent or domain unreadable, 0.0 = at or above target)
    strategic: bool  # whether the query names a STRATEGIC_TERMS priority
    source_quality_score: float
    total_score: float
    reason: str  # a short, human-readable justification (printed/returned, never parsed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain, "query": self.query, "recency_score": round(self.recency_score, 3), "strategic": self.strategic,
            "source_quality_score": self.source_quality_score, "total_score": round(self.total_score, 3), "reason": self.reason,
        }


def is_strategic(query: str) -> bool:
    lowered = query.lower()
    return any(term in lowered for term in STRATEGIC_TERMS)


def recency_scores(papers_by_domain: dict[str, int] | None) -> dict[str, float]:
    """
    {domain: 0..1} for every fetcher domain, from a {domain: papers ingested in the window} map (None when the count is unavailable, treated as
    every domain scoring the worst case 1.0 -- see the module docstring). A domain absent from the map (nothing ingested in the window) also scores
    1.0. A domain at or above TARGET_PAPERS_PER_DOMAIN scores 0.0; between the two it scales linearly. Pure.
    """
    out: dict[str, float] = {}
    for spec in DOMAINS:
        if papers_by_domain is None:
            out[spec.domain] = 1.0
            continue
        papers = max(0, int(papers_by_domain.get(spec.domain, 0) or 0))
        out[spec.domain] = max(0.0, 1.0 - min(papers, TARGET_PAPERS_PER_DOMAIN) / TARGET_PAPERS_PER_DOMAIN)
    return out


async def domain_gaps(window_days: int = DEFAULT_WINDOW_DAYS) -> dict[str, int] | None:
    """{domain: papers ingested in the last ``window_days``}, from IngestionAudit. None when the count cannot be read (no database, or the migration is not applied). Never raises."""
    end = datetime.now(timezone.utc).replace(tzinfo=None)
    start = end - timedelta(days=window_days)
    try:
        rows = await ingestion_audit_store.summary_by_domain(start, end)
    except Exception as exc:
        logger.warning("coo_prioritizer: could not read domain coverage (%s); every domain is treated as equally overdue", type(exc).__name__)
        return None
    return {row["domain"]: int(row["papers"] or 0) for row in rows}


def score_candidates(papers_by_domain: dict[str, int] | None) -> list[Candidate]:
    """Every (domain, query) pair from the three fetchers' own keyword pools, scored and sorted best first (ties: domain registry order, then query order). Pure."""
    recency = recency_scores(papers_by_domain)
    out: list[Candidate] = []
    for spec in DOMAINS:
        gap = recency[spec.domain]
        for query in spec.keywords:
            strategic = is_strategic(query)
            total = RECENCY_WEIGHT * gap + STRATEGIC_WEIGHT * (1.0 if strategic else 0.0) + SOURCE_WEIGHT * SOURCE_QUALITY_SCORE
            reasons = [f"{spec.domain} is {'unreadable' if papers_by_domain is None else f'{int(gap * TARGET_PAPERS_PER_DOMAIN)} paper(s) short of its target'} in the last window"]
            if strategic:
                reasons.append("names a strategic priority (marine tilapia / RAS / biofloc / Singapore-ASEAN)")
            reasons.append("peer-reviewed (PubMed)")
            out.append(Candidate(spec.domain, query, gap, strategic, SOURCE_QUALITY_SCORE, total, "; ".join(reasons)))
    out.sort(key=lambda c: (-c.total_score, DOMAINS.index(next(s for s in DOMAINS if s.domain == c.domain)), c.query))
    return out


# ----------------------------------------------------------------------------------------------------------- time allocation (Task 2 of the wiring)
MIN_DOMAIN_TIME_FRACTION = 0.15  # every domain gets at least this fraction of the total budget, however small its own gap: a temporary imbalance must never fully starve a domain
QUERIES_PER_DOMAIN = 5  # a ceiling on how many of a domain's own (ranked) queries plan_run hands to the fetcher; today's domains have at most 5 queries each anyway


def time_allocation(papers_by_domain: dict[str, int] | None, total_seconds: float, *, min_fraction: float = MIN_DOMAIN_TIME_FRACTION) -> dict[str, float]:
    """
    {domain: seconds}, summing to ``total_seconds``, weighted by each domain's recency/coverage gap
    (recency_scores): the emptier a domain, the larger its share of the run's time budget. Every domain gets at
    least ``min_fraction`` of ``total_seconds`` even at gap 0, so the busiest domain can never reduce another to
    zero time. When every domain is fully covered (every gap 0) the budget is split evenly. Pure.
    """
    gaps = recency_scores(papers_by_domain)
    weights = {spec.domain: gaps[spec.domain] for spec in DOMAINS}
    total_weight = sum(weights.values())
    equal_share = total_seconds / len(DOMAINS)
    if total_weight <= 0:
        return {spec.domain: equal_share for spec in DOMAINS}
    floor = total_seconds * min_fraction
    remaining = total_seconds - floor * len(DOMAINS)
    if remaining <= 0:  # the floors alone already exceed the budget (a very short --hours test run): split evenly instead of going negative
        return {spec.domain: equal_share for spec in DOMAINS}
    return {spec.domain: floor + remaining * (weights[spec.domain] / total_weight) for spec in DOMAINS}


def queries_by_domain(candidates: list[Candidate], *, per_domain: int = QUERIES_PER_DOMAIN) -> dict[str, list[str]]:
    """{domain: [query, ...]}, each domain's own queries in the order ``candidates`` lists them, at most ``per_domain`` each. Every fetcher domain is a key, even with an empty list. Pure."""
    out: dict[str, list[str]] = {spec.domain: [] for spec in DOMAINS}
    for candidate in candidates:
        bucket = out.get(candidate.domain)
        if bucket is not None and len(bucket) < per_domain:
            bucket.append(candidate.query)
    return out


async def plan_run(*, total_hours: float, window_days: int = DEFAULT_WINDOW_DAYS, use_coo_review: bool = True) -> dict[str, Any]:
    """
    What scripts/sustainable_fetcher.py needs for one run: a per-domain query list AND a per-domain time slice
    (seconds), both weighted by the SAME coverage gap, together spending ``total_hours``.

    NEVER RAISES: a database or model problem degrades the ranking (see domain_gaps and coo_review) but this
    always returns a full, usable plan with every domain present and non-empty. If the COO review trims a
    domain's queries to nothing (every one of its candidates was dropped from the kept list), that domain falls
    back to ITS OWN top code-ranked queries rather than being skipped for the cycle -- the review may reorder or
    shorten the GLOBAL list, but it can never silently zero out one domain's turn.
    """
    gaps = await domain_gaps(window_days)
    ranked = score_candidates(gaps)
    pool_size = max(8, QUERIES_PER_DOMAIN * len(DOMAINS))  # wide enough that the review sees at least a few real candidates per domain
    reviewed, used_review = coo_review(ranked, pool_size=pool_size) if use_coo_review else (ranked, False)
    queries = queries_by_domain(reviewed if used_review else ranked)
    code_ranked_queries = queries_by_domain(ranked)
    for spec in DOMAINS:
        if not queries[spec.domain]:
            queries[spec.domain] = code_ranked_queries[spec.domain]
    seconds = time_allocation(gaps, total_hours * 3600)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "window_days": window_days, "coo_reviewed": used_review,
        "domain_gaps": gaps,
        "domains": {spec.domain: {"queries": queries[spec.domain], "seconds": round(seconds[spec.domain], 1)} for spec in DOMAINS},
    }


# ----------------------------------------------------------------------------------------------------------- the optional COO (Haiku) review
_client: Any = None  # tests replace this; None means "build the real one on first use" (same pattern as chief_of_staff.py)


def _get_client() -> Any:
    global _client
    if _client is None:
        import anthropic  # imported here so this module (and every test of it) loads without the SDK being configured

        _client = anthropic.Anthropic(max_retries=1, timeout=REVIEW_TIMEOUT_SECONDS)  # reads ANTHROPIC_API_KEY
    return _client


def _candidate_block(candidates: list[Candidate]) -> str:
    lines = [f"- domain={c.domain} strategic={c.strategic} gap_score={c.recency_score:.2f} query=\"{c.query}\"" for c in candidates]
    return "\n".join(lines)


def _parse_review(raw: str, pool: list[Candidate]) -> list[Candidate] | None:
    """The reviewed order (candidates from ``pool``, in the model's "keep" order), or None when the reply names no valid query from ``pool``."""
    try:
        parsed = json.loads(re.search(r"\{.*\}", raw, re.DOTALL).group(0))
    except (AttributeError, ValueError):
        return None
    keep = parsed.get("keep") if isinstance(parsed, dict) else None
    if not isinstance(keep, list) or not keep:
        return None
    by_query = {c.query: c for c in pool}
    ordered = [by_query[q] for q in keep if isinstance(q, str) and q in by_query]
    seen: set[str] = set()
    ordered = [c for c in ordered if not (c.query in seen or seen.add(c.query))]  # de-dupe while keeping the model's order
    return ordered or None


def coo_review(candidates: list[Candidate], *, pool_size: int = 8) -> tuple[list[Candidate], bool]:
    """
    Ask the COO (one small Haiku call, like chief_of_staff's router) to review and reorder the top ``pool_size`` code-ranked candidates.
    Returns (reviewed candidates from the pool, whether the review was used). On ANY problem (no API key, a timeout, an unreadable reply) this
    returns the code-ranked pool UNCHANGED and False -- the review can only REORDER/TRIM the code's own ranked list, never invent a query, and a
    failure never blocks prioritize() from returning a result. Never raises.
    """
    pool = candidates[:pool_size]
    if not pool:
        return pool, False
    try:
        client = _get_client()
        response = client.messages.create(
            model=tier_model(REVIEW_TIER), max_tokens=REVIEW_MAX_TOKENS, system=_REVIEW_SYSTEM, thinking={"type": "disabled"},
            messages=[{"role": "user", "content": f"<<<CANDIDATES\n{_candidate_block(pool)}\nCANDIDATES>>>"}],
        )
        text = "".join(block.text for block in response.content if getattr(block, "type", None) == "text")
        reviewed = _parse_review(text, pool)
    except Exception as exc:  # no key, a timeout, a malformed reply: the review is optional, so a problem here must never stop prioritization
        logger.warning("coo_prioritizer: the COO review failed (%s); using the code-ranked order", type(exc).__name__)
        return pool, False
    if reviewed is None:
        return pool, False
    return reviewed, True


# ----------------------------------------------------------------------------------------------------------- the public entry point
async def prioritize(*, window_days: int = DEFAULT_WINDOW_DAYS, limit: int = DEFAULT_LIMIT, use_coo_review: bool = True) -> dict[str, Any]:
    """
    The day's prioritized queries: {generated_at, window_days, coo_reviewed, queries: [{domain, query, ...}, ...]}. ``limit`` is clamped to
    MIN_LIMIT..MAX_LIMIT ("a prioritized list of 3-5 specific search queries"). Never raises: a database or model problem degrades the ranking
    (see domain_gaps and coo_review) but always returns a usable list.
    """
    limit = max(MIN_LIMIT, min(MAX_LIMIT, int(limit)))
    gaps = await domain_gaps(window_days)
    ranked = score_candidates(gaps)
    reviewed, used_review = coo_review(ranked) if use_coo_review else (ranked, False)
    chosen = reviewed[:limit] if len(reviewed) >= MIN_LIMIT else ranked[:limit]  # a review that trimmed below MIN_LIMIT falls back to the code ranking
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "window_days": window_days, "coo_reviewed": used_review,
        "queries": [c.as_dict() for c in chosen],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rank the fetchers' PubMed queries by coverage gap, strategic relevance and source quality, optionally reviewed by the COO (Haiku).")
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS, help=f"Coverage window in days (default {DEFAULT_WINDOW_DAYS}).")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"How many queries to return, {MIN_LIMIT}-{MAX_LIMIT} (default {DEFAULT_LIMIT}).")
    parser.add_argument("--no-review", action="store_true", help="Skip the COO (Haiku) review; print the code-ranked list as-is.")
    parser.add_argument("--plan", type=float, metavar="HOURS", default=None,
                         help="Instead of the flat 3-5 query list, print sustainable_fetcher.py's per-domain run plan (queries + time slice) for a HOURS-long run.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    if args.plan is not None:
        result = asyncio.run(plan_run(total_hours=args.plan, window_days=args.window_days, use_coo_review=not args.no_review))
    else:
        result = asyncio.run(prioritize(window_days=args.window_days, limit=args.limit, use_coo_review=not args.no_review))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
