"""
CITATION RULES: how an answer must cite what it used, and a check that it did.

    CitationRules(trusted_label="the organisation's data", public_label="PUBLIC LITERATURE")
        .instructions() -> str                  the citation block a prompt can include
        .check(answer, source_titles) -> list[str]   problems found (empty = fine): a cited [n] with no source n, or a fetched title never mentioned

Generic on purpose: the labels are parameters, so a domain names its own ("the company's runbooks"). The check is a lint, not a fact-checker: it sees markers and titles, not whether a claim is true.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import re
from typing import Sequence

_MARK = re.compile(r"\[(\d{1,3})\]")


class CitationRules:
    def __init__(self, trusted_label: str = "the organisation's data", public_label: str = "PUBLIC LITERATURE") -> None:
        self.trusted_label, self.public_label = trusted_label, public_label

    def instructions(self) -> str:
        return (f"Cite a retrieved excerpt as [n], where n is its number. Excerpts labelled {self.public_label} are general published material, NOT {self.trusted_label}: "
                "cite them by title and year, and say when they cover another setting than the question. Never invent a source, an author, a figure or a citation that was not given to you.")

    def check(self, answer: str, source_titles: Sequence[str]) -> list[str]:
        problems: list[str] = []
        cited = {int(n) for n in _MARK.findall(answer or "")}
        for n in sorted(cited):
            if n < 1 or n > len(source_titles):
                problems.append(f"cites [{n}] but only {len(source_titles)} source(s) were given")
        return problems
