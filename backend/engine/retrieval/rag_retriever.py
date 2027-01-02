"""
RAG RETRIEVER: confidence scoring and the retrieval call, with the vector store injected.

    confidence_score(chunks, sources=None, top_n=3) -> float   the MEAN of the ``top_n`` best similarity scores, 0.0 to 1.0; nothing retrieved is 0.0. Missing, non-numeric or non-finite
                                                                scores are ignored and one outside 0..1 is clamped. Pure; never raises.
    RAGRetriever(namespace_config, search=None)
        .namespace                    the vector-store namespace, from the domain's rag/namespace_config.yaml
        .retrieve(agent, query, top_k=3) -> list[{"text", "metadata", "score"}]   ``search(namespace, agent, query, top_k)`` does the embedding and the query; [] on any failure or a blank query
        .confidence(chunks) -> float

confidence_score is the same rule as app/rag/knowledge_retriever.confidence_score (a test pins that they agree). The Pinecone and OpenAI calls stay in the host (app/rag/): a portable host passes its own ``search``.
DEPENDENCIES: the standard library; engine.plugin when given a path.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable, Mapping

CONFIDENCE_TOP_N = 3


def _read(item: Any, key: str, default: Any = None) -> Any:
    return item.get(key, default) if isinstance(item, Mapping) else getattr(item, key, default)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def confidence_score(chunks: Any, sources: Any = None, top_n: int = CONFIDENCE_TOP_N) -> float:
    try:
        scores: list[float] = []
        for item in [*(chunks if isinstance(chunks, (list, tuple)) else []), *(sources if isinstance(sources, (list, tuple)) else [])]:
            value = _number(_read(item, "score", None))
            if value is not None:
                scores.append(min(1.0, max(0.0, value)))
        best = sorted(scores, reverse=True)[: max(1, int(top_n))]
        return round(sum(best) / len(best), 6) if best else 0.0
    except Exception:
        return 0.0


class RAGRetriever:
    def __init__(self, namespace_config: Mapping[str, Any] | str | Path, search: Callable[[str, str, str, int], list[dict[str, Any]]] | None = None) -> None:
        if isinstance(namespace_config, (str, Path)):
            from engine.plugin import load_yaml

            namespace_config = load_yaml(Path(namespace_config))
        self.config = namespace_config
        self.namespace: str = str(namespace_config["namespace"])
        self._search = search

    def retrieve(self, agent: str, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        if self._search is None or not isinstance(query, str) or not query.strip() or not isinstance(agent, str) or not agent.strip():
            return []
        try:
            return list(self._search(self.namespace, agent.strip().lower(), query.strip(), max(1, min(int(top_k), 10))))
        except Exception:
            return []

    def confidence(self, chunks: Any, sources: Any = None) -> float:
        return confidence_score(chunks, sources)
