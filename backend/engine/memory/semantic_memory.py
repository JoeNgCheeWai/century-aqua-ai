"""
SEMANTIC MEMORY: the RAG / vector-store interface of a domain. It reads the domain's rag/namespace_config.yaml and delegates the search to an injected function.

    SemanticMemory(namespace_config, search=None)        namespace_config = the parsed YAML (dict) or its path
        .namespace -> str
        .embedding_model -> str | None
        .query(agent, text, top_k=3) -> list[{"text", "metadata", "score"}]
        .confidence(chunks) -> float                      the mean of the 3 best scores (engine.retrieval.confidence_score)

DEPENDENCIES: engine.retrieval. The vector store itself (Pinecone, embeddings) is the host's: pass ``search(namespace, agent, query, top_k)``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from engine.retrieval.rag_retriever import RAGRetriever


class SemanticMemory:
    def __init__(self, namespace_config: Mapping[str, Any] | str | Path, search: Callable[[str, str, str, int], list[dict[str, Any]]] | None = None) -> None:
        self._retriever = RAGRetriever(namespace_config, search)
        self.namespace = self._retriever.namespace
        self.embedding_model: str | None = self._retriever.config.get("embedding_model")

    def query(self, agent: str, text: str, top_k: int = 3) -> list[dict[str, Any]]:
        return self._retriever.retrieve(agent, text, top_k)

    def confidence(self, chunks: Any, sources: Any = None) -> float:
        return self._retriever.confidence(chunks, sources)
