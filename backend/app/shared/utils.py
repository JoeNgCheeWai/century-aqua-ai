"""
SHARED UTILITIES: small, pure helpers that the memory, orchestration and learning layers each used to carry their own copy of.

This package imports NOTHING from the rest of ``app`` (standard library only), so any layer may import it without creating an import cycle.

    naive_utc(moment)   a datetime or ISO text as a naive-UTC datetime (how Prisma's TIMESTAMP(3) columns come back), or None
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def naive_utc(moment: Any) -> datetime | None:
    """
    A datetime or ISO text (a trailing ``Z`` is read as UTC) as a NAIVE UTC datetime, which is how the database stores and returns times. NEVER RAISES.
      * a datetime with a zone is converted to UTC and the zone is dropped
      * a datetime with no zone is taken to be UTC already and is returned unchanged
      * text that is not an ISO date, and anything that is neither text nor a datetime (None, a number, a ``date``): None
    (``app.governance.db.naive_utc`` is a separate function with the same name: it prepares SQL parameters. This one is for reading values back.)
    """
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment
