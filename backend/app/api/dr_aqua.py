"""
POST /api/dr_aqua: the public "Airlock" endpoint of Dr. Aqua, with the tier decided by the SERVER, a rolling rate limit, Haiku only and early termination.

    request   {message, history[, reset_epoch]}. There is NO user_tier (and no model) field. A body that carries one is read and ignored: Pydantic drops the unknown key, and nothing here looks for it.
    headers   X-Internal-Dr-Aqua-Key (optional) + X-User-Id (optional) + X-Client-Ip (optional, only with the key). See resolve_tier_from_auth.

ORDER OF EVENTS (each step can end the request before the next, and nothing after a refusal costs money):
  1. the key, if one was sent (wrong: 401)      2. the tier, from the server's own records     3. the kill switch (503)     4. the rate limit (free and pro: 10 messages per 5 hours: 429 + the
  upsell, NO model call)     5. the Gatekeeper (one Haiku call: off-topic questions stop here)     6. the Chief of Staff, plan-only, when ENABLE_CHIEF_OF_STAFF and ENABLE_CHIEF_OF_STAFF_DR_AQUA are on
  7. Dr. Aqua on claude-haiku-5-5 (hardcoded)     8. the guards: the confidence line is read and removed, a "don't know" becomes a redirection, and the answer is returned directly at >= 90% confidence
  or flagged needs_escalation with a polite hand-over.

WHAT THE FLAG COVERS. ENABLE_CHIEF_OF_STAFF_DR_AQUA switches on the plan (step 6) and the audit record (executionMeta). Steps 1 to 5, 7 and 8 do not depend on it: tier resolution, the rate limit and the Haiku
model are protections, not orchestration. POST /api/chat (app/main.py) is unchanged.

HONEST LIMITS. The rate limit is in memory, per process (a restart clears it; N instances allow N times the limit; Render runs one). Anonymous callers are limited by IP; when the platform's own server calls on
their behalf it must send X-Client-Ip, or every anonymous visitor shares ONE bucket (they all arrive from the server's address). The confidence is the model's own claim.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agents import dr_aqua, dr_aqua_guards as guards
from app.agents.gatekeeper import is_aquaculture_related
from app.api import cos_gateway
from app.api.cao import CAOMessage, CAOResponse
from app.api.security import require_actor, require_agent_active, require_dr_aqua_key
from app.governance import audit, db
from app.governance.rate_limit import DR_AQUA_MAX_MESSAGES, DR_AQUA_WINDOW_SECONDS, dr_aqua_limiter
from app.governance.scoring import Score
from app.orchestration.orchestrator_agent import normalize_tier

router = APIRouter()
logger = logging.getLogger(__name__)

AGENT_ID = "dr_aqua"
RATE_LIMITED_TIERS = frozenset({"free", "pro"})
OUT_OF_SCOPE_REPLY = ("I'm the Century Aquaculture assistant, so I can only help with aquaculture topics such as species, water quality, feed, health and farm operations. "
                      "Could you rephrase your question along those lines?")  # the same words POST /api/chat uses
INTERNAL_USERS_ENV = "DR_AQUA_INTERNAL_USERS"
PROXY_HOPS_ENV = "DR_AQUA_TRUSTED_PROXY_HOPS"
LOOKUP_TIMEOUT_SECONDS = 5.0
# The frontend's User.role values (prisma enum Role) and the backend tier each maps to. "research" has no backend tier of its own: it gets the PRO tier (the paid limit, nothing above it).
ROLE_TO_TIER = {"free": "free", "pro": "pro", "research": "pro", "enterprise": "enterprise", "internal": "internal"}
_IP = re.compile(r"^[0-9A-Fa-f:.]{3,45}$")


class DrAquaRequest(BaseModel):
    """The public request. No tier, no model: those are decided here, never by the caller. Extra keys (a client's ``user_tier``) are ignored, not read."""

    message: str = Field(..., min_length=1, max_length=4000)
    history: list[CAOMessage] = Field(default_factory=list)
    reset_epoch: int | None = Field(default=None, ge=0)


class DrAquaResponse(CAOResponse):
    """The executives' response contract (response, reply, reasoning_chain, scenarios, pre_consultation_requests, authorization_request, chat_reply, audit_id, reset_epoch, sources, model ...) plus the airlock's own fields."""

    authorization_request: None = None  # Dr. Aqua proposes nothing to approve: always null, as for any answer that asks for no change
    in_scope: bool = True
    needs_escalation: bool = False
    escalation_reasons: list[str] = Field(default_factory=list)
    tier: str = "free"  # the tier the SERVER resolved: shown so the caller can see what was applied, never an input
    rate_limit: dict[str, Any] | None = None  # {limit, used, window_hours} for the limited tiers, else null


@dataclass
class ResolvedTier:
    tier: str
    source: str  # anonymous | database | allow_list | unknown_user | lookup_failed
    user_id: str | None = None
    banned: bool = False


# ----------------------------------------------------------------------------------------------------------------------- step 2: the tier, from the server's own records
def _lookup_role_sync(clerk_id: str) -> tuple[str, bool] | None:
    """(role, banned) for a signed-in user from the frontend's User table (the same Postgres database the backend's governance layer reads), or None when there is no such user."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "role"::text, "bannedAt" IS NOT NULL FROM "User" WHERE "clerkId" = %s', (clerk_id,))
        row = cur.fetchone()
        return (str(row[0]), bool(row[1])) if row else None


async def resolve_tier_from_auth(provided_key: str | None, user_id: str | None) -> ResolvedTier:
    """
    THE TIER, decided by the server from what it can verify; the request body is never consulted. Fails CLOSED to "free" at every step.

      no key presented                    -> free, "anonymous". Whatever the caller says about itself changes nothing: an X-User-Id without the key is ignored too.
      a wrong key                         -> HTTP 401 (never quietly downgraded: a misconfigured server should be loud)
      the right key and no X-User-Id      -> free ("anonymous": the platform's server forwarding a visitor who is not signed in)
      the right key and a user id         -> that user's role in the User table (research counts as pro). A user who is not in the table, a database that is not configured or cannot be read, an unknown role and
                                             a BANNED user are all free (the banned one is also refused by the endpoint). A user id in DR_AQUA_INTERNAL_USERS is "internal" (the staff allow-list; only on a keyed request).
    Never raises except the 401. LIMIT: the key is a shared secret, so a holder of it can name any user; that is the same trust the executives' key-and-X-User-Id design already rests on.
    """
    if provided_key is None or not provided_key.strip():
        return ResolvedTier("free", "anonymous")
    require_dr_aqua_key(provided_key)  # raises 401 (or 503 if the server has no key configured)
    who = (user_id or "").strip()
    if not who:
        return ResolvedTier("free", "anonymous")
    try:
        require_actor(who, "X-User-Id", required=False)
    except HTTPException:
        return ResolvedTier("free", "anonymous")  # an id that is not a clean actor id is not an identity
    staff = {u.strip() for u in os.getenv(INTERNAL_USERS_ENV, "").split(",") if u.strip()}
    if who in staff:
        return ResolvedTier("internal", "allow_list", who)
    if not db.is_configured():
        return ResolvedTier("free", "lookup_failed", who)
    try:
        found = await asyncio.wait_for(db.run(_lookup_role_sync, who), timeout=LOOKUP_TIMEOUT_SECONDS)
    except Exception as exc:  # a timeout, a missing table, a connection problem: the user gets the free tier, never a guess
        logger.warning("dr_aqua: the plan of a user could not be looked up (%s); treated as free", type(exc).__name__)
        return ResolvedTier("free", "lookup_failed", who)
    if found is None:
        return ResolvedTier("free", "unknown_user", who)
    role, banned = found
    return ResolvedTier(normalize_tier(ROLE_TO_TIER.get(role, "free")), "database", who, banned)


def _client_ip(request: Request, trusted: bool, forwarded: str | None) -> str:
    """The key the anonymous rate limit counts against. Only a KEYED caller (the platform's own server) may say who the visitor is (X-Client-Ip); otherwise it is the connection's own address."""
    if trusted and forwarded:
        candidate = forwarded.split(",")[0].strip()
        if _IP.match(candidate):
            return candidate
    return request.client.host if request.client else "unknown"


def limit_key(resolved: ResolvedTier, ip: str) -> str:
    """Signed-in users are counted by user id (so a new IP does not reset them), anonymous callers by IP. The prefix keeps the two spaces apart."""
    return f"user:{resolved.user_id}" if resolved.user_id else f"ip:{ip}"


# ----------------------------------------------------------------------------------------------------------------------- the response
def _rate_info(tier: str, key: str) -> dict[str, Any] | None:
    if tier not in RATE_LIMITED_TIERS:
        return None
    return {"limit": DR_AQUA_MAX_MESSAGES, "used": dr_aqua_limiter.used(key), "window_hours": DR_AQUA_WINDOW_SECONDS / 3600.0}


def _build(reply: str, *, tier: str, epoch: int | None, discarded: bool, escalated: bool = False, reasons: list[str] | None = None, in_scope: bool = True,
           audit_id: int | None = None, rate: dict[str, Any] | None = None, model: str | None = None) -> DrAquaResponse:
    from app.agents.chat_reply import vetted_chat_reply

    return DrAquaResponse(response=reply, reply=reply, reasoning_chain=[], scenarios=None, audit_id=audit_id, reset_epoch=epoch, history_discarded=discarded, sources=[],
                          chat_reply=vetted_chat_reply(reply), model=model, in_scope=in_scope, needs_escalation=escalated, escalation_reasons=list(reasons or []), tier=tier, rate_limit=rate)


def _rate_limited(resolved: ResolvedTier, wait: float, key: str, epoch: int | None, discarded: bool) -> JSONResponse:
    """The standard upsell, HTTP 429, built with NO model call. The body is the executives' contract plus the frontend's existing error fields (error, resetTime)."""
    message, reset = guards.upsell_message(resolved.tier, wait, max_messages=DR_AQUA_MAX_MESSAGES, window_hours=DR_AQUA_WINDOW_SECONDS / 3600.0)
    body = _build(message, tier=resolved.tier, epoch=epoch, discarded=discarded, rate=_rate_info(resolved.tier, key)).model_dump()
    body.update(error="RATE_LIMIT_EXCEEDED", resetTime=reset)
    return JSONResponse(status_code=429, content=body, headers={"Retry-After": str(max(1, int(wait + 0.999)))})


async def _record(plan_on: bool, user_id: str, query: str, reply: str, meta: dict[str, Any]) -> int | None:
    """One audit row WITH executionMeta, only when the Chief of Staff integration is on. The public agent is outside the executive constitution, so the row carries a neutral score (100, with a finding
    that says it was not scored) rather than a constitutional score the answer was never written to earn: a real one would count every answer as a violation (no 'Recommendation for human review' line)."""
    if not plan_on:
        return None
    try:
        score = Score(score=100, findings=["not scored: the public agent is outside the executive constitution"])
        audit_id, _ = await audit.record_response(AGENT_ID, user_id, query, reply, [], score=score, execution_meta=meta)
        return audit_id
    except Exception as exc:  # the answer is never lost to its audit row
        logger.warning("dr_aqua: the answer could not be recorded (%s)", type(exc).__name__)
        return None


@router.post("/api/dr_aqua", response_model=DrAquaResponse)
async def dr_aqua_endpoint(
    request: DrAquaRequest,
    http_request: Request,
    x_internal_dr_aqua_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
    x_client_ip: str | None = Header(default=None),
):
    # 1-2. THE TIER, from the server's own records. The body has no tier field and this function never reads one.
    resolved = await resolve_tier_from_auth(x_internal_dr_aqua_key, x_user_id)
    trusted = bool(x_internal_dr_aqua_key and x_internal_dr_aqua_key.strip())
    if resolved.banned:
        raise HTTPException(status_code=403, detail="This account is suspended.")
    tier = resolved.tier
    key = limit_key(resolved, _client_ip(http_request, trusted, x_client_ip))
    who = resolved.user_id or "anonymous"
    # 3. The kill switch (503), before anything is charged.
    await require_agent_active(AGENT_ID)

    history = [{"role": m.role, "content": m.content} for m in request.history]
    epoch, discarded = None, False
    if request.reset_epoch is not None:  # Clause 15, as for the executives; looked up only when the caller sent an epoch, so an ordinary public message costs no database read
        epoch = await audit.current_epoch(AGENT_ID)
        if epoch is not None and request.reset_epoch < epoch:
            history, discarded = [], True

    # 4. THE RATE LIMIT: free and pro, 10 messages per rolling 5 hours. Refused here = the standard upsell and NO model call of any kind (not even the Gatekeeper).
    limited = tier in RATE_LIMITED_TIERS
    if limited:
        wait = dr_aqua_limiter.acquire(key)
        if wait > 0:
            return _rate_limited(resolved, wait, key, epoch, discarded)

    try:
        # 5. The Gatekeeper (Haiku): an off-topic question is turned away before Dr. Aqua is called.
        if not await is_aquaculture_related(request.message):
            return _build(OUT_OF_SCOPE_REPLY, tier=tier, epoch=epoch, discarded=discarded, in_scope=False, rate=_rate_info(tier, key))

        # 6. THE CHIEF OF STAFF, plan-only (both ENABLE_CHIEF_OF_STAFF and ENABLE_CHIEF_OF_STAFF_DR_AQUA on, else nothing is called). The SERVER-resolved tier goes in. The gateway's sub-task "slice" is
        # not used: the public agent always answers the visitor's own words. A failure or timeout is logged and Dr. Aqua answers without a plan.
        plan_on = cos_gateway.enabled(AGENT_ID)
        prepared = await cos_gateway.prepare(AGENT_ID, request.message, tier, history, who)
        plan = guards.lock_memory_for_free(prepared.plan, tier)  # the FREE tier: save_memory and search_memory off, in code, whatever the plan said
        query_type, decomposed = guards.plan_facts(plan)

        # 7. DR. AQUA, on claude-haiku-5-5 (hardcoded in the agent). The plan's model_override is only recorded, never obeyed.
        raw = await dr_aqua.get_aquaculture_answer(request.message, history, airlock=True)
    except HTTPException:
        raise
    except Exception as exc:
        if limited:
            dr_aqua_limiter.refund(key)  # no answer, so no charge (the frontend's own limiter refunds the same way)
        print(f"ERROR IN DR. AQUA: {type(exc).__name__}")
        raise HTTPException(status_code=502, detail=f"Dr. Aqua unavailable: {type(exc).__name__}") from exc

    # 8. THE GUARDS. The confidence line is read and removed; a "don't know" is replaced; >= 90% (on a question that is neither strategic nor split) is returned as it is.
    text, confidence = guards.parse_confidence(raw)
    text, intercepted = guards.intercept_unknown(text)
    escalate, reasons = guards.decide_escalation(confidence, query_type, decomposed, intercepted)
    reply = text if not escalate else (text.rstrip() + "\n\n" + guards.handover_message(plan, tier)).strip()
    meta = guards.execution_meta(plan, tier=tier, tier_source=resolved.source, model=dr_aqua.DR_AQUA_MODEL, confidence=confidence, escalated=escalate, reasons=reasons, intercepted=intercepted)
    audit_id = await _record(plan_on, who, request.message, reply, meta)
    return _build(reply, tier=tier, epoch=epoch, discarded=discarded, escalated=escalate, reasons=reasons, audit_id=audit_id, rate=_rate_info(tier, key), model=dr_aqua.DR_AQUA_MODEL)
