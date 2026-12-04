"""
Shared pieces of the four Mission Control admin READ endpoints (backend/docs/mission_control_apis_design.md):

    GET /api/admin/escalations    GET /api/admin/token-ledger    GET /api/admin/audit    GET /api/admin/agents/status

All four are gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key, require_admin_key), checked BEFORE any parameter is looked at. They only read, so
unlike the kill switch they need no X-Admin-Id. A database problem is a 503, never an empty answer: an empty list would tell the CEO that nothing needs them.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from fastapi import HTTPException

from app.governance import db

logger = logging.getLogger(__name__)

MISSING_SCHEMA_CODES = ("42703", "42P01")  # Postgres: undefined column, undefined table (a migration has not been applied)
RISK_LEVELS = ("low", "medium", "high", "critical")
ACTION_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
TARGET_ID = re.compile(r"^[A-Za-z0-9_.:@+\-]{1,100}$")


def now_utc() -> datetime:
    """Now as the naive UTC datetime the database compares against."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def require_database(what: str) -> None:
    if not db.is_configured():
        raise HTTPException(status_code=503, detail=f"{what} unavailable: the governance database is not configured.")


def unavailable(what: str, exc: BaseException) -> HTTPException:
    """The 503 for a read that failed. Never carries the driver's text (it could hold a connection string); a missing table or column says so."""
    first = exc.args[0] if exc.args else None
    code = first.get("C") if isinstance(first, dict) else None
    logger.error("admin %s: could not read (%s%s)", what, type(exc).__name__, f" {code}" if code else "")
    if code in MISSING_SCHEMA_CODES:
        return HTTPException(
            status_code=503,
            detail=f"{what} unavailable: a table or column it reads does not exist on this database (a migration has not been applied). "
                   "This does not mean there is nothing to report.")
    return HTTPException(status_code=503, detail=f"{what} unavailable: could not read the database.")


def check_text(value: str | None, pattern: re.Pattern[str], name: str) -> str | None:
    """A filter value that must match ``pattern`` (else 422), or None when it was not given."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if not pattern.match(text):
        raise HTTPException(status_code=422, detail=f"{name} is not valid.")
    return text
