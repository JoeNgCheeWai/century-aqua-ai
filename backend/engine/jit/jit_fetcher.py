"""
GENERIC JIT FETCHER CORE: turn a question into searchable keywords, relax them step by step, scope the search to a domain, and collect candidates from pluggable source adapters.

    extract_keywords(question)            -> list[str]   searchable words, in order, no stop words, at most MAX_TERMS
    relaxations(keywords)                 -> list[list[str]]   keyword sets to try, strictest first
    JITFetcher(sources)                   sources = the domain's jit/sources.yaml (a dict, or a path to it)
        .scope(domain)                    -> str         the source clause that keeps a search inside the domain
        .uses(source, domain)             -> bool        whether a source is searched for a domain
        .queries(question, domain)        -> list[str]   every query string, strictest first (keywords ANDed, then the scope)
        .search(question, domain, adapters) -> (candidates, trace)   adapters: {source name: SourceAdapter}

DEPENDS ON THE DOMAIN PLUGIN FOR: the scope clauses, the domains that also use a second source, and the list of sources (all in jit/sources.yaml). Nothing here names a field of study.
The relevance filter (a model scores each paper), the budget, the cache and the audit row are not here: they are the host application's (for the reference host, app/orchestration/jit_fetcher.py).
DEPENDENCIES: the standard library; engine.plugin only when given a path.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

STOPWORDS = frozenset(
    "a an the and or not but nor so if then than also very just only any all some such each both either what which who whom whose how why when where while is are was were be been being am do does did "
    "doing done can could should would will shall may might must have has had having for of in on at to from with without within by about into onto over under between among as that this these "
    "those it its their there here they them we our us you your i me my he she his her tell show give need want know find get best good better recent latest new current study studies paper papers "
    "research literature evidence please dose doses dosage dosing way ways thing things etc via per vs versus".split())
MAX_TERMS, MIN_TERMS, MAX_ATTEMPTS = 5, 2, 4  # keywords kept; fewest an attempt may use; searches one question may make (5, 4, 3, then 2 keywords)
_WORD = re.compile(r"[a-z0-9][a-z0-9-]*[a-z0-9]|[a-z0-9]")  # letters, digits and hyphens only: nothing in a question can add a field tag or an operator to a search


def extract_keywords(question: str) -> list[str]:
    """The question's searchable words in order: lower case, no stop words, no repeats, at most MAX_TERMS."""
    found: list[str] = []
    for word in _WORD.findall(question.lower()):
        if len(word) >= 2 and word not in STOPWORDS and word not in found:
            found.append(word)
    return found[:MAX_TERMS]


def relaxations(keywords: list[str]) -> list[list[str]]:
    """The keyword sets to try, strictest first: all of them, then dropping the LAST keyword one at a time down to MIN_TERMS (at most MAX_ATTEMPTS sets)."""
    if len(keywords) <= MIN_TERMS:
        return [keywords] if keywords else []
    return [keywords[:n] for n in range(len(keywords), MIN_TERMS - 1, -1)][:MAX_ATTEMPTS]


class JITFetcher:
    """The domain-configured part of a just-in-time literature search. ``sources`` is the parsed jit/sources.yaml (or its path)."""

    def __init__(self, sources: Mapping[str, Any] | str | Path) -> None:
        if isinstance(sources, (str, Path)):
            from engine.plugin import load_yaml

            sources = load_yaml(Path(sources))
        self.config: Mapping[str, Any] = sources
        self.sources: list[str] = [str(s) for s in (sources.get("sources") or [])]
        self._primary = self.sources[0] if self.sources else ""
        self._blocks: dict[str, Mapping[str, Any]] = {name: (sources.get(name) or {}) for name in self.sources}
        # a source after the first is searched only for the domains listed under "<source>_domains"
        self._extra_domains: dict[str, set[str]] = {name: set(sources.get(f"{name}_domains") or []) for name in self.sources[1:]}

    def scope(self, domain: str, source: str | None = None) -> str:
        """The clause that keeps a search of ``source`` (default: the first source) inside the domain; the source's default scope when the domain has none of its own."""
        block = self._blocks.get(source or self._primary) or {}
        return str((block.get("domain_scope") or {}).get(domain, block.get("default_scope", "")))

    def uses(self, source: str, domain: str) -> bool:
        """True when ``source`` is searched for ``domain``: the first source always is; every other only for the domains listed under ``<source>_domains``."""
        return source == self._primary or domain in self._extra_domains.get(source, set())

    def queries(self, question: str, domain: str) -> list[str]:
        """Every query of the primary source for a question, strictest first: the keywords ANDed, then the domain scope. [] when the question has no searchable keyword."""
        scope = self.scope(domain)
        return [" AND ".join(terms) + (f" AND {scope}" if scope else "") for terms in relaxations(extract_keywords(question))]

    def search(self, question: str, domain: str, adapters: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """(candidates, trace). Each adapter is asked in the order of ``sources`` when ``uses`` says so. An adapter that raises is recorded in the trace and skipped, so one source's outage does not lose the other's papers."""
        keywords = extract_keywords(question)
        trace: dict[str, Any] = {"keywords": keywords}
        papers: list[dict[str, Any]] = []
        if not keywords:
            return papers, trace
        for name in self.sources:
            adapter = adapters.get(name)
            if adapter is None or not self.uses(name, domain):
                continue
            try:
                found = list(adapter.search(keywords, self.scope(domain, name)))
                trace[name] = {"found": len(found)}
                papers.extend(found)
            except Exception as exc:  # only the TYPE: the message can carry a URL or a key
                trace[name] = {"error": type(exc).__name__}
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for paper in papers:
            key = str(paper.get("url") or paper.get("title") or "").strip().lower()
            if key and key not in seen:
                seen.add(key)
                unique.append(paper)
        return unique, trace

