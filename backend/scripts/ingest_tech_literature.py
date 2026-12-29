"""
The TECH LITERATURE ingestion run (Step 2B of 4): fetch -> filter -> summarise -> embed -> store -> audit, with a spending cap.

    cd backend; python scripts/ingest_tech_literature.py [--dry-run] [--max-papers 50] [--domain cyber_defense]

PER PAPER (app/governance/tech_literature_ingest.py does the fetching and both Haiku steps; this script only wires them):
  1. fetch_all_sources()                  arXiv, OWASP, Anthropic, MITRE (a fetcher that fails costs only its own papers)
  2. skip what is already stored          one batched Pinecone ``fetch`` by id, BEFORE any paid call, so a re-run never pays for a paper twice
  3. classify the domain, apply --domain  free keyword rules (``classify_domain``), BEFORE any paid call
  4. filter_relevance(paper, 0.7)         one Haiku call; a paper below the threshold (or that Haiku cannot score) is skipped
  5. generate_summary(paper)              one Haiku call (its own fallback is the truncated abstract)
  6. embed title + summary                the existing OpenAI client, app/rag/embeddings (text-embedding-3-small, 1536 dimensions)
  7. TechLiteratureVector -> upsert       tech_literature_store.upsert_vector (the ``tech_literature`` namespace); NOT in --dry-run
  8. IngestionAudit row                   ingestion_audit_store.record_async, only AFTER the upsert succeeded; NOT in --dry-run

--dry-run does steps 1-6 for real (it spends the same Haiku and embedding money, to prove the pipeline) and writes NOTHING: no upsert, no audit row.

THE AUDIT ROW. The IngestionAudit table has no ``action`` column and this step adds no migration, so the action ``tech_literature_ingested`` is written in its ``contentType`` column. paperId is the
vector id, title/source are the paper's, ``domain`` is its tech-literature domain, chunkCount is 1, and tokenCostEstimate is the TOKENS spent on the paper (the Haiku calls' budget plus the embedded text).
Writing a row never raises (ingestion_audit_store.record): a database outage can cost a run its audit rows, never a paper its place in Pinecone.

COST GOVERNANCE. The run adds up an ESTIMATE as it goes (HAIKU_CALL_COST_USD per Haiku call, EMBEDDING_COST_USD per embedding; flat assumptions, not measured prices) and stops BEFORE starting a paper that
could take it over the cap, TECH_LIT_MONTHLY_BUDGET (dollars, default 20.0). LIMIT: the estimate is this run's own spend; no ledger is kept between runs, so the cap bounds one run, not a calendar month.

--max-papers is the most papers one run will INGEST (in --dry-run: would ingest). Papers that are already stored, outside --domain, or not relevant do not count towards it, so a run can look at more
papers than that; the spending cap is what bounds the cost of looking.

ONE BAD PAPER NEVER STOPS THE RUN: every paper is processed inside try/except and a failure is counted and reported. Progress is printed every PROGRESS_EVERY papers.
Exit code: 0 when nothing failed, 1 when a paper failed, 2 when the setup is missing (a key, Pinecone).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import ingestion_audit_store, tech_literature_store  # noqa: E402
from app.governance import tech_literature_ingest as tli  # noqa: E402
from app.models.ingestion_audit import IngestionAudit  # noqa: E402
from app.models.tech_literature import DOMAINS, TechLiteratureVector  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402
from app.rag.document_processor import estimate_tokens  # noqa: E402

AUDIT_ACTION = "tech_literature_ingested"  # written in IngestionAudit.contentType (the table has no action column)
BUDGET_ENV = "TECH_LIT_MONTHLY_BUDGET"
DEFAULT_BUDGET_USD = 20.0
HAIKU_CALL_COST_USD = 0.0001  # assumed, per Haiku call (relevance, summary)
EMBEDDING_COST_USD = 0.00002  # assumed, per embedding
RELEVANCE_TOKENS = 200  # the module's own per-paper estimates (tech_literature_ingest docstring)
SUMMARY_TOKENS = 400
DEFAULT_MAX_PAPERS = 50
PROGRESS_EVERY = 10
RELEVANCE_THRESHOLD = 0.7
FETCH_CHECK_BATCH = 100  # ids per Pinecone fetch (the existence check)
DEFAULT_DOMAIN = "llm_orchestration"  # the generic LLM bucket, for a paper no rule places

# What --domain searches arXiv for (the hardcoded sources are always included, then filtered by domain like everything else).
DOMAIN_ARXIV_QUERIES = {
    "multi_agent_systems": 'abs:"multi-agent" OR abs:"agent coordination" OR abs:"LLM agents" OR abs:"agentic" OR abs:"agent communication"',
    "cyber_defense": 'abs:"cyber defense" OR abs:"prompt injection" OR abs:"LLM security" OR abs:"adversarial attack" OR abs:"IoT security" OR abs:"intrusion detection"',
    "rag": 'abs:"retrieval-augmented" OR abs:"retrieval augmented generation" OR abs:"dense retrieval" OR abs:"reranking" OR abs:"hybrid search"',
    "llm_orchestration": 'abs:"LLM orchestration" OR abs:"agent orchestration" OR abs:"tool use" OR abs:"agent workflow" OR abs:"multi-agent orchestration"',
    "ai_safety": 'abs:"AI safety" OR abs:"alignment" OR abs:"red teaming"',
    "aquaculture_tech": 'abs:"aquaculture" OR abs:"fish farming" OR abs:"precision aquaculture" OR abs:"smart agriculture" OR abs:"precision agriculture"',
}

# (label, regex) per domain, matched on the lower-cased title + abstract/description. The labels become the vector's relevance_tags.
_KEYWORDS: dict[str, tuple[tuple[str, str], ...]] = {
    "multi_agent_systems": (("multi-agent", r"multi[- ]?agent"), ("agent coordination", r"agent (coordination|collaboration|swarm)"), ("agents", r"\bagent(s|ic)?\b"), ("autonomous", r"autonomous")),
    "cyber_defense": (("cyber", r"cyber"), ("security", r"\bsecurity\b"), ("attack", r"\battack"), ("adversarial", r"adversar"), ("vulnerability", r"vulnerab"),
                      ("prompt injection", r"prompt injection|injection"), ("jailbreak", r"jailbreak"), ("poisoning", r"poison"), ("threat", r"\bthreat")),
    "rag": (("rag", r"\brag\b"), ("retrieval", r"retriev"), ("vector", r"\bvectors?\b"), ("embedding", r"embedding"), ("reranking", r"rerank"), ("knowledge base", r"knowledge base")),
    "llm_orchestration": (("orchestration", r"orchestrat"), ("workflow", r"workflow"), ("tool use", r"tool[- ](use|calling)|function calling"), ("routing", r"\brouting\b"), ("prompt chaining", r"prompt chain")),
    "ai_safety": (("safety", r"\bsafety\b"), ("alignment", r"align(ment|ed)\b|misalign"), ("deception", r"decepti"), ("interpretability", r"interpretab"),
                  ("red teaming", r"red[- ]team"), ("hallucination", r"hallucinat|misinformation")),
    "aquaculture_tech": (("aquaculture", r"aquacultur"), ("fish", r"\bfish"), ("shrimp", r"shrimp"), ("water quality", r"water quality"), ("hatchery", r"hatcher")),
}
_SOURCE_PRIOR = {"owasp": "cyber_defense", "mitre": "cyber_defense", "anthropic": "ai_safety"}  # a tie-breaker, worth one keyword
_CATEGORY_PRIOR = {"cs.cr": "cyber_defense", "cs.ma": "multi_agent_systems"}


def classify_domain(paper: dict[str, Any]) -> tuple[str, list[str]]:
    """(the paper's tech-literature domain, its relevance tags). Pure keyword rules, free and deterministic; ties go to the earlier domain in DOMAINS, no match at all to DEFAULT_DOMAIN."""
    text = tli.paper_text(paper).lower()
    categories = [str(c) for c in (paper.get("categories") or [])]
    prior = {_SOURCE_PRIOR.get(str(paper.get("source", "")).lower())} | {_CATEGORY_PRIOR.get(c.lower()) for c in categories}
    matched = {d: [label for label, pattern in _KEYWORDS[d] if re.search(pattern, text)] for d in DOMAINS}
    scores = {d: len(matched[d]) + (1 if d in prior else 0) for d in DOMAINS}
    domain = max(DOMAINS, key=lambda d: scores[d])
    if scores[domain] == 0:
        domain = DEFAULT_DOMAIN
    tags = [*matched[domain], *categories, str(paper.get("source", "")).lower()]
    return domain, list(dict.fromkeys(t for t in tags if t))


def paper_vector_id(paper: dict[str, Any]) -> str:
    """A stable id for a paper: its source and a hash of its url (an arXiv version suffix is dropped, so v1 and v2 are one paper). The same paper is always the same id, which is what lets a re-run skip it."""
    url = str(paper.get("url") or paper.get("title") or "").strip().lower()
    if str(paper.get("source", "")).lower() == "arxiv":
        url = re.sub(r"v\d+$", "", url)
    source = re.sub(r"[^a-z0-9]", "", str(paper.get("source", "")).lower()) or "paper"
    return f"{source}-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}"


def budget_from_env(log: Callable[[str], None] = print) -> float:
    """The spending cap in dollars: TECH_LIT_MONTHLY_BUDGET, or DEFAULT_BUDGET_USD when it is unset, not a number, or negative (a bad value is reported, never silently 'unlimited')."""
    raw = os.getenv(BUDGET_ENV, "").strip()
    if not raw:
        return DEFAULT_BUDGET_USD
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isnan(value) or math.isinf(value) or value < 0:
        log(f"  ! {BUDGET_ENV}={raw!r} is not a usable dollar amount; using the default ${DEFAULT_BUDGET_USD:.2f}")
        return DEFAULT_BUDGET_USD
    return value


def already_stored(ids: list[str], log: Callable[[str], None] = print) -> set[str]:
    """Which of these vector ids are already in the ``tech_literature`` namespace (batched Pinecone fetch, read-only). NEVER RAISES: a failed lookup means 'not known to be stored'."""
    found: set[str] = set()
    try:
        index = vector_db.init_pinecone()
        for start in range(0, len(ids), FETCH_CHECK_BATCH):
            response = index.fetch(ids=ids[start : start + FETCH_CHECK_BATCH], namespace=tech_literature_store.NAMESPACE)
            found.update(str(vector_id) for vector_id in (vector_db._field(response, "vectors", {}) or {}))
    except Exception as exc:
        log(f"  ! could not check Pinecone for papers already stored ({type(exc).__name__}); treating every paper as new")
    return found


@dataclass
class RunResult:
    """What one run did. ``ingested`` is papers stored (in a dry run: papers that WOULD have been stored)."""

    dry_run: bool = False
    domain: str | None = None
    budget_usd: float = DEFAULT_BUDGET_USD
    fetched: int = 0
    already_stored: int = 0
    other_domain: int = 0
    evaluated: int = 0  # papers that went to Haiku
    not_relevant: int = 0
    ingested: int = 0
    audited: int = 0  # audit rows actually written
    failed: int = 0
    haiku_calls: int = 0
    embedding_calls: int = 0
    estimated_cost_usd: float = 0.0
    stopped_reason: str = ""  # "", "max-papers", "budget"
    failures: list[str] = field(default_factory=list)
    started: str = ""
    finished: str = ""

    def charge(self, haiku: int = 0, embedding: int = 0) -> None:
        self.haiku_calls += haiku
        self.embedding_calls += embedding
        self.estimated_cost_usd = self.haiku_calls * HAIKU_CALL_COST_USD + self.embedding_calls * EMBEDDING_COST_USD


PER_PAPER_COST_USD = 2 * HAIKU_CALL_COST_USD + EMBEDDING_COST_USD  # the worst case for one paper: both Haiku calls and the embedding


@dataclass(frozen=True)
class Candidate:
    """A fetched paper with what the free rules decided about it before any paid call."""

    paper: dict[str, Any]
    vector_id: str
    domain: str
    tags: list[str]


def plan_candidates(papers: list[dict[str, Any]], domain: str | None, result: RunResult) -> list[Candidate]:
    """The papers worth looking at: unique by vector id, and (with --domain) in that domain. Counts what it drops into ``result``. Free: no network, no model."""
    seen: set[str] = set()
    candidates: list[Candidate] = []
    for paper in papers:
        if not isinstance(paper, dict) or not tli.paper_text(paper):
            continue
        vector_id = paper_vector_id(paper)
        if vector_id in seen:
            continue
        seen.add(vector_id)
        paper_domain, tags = classify_domain(paper)
        if domain and paper_domain != domain:
            result.other_domain += 1
            continue
        candidates.append(Candidate(paper, vector_id, paper_domain, tags))
    return candidates


def _label(candidate: Candidate) -> str:
    return f"{candidate.paper.get('title', '')[:80]} [{candidate.paper.get('source', '?')}]"


async def process_candidate(candidate: Candidate, result: RunResult, *, dry_run: bool, threshold: float, log: Callable[[str], None]) -> None:
    """One paper through filter -> summary -> embedding -> vector -> upsert -> audit. RAISES on any failure (run_ingestion records it and moves on). Every paid call is added to ``result`` as it is made."""
    paper = candidate.paper
    result.evaluated += 1
    result.charge(haiku=1)
    if not await asyncio.to_thread(tli.filter_relevance, paper, threshold):
        result.not_relevant += 1
        log(f"  - not relevant (below {threshold}): {_label(candidate)}")
        return

    result.charge(haiku=1)
    summary = await asyncio.to_thread(tli.generate_summary, paper)
    text = f"{paper.get('title', '')}\n\n{summary}".strip()
    result.charge(embedding=1)
    embedding = await embeddings.generate_embedding(text)  # the existing client: text-embedding-3-small, 1536 dimensions
    vector = TechLiteratureVector(
        id=candidate.vector_id, source=str(paper.get("source", "")), url=str(paper.get("url", "")), title=str(paper.get("title", "")),
        authors=[str(a) for a in (paper.get("authors") or [])], published_date=str(paper.get("published_date") or ""), domain=candidate.domain,
        relevance_tags=list(candidate.tags), ingested_date=datetime.now(timezone.utc).isoformat(timespec="seconds"), summary=summary, embedding=embedding,
    )
    if dry_run:
        result.ingested += 1
        log(f"  + [dry run] would ingest ({candidate.domain}): {_label(candidate)}")
        return

    await asyncio.to_thread(tech_literature_store.upsert_vector, vector)
    result.ingested += 1
    log(f"  + ingested ({candidate.domain}): {_label(candidate)}")
    # The audit row is written only AFTER the upsert succeeded, and record never raises: a database problem can cost this row, never the paper.
    row_id = await ingestion_audit_store.record_async(IngestionAudit(
        paper_id=vector.id, title=vector.title[:500], source=vector.source, content_type=AUDIT_ACTION, domain=vector.domain, chunk_count=1,
        token_cost_estimate=RELEVANCE_TOKENS + SUMMARY_TOKENS + estimate_tokens(text),
    ))
    if row_id is not None:
        result.audited += 1


async def run_ingestion(*, dry_run: bool = False, max_papers: int = DEFAULT_MAX_PAPERS, domain: str | None = None, budget_usd: float | None = None,
                        threshold: float = RELEVANCE_THRESHOLD, log: Callable[[str], None] = print) -> RunResult:
    """
    The whole run (see the module note). NEVER RAISES: a fetch problem ends the run with an empty result, and one paper's failure is recorded and the next paper is processed.
    Stops when ``max_papers`` are ingested, or BEFORE a paper that could take the estimated spend over ``budget_usd`` (default: TECH_LIT_MONTHLY_BUDGET).
    """
    result = RunResult(dry_run=dry_run, domain=domain, budget_usd=budget_usd if budget_usd is not None else budget_from_env(log), started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    log(f"=== tech literature ingestion ({'DRY RUN: nothing is written' if dry_run else 'live'}; max {max_papers} papers; domain {domain or 'any'}; budget ${result.budget_usd:.2f}) ===")
    try:
        fetch_args = {"arxiv_query": DOMAIN_ARXIV_QUERIES[domain]} if domain in DOMAIN_ARXIV_QUERIES else {}
        papers = await asyncio.to_thread(tli.fetch_all_sources, **fetch_args)
        result.fetched = len(papers)
        candidates = plan_candidates(papers, domain, result)
        stored = await asyncio.to_thread(already_stored, [c.vector_id for c in candidates], log) if candidates else set()
        result.already_stored = len([c for c in candidates if c.vector_id in stored])
        candidates = [c for c in candidates if c.vector_id not in stored]
    except Exception as exc:  # the fetchers never raise; this is the last net
        result.failed += 1
        result.failures.append(f"fetch/plan: {type(exc).__name__}: {exc}")
        log(f"  ! {result.failures[-1]}")
        candidates = []
    log(f"  fetched {result.fetched}; {result.already_stored} already stored, {result.other_domain} outside the domain; {len(candidates)} to look at")

    for number, candidate in enumerate(candidates, start=1):
        if result.ingested >= max_papers:
            result.stopped_reason = "max-papers"
            log(f"  max papers ({max_papers}) reached; stopping")
            break
        if result.estimated_cost_usd + PER_PAPER_COST_USD > result.budget_usd:
            result.stopped_reason = "budget"
            log(f"  budget cap reached (spent ~${result.estimated_cost_usd:.4f} of ${result.budget_usd:.2f}); stopping before the next paper")
            break
        try:
            await process_candidate(candidate, result, dry_run=dry_run, threshold=threshold, log=log)
        except Exception as exc:  # one bad paper (Haiku, embedding, Pinecone) must never stop the rest
            result.failed += 1
            result.failures.append(f"{_label(candidate)}: {type(exc).__name__}: {exc}")
            log(f"  ! FAILED {_label(candidate)}: {type(exc).__name__}: {exc}")
        if number % PROGRESS_EVERY == 0:
            log(f"  progress: {number}/{len(candidates)} looked at, {result.ingested} {'would be ' if dry_run else ''}ingested, {result.not_relevant} not relevant, {result.failed} failed, ~${result.estimated_cost_usd:.4f} spent")
    result.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return result


def print_report(result: RunResult, log: Callable[[str], None] = print) -> None:
    """The end-of-run report: papers processed and the estimated cost."""
    verb = "would be ingested (dry run, nothing written)" if result.dry_run else "ingested"
    log("")
    log(f"Summary: {result.ingested} paper(s) {verb}; {result.evaluated} looked at by Haiku, {result.not_relevant} not relevant, {result.failed} failed.")
    log(f"  fetched {result.fetched}; skipped {result.already_stored} already stored and {result.other_domain} outside --domain.")
    log(f"  estimated cost ~${result.estimated_cost_usd:.4f} of ${result.budget_usd:.2f} ({result.haiku_calls} Haiku call(s) at ${HAIKU_CALL_COST_USD}, {result.embedding_calls} embedding(s) at ${EMBEDDING_COST_USD}).")
    if not result.dry_run:
        log(f"  audit rows written: {result.audited} of {result.ingested}.")
        if result.audited < result.ingested:
            log("  ! some audit rows were not written (is GOVERNANCE_DATABASE_URL set and reachable?); the papers themselves are stored.")
    if result.stopped_reason:
        log(f"  stopped early: {'the budget cap' if result.stopped_reason == 'budget' else '--max-papers'} was reached.")
    if result.evaluated and result.not_relevant == result.evaluated:
        log("  ! every paper was judged not relevant; if that is unexpected, check ANTHROPIC_API_KEY (an unscorable paper counts as not relevant).")
    for failure in result.failures:
        log(f"  issue: {failure}")


def missing_setup(dry_run: bool) -> list[str]:
    """What the run needs that is not configured. A dry run does not need Pinecone (it only reads it, when it can, to skip stored papers)."""
    missing = []
    if not os.getenv("ANTHROPIC_API_KEY"):
        missing.append("ANTHROPIC_API_KEY")
    if not embeddings.is_configured():
        missing.append("OPENAI_API_KEY")
    if not dry_run and not vector_db.is_configured():
        missing.append("PINECONE_API_KEY and PINECONE_INDEX")
    return missing


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch tech literature (arXiv, OWASP, Anthropic, MITRE), keep what Haiku finds relevant, summarise, embed and store it in the tech_literature namespace.")
    parser.add_argument("--dry-run", action="store_true", help="Do everything except write: no Pinecone upsert and no audit row (the Haiku and embedding calls are still made and paid).")
    parser.add_argument("--max-papers", type=int, default=DEFAULT_MAX_PAPERS, help=f"Most papers to ingest this run (default {DEFAULT_MAX_PAPERS}).")
    parser.add_argument("--domain", choices=DOMAINS, default=None, help="Only ingest papers of this domain (default: all domains).")
    return parser


def load_env() -> None:
    """Read backend/.env into the environment (values already set win, as in the other scripts). A missing python-dotenv only means the keys must already be in the environment."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(BACKEND_DIR / ".env")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_papers < 1:
        print("--max-papers must be at least 1.", file=sys.stderr)
        return 2
    load_env()
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    missing = missing_setup(args.dry_run)
    if missing:
        print(f"Cannot run: not configured: {', '.join(missing)}. Nothing was fetched or spent.", file=sys.stderr)
        return 2
    result = asyncio.run(run_ingestion(dry_run=args.dry_run, max_papers=args.max_papers, domain=args.domain))
    print_report(result)
    return 1 if result.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
