"""
GET /api/admin/agents/status: the kill switch and each agent's health. Read-only. INTERNAL_ADMIN_KEY (see api/admin/common.py).

    include_public (default true)   also list the customer-facing agent (dr_aqua)
    window_hours (1-168, default 24)  the window for the run counts

One entry per registered agent: its registry facts (tier, model tier, flat price, output cap), whether its key is configured (a boolean: the key is never shown),
``state`` running | killed (with who and when), the reset epoch and violation count, the last activity, and the runs in the window. ``pending_authorizations``
is not limited to the window: a pending decision is pending whenever it was raised.

FAIL CLOSED: the kill state is read through kill_switch.killed_agents, the function the executor uses. If it cannot be read (KillSwitchUnavailable) the answer is a 503,
never ``running``. An agent with no AgentState row has never been used, so it is running with epoch 0.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, Query

from app.agents import registry
from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import admin_store, db, kill_switch

router = APIRouter()

WHAT = "Agent status"
UNREADABLE = "Agent status unavailable: the kill switch state could not be read, so no agent is reported as running."


def _count(row: dict[str, Any] | None, key: str) -> int:
    return int((row or {}).get(key) or 0)


@router.get("/agents/status")
async def agents_status(
    include_public: bool = Query(default=True),
    window_hours: int = Query(default=24, ge=1, le=168),
    x_internal_admin_key: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    common.require_database(WHAT)
    specs = [(spec, False) for spec in registry.AGENTS.values()]
    if include_public:
        specs += [(spec, True) for spec in registry.PUBLIC_AGENTS.values()]
    ids = [spec.agent_id for spec, _ in specs]
    now = common.now_utc()
    try:
        killed = await kill_switch.killed_agents(ids)
    except kill_switch.KillSwitchUnavailable as exc:
        common.logger.error("admin agent status: the kill state could not be read (%s)", exc)
        raise common.HTTPException(status_code=503, detail=UNREADABLE) from exc
    try:
        states, activity = await admin_store.agent_health(ids, now - timedelta(hours=window_hours))
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    agents = []
    for spec, public in specs:
        state, health, mark = states.get(spec.agent_id), activity.get(spec.agent_id), killed.get(spec.agent_id)
        agents.append({
            "agent_id": spec.agent_id, "title": spec.title, "public": public, "available": spec.available, "min_tier": spec.min_tier,
            "model_tier": spec.model_tier, "cost_per_query_usd": spec.cost_per_query_usd, "max_output_tokens": spec.max_output_tokens,
            "key_configured": bool(os.getenv(spec.key_env, "")),
            "state": "killed" if mark else "running",
            "killed_at": mark["killed_at"] if mark else None, "killed_by": mark["killed_by"] if mark else None,
            "reset_epoch": _count(state, "resetEpoch"), "last_reset": admin_store.iso_utc((state or {}).get("lastReset")),
            "constitutional_violations": _count(state, "constitutionalViolations"),
            "last_activity_at": admin_store.iso_utc((health or {}).get("last_activity")),
            "window": {"runs": _count(health, "runs"), "success": _count(health, "success"), "failed": _count(health, "failed"),
                       "blocked": _count(health, "blocked"), "pending_authorizations": _count(health, "pending_authorizations")},
        })
    return {
        "generated_at": admin_store.iso_utc(now), "window_hours": window_hours,
        "kill_switch": {"readable": True, "killed_count": len(killed)},
        "agents": agents,
    }
