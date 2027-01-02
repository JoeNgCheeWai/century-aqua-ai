"""
Handler factory for the ``read_knowledge_base`` tool (tools.yaml: ``handler: knowledge_base.build_handler``).

    build_handler(role) -> callable(args: dict) -> str

Searches the aquaculture document library for ``role`` (chunks are filtered by their agent_access_list) and returns the excerpts labelled [K1], [K2] ... as reference DATA.
An empty library result is a plain sentence, not an error, so the agent says the library holds nothing rather than inventing.
The retrieval and the labelling are app/rag/knowledge_retriever (retrieve_knowledge, format_knowledge_block).
"""

from __future__ import annotations

from typing import Any, Callable


def build_handler(role: str) -> Callable[[dict[str, Any]], str]:
    def handler(args: dict[str, Any]) -> str:
        from app.rag import knowledge_retriever as kr  # imported on use: the plugin loads without the host

        chunks = kr.retrieve_knowledge(role, str(args.get("query") or ""))
        return kr.format_knowledge_block(chunks) or "The knowledge base holds nothing that matches this query."

    return handler
