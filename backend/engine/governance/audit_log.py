"""
AUDIT LOG INTERFACE: one append-only record per decision the system makes (a screen that blocked, a tool that ran, a fetch that was paid for).

    AuditLog(sink=None)
        .record(actor, action, target="", details=None) -> dict    never raises; a failing sink is counted in ``sink_errors``, and the entry is still kept in memory
        .entries(action=None) -> list[dict]                        what this process has recorded (newest last)
    sink: any callable ``sink(entry: dict) -> None``. The reference host (app/) writes the ``AdminAuditLog`` table (agents/exec_tools._jit_audit); a host with no database passes none.

The entry holds metadata only. Callers must not put a user's text in ``details``: pass a hash or a length (audit_hash below).
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timezone
from typing import Any, Callable

MAX_ENTRIES = 1000


def audit_hash(text: Any) -> str:
    """A short SHA-256 of a text: what the audit trail keeps INSTEAD of the text."""
    return hashlib.sha256((text if isinstance(text, str) else "").encode("utf-8")).hexdigest()[:16]


class AuditLog:
    def __init__(self, sink: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._sink, self._lock = sink, threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self.sink_errors = 0

    def record(self, actor: str, action: str, target: str = "", details: dict[str, Any] | None = None) -> dict[str, Any]:
        entry = {"at": datetime.now(timezone.utc).isoformat(), "actor": str(actor)[:60], "action": str(action)[:60], "target": str(target)[:60], "details": dict(details or {})}
        with self._lock:
            self._entries.append(entry)
            del self._entries[:-MAX_ENTRIES]
        if self._sink is not None:
            try:
                self._sink(entry)
            except Exception:
                self.sink_errors += 1
        return entry

    def entries(self, action: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._entries if action is None or e["action"] == action]
