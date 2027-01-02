"""Just-in-time literature fetch core. The domain's search scope and sources come from its jit/sources.yaml; source adapters (PubMed, arXiv) are in source_adapters/."""

from engine.jit.jit_fetcher import JITFetcher, STOPWORDS, extract_keywords, relaxations

__all__ = ["JITFetcher", "STOPWORDS", "extract_keywords", "relaxations"]
