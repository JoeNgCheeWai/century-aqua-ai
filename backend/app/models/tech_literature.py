"""
The record of the TECH LITERATURE RESEARCH capability (Step 1 of 3: the storage layer).

One ``TechLiteratureVector`` is one piece of technical literature (a paper, a standard, a vendor post) as it is stored in Pinecone: where it came from, what it is about,
a short summary, and the embedding that lets it be found by meaning. It is a plain record: no behaviour. Storing and searching it is app/governance/tech_literature_store.py.
Nothing here fetches, summarises or embeds anything: that is the ingestion step, built separately.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional  # noqa: F401  (kept for the optional fields a later step may add)

DOMAINS = ("multi_agent_systems", "cyber_defense", "rag", "llm_orchestration", "ai_safety", "aquaculture_tech")


@dataclass
class TechLiteratureVector:
    id: str  # Pinecone vector ID
    source: str  # "arXiv", "OWASP", "Anthropic", etc.
    url: str
    title: str
    authors: list[str]
    published_date: str  # ISO format
    domain: str  # one of DOMAINS: "multi_agent_systems", "cyber_defense", "rag", "llm_orchestration", "ai_safety", "aquaculture_tech"
    relevance_tags: list[str]
    ingested_date: str  # ISO format
    summary: str  # Haiku-generated 200-word summary
    embedding: list[float]  # OpenAI embedding vector
