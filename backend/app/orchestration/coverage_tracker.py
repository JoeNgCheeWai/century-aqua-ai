"""
The COVERAGE TRACKER: how many documents the knowledge base holds for each of the four domains, which domains are under-served, and what priority each deserves
right now (Phase 4 of the fetcher orchestration).

WHAT IS COUNTED. One document is one ``IngestedSource`` row whose ``chunks`` is above zero (a page that was really embedded and stored; a row with zero chunks is a claim
still in flight or a failure that releases itself). The row's ``domain`` column is written at ingestion by the epistemic tagger. Pages ingested BEFORE that column
existed, or by the COO's manual queue, have no domain: they are reported as ``untagged`` and count toward no domain. Nothing here guesses a domain from a URL after the
fact, because a guessed count would hide a real gap.

WHAT "UNDER-SERVED" MEANS. A domain's ``ratio`` is documents / target (the target is DomainConfig.target_documents, a provisional number in the registry). Then:
    ratio under 0.25  -> HIGH    ratio under 0.75 -> MED    ratio under 1.0 -> LOW    1.0 or more -> covered: nothing is queued
    under-served = ratio under 0.50
Domains are ranked emptiest first (ratio, then the registry's order), so the scheduler always feeds the domain furthest from its target. The thresholds are module
constants: provisional, like every number in this layer.

WHEN THE COUNT IS UNAVAILABLE (no database, or the add_ingested_source_epistemic_fields migration is not applied: Postgres 42703) ``get_coverage`` returns a report with
``ok=False`` and a plain reason. It never returns zeros in that case: "we cannot count" must not read as "everything is empty", or the scheduler would flood the queue.

``compute_coverage`` and everything above the database section are pure (no database, no network); only ``count_documents_by_domain`` and ``get_coverage`` touch the
database. Nothing here raises.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Mapping

from app.governance import db, fetch_queue
from app.orchestration import domain_registry as registry
from app.rag import web_ingest

logger = logging.getLogger(__name__)

HIGH_BELOW = 0.25
MED_BELOW = 0.75
COVERED_AT = 1.0
UNDER_SERVED_BELOW = 0.50
UNTAGGED = "untagged"
PRIORITIES = fetch_queue.PRIORITIES  # HIGH, MED, LOW: the same three words the queue stores


@dataclass(frozen=True)
class DomainCoverage:
    domain: str
    documents: int
    target: int
    ratio: float  # documents / target, not capped (a domain at 2.0 holds twice its target)
    priority: str | None  # HIGH | MED | LOW, or None when the domain is covered
    under_served: bool

    @property
    def covered(self) -> bool:
        return self.priority is None

    @property
    def deficit(self) -> int:
        """How many more documents it takes to reach the target (0 when covered)."""
        return max(0, self.target - self.documents)


@dataclass
class CoverageReport:
    ok: bool
    domains: list[DomainCoverage] = field(default_factory=list)
    untagged: int = 0  # ingested pages that have no domain tag
    other: int = 0  # pages tagged with a domain key the registry no longer knows
    error: str = ""

    def get(self, domain: str) -> DomainCoverage | None:
        return next((d for d in self.domains if d.domain == domain), None)

    def as_dict(self) -> dict:
        """A plain, JSON-ready view for the API and the audit log."""
        return {"ok": self.ok, "error": self.error, "untagged": self.untagged, "other": self.other,
                "domains": [{"domain": d.domain, "documents": d.documents, "target": d.target, "ratio": round(d.ratio, 3), "priority": d.priority,
                             "under_served": d.under_served, "deficit": d.deficit} for d in self.domains]}


def priority_for(ratio: float) -> str | None:
    """The queue priority a domain at this ratio deserves, or None when it is covered."""
    if ratio >= COVERED_AT:
        return None
    if ratio < HIGH_BELOW:
        return "HIGH"
    return "MED" if ratio < MED_BELOW else "LOW"


def compute_coverage(counts: Mapping[str, int]) -> list[DomainCoverage]:
    """
    One DomainCoverage per registry domain, in registry order, from a {domain: document count} map. A domain missing from the map has zero documents; a negative or
    non-integer count is treated as zero (a bad number must not make a domain look covered). Pure.
    """
    out: list[DomainCoverage] = []
    for key, config in registry.REGISTRY.items():
        raw = counts.get(key, 0) if isinstance(counts, Mapping) else 0
        documents = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0
        ratio = documents / config.target_documents
        out.append(DomainCoverage(key, documents, config.target_documents, ratio, priority_for(ratio), ratio < UNDER_SERVED_BELOW))
    return out


def rank_domains(coverage: list[DomainCoverage]) -> list[DomainCoverage]:
    """The domains that still need documents, emptiest first (ratio, then registry order). Covered domains are left out."""
    order = {key: i for i, key in enumerate(registry.domain_keys())}
    return sorted((d for d in coverage if not d.covered), key=lambda d: (d.ratio, order.get(d.domain, len(order))))


def under_served(coverage: list[DomainCoverage]) -> list[DomainCoverage]:
    """The domains below the under-served line, emptiest first."""
    return [d for d in rank_domains(coverage) if d.under_served]


def adjust_priorities(coverage: list[DomainCoverage]) -> dict[str, str]:
    """{domain: HIGH | MED | LOW} for every domain that is not covered. The priority moves with the count: as a domain fills up its requests drop from HIGH to LOW."""
    return {d.domain: d.priority for d in coverage if d.priority is not None}


# ------------------------------------------------------------------------------------------------------------------------ the database
def _count_sync() -> dict[str, int]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT COALESCE("domain", %s) AS domain, COUNT(*) AS n FROM "IngestedSource" WHERE "chunks" > 0 GROUP BY 1', (UNTAGGED,))
        return {row["domain"]: int(row["n"]) for row in db.fetch_all(cur)}


def count_documents_by_domain() -> dict[str, int] | tuple[None, str]:
    """
    {domain: documents}, with untagged pages under the key ``untagged``. When it cannot count it returns ``(None, reason)`` instead: a tuple, so no caller can mistake
    "unavailable" for an empty dict. Never raises.
    """
    if not db.is_configured():
        return None, "the database is not configured"
    try:
        return _count_sync()
    except Exception as exc:
        if web_ingest.sqlstate(exc) == "42703":
            return None, "the add_ingested_source_epistemic_fields migration is not applied, so documents cannot be counted by domain"
        logger.error("coverage_tracker: could not count (%s)", type(exc).__name__)
        return None, f"the document count could not be read ({type(exc).__name__})"


def report_from_counts(counts: Mapping[str, int]) -> CoverageReport:
    """The report for a {domain: count} map (the pure half of get_coverage)."""
    known = set(registry.REGISTRY)
    return CoverageReport(True, compute_coverage(counts), untagged=int(counts.get(UNTAGGED, 0) or 0),
                          other=sum(int(n) for k, n in counts.items() if k not in known and k != UNTAGGED))


async def get_coverage() -> CoverageReport:
    """The live coverage report. ``ok`` is False, with the reason, when the count is unavailable. Never raises."""
    counted = await db.run(count_documents_by_domain)
    if isinstance(counted, tuple):
        return CoverageReport(False, error=counted[1])
    return report_from_counts(counted)

