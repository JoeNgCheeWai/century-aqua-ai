"""
Domain fetcher: fish microbiology, aquatic microbiome, aquaculture pathogens and vaccine efficacy, for the CSO
(Chief Science Officer). Part of the 10-Day Scheduled Fetcher (see scheduled_10day_fetch.py).

Searches PubMed (NCBI E-utilities) for each keyword below, skips papers already in the ``knowledge_base``
Pinecone namespace (by a deterministic id derived from DOI/PMID), and chunks + embeds + upserts the rest,
tagged ``agent_access_list: ["cso"]`` and ``content_type: "scientific_paper"``. No change to
knowledge_retriever.py or any agent endpoint is needed: the CSO already searches this namespace with that
filter (app/rag/knowledge_retriever.retrieve_knowledge), so a chunk becomes answerable the moment it lands.

Run standalone (from backend/):
    venv\\Scripts\\python.exe scripts\\fetch_microbiology.py              # up to 10 new papers
    venv\\Scripts\\python.exe scripts\\fetch_microbiology.py --limit 5

Or import run_fetch_domain(MICROBIOLOGY, ...) from an orchestrator (scheduled_10day_fetch.py does this,
with a shared time budget across all three domains).


DOMAIN KEY (Sprint 2): the ``domain`` tag is now a key of app/orchestration/domain_registry.py (fish_health), not the private label it carried before (fish_microbiology), so a paper this script
ingests is counted, attributed and visible next to the web fetcher's pages. A test pins that every manual fetcher's domain is a registered key.

Rate limit: shared with the other two fetchers via _fetch_common.RATE_LIMITER (3 NCBI requests/second with no
NCBI_API_KEY; set one in backend/.env to raise this to 10/second).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fetch_common import DomainSpec, standalone_main  # noqa: E402

MICROBIOLOGY = DomainSpec(
    name="microbiology",
    agent_access_list=("cso",),
    content_type="scientific_paper",
    domain="fish_health",
    keywords=(
        "fish microbiology",
        "aquatic microbiome",
        "aquaculture pathogen",
        "tilapia disease",
        "fish vaccine efficacy",
    ),
)

if __name__ == "__main__":
    raise SystemExit(standalone_main(MICROBIOLOGY))
