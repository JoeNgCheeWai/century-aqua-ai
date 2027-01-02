"""
ARXIV ADAPTER: keywords -> arXiv papers, using arXiv's field syntax (``abs:word AND abs:word``): a whole question as one phrase matches nothing.

    ArxivAdapter(fetch=None, limit=4, max_terms=3)   ``fetch(query: str, limit: int) -> list[dict]`` is injected (the reference host passes governance.tech_literature_ingest.fetch_arxiv)
    .search(keywords, scope)                         -> list of paper dicts. ``scope`` is not used: arXiv is only asked for the domains that list it (sources.yaml, ``arxiv_domains``).
"""

from __future__ import annotations

from typing import Any, Callable

from engine.jit.source_adapters.pubmed_adapter import NotConfigured


class ArxivAdapter:
    name = "arxiv"

    def __init__(self, fetch: Callable[[str, int], list[dict[str, Any]]] | None = None, limit: int = 4, max_terms: int = 3) -> None:
        self.fetch, self.limit, self.max_terms = fetch, limit, max_terms

    def query(self, keywords: list[str]) -> str:
        return " AND ".join(f"abs:{k}" for k in keywords[: self.max_terms])

    def search(self, keywords: list[str], scope: str = "") -> list[dict[str, Any]]:
        if self.fetch is None:
            raise NotConfigured("ArxivAdapter has no fetch function")
        if not keywords:
            return []
        return list(self.fetch(self.query(keywords), self.limit))[: self.limit]
