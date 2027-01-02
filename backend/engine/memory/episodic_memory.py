"""
EPISODIC MEMORY: the conversation history of one user, bounded.

    EpisodicMemory(max_turns=20, max_chars=4000)
        .add(user_id, role, content)        role is "user" or "assistant"; content is cut to max_chars
        .history(user_id) -> list[dict]     the last max_turns turns, oldest first, as [{"role", "content"}] (the shape a chat model takes)
        .clear(user_id)

One user's history is never visible to another: every call takes the user id and there is no way to list across users. In memory and per process (a restart forgets).
The reference host's durable episodic store is app/agents/memory_tools (Postgres plus a vector namespace); this is the portable interface.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any


class EpisodicMemory:
    def __init__(self, max_turns: int = 20, max_chars: int = 4000) -> None:
        self.max_turns, self.max_chars = max(1, int(max_turns)), max(1, int(max_chars))
        self._lock = threading.Lock()
        self._turns: dict[str, deque[dict[str, str]]] = {}

    def add(self, user_id: str, role: str, content: str) -> None:
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise ValueError("role must be 'user' or 'assistant' and content a string")
        with self._lock:
            self._turns.setdefault(str(user_id), deque(maxlen=self.max_turns)).append({"role": role, "content": content[: self.max_chars]})

    def history(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self._turns.get(str(user_id), ())]

    def clear(self, user_id: str) -> None:
        with self._lock:
            self._turns.pop(str(user_id), None)
