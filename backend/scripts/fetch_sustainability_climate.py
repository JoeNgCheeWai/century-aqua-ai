"""
Domain fetcher: aquaculture sustainability, climate impact, ESG and ASEAN trade geopolitics, for the Chief of
Staff and the CAO (synthesis and strategy). Part of the 10-Day Scheduled Fetcher (see scheduled_10day_fetch.py).

Searches PubMed (NCBI E-utilities) for each keyword below, skips papers already in the ``knowledge_base``
Pinecone namespace (by a deterministic id derived from DOI/PMID), and chunks + embeds + upserts the rest,
tagged ``agent_access_list: ["cos", "cao"]`` and ``content_type: "policy_paper"``. No change to
knowledge_retriever.py or any agent endpoint is needed: the CoS and the CAO already search this namespace with
that filter (app/rag/knowledge_retriever.retrieve_knowledge / retrieve_cross_domain), so a chunk becomes
answerable the moment it lands.

Run standalone (from backend/):
    venv\\Scripts\\python.exe scripts\\fetch_sustainability_climate.py              # up to 10 new papers
    venv\\Scripts\\python.exe scripts\\fetch_sustainability_climate.py --limit 5

Or import run_fetch_domain(SUSTAINABILITY_CLIMATE, ...) from an orchestrator (scheduled_10day_fetch.py does
this, with a shared time budget across all three domains).

NOTE on "FAO / World Bank / IPCC aquaculture reports": those bodies publish as web and PDF reports, not
PubMed-indexed journal articles. This script searches PubMed for the SAME topics (environmental sustainability,
climate impact, ESG, ASEAN trade and geopolitics in aquaculture), which does return the peer-reviewed
literature that cites and analyses those reports, keeping all three fetchers on the one trusted, rate-limited
API rather than adding bespoke scrapers for each institution (a separate, larger change if ever needed).


DOMAIN KEY (Sprint 2): the ``domain`` tag is now a key of app/orchestration/domain_registry.py (climate_change), not the private label it carried before (sustainability_climate), so a paper this script
ingests is counted, attributed and visible next to the web fetcher's pages. A test pins that every manual fetcher's domain is a registered key and that no two share one.
THE MAPPING IS LOSSY: this spec holds one domain for four keywords. climate_change fits two of them (climate impact, environmental sustainability); ESG and ASEAN trade geopolitics would fit
aqua_economics and geopolitics, but one DomainSpec carries one tag and the COO prioritizer and sustainable_fetcher key their time plans by it, so splitting it is a larger change.

Rate limit: shared with the other two fetchers via _fetch_common.RATE_LIMITER (3 NCBI requests/second with no
NCBI_API_KEY; set one in backend/.env to raise this to 10/second).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fetch_common import DomainSpec, standalone_main  # noqa: E402

SUSTAINABILITY_CLIMATE = DomainSpec(
    name="sustainability_climate",
    agent_access_list=("cos", "cao"),
    content_type="policy_paper",
    domain="climate_change",
    keywords=(
        "aquaculture environmental sustainability",
        "climate change impact aquaculture",
        "ESG aquaculture",
        "ASEAN aquaculture trade geopolitics",
    ),
)

if __name__ == "__main__":
    raise SystemExit(standalone_main(SUSTAINABILITY_CLIMATE))
