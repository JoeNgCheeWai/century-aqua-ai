"""
DEEPAQUA STUDIO, shared pieces (Track 2A): the switches, ids and prompt-data helpers.

WHAT STUDIO IS. A multi-pass document generator: a boardroom report goes in, a branded Word and PDF report comes out. outline (1 Sonnet call) -> chapters (1 Sonnet call each) -> assets (local: matplotlib and
pandas) -> assembly (local: python-docx and reportlab). It is a WRITER, not a decider: it adds no approval step of its own. It reads only a boardroom report that already passed the boardroom's own gate (api/studio.py).

SWITCHES, all read on every call so a dashboard change takes effect at once:
  ENABLE_DEEPAQUA_STUDIO         on/true/1/yes turns the endpoints on. Default OFF: they answer 503 and nothing else in this package runs.
  STUDIO_MAX_COST                dollars one report may be ESTIMATED to cost before it is refused (HTTP 402), and the ceiling the run itself stops at. Default 5.00; a bad value is the default.
  STUDIO_DEFAULT_REPORT_TYPE     the type used when a request names none. Default strategic_brief; a value that is not a report type is the default.
  STUDIO_REPORTS_DIR             where reports are written. Default: a folder under the system temp directory (the container's /app is not writable by its user).

HONEST LIMITS. (1) Report files and the job registry live on the instance's own disk and memory; a Render restart or redeploy loses them. (2) Every model call is metered in the orchestration ledger, but the dollar
figures are ESTIMATES from the ledger's PRICING table, not an invoice. (3) Nothing here checks a chapter's facts: the prompts forbid invented figures and code checks the charts' numbers against the source, nothing more.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENABLE_ENV = "ENABLE_DEEPAQUA_STUDIO"
MAX_COST_ENV, DEFAULT_MAX_COST_USD = "STUDIO_MAX_COST", 5.0
DEFAULT_TYPE_ENV = "STUDIO_DEFAULT_REPORT_TYPE"
REPORTS_DIR_ENV = "STUDIO_REPORTS_DIR"
REPORT_TYPES = ("investment", "feasibility", "market_analysis", "strategic_brief")
DEFAULT_REPORT_TYPE = "strategic_brief"
_ON = ("on", "true", "1", "yes")
AUTHOR = "Century Aqua AI \u00b7 DeepAqua Studio"
MAX_SOURCE_CHARS = 24000  # the boardroom report handed to every call; a longer one is cut (and the report says so)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def studio_enabled() -> bool:
    """True only when ENABLE_DEEPAQUA_STUDIO is on/true/1/yes. Anything else, unset included, is OFF."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in _ON


def max_cost_usd() -> float:
    """STUDIO_MAX_COST in dollars (default 5.00). Unset, not a number, not finite or not above zero is the default: a typo never lifts the limit."""
    try:
        value = float(os.getenv(MAX_COST_ENV, "").strip())
    except ValueError:
        return DEFAULT_MAX_COST_USD
    return value if math.isfinite(value) and value > 0 else DEFAULT_MAX_COST_USD


def default_report_type() -> str:
    value = os.getenv(DEFAULT_TYPE_ENV, "").strip().lower()
    return value if value in REPORT_TYPES else DEFAULT_REPORT_TYPE


def reports_root() -> Path:
    """The folder reports are written under: STUDIO_REPORTS_DIR, else <system temp>/deepaqua_studio/reports. Not created here."""
    configured = os.getenv(REPORTS_DIR_ENV, "").strip()
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "deepaqua_studio" / "reports"


def new_report_id() -> str:
    return str(uuid.uuid4())


def valid_report_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID.match(value))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean(text: Any) -> str:
    """Text that goes into a prompt as DATA: it cannot close the <<<...>>> fence around it."""
    return str(text or "").replace("<<<", "< < <").replace(">>>", "> > >")


def fence(label: str, text: Any) -> str:
    return f"<<<{label}\n{clean(text)}\n{label}>>>"


def digest(text: Any) -> str | None:
    """A short fingerprint of a text, so an audit row can say WHICH question without storing it."""
    value = text if isinstance(text, str) else ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] if value else None


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)
