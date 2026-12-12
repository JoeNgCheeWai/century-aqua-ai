"""
Shared core for the three domain knowledge fetchers (fetch_microbiology.py, fetch_operations_hydrology.py,
fetch_sustainability_climate.py) and the 10-day orchestrator (scheduled_10day_fetch.py).

PIPELINE (per domain): PubMed E-utilities search -> fetch abstract (title, abstract, DOI, year, journal) ->
dedupe against Pinecone by a DETERMINISTIC vector id (sha256 of the DOI, else the PMID) -> chunk the abstract
text (document_processor.chunk_text, the same chunker the rest of the RAG stack uses) -> embed
(app/rag/embeddings, text-embedding-3-small) -> upsert to the EXISTING ``knowledge_base`` Pinecone namespace
(app/rag/vector_db), tagged with agent_access_list and content_type.

WHY THE EXISTING ``knowledge_base`` NAMESPACE, AND NO NEW CODE IN knowledge_retriever.py: that namespace, and
its ``agent_access_list`` filter, is exactly what app/rag/knowledge_retriever.retrieve_knowledge already
searches for every agent, with no code change needed; a chunk tagged ``agent_access_list: ["cso"]`` becomes
visible to the CSO the moment it is upserted, through the same path the CAO/CTO/CoS queries already verified.

WHY ABSTRACTS, NOT FULL-TEXT PDFS: a PubMed search across broad keyword sets returns many non-open-access
papers (publisher paywalled); each paper's own OWN abstract (always public on PubMed, unlike many paywalled
PDFs) is reliable, fast and respects rate limits far better than resolving and downloading per-paper full text,
which scripts/auto_fetch_literature.py already does, against PMC specifically, for the CAO's own literature
feed. Document type is "scientific_paper" / "technical_paper" / "policy_paper" per domain, with a PubMed
citation (title, journal, year, DOI, PMID) always present, so an answer can cite it like any other source.

DEDUPLICATION: Pinecone has no server-side "does this id exist" shortcut other than fetch-by-id, so BEFORE
embedding (which costs money) every candidate's deterministic id is checked with ONE batched
``index.fetch(ids=[...])`` call per page of candidates; ids already present are skipped. The id is derived
from the DOI when the paper has one (most reliable, stable across runs), else the PMID. This also makes a
re-run of the whole 10-day schedule safe: a paper already stored is never re-embedded or duplicated.

RATE LIMIT: NCBI allows 3 requests/second without an API key (set NCBI_API_KEY in backend/.env to raise this
to 10/second, honoured automatically). ``_RateLimiter`` enforces a minimum gap between any two NCBI calls
across the whole process, not just within one domain, so running all three fetchers back to back (as the
orchestrator does) never exceeds the limit either.

NEVER RAISES ACROSS A WHOLE DOMAIN: ``run_fetch_domain`` catches every per-paper and per-page problem,
recording it as a failure and moving on, so one bad abstract, one rate-limit bounce or one malformed record
cannot stop the rest of a 1-hour run. A missing OPENAI_API_KEY / PINECONE_API_KEY / PINECONE_INDEX is the one
thing that stops a domain outright (nothing could be stored anyway), reported clearly.

AUDIT TRAIL: after each paper's Pinecone upsert succeeds, one row is written to the ``IngestionAudit`` table
(app/governance/ingestion_audit_store.record), a PostgreSQL record separate from the vectors themselves, used
by GET /api/admin/ingestion-stats. Writing it never raises and never touches the Pinecone upsert's own result:
a database outage can cost this run its audit rows, never its ingested papers.

COO PRIORITIZATION: ``run_fetch_domain`` takes an optional ``keywords`` override (a subset/reordering of a
domain's own queries) and a ``coo_prioritized`` flag, both set by scripts/sustainable_fetcher.py from
scripts/coo_prioritizer.py's ranking. Neither changes the pipeline itself: a prioritized run is the SAME
search -> dedupe -> chunk -> embed -> upsert -> audit sequence, just over a different (shorter, ranked) set of
queries, with the audit rows it writes labelled accordingly.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import os  # noqa: E402

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.governance import ingestion_audit_store  # noqa: E402
from app.models.ingestion_audit import IngestionAudit  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402
from app.rag.document_processor import MIN_CHUNK_CHARS, chunk_text, estimate_tokens  # noqa: E402

KNOWLEDGE_NAMESPACE = "knowledge_base"  # the SAME namespace scripts/ingest_documents.py writes and knowledge_retriever.py reads; no retrieval code changes needed
SOURCE_NAME = "PubMed"  # app/models/ingestion_audit.IngestionAudit.source: every paper this module fetches comes from PubMed E-utilities
EUTILS_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
USER_AGENT = "CenturyAquaAI-domain-fetcher/1.0"
MAX_METADATA_BYTES = 38_000  # Pinecone's 40 KB/vector ceiling, with headroom (matches scripts/ingest_documents.py)
FETCH_CHECK_BATCH = 100  # ids per index.fetch() existence check (Pinecone's own practical ceiling per call)
ESEARCH_RETMAX = 60  # PMIDs requested per keyword search
NCBI_CALLS_PER_SECOND = 3.0  # NCBI's documented ceiling with no API key


def _rate() -> float:
    """Seconds between NCBI calls: 1/10 with NCBI_API_KEY set (NCBI's documented higher limit), else 1/3."""
    return 1.0 / (10.0 if os.getenv("NCBI_API_KEY") else NCBI_CALLS_PER_SECOND)


class _RateLimiter:
    """A minimum gap between calls, shared process-wide (so three fetchers run back to back never exceed NCBI's limit together)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_ok = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_ok - now)
            self._next_ok = max(now, self._next_ok) + _rate()
        if delay:
            time.sleep(delay)


RATE_LIMITER = _RateLimiter()


class FetchError(Exception):
    """A network or parsing problem for one request. Message carries only what is safe to log (no secrets)."""


@dataclass(frozen=True)
class Paper:
    """One PubMed abstract record, ready to chunk and embed."""

    pmid: str
    title: str
    abstract: str
    journal: str
    year: int
    doi: str = ""
    query: str = ""

    @property
    def vector_id_source(self) -> str:
        """What the deterministic id is derived from: the DOI when there is one (stable across sources), else the PMID."""
        return f"doi:{self.doi.lower()}" if self.doi else f"pmid:{self.pmid}"


# --------------------------------------------------------------------------- #
# HTTP (stdlib only, same guardrails as scripts/auto_fetch_literature.py: HTTPS only, retries on 429/5xx)
# --------------------------------------------------------------------------- #
def http_get(url: str, params: dict[str, str] | None = None, *, timeout: float = 30.0, retries: int = 3) -> bytes:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    last = "unknown error"
    for attempt in range(retries + 1):
        retryable = True
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            retryable = exc.code in (429, 500, 502, 503, 504)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = type(exc).__name__
        if not retryable or attempt == retries:
            break
        time.sleep(2.0 * (attempt + 1))
    raise FetchError(last)


def _ncbi_params(extra: dict[str, str]) -> dict[str, str]:
    params = {"tool": "century_aqua_ai", "retmode": "json", **extra}
    if os.getenv("CONTACT_EMAIL"):
        params["email"] = os.environ["CONTACT_EMAIL"]
    if os.getenv("NCBI_API_KEY"):
        params["api_key"] = os.environ["NCBI_API_KEY"]
    return params


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", text or ""))).strip()


# --------------------------------------------------------------------------- #
# PubMed search (esearch) and abstract fetch (efetch, XML)
# --------------------------------------------------------------------------- #
def search_pubmed_ids(query: str, retmax: int = ESEARCH_RETMAX) -> list[str]:
    """PMIDs for ``query`` (title/abstract search), most relevant first. Raises FetchError on a network problem."""
    RATE_LIMITER.wait()
    data = json.loads(http_get(f"{EUTILS_URL}/esearch.fcgi", _ncbi_params({
        "db": "pubmed", "term": query, "retmax": str(retmax), "sort": "relevance",
    })).decode("utf-8", errors="replace"))
    return list((data.get("esearchresult") or {}).get("idlist") or [])


def _year_of(article: ET.Element) -> int | None:
    for path in (".//JournalIssue/PubDate", ".//ArticleDate"):
        date = article.find(path)
        if date is None:
            continue
        year = date.findtext("Year")
        if year and year.isdigit():
            return int(year)
        medline = date.findtext("MedlineDate")
        match = re.search(r"\b(1[89]\d\d|20\d\d)\b", medline or "")
        if match:
            return int(match.group(1))
    return None


def _parse_pubmed_article(article: ET.Element, query: str) -> Paper | None:
    """One <PubmedArticle> -> a Paper, or None if it lacks a PMID, title or abstract (never partially ingested)."""
    pmid = (article.findtext(".//PMID") or "").strip()
    title = clean_text(" ".join(t.itertext()).strip() if (t := article.find(".//ArticleTitle")) is not None else "")
    abstract_parts = [clean_text(" ".join(node.itertext())) for node in article.findall(".//Abstract/AbstractText")]
    abstract = " ".join(part for part in abstract_parts if part)
    journal = clean_text(article.findtext(".//Journal/Title") or article.findtext(".//Journal/ISOAbbreviation") or "")
    year = _year_of(article)
    doi = ""
    for eloc in article.findall(".//ELocationID"):
        if eloc.get("EIdType") == "doi" and eloc.text:
            doi = eloc.text.strip()
            break
    if not doi:
        for article_id in article.findall(".//PubmedData/ArticleIdList/ArticleId"):
            if article_id.get("IdType") == "doi" and article_id.text:
                doi = article_id.text.strip()
                break
    if not (pmid and title and abstract and year):
        return None  # strict tagging, as auto_fetch_literature.py requires title+year: never ingest a half-record
    return Paper(pmid=pmid, title=title, abstract=abstract, journal=journal, year=year, doi=doi, query=query)


def fetch_pubmed_abstracts(pmids: list[str], query: str = "") -> list[Paper]:
    """Full records (title, abstract, journal, year, DOI) for up to 200 PMIDs in one efetch call. Raises FetchError."""
    if not pmids:
        return []
    RATE_LIMITER.wait()
    raw = http_get(f"{EUTILS_URL}/efetch.fcgi", {
        **_ncbi_params({"db": "pubmed", "id": ",".join(pmids), "rettype": "abstract", "retmode": "xml"}),
    })
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FetchError(f"malformed PubMed XML: {type(exc).__name__}") from exc
    papers: list[Paper] = []
    for article in root.findall(".//PubmedArticle"):
        parsed = _parse_pubmed_article(article, query)
        if parsed is not None:
            papers.append(parsed)
    return papers


# --------------------------------------------------------------------------- #
# Deduplication: a deterministic id (sha256 of the DOI, else the PMID), checked against Pinecone before embedding
# --------------------------------------------------------------------------- #
def paper_id_prefix(paper: Paper) -> str:
    """The stable vector-id PREFIX for one paper (a hash of its DOI or PMID): every chunk of it is '<prefix>-NNNNN'."""
    digest = hashlib.sha256(paper.vector_id_source.encode("utf-8")).hexdigest()[:24]
    return f"domkb-{digest}"


async def already_ingested(id_prefixes: list[str], namespace: str = KNOWLEDGE_NAMESPACE) -> set[str]:
    """Which of these id PREFIXES already have at least one chunk (their '-00001') in Pinecone. NEVER RAISES: a lookup failure means 'not known to be a duplicate', never a crash."""
    import asyncio

    if not id_prefixes:
        return set()
    index = await asyncio.to_thread(vector_db.init_pinecone)
    found: set[str] = set()
    probe_ids = [f"{prefix}-00001" for prefix in id_prefixes]
    for start in range(0, len(probe_ids), FETCH_CHECK_BATCH):
        batch = probe_ids[start : start + FETCH_CHECK_BATCH]
        try:
            response = await asyncio.to_thread(lambda b=batch: index.fetch(ids=b, namespace=namespace))
        except Exception:
            continue  # treat as "unknown"; a false negative only costs one re-embed, never a crash
        vectors = getattr(response, "vectors", None) or (response.get("vectors") if isinstance(response, dict) else {}) or {}
        for vector_id in vectors:
            found.add(vector_id.rsplit("-", 1)[0])
    return found


# --------------------------------------------------------------------------- #
# Chunk, embed, upsert (reuses the library's own chunker, embedder and vector store: no new pipeline code)
# --------------------------------------------------------------------------- #
def citation_text(paper: Paper) -> str:
    """The abstract prefixed with its own citation line, so every chunk is self-describing even out of context."""
    cite = f"{paper.title}. {paper.journal} ({paper.year})."
    if paper.doi:
        cite += f" DOI: {paper.doi}."
    return f"{cite}\n\n{paper.abstract}"


def build_chunks(paper: Paper, agent_access_list: list[str], content_type: str, domain: str) -> list[dict[str, Any]]:
    """This paper's text (its citation line + abstract) -> Pinecone-ready chunk dicts with full metadata. [] if the text is too short to chunk."""
    text = citation_text(paper)
    pieces = [p for p in chunk_text(text) if len(p) >= MIN_CHUNK_CHARS]
    if not pieces:
        return []
    prefix = paper_id_prefix(paper)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    chunks: list[dict[str, Any]] = []
    for number, piece in enumerate(pieces, start=1):
        metadata: dict[str, Any] = {
            "document_name": paper.title[:200],
            "source_file": paper.title[:200],
            "chunk_index": number,
            "chunk_count": len(pieces),
            "content_type": content_type,
            "document_type": content_type,
            "agent_access": ",".join(agent_access_list),
            "agent_access_list": list(agent_access_list),
            "text_preview": piece[:100],
            "section_heading": "Abstract",
            "domain": domain,
            "source_type": "pubmed",
            "source_api": "pubmed",
            "paper_title": paper.title,
            "journal": paper.journal,
            "year": paper.year,
            "doi": paper.doi,
            "pmid": paper.pmid,
            "reliability": "external_literature",
            "date_ingested": stamp,
            "text": piece,
        }
        if len(piece.encode("utf-8")) > MAX_METADATA_BYTES:
            continue  # a single oversized chunk is skipped, never silently truncated into bad data
        chunks.append({"id": f"{prefix}-{number:05d}", "metadata": metadata})
    return chunks


async def embed_and_upsert(chunks: list[dict[str, Any]], namespace: str = KNOWLEDGE_NAMESPACE) -> int:
    """Embed every chunk's text and upsert to Pinecone. Returns the number of vectors stored. Raises on an embedding or Pinecone failure (the caller records it as this paper's failure)."""
    if not chunks:
        return 0
    vectors = await embeddings.generate_embeddings_batch([c["metadata"]["text"] for c in chunks])
    payload = [{**c["metadata"], "chunk_id": c["id"], "embedding": v} for c, v in zip(chunks, vectors)]
    return await vector_db.upsert_chunks(payload, namespace=namespace)


# --------------------------------------------------------------------------- #
# One domain's run: search every keyword, dedupe, chunk+embed+upsert what is new
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DomainSpec:
    """One fetcher's identity: which agents may read its chunks, how they are labelled, and what to search for."""

    name: str  # "microbiology", "operations_hydrology", "sustainability_climate" — used only in logs
    agent_access_list: tuple[str, ...]
    content_type: str
    keywords: tuple[str, ...]
    domain: str  # the ``domain`` metadata tag (distinct from Century Aqua's own aquaculture_industry / platform_architecture domains)


@dataclass
class DomainRunResult:
    domain: str
    papers_found: int = 0  # distinct candidates returned by PubMed across all keywords
    papers_new: int = 0  # not already in Pinecone
    papers_ingested: int = 0  # successfully chunked, embedded and upserted
    papers_duplicate: int = 0
    papers_failed: int = 0
    chunks_created: int = 0
    chunks_upserted: int = 0
    per_keyword: dict[str, int] = field(default_factory=dict)  # keyword -> candidates found
    failures: list[str] = field(default_factory=list)
    started: str = ""
    finished: str = ""


async def run_fetch_domain(spec: DomainSpec, *, limit: int = 10, log: Callable[[str], None] = print, deadline: float | None = None,
                            coo_prioritized: bool = False, keywords: tuple[str, ...] | None = None) -> DomainRunResult:
    """
    Search every keyword in ``keywords`` (or, when not given, ``spec.keywords``), dedupe against Pinecone, then
    chunk + embed + upsert up to ``limit`` NEW papers. NEVER RAISES: a search or a single paper's failure is
    recorded in the result and the run continues with the next keyword or paper. ``deadline`` (monotonic
    seconds, as from time.monotonic()) is an optional time budget: once passed, no new paper is started (an
    in-flight one still finishes).

    ``keywords`` lets a caller (scripts/sustainable_fetcher.py, via scripts/coo_prioritizer.py) run a SUBSET or
    a reordering of this domain's own queries instead of the full default list, without touching the pipeline
    below. ``None`` or empty means "use spec.keywords", exactly as before this parameter existed: every existing
    caller (fetch_microbiology.py and friends via standalone_main, scheduled_10day_fetch.py) is unaffected.

    ``coo_prioritized`` is written, unchanged, onto EVERY IngestionAudit row this call writes (app/governance/ingestion_audit_store.record):
    True only when the caller's queries came from coo_prioritizer.py. It does not change what is fetched or how; it only labels the audit trail.
    """
    result = DomainRunResult(domain=spec.name, started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    agent_list = list(spec.agent_access_list)
    search_keywords = tuple(keywords) if keywords else spec.keywords
    log(f"=== {spec.name} (agents={list(spec.agent_access_list)}, content_type={spec.content_type}) ===")

    if not embeddings.is_configured() or not vector_db.is_configured():
        result.failures.append("OPENAI_API_KEY and/or PINECONE_API_KEY/PINECONE_INDEX not configured; nothing was fetched")
        log(f"  SKIPPED: {result.failures[-1]}")
        result.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return result

    candidates: dict[str, Paper] = {}  # pmid -> Paper, deduped within this run
    for keyword in search_keywords:
        if deadline is not None and time.monotonic() >= deadline:
            log(f"  time budget reached before searching '{keyword}'; stopping the search phase")
            break
        try:
            pmids = search_pubmed_ids(keyword)
            log(f"  '{keyword}': {len(pmids)} PMID(s) found")
            result.per_keyword[keyword] = len(pmids)
            new_pmids = [p for p in pmids if p not in candidates]
            for start in range(0, len(new_pmids), 200):  # efetch accepts many ids per call; 200 is a conservative batch
                papers = fetch_pubmed_abstracts(new_pmids[start : start + 200], keyword)
                for paper in papers:
                    candidates.setdefault(paper.pmid, paper)
        except FetchError as exc:
            result.failures.append(f"search '{keyword}': {exc}")
            log(f"  ! search failed for '{keyword}': {exc}")
        except Exception as exc:  # a malformed record must never stop the other keywords
            result.failures.append(f"search '{keyword}': {type(exc).__name__}: {exc}")
            log(f"  ! unexpected error for '{keyword}': {type(exc).__name__}: {exc}")

    result.papers_found = len(candidates)
    log(f"  {result.papers_found} distinct candidate paper(s) across {len(search_keywords)} keyword(s)")
    if not candidates:
        result.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return result

    papers = list(candidates.values())
    prefixes = {paper.pmid: paper_id_prefix(paper) for paper in papers}
    try:
        existing = await already_ingested(list(prefixes.values()))
    except Exception as exc:  # a dedupe-check failure must not block the run: treat everything as new
        existing = set()
        result.failures.append(f"dedup check failed ({type(exc).__name__}); treating all candidates as new")
        log(f"  ! {result.failures[-1]}")

    new_papers = [p for p in papers if prefixes[p.pmid] not in existing]
    result.papers_duplicate = len(papers) - len(new_papers)
    result.papers_new = len(new_papers)
    log(f"  {result.papers_duplicate} already in the knowledge base (skipped); {result.papers_new} new")

    for paper in new_papers[:limit]:
        if deadline is not None and time.monotonic() >= deadline:
            log("  time budget reached; stopping before the next paper")
            break
        label = f"{paper.title[:90]} (PMID {paper.pmid}, {paper.year})"
        try:
            chunks = build_chunks(paper, agent_list, spec.content_type, spec.domain)
            if not chunks:
                result.papers_failed += 1
                result.failures.append(f"{label}: abstract too short to chunk")
                log(f"  ! {label}: abstract too short to chunk")
                continue
            upserted = await embed_and_upsert(chunks)
            result.papers_ingested += 1
            result.chunks_created += len(chunks)
            result.chunks_upserted += upserted
            log(f"  [{result.papers_ingested}] {label}: {len(chunks)} chunk(s), {upserted} upserted")
            # The audit row is written AFTER the Pinecone upsert succeeds, and never changes it: ingestion_audit_store.record never raises, so a
            # database hiccup here can only cost this one audit row, never the paper's place in the knowledge base.
            token_estimate = sum(estimate_tokens(c["metadata"]["text"]) for c in chunks)
            await ingestion_audit_store.record_async(IngestionAudit(
                paper_id=paper_id_prefix(paper), title=paper.title[:500], source=SOURCE_NAME, content_type=spec.content_type, domain=spec.domain,
                chunk_count=upserted, token_cost_estimate=token_estimate, coo_prioritized=coo_prioritized, agent_access=agent_list,
            ))
        except Exception as exc:  # one bad paper (embedding error, Pinecone hiccup) must never stop the rest
            result.papers_failed += 1
            result.failures.append(f"{label}: {type(exc).__name__}: {exc}")
            log(f"  ! FAILED {label}: {type(exc).__name__}: {exc}")

    result.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    log(f"  --- {spec.name}: {result.papers_ingested} ingested, {result.papers_duplicate} duplicate, "
        f"{result.papers_failed} failed, {result.chunks_upserted} chunks upserted ---")
    return result


# --------------------------------------------------------------------------- #
# A standalone CLI for ONE domain fetcher (fetch_microbiology.py etc. each call this with their own DomainSpec)
# --------------------------------------------------------------------------- #
def standalone_main(spec: DomainSpec, argv: list[str] | None = None) -> int:
    """`python scripts/fetch_<domain>.py [--limit N]`: run this one domain's fetch to completion (no time budget) and print a summary. Exit 0 if nothing failed, 1 otherwise."""
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description=f"Fetch new {spec.name} papers from PubMed into the knowledge_base namespace (agents: {list(spec.agent_access_list)}).")
    parser.add_argument("--limit", type=int, default=10, help="Maximum NEW papers to ingest this run (default 10).")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    result = asyncio.run(run_fetch_domain(spec, limit=args.limit))
    print(f"\nSummary: {result.papers_ingested}/{result.papers_new} new paper(s) ingested "
          f"({result.papers_duplicate} already present), {result.chunks_upserted} chunks upserted.")
    for failure in result.failures:
        print(f"  issue: {failure}", file=sys.stderr)
    return 1 if result.papers_failed else 0
