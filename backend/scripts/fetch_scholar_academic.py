"""
Domain fetcher: peer-reviewed aquaculture, fish nutrition, breeding, environmental and policy research (reviews and meta-analyses first), for the registered domain
``scholar_academic`` (Fetcher Sprint 2). Read by the CSO (its literature search is limited to the domains fish_health and scholar_academic), the CAO and the Chief of Staff.

Searches PubMed (NCBI E-utilities) for each keyword below, skips papers already in the ``knowledge_base`` Pinecone namespace (by a deterministic id derived from DOI/PMID), and
chunks + embeds + upserts the rest, tagged ``domain: "scholar_academic"``, ``agent_access_list: ["cao", "cso", "cos"]`` and ``content_type: "scientific_paper"``. It is the same
pipeline as fetch_microbiology.py (_fetch_common.run_fetch_domain): a record is a PubMed ABSTRACT with its citation line, not the full paper. Only the TARGETS differ.

Run standalone (from backend/):
    venv\\Scripts\\python.exe scripts\\fetch_scholar_academic.py --limit 110

NOT in the 10-day or the twice-weekly schedule: scheduled_10day_fetch.py, sustainable_fetcher.py and coo_prioritizer.py each split their time across exactly the three older specs, and adding a
fourth changes that split and their tests. Adding it is a one-line change there, left as the owner's decision.

Rate limit: shared with the other fetchers via _fetch_common.RATE_LIMITER (3 NCBI requests/second with no NCBI_API_KEY).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fetch_common import DomainSpec, standalone_main  # noqa: E402

SCHOLAR_ACADEMIC = DomainSpec(
    name="scholar_academic",
    agent_access_list=("cao", "cso", "cos"),
    content_type="scientific_paper",
    domain="scholar_academic",
    keywords=(
        # [tiab] limits a term to the title and abstract: without it PubMed also matches papers that only mention aquaculture in passing (a first run on loose terms was 81% on-topic, this form 99%).
        "aquaculture[tiab] AND (systematic review[pt] OR meta-analysis[pt] OR review[pt])",
        "tilapia[tiab] AND (review[pt] OR meta-analysis[pt])",
        "aquaculture[tiab] AND (nutrition[tiab] OR feed[tiab]) AND (review[pt] OR meta-analysis[pt])",
        "aquaculture[tiab] AND (selective breeding[tiab] OR genetic improvement[tiab]) AND review[pt]",
        "integrated multi-trophic aquaculture[tiab]",
        "aquaculture[tiab] AND life cycle assessment[tiab]",
        "fish[tiab] AND immunology[tiab] AND aquaculture[tiab] AND review[pt]",
        "aquaculture[tiab] AND (governance[tiab] OR policy[tiab]) AND review[pt]",
        "aquaculture[tiab] AND climate change[tiab] AND review[pt]",
        "shrimp[tiab] AND aquaculture[tiab] AND review[pt]",
    ),
)

if __name__ == "__main__":
    raise SystemExit(standalone_main(SCHOLAR_ACADEMIC))
