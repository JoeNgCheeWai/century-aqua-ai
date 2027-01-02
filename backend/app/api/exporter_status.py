"""
GET /api/internal/exporter_status: is the Trajectory Exporter on, and is it ready? One read, no model call, no database call.

    header   X-Internal-Admin-Key: <INTERNAL_ADMIN_KEY>     (required; checked FIRST, exactly like every other read-only operator route, e.g. GET /api/admin/prediction-stats)
    200      trajectory_capture.status(): {enabled, sink, sink_setting, sink_configured, sink_in_use, restart_needed, min_confidence, thinking_effort, immune_system_on, stats}
    401/503  a missing or wrong key / INTERNAL_ADMIN_KEY not set on the server (fails closed). No agent key opens it.

It answers from the environment NOW, so it is the live truth (the startup line in the log is only a snapshot of the boot). It holds no secret (no bucket name, path, database URL or key) and no
conversation text: only switches, a threshold and counters. It never builds the exporter (asking has no side effect) and never writes. See SYSTEM_MANUAL.md section 1.3.
"""

from __future__ import annotations

from fastapi import APIRouter, Header

from app.api.security import require_admin_key

router = APIRouter()


@router.get("/api/internal/exporter_status")
async def exporter_status(x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    from app.orchestration import trajectory_capture  # imported here: a problem in the exporter can never stop the app from starting

    return trajectory_capture.status()
