"""
Domain fetcher: aquaculture operations, wastewater treatment, RAS hydrology and water-quality compliance, for
the COO (Chief Operating Officer). Part of the 10-Day Scheduled Fetcher (see scheduled_10day_fetch.py).

Searches PubMed (NCBI E-utilities) for each keyword below, skips papers already in the ``knowledge_base``
Pinecone namespace (by a deterministic id derived from DOI/PMID), and chunks + embeds + upserts the rest,
tagged ``agent_access_list: ["coo"]`` and ``content_type: "technical_paper"``. No change to
knowledge_retriever.py or any agent endpoint is needed: the COO already searches this namespace with that
filter (app/rag/knowledge_retriever.retrieve_knowledge), so a chunk becomes answerable the moment it lands.

Run standalone (from backend/):
    venv\\Scripts\\python.exe scripts\\fetch_operations_hydrology.py              # up to 10 new papers
    venv\\Scripts\\python.exe scripts\\fetch_operations_hydrology.py --limit 5

Or import run_fetch_domain(OPERATIONS_HYDROLOGY, ...) from an orchestrator (scheduled_10day_fetch.py does
this, with a shared time budget across all three domains).

NOTE on "SFA aquaculture compliance": Singapore Food Agency material is mostly published as web pages and PDF
guidance documents, not PubMed-indexed papers, so this keyword is searched on PubMed too (it still surfaces
academic literature that cites SFA standards) rather than through a separate scraper, to keep this script to
the one trusted API all three fetchers share and to respect the "PubMed API / FAO / academic journals" source
list without adding a second, unvetted web-scraping path.


DOMAIN KEY (Sprint 2): the ``domain`` tag is now a key of app/orchestration/domain_registry.py (aquaculture_technology), not the private label it carried before (aquaculture_operations), so a paper this script
ingests is counted, attributed and visible next to the web fetcher's pages. A test pins that every manual fetcher's domain is a registered key.

Rate limit: shared with the other two fetchers via _fetch_common.RATE_LIMITER (3 NCBI requests/second with no
NCBI_API_KEY; set one in backend/.env to raise this to 10/second).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fetch_common import DomainSpec, standalone_main  # noqa: E402

OPERATIONS_HYDROLOGY = DomainSpec(
    name="operations_hydrology",
    agent_access_list=("coo",),
    content_type="technical_paper",
    domain="aquaculture_technology",
    keywords=(
        "aquaculture wastewater treatment",
        "recirculating aquaculture system hydrology",
        "water quality management fish farm",
        "SFA aquaculture compliance",
    ),
)

if __name__ == "__main__":
    raise SystemExit(standalone_main(OPERATIONS_HYDROLOGY))
