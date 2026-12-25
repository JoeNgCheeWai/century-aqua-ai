"""
Shared access checks for the internal executive-agent endpoints.

Both the cross-check and the kill switch are gated by INTERNAL_CAO_KEY (sent in
the X-Internal-CAO-Key header), exactly like /api/cao. Fail closed: if the key
is not configured on the server the endpoints answer 503 and never run.

A shared key identifies the CALLER SYSTEM, not a person. To record WHO acted, the
trusted caller (the Next.js server, after its own staff check) sends the person's
id in the X-Admin-Id header (kill switch) or X-User-Id header (agent queries).
Those headers are only as trustworthy as the key that accompanies them: anyone
holding the key can claim any id. That is a known limit of a shared-key design,
documented in the retired project-context file ("Honest limits", git history at 4de48cb), and the reason the key must stay server-side.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets

from fastapi import HTTPException

logger = logging.getLogger(__name__)

KEY_ENV = "INTERNAL_CAO_KEY"
CAO_KEY_HEADER = "X-Internal-CAO-Key"
# The COO has its OWN key: the CAO key does not open /api/coo and the COO key does not open /api/cao.
COO_KEY_ENV = "INTERNAL_COO_KEY"
COO_KEY_HEADER = "X-Internal-COO-Key"
# Same for the CTO (Phase 3): its own key, its own header.
CTO_KEY_ENV = "INTERNAL_CTO_KEY"
CTO_KEY_HEADER = "X-Internal-CTO-Key"
# And for the CMO (Phase 4): its own key, its own header.
CMO_KEY_ENV = "INTERNAL_CMO_KEY"
CMO_KEY_HEADER = "X-Internal-CMO-Key"
# And for the Chief Science Officer: its own key, its own header. No other agent's key opens /api/cso, and the CSO key opens nothing else.
CSO_KEY_ENV = "INTERNAL_CSO_KEY"
CSO_KEY_HEADER = "X-Internal-CSO-Key"
# And for the Chief of Staff's conversation endpoint (POST /api/cos, Phase 1): its own key, its own header. No other key opens it, and this key opens nothing else.
COS_KEY_ENV = "INTERNAL_COS_KEY"
COS_KEY_HEADER = "X-Internal-Cos-Key"
# And for the Council Protocol (Phase 5): its own key, its own header. No agent key opens /api/council.
COUNCIL_KEY_ENV = "INTERNAL_COUNCIL_KEY"
COUNCIL_KEY_HEADER = "X-Internal-Council-Key"
# And for the Negative Design Space data donations: its own key, its own header. No agent key opens /api/donations.
DONATIONS_KEY_ENV = "INTERNAL_DONATIONS_KEY"
DONATIONS_KEY_HEADER = "X-Internal-Donations-Key"
# And for the Orchestrator's LLM execution endpoint: its own key, its own header. No agent key opens /api/orchestrate.
ORCHESTRATION_KEY_ENV = "INTERNAL_ORCHESTRATION_KEY"
ORCHESTRATION_KEY_HEADER = "X-Internal-Orchestration-Key"
# And for the kill-switch admin endpoints (POST /api/admin/agents/{agent}/kill and /restore): their own key, their own header. No agent key opens them.
ADMIN_KEY_ENV = "INTERNAL_ADMIN_KEY"
ADMIN_KEY_HEADER = "X-Internal-Admin-Key"
# And for the PUBLIC Dr. Aqua endpoint (POST /api/dr_aqua). Unlike the executives' keys it is OPTIONAL on a request: no key means an anonymous FREE caller. Sending it marks the caller as the
# platform's own trusted server (the Next.js route), which may name the signed-in user (X-User-Id) so the SERVER can look up that user's real plan. A wrong key is refused (401), never ignored.
DR_AQUA_KEY_ENV = "INTERNAL_DR_AQUA_KEY"
DR_AQUA_KEY_HEADER = "X-Internal-Dr-Aqua-Key"
# The Boardroom Execution Path (POST /api/boardroom, GET /api/boardroom/{job_id}): its own key, for the platform's own server. And the CEO's key, which alone may APPROVE a report
# for delivery (and read one still awaiting approval). Neither opens any other endpoint and no other key opens these.
BOARDROOM_KEY_ENV = "INTERNAL_BOARDROOM_KEY"
BOARDROOM_KEY_HEADER = "X-Internal-Boardroom-Key"
CEO_KEY_ENV = "INTERNAL_CEO_KEY"
CEO_KEY_HEADER = "X-Internal-CEO-Key"
# The founder console (GET /api/agents/status, /api/system/pulse, /api/audit/recent): its own READ-ONLY key. It opens nothing else, and no other key opens those three.
FOUNDER_KEY_ENV = "INTERNAL_FOUNDER_KEY"
FOUNDER_KEY_HEADER = "X-Internal-Founder-Key"
# DeepAqua Studio (POST /api/studio/generate-report, GET /api/studio/reports/...): its own key, for the platform's own server, which makes the tier and user claims (as for the boardroom). It opens nothing else.
STUDIO_KEY_ENV = "INTERNAL_STUDIO_KEY"
STUDIO_KEY_HEADER = "X-Internal-Studio-Key"
_ACTOR = re.compile(r"^[A-Za-z0-9_.:@+\-]{1,100}$")


# What a key configured on the server must look like when its endpoint is STRICT (today: the CSO and the Chief of Staff): the output of secrets.token_hex(32), exactly 64 hex characters.
# Not applied to the older keys (CAO and the rest): some are legitimately other shapes (the CAO's is documented as secrets.token_urlsafe(32), 43 characters), and tightening them
# would lock those endpoints out on deploy. Moving them over is a separate decision, made key by key after checking what each deployed value looks like.
HEX_KEY = re.compile(r"[0-9a-fA-F]{64}")
PLACEHOLDER_MARKERS = ("your-", "your_", "placeholder", "changeme", "change-me", "change_me", "replace-me", "replace_me")


def server_key_problem(value: str | None) -> str | None:
    """
    Why a key configured ON THE SERVER is not acceptable for a strict endpoint, or None when it is. Pure. The reason never contains the value (or its length).

    Checked in this order: empty or blank; looks like a placeholder (``your-...``, ``placeholder``, ``changeme``...: the text a copied .env.example would hold); not exactly 64
    hexadecimal characters. The hex rule already rules every placeholder out; the explicit list is there so the log says WHY. Whitespace is not stripped: a key with a trailing space or
    newline is a different key from the one a caller sends, so it is reported as malformed (fixed in the host's environment settings), never quietly trimmed.
    """
    if not isinstance(value, str) or not value.strip():
        return "it is empty"
    lowered = value.lower()
    if any(marker in lowered for marker in PLACEHOLDER_MARKERS):
        return "it looks like a placeholder"
    if not HEX_KEY.fullmatch(value):
        return "it is not exactly 64 hexadecimal characters"
    return None


def require_internal_key(provided: str | None, key_env: str = KEY_ENV, header: str = CAO_KEY_HEADER, *, strict: bool = False) -> None:
    """
    Raise 503 if the server has no key, 401 if the caller's key is missing or wrong.

    The defaults are the CAO's key and header, so every existing caller is unchanged. ``strict=True`` (the CSO and the Chief of Staff) also refuses to run on a server key that is a
    placeholder or not 64 hex characters (see server_key_problem): 503, exactly as if it were unset, so a caller learns nothing about why, and the key is never compared.
    """
    expected = os.getenv(key_env, "")
    if not expected:
        # Logged (names only, never a key or its length), because a refused call used to leave nothing in Render's logs.
        print(f"KEY CHECK: {key_env} is not set on this server; answering 503", flush=True)
        raise HTTPException(status_code=503, detail=f"Endpoint disabled: {key_env} is not configured.")
    if strict:
        problem = server_key_problem(expected)
        if problem:
            print(f"KEY CHECK: {key_env} is set but unusable ({problem}); answering 503", flush=True)
            raise HTTPException(status_code=503, detail=f"Endpoint disabled: {key_env} is not configured.")  # the same words as unset: the caller cannot tell the two apart
    if not provided or not secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        print(f"KEY CHECK: {header} was {'missing' if not provided else 'present but did not match ' + key_env}; answering 401", flush=True)
        raise HTTPException(status_code=401, detail=f"Invalid or missing {header} header.")


def require_coo_key(provided: str | None) -> None:
    """The COO endpoint's gate: INTERNAL_COO_KEY in the X-Internal-COO-Key header. Fails closed (503) if unset."""
    require_internal_key(provided, COO_KEY_ENV, COO_KEY_HEADER)


def require_cto_key(provided: str | None) -> None:
    """The CTO endpoint's gate: INTERNAL_CTO_KEY in the X-Internal-CTO-Key header. Fails closed (503) if unset."""
    require_internal_key(provided, CTO_KEY_ENV, CTO_KEY_HEADER)


def require_cmo_key(provided: str | None) -> None:
    """The CMO endpoint's gate: INTERNAL_CMO_KEY in the X-Internal-CMO-Key header. Fails closed (503) if unset."""
    require_internal_key(provided, CMO_KEY_ENV, CMO_KEY_HEADER)


def require_cso_key(provided: str | None) -> None:
    """The CSO endpoint's gate: INTERNAL_CSO_KEY in the X-Internal-CSO-Key header. STRICT: fails closed (503) if unset, a placeholder, or not 64 hex characters."""
    require_internal_key(provided, CSO_KEY_ENV, CSO_KEY_HEADER, strict=True)


def require_cos_key(provided: str | None) -> None:
    """The Chief of Staff endpoint's gate: INTERNAL_COS_KEY in the X-Internal-Cos-Key header. STRICT: fails closed (503) if unset, a placeholder, or not 64 hex characters."""
    require_internal_key(provided, COS_KEY_ENV, COS_KEY_HEADER, strict=True)


def require_dr_aqua_key(provided: str | None) -> None:
    """The check for a Dr. Aqua caller that PRESENTS a key: INTERNAL_DR_AQUA_KEY in X-Internal-Dr-Aqua-Key. 503 if the server has none, 401 if it does not match. Call it only when a key was sent."""
    require_internal_key(provided, DR_AQUA_KEY_ENV, DR_AQUA_KEY_HEADER)


def require_boardroom_key(provided: str | None) -> None:
    """The Boardroom endpoints' gate: INTERNAL_BOARDROOM_KEY in X-Internal-Boardroom-Key. Fails closed (503) if unset, 401 if missing or wrong."""
    require_internal_key(provided, BOARDROOM_KEY_ENV, BOARDROOM_KEY_HEADER)


def require_studio_key(provided: str | None) -> None:
    """DeepAqua Studio's gate: INTERNAL_STUDIO_KEY in X-Internal-Studio-Key. Fails closed (503) if unset, 401 if missing or wrong."""
    require_internal_key(provided, STUDIO_KEY_ENV, STUDIO_KEY_HEADER)


def require_ceo_key(provided: str | None) -> None:
    """The CEO's gate (approving a boardroom report): INTERNAL_CEO_KEY in X-Internal-CEO-Key. Fails closed (503) if unset, 401 if missing or wrong."""
    require_internal_key(provided, CEO_KEY_ENV, CEO_KEY_HEADER)


def require_founder_key(provided: str | None) -> None:
    """The founder console's gate: INTERNAL_FOUNDER_KEY in X-Internal-Founder-Key. Fails closed (503) if unset, 401 if missing or wrong."""
    require_internal_key(provided, FOUNDER_KEY_ENV, FOUNDER_KEY_HEADER)


def require_council_key(provided: str | None) -> None:
    """The council endpoints' gate: INTERNAL_COUNCIL_KEY in X-Internal-Council-Key. Fails closed (503) if unset."""
    require_internal_key(provided, COUNCIL_KEY_ENV, COUNCIL_KEY_HEADER)


def require_donations_key(provided: str | None) -> None:
    """The donations endpoint's gate: INTERNAL_DONATIONS_KEY in X-Internal-Donations-Key. Fails closed (503) if unset."""
    require_internal_key(provided, DONATIONS_KEY_ENV, DONATIONS_KEY_HEADER)


def require_orchestration_key(provided: str | None) -> None:
    """The orchestrator execution endpoint's gate: INTERNAL_ORCHESTRATION_KEY in X-Internal-Orchestration-Key. Fails closed (503) if unset."""
    require_internal_key(provided, ORCHESTRATION_KEY_ENV, ORCHESTRATION_KEY_HEADER)


def require_admin_key(provided: str | None) -> None:
    """The kill-switch admin endpoints' gate: INTERNAL_ADMIN_KEY in X-Internal-Admin-Key. Fails closed (503) if unset."""
    require_internal_key(provided, ADMIN_KEY_ENV, ADMIN_KEY_HEADER)


KILL_CHECK_TIMEOUT_SECONDS = 8.0  # same bound as the Orchestrator's executor; past this the check fails CLOSED


async def require_agent_active(agent_id: str) -> None:
    """
    The kill switch for the direct agent endpoints (/api/cao, /api/coo, /api/cto, /api/cmo), the same rule the Council and the
    Orchestrator apply. Call it AFTER the key and actor checks (an unauthenticated caller must learn nothing about the kill state)
    and BEFORE any ``try`` that turns errors into 502, so the 503 is not masked.

    Raises HTTPException(503) when the agent is killed, or when the kill state cannot be read or does not answer in time (fail closed).
    Returns None when the agent may run. Like kill_switch.killed_agents, no database configured (or the migration not applied) means
    nobody can have been killed.
    """
    from app.governance import kill_switch  # lazy: keeps this module light and free of import cycles

    try:
        killed = await asyncio.wait_for(kill_switch.killed_agents([agent_id]), timeout=KILL_CHECK_TIMEOUT_SECONDS)
    except Exception as exc:  # includes a timeout and KillSwitchUnavailable: a safety control that cannot be read is not assumed off
        logger.error("kill switch: the state of %s could not be read (%s); refusing the request (fail closed)", agent_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Kill-switch state could not be read; refusing (fail closed).") from exc
    if agent_id in killed:
        logger.warning("kill switch: refused a request to %s because it is switched off", agent_id)
        raise HTTPException(status_code=503, detail=f"AI_{agent_id.upper()} is switched off (kill switch). No model call was made.")


def require_actor(value: str | None, header: str, *, required: bool) -> str:
    """
    Validate an actor id header. Required for actions that change state (the
    kill switch must say who did it); optional for queries (falls back to 'unknown').
    """
    if not value:
        if required:
            raise HTTPException(status_code=400, detail=f"{header} header is required so the action can be attributed.")
        return "unknown"
    if not _ACTOR.match(value):
        raise HTTPException(status_code=400, detail=f"{header} header has an invalid format.")
    return value
