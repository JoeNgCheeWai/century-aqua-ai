"""
GET /api/admin/token-ledger: what the LLM calls used and cost, summed from AgentAuditLog.executionMeta. Read-only. INTERNAL_ADMIN_KEY (see api/admin/common.py).

NOT the donation TokenLedger. The cost figures come only from executionMeta (one row per executor or Council model call). The Prisma ``TokenLedger`` table is the
payout record for negative-design-space donations, a different thing: with include_payouts (default true) it comes back in its own ``payouts`` object and is never added into
``totals``. No contributor id, no query and no response is read or returned.

    days (1-90, default 30)                    or start_date / end_date (a date = a whole UTC day, or an ISO datetime)
    agent_id                                   one agent
    group_by                                   agent (default) | day | model | tier
    include_payouts                            default true

``cost_usd`` is the registry's flat price per API call (``cost_basis`` says so), not token pricing. Returns {period, cost_basis, totals, group_by, groups, payouts}.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from app.api.admin import common
from app.api.audit_logs import parse_bound
from app.api.security import require_admin_key
from app.governance import admin_store, db

router = APIRouter()

WHAT = "Token ledger"
GROUP_BY = tuple(admin_store.USAGE_GROUPS)
MAX_DAYS, DEFAULT_DAYS = 90, 30
COST_BASIS = "registry cost_per_query_usd per model call (not token pricing)"
PAYOUT_NOTE = "TokenLedger records donation token payouts, a different thing from LLM cost"


def _num(value: Any) -> int:
    return int(value or 0)


def _cache(row: dict[str, Any]) -> dict[str, Any]:
    """Prompt-cache figures. ``input_tokens`` is the TOTAL input, so hit_rate = reads / input. Rows from before caching simply add 0."""
    written, read, total = _num(row.get("cache_creation_input_tokens")), _num(row.get("cache_read_input_tokens")), _num(row["input_tokens"])
    return {"cache_creation_input_tokens": written, "cache_read_input_tokens": read, "cache_hit_rate": round(read / total, 4) if total > 0 else 0.0}


def _usage(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "runs": _num(row["runs"]), "api_calls": _num(row["api_calls"]), "input_tokens": _num(row["input_tokens"]), "output_tokens": _num(row["output_tokens"]),
        "thinking_tokens": _num(row["thinking_tokens"]), "cost_usd": round(float(row["cost_usd"] or 0), 4), **_cache(row),
    }


@router.get("/token-ledger")
async def token_ledger(
    days: int | None = Query(default=None, ge=1, le=MAX_DAYS),
    start_date: str | None = Query(default=None, max_length=40),
    end_date: str | None = Query(default=None, max_length=40),
    agent_id: str | None = Query(default=None, max_length=32),
    group_by: str = Query(default="agent", max_length=8),
    include_payouts: bool = Query(default=True),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    if group_by not in GROUP_BY:
        raise HTTPException(status_code=422, detail=f"group_by must be one of {list(GROUP_BY)}.")
    if agent_id is not None and not db.valid_agent_id(agent_id):
        raise HTTPException(status_code=422, detail="agent_id is not a valid agent id.")
    start = parse_bound(start_date, "start_date", end=False)
    end = parse_bound(end_date, "end_date", end=True)
    if days is not None and (start is not None or end is not None):
        raise HTTPException(status_code=422, detail="Give either days or start_date/end_date, not both.")
    now = common.now_utc()
    end = end or now
    start = start or end - timedelta(days=days or DEFAULT_DAYS)
    if start >= end:
        raise HTTPException(status_code=422, detail="start_date must be before end_date.")
    if end - start > timedelta(days=MAX_DAYS, seconds=1):
        raise HTTPException(status_code=422, detail=f"The period can be at most {MAX_DAYS} days.")
    common.require_database(WHAT)
    try:
        totals, groups, payouts = await admin_store.usage_summary(start=start, end=end, agent_id=agent_id, group_by=group_by, include_payouts=include_payouts)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    body: dict[str, Any] = {
        "period": {"start": admin_store.iso_utc(start), "end": admin_store.iso_utc(end), "days": round((end - start).total_seconds() / 86400, 2)},
        "cost_basis": COST_BASIS,
        "totals": {
            **_usage(totals), "rows_missing_cost": _num(totals["rows_missing_cost"]),
            "by_status": {"success": _num(totals["success"]), "failed": _num(totals["failed"]), "blocked_by_kill_switch": _num(totals["blocked"])},
        },
        "group_by": group_by,
        "groups": [{"key": row["k"], **_usage(row), "failed": _num(row["failed"]), "blocked": _num(row["blocked"])} for row in groups],
    }
    if include_payouts and payouts is not None:  # the flag is the contract: it does not depend on the store having skipped the read
        body["payouts"] = {"note": PAYOUT_NOTE, **payouts}
    return body
