"""
EXECUTIVE MEMORY: long-term strategic notes an agent saves for later, with a probation step before a note is trusted.

    ExecutiveMemory(max_notes=500, min_insight_chars=20)
        .save(role, title, insight, user_id=None) -> {"status": "active" | "probation" | "refused", "reason": str, "id": str | None}
        .search(text, role=None, user_id=None, limit=3) -> list[dict]       active notes only, best word-overlap first; a user sees their own notes and the shared pool, never another user's
        .approve(note_id) / .archive(note_id) -> bool                       probation -> active; any -> archived (soft delete: nothing is ever deleted)

RULES (the same shape as the reference host's controller, app/memory/controller.py): a too-short note is refused; a near-duplicate (word overlap over 0.8) is refused; a note from a user goes on probation
until a person approves it. In memory and per process; the durable store is the host's (Postgres plus a vector namespace). LIMIT: search ranks by word overlap, not meaning: a real host injects embeddings.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import hashlib
import re
import threading
from typing import Any

_WORD = re.compile(r"[a-z0-9]{3,}")


def _tokens(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


class ExecutiveMemory:
    def __init__(self, max_notes: int = 500, min_insight_chars: int = 20) -> None:
        self.max_notes, self.min_insight_chars = max_notes, min_insight_chars
        self._lock = threading.Lock()
        self._notes: dict[str, dict[str, Any]] = {}

    def save(self, role: str, title: str, insight: str, user_id: str | None = None) -> dict[str, Any]:
        if not all(isinstance(x, str) for x in (role, title, insight)) or not role.strip():
            return {"status": "refused", "reason": "role, title and insight must be text", "id": None}
        if len(insight.strip()) < self.min_insight_chars:
            return {"status": "refused", "reason": "low_salience", "id": None}
        tokens = _tokens(title + " " + insight)
        with self._lock:
            if len(self._notes) >= self.max_notes:
                return {"status": "refused", "reason": "memory_full", "id": None}
            for note in self._notes.values():
                if note["role"] == role and note["status"] != "archived" and _overlap(tokens, note["tokens"]) > 0.8:
                    return {"status": "refused", "reason": "near_duplicate", "id": None}
            note_id = hashlib.sha256(f"{role}|{title}|{insight}|{user_id}".encode("utf-8")).hexdigest()[:16]
            status = "probation" if user_id else "active"
            self._notes[note_id] = {"id": note_id, "role": role, "title": title, "insight": insight, "user_id": user_id, "status": status, "tokens": tokens}
            return {"status": status, "reason": "saved", "id": note_id}

    def search(self, text: str, role: str | None = None, user_id: str | None = None, limit: int = 3) -> list[dict[str, Any]]:
        query = _tokens(text or "")
        with self._lock:
            visible = [n for n in self._notes.values() if n["status"] == "active" and (role is None or n["role"] == role) and n["user_id"] in (None, user_id)]
            ranked = sorted(((_overlap(query, n["tokens"]), n) for n in visible), key=lambda p: -p[0])
        return [{k: v for k, v in n.items() if k != "tokens"} | {"score": round(s, 4)} for s, n in ranked if s > 0][: max(1, limit)]

    def _set(self, note_id: str, status: str, only_from: str | None = None) -> bool:
        with self._lock:
            note = self._notes.get(note_id)
            if note is None or (only_from is not None and note["status"] != only_from):
                return False
            note["status"] = status
            return True

    def approve(self, note_id: str) -> bool:
        return self._set(note_id, "active", only_from="probation")

    def archive(self, note_id: str) -> bool:
        return self._set(note_id, "archived")
