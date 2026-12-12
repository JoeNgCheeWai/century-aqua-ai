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
    domain="sustainability_climate",
    keywords=(
        "aquaculture environmental sustainability",
        "climate change impact aquaculture",
        "ESG aquaculture",
        "ASEAN aquaculture trade geopolitics",
    ),
)

if __name__ == "__main__":
    raise SystemExit(standalone_main(SUSTAINABILITY_CLIMATE))
