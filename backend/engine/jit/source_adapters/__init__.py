"""Source adapters: one small class per external source. An adapter has ``name`` and ``search(keywords, scope) -> list[paper dict]`` and nothing else, so a new source is one file."""

from __future__ import annotations

from typing import Any, Protocol


class SourceAdapter(Protocol):
    """What the JIT core needs from a source. A paper is a dict with at least ``title`` and ``url``; ``abstract``, ``source``, ``published_date`` are used when present."""

    name: str

    def search(self, keywords: list[str], scope: str) -> list[dict[str, Any]]: ...
