"""
PUBMED ADAPTER: keywords -> PubMed papers. The keywords are ANDed and scoped with the domain's clause, strictest first, relaxing one keyword at a time until a query gives papers.

    PubMedAdapter(fetch=None, limit=10)   ``fetch(term: str, limit: int) -> list[dict]`` does the network call; it is injected so tests and other hosts need no PubMed access.
    .search(keywords, scope)              -> list of paper dicts (title, abstract, url, source="PubMed", published_date)

The reference host passes its own ``fetch`` (app/orchestration/jit_fetcher, which reuses scripts/_fetch_common). Without one, search() raises NotConfigured rather than pretending to have searched.
DEPENDENCIES: engine.jit.jit_fetcher (keywords, relaxation). No network code of its own.
"""

from __future__ import annotations

from typing import Any, Callable

from engine.jit.jit_fetcher import relaxations


class NotConfigured(RuntimeError):
    """The adapter has no fetch function: nothing was searched."""


class PubMedAdapter:
    name = "pubmed"

    def __init__(self, fetch: Callable[[str, int], list[dict[str, Any]]] | None = None, limit: int = 10) -> None:
        self.fetch, self.limit = fetch, limit

    def term(self, keywords: list[str], scope: str) -> str:
        return " AND ".join(keywords) + (f" AND {scope}" if scope else "")

    def search(self, keywords: list[str], scope: str) -> list[dict[str, Any]]:
        if self.fetch is None:
            raise NotConfigured("PubMedAdapter has no fetch function")
        for terms in relaxations(keywords):
            papers = self.fetch(self.term(terms, scope), self.limit)
            if papers:
                return papers[: self.limit]
        return []
