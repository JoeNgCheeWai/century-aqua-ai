"""
The kill switch's admin endpoints (the controls for governance/kill_switch.kill_agent / restore_agent):

    POST /api/admin/agents/{agent_name}/kill      turn an agent OFF for the Orchestrator's LLM executor
    POST /api/admin/agents/{agent_name}/restore   turn it back ON

This is the on/off STATE (AgentState.killedAt). It is separate from POST /api/admin/agents/{agent_id}/reset (api/admin/agents/reset.py),
which clears an agent's conversation history and is gated by INTERNAL_CAO_KEY.

Both are gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), checked FIRST, before the agent name is looked at, so an unauthenticated
caller learns nothing about which agents exist. 503 if the key is unset on the server (fail closed). No agent key opens them. Both also need
X-Admin-Id (who did it): the kill and the restore are each recorded in AdminAuditLog under that id, so a bare "someone" is not accepted.

    200 {"status": "killed", "agent", "killedAt"}  |  200 {"status": "restored", "agent"}
    401 bad or missing key | 400 missing or malformed X-Admin-Id | 404 unknown agent
    409 {"status": "alreadyKilled", ...}  (kill)    409 {"status": "notKilled", ...}  (restore)
    503 the database is not configured or the change failed (nothing was changed)

The router has no prefix of its own: main.py mounts it under /api/admin.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.agents import registry
from app.api.security import require_actor, require_admin_key
from app.governance import db, kill_switch

logger = logging.getLogger(__name__)
router = APIRouter()


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _require_known(agent_name: str) -> None:
    if not registry.is_known(agent_name):
        raise HTTPException(status_code=404, detail="Unknown agent.")


@router.post("/agents/{agent_name}/kill")
async def kill_agent_endpoint(
    agent_name: str,
    request: Request,
    x_internal_admin_key: str | None = Header(default=None),
    x_admin_id: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    killed_by = require_actor(x_admin_id, "X-Admin-Id", required=True)
    _require_known(agent_name)
    try:
        result = await kill_switch.kill_agent(agent_name, killed_by, _ip(request))
    except kill_switch.UnknownAgentError as exc:
        raise HTTPException(status_code=404, detail="Unknown agent.") from exc
    except ValueError as exc:  # no usable killed_by (cannot happen after require_actor; kept so it is never a 500)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except db.GovernanceDBError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc  # nothing was changed

    if result["alreadyKilled"]:
        # The first kill's who and when are kept; this one changed nothing and is not logged again.
        return JSONResponse(
            status_code=409,
            content={"status": "alreadyKilled", "agent": agent_name, "killedAt": result["killedAt"], "killedBy": result["killedBy"]},
        )
    return {"status": "killed", "agent": agent_name, "killedAt": result["killedAt"]}


@router.post("/agents/{agent_name}/restore")
async def restore_agent_endpoint(
    agent_name: str,
    request: Request,
    x_internal_admin_key: str | None = Header(default=None),
    x_admin_id: str | None = Header(default=None),
):
    require_admin_key(x_internal_admin_key)  # before anything else
    restored_by = require_actor(x_admin_id, "X-Admin-Id", required=True)
    _require_known(agent_name)
    try:
        result = await kill_switch.restore_agent(agent_name, restored_by, _ip(request))
    except kill_switch.UnknownAgentError as exc:
        raise HTTPException(status_code=404, detail="Unknown agent.") from exc
    except db.GovernanceDBError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc  # nothing was changed

    if not result["restored"]:
        return JSONResponse(status_code=409, content={"status": "notKilled", "agent": agent_name})
    return {"status": "restored", "agent": agent_name}
