"""
The DeepAqua System Control (founder console) feed: four READ-ONLY endpoints. Nothing here writes, runs an agent or calls a model.

    GET /api/agents/status        the roster of AI executives and what each is doing           INTERNAL_FOUNDER_KEY  (header X-Internal-Founder-Key)
    GET /api/system/pulse         system health: queries, tokens, optimizer, memory, boardroom  INTERNAL_FOUNDER_KEY
    GET /api/audit/recent         the newest AdminAuditLog rows (?limit=1-100, default 20)      INTERNAL_FOUNDER_KEY
    GET /api/boardroom/pending    boardroom jobs waiting for the CEO                            INTERNAL_CEO_KEY      (header X-Internal-CEO-Key; the stricter key)

KEYS. Each key is checked before anything else (503 if it is unset on the server, 401 if missing or wrong). They are different keys: the founder key does not open /api/boardroom/pending and the
CEO key does not open the other three. Neither opens any other endpoint.

RATE LIMIT. 100 requests per rolling 60 seconds PER KEY (``rate_limit.console_limiter``): the three founder endpoints share the founder key's budget, the pending endpoint has the CEO key's. It is
taken only AFTER the key is verified, so a caller with a wrong key cannot use up the real key's budget. Over the limit: 429 with Retry-After. The state is in memory, per process (Render runs one instance).

NO SENSITIVE DATA. No full report, no answer, no memo, no AdminAuditLog ``details`` document, no actor id of a person. A question is shown only as a capped preview with e-mail addresses and
secret-looking strings masked. ``user_id`` is a one-way pseudonym (``user_`` + 12 hex characters of its SHA-256): the real id may be an e-mail address (the id format allows ``@``), and the
pseudonym is stable, so the same user is recognisable across jobs without being identified. LIMIT: a pattern mask cannot find every personal detail in free text, so a preview can still hold
what a person typed. These endpoints are for the founder and the CEO, behind their keys, and must not be exposed further.

HONEST LIMITS (what each number really is)
  * Agent ``processing``: only an agent seated in a council session that is RUNNING now. The backend keeps no registry of in-flight direct calls (/api/cao and the like), so one of those shows idle.
    ``waiting_approval``: the agent has an authorization request nobody has decided yet. ``last_activity``: its newest AgentAuditLog row (Dr. Aqua writes audit rows only when the Chief of Staff
    integration is on). The kill switch is not shown: the three statuses have no "killed".
  * Every agent in ROSTER is now ``live: true`` (the CSO and the Chief of Staff were flipped when their chat was wired into the console). ``live`` is what the console's composer obeys: set it to false to show an agent as planned again.
  * ``active_queries``: boardroom jobs queued or running plus council sessions running, in this process.
  * Tokens: input + output tokens from AgentAuditLog.executionMeta (executor, council and consultation rows), UTC day and calendar month. Direct /api/cao-style answers record no token counts, so
    they are not in it. A boardroom session's own token count is an estimate that overlaps those rows, so it is not added.
  * ``parameters_adjusted``: how many (tier, query type) pairs have an ACTIVE Gaussian-tuned RAG configuration; ``last_tune``: the newest time one was adopted or renewed. That state is a file on
    this server's disk (wiped on a redeploy on Render's free plan, which reads as "nothing tuned yet").
  * ``predictions_resolved``: read live from the Prediction table (Postgres, app/governance/prediction_store.py; moved out of the parameter file on Dec 11, 2026): a real
    lifetime total, not a floor. 0 on a database problem (this one figure never 503s the whole system pulse).
  * Boardroom counts and /api/boardroom/pending come from the in-memory job table: a restart empties it (documented in app/api/boardroom.py).
  * An AdminAuditLog row that carries no status, tier or token count in ``details`` shows those fields as null, never as a guess.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, Query
from fastapi.responses import JSONResponse

from app.agents import council, registry
from app.agents.execution_plan import redact_secrets
from app.api import boardroom
from app.api.admin import common
from app.api.security import require_ceo_key, require_founder_key
from app.governance import console_store
from app.governance.rate_limit import console_limiter
from app.orchestration import memory_controller, optimization_engine

logger = logging.getLogger(__name__)
router = APIRouter()

QUERY_PREVIEW_CHARS = 120  # a question's preview on the status board
JOB_QUERY_CHARS = 300  # a pending job's question
REPORT_PREVIEW_CHARS = 200  # the start of a draft report: never the whole of it
DEFAULT_LIMIT, MAX_LIMIT = 20, 100
FOUNDER_LIMIT_KEY, CEO_LIMIT_KEY = "founder", "ceo"  # the limiter's bucket names (labels, never the secret itself)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_AI_ACTOR = re.compile(r"^ai_([a-z][a-z0-9_]{0,30})$")
SYSTEM_ACTORS = {"chief_of_staff": "Chief of Staff", "ai_boardroom": "Boardroom"}
IDLE, PROCESSING, WAITING_APPROVAL = "idle", "processing", "waiting_approval"

# The roster, in the order the console shows it. ``live`` False: listed, but not running as far as the console is concerned. ``agent_id`` is the audit/registry id (None: no agent of that id).
ROSTER: tuple[dict[str, Any], ...] = (
    {"name": "CAO", "agent_id": "cao", "live": True},
    {"name": "COO", "agent_id": "coo", "live": True},
    {"name": "CTO", "agent_id": "cto", "live": True},
    {"name": "CMO", "agent_id": "cmo", "live": True},
    {"name": "Dr. Aqua", "agent_id": "dr_aqua", "live": True, "role": "Customer-facing aquaculture assistant"},
    {"name": "CSO", "agent_id": "cso", "live": True},  # POST /api/cso (key INTERNAL_CSO_KEY); the role is the registry's "Chief Science Officer"
    {"name": "Chief of Staff", "agent_id": "cos", "live": True, "role": "Chief of Staff & Strategic Advisor"},  # Phase 1: POST /api/cos (a conversation; the orchestration side is unchanged)
)


# ----------------------------------------------------------------------------------------------------------------------- helpers
def _gate(provided: str | None, check, bucket: str) -> JSONResponse | None:
    """Verify the key FIRST (raises 503 / 401), then take one slot of that key's budget. Returns the 429 response when the key is over its limit, else None."""
    check(provided)
    wait = console_limiter.acquire(bucket)
    if wait > 0:
        retry = max(1, int(wait + 0.999))
        return JSONResponse(status_code=429, content={"detail": f"Rate limit exceeded: at most {console_limiter.max_calls} requests per minute per key. Retry in {retry}s."},
                            headers={"Retry-After": str(retry)})
    return None


def _iso(moment: Any) -> str | None:
    """A time as UTC with a trailing Z, to the second ("2026-12-09T10:30:00Z"). A naive value is UTC (how Prisma stores them). None for anything that is not a time."""
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    naive = moment.replace(tzinfo=None) if moment.tzinfo is None else moment.astimezone(timezone.utc).replace(tzinfo=None)
    return naive.isoformat(timespec="seconds") + "Z"


def _preview(text: Any, limit: int) -> str:
    """At most ``limit`` characters of free text on one line, with secret-looking strings and e-mail addresses masked. Masking runs BEFORE the cut, so a half-cut address cannot slip through."""
    flat = " ".join(str(text or "").split())
    flat = _EMAIL.sub("[email]", redact_secrets(flat))
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)].rstrip() + "\u2026"


def pseudonym(user_id: Any) -> str:
    """A stable one-way label for a user id: ``user_`` + the first 12 hex characters of its SHA-256. The same id always gives the same label; the id cannot be read back from it."""
    return "user_" + hashlib.sha256(str(user_id or "").encode("utf-8")).hexdigest()[:12]


def _int_or_none(value: Any) -> int | None:
    try:
        return int(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _agent_label(actor: Any, target_type: Any, target_id: Any) -> str | None:
    """Which AI agent an audit row is about: an ``ai_*`` actor (or a known system actor), else the agent a kill / reset row targets. A person's id is NEVER returned (None)."""
    actor = str(actor or "")
    if actor in SYSTEM_ACTORS:
        return SYSTEM_ACTORS[actor]
    match = _AI_ACTOR.match(actor)
    if match:
        return match.group(1).upper()
    if target_type == "Agent" and isinstance(target_id, str) and registry.is_known(target_id):
        return target_id.upper()
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def tuning_facts(params: dict[str, Any]) -> tuple[int, str | None]:
    """(how many Gaussian-tuned configurations are active, when one was last adopted or renewed) from the parameter file's ``rag_config`` (tier -> query type -> entry). Pure."""
    adjusted, newest = 0, None
    for by_type in (params.get("rag_config") or {}).values():
        if not isinstance(by_type, dict):
            continue
        for entry in by_type.values():
            if not isinstance(entry, dict) or entry.get("status") != "active":
                continue
            adjusted += 1
            stamp = _iso(entry.get("renewed_at") or entry.get("adopted_at"))
            if stamp and (newest is None or stamp > newest):
                newest = stamp
    return adjusted, newest


def prediction_counts() -> tuple[int, int]:
    """(open, resolved) predictions, read from the Prediction table (Dec 11, 2026: predictions moved out of the parameter file into Postgres;
    see app/governance/prediction_store.py). A shadow-mode prediction was never stored, so it is not here. (0, 0) on a database problem: the
    system pulse is best-effort and must never 503 over this one figure."""
    try:
        from app.governance import prediction_store

        stats = prediction_store.get_prediction_stats()
        return stats["open"], stats["resolved_correct"] + stats["resolved_incorrect"]
    except Exception as exc:
        logger.error("founder_console: the prediction counts could not be read (%s)", type(exc).__name__)
        return 0, 0


def _learned_state() -> dict[str, Any]:
    """The parameter file's tuning facts plus the prediction counts (a file read and a database read, so it is run in a worker thread). Never
    raises: the store reads an unreadable file as 'nothing learned', and prediction_counts fails closed to (0, 0)."""
    params = optimization_engine.get_engine().store.load()
    adjusted, last_tune = tuning_facts(params)
    pending, resolved = prediction_counts()
    return {"adjusted": adjusted, "last_tune": last_tune, "pending": pending, "resolved": resolved}


def boardroom_counts(now: datetime) -> dict[str, int]:
    """The in-memory job table's counts. ``approved_today``: approved since 00:00 UTC today."""
    since = _day_start(now).isoformat(timespec="seconds") + "Z"
    counts = {"queued": 0, "running": 0, "pending_approval": 0, "approved_today": 0}
    for job in list(boardroom.boardroom_jobs.values()):
        if job.status in (boardroom.QUEUED, boardroom.RUNNING, boardroom.PENDING_APPROVAL):
            counts[job.status] += 1
        elif job.status == boardroom.APPROVED and (_iso(job.approved_at) or "") >= since:
            counts["approved_today"] += 1
    return counts


# ----------------------------------------------------------------------------------------------------------------------- GET /api/agents/status
@router.get("/api/agents/status")
async def agents_status(x_internal_founder_key: str | None = Header(default=None)):
    limited = _gate(x_internal_founder_key, require_founder_key, FOUNDER_LIMIT_KEY)
    if limited is not None:
        return limited
    common.require_database("Agent status")
    ids = [item["agent_id"] for item in ROSTER if item["live"] and item["agent_id"]]
    try:
        activity, running = await console_store.agent_snapshot(ids, _utc_now())
    except Exception as exc:
        raise common.unavailable("Agent status", exc) from exc
    busy: dict[str, str] = {}  # agent id -> the preview of the newest RUNNING council session it sits in
    for session in running:  # newest first, so the first one seen for an agent is its newest
        for agent_id in session.get("participatingAgents") or []:
            busy.setdefault(agent_id, _preview(session.get("query"), QUERY_PREVIEW_CHARS))
    agents = []
    for item in ROSTER:
        agent_id, live = item["agent_id"], item["live"]
        spec = registry.AGENTS.get(agent_id) if agent_id else None
        status, current, last = IDLE, None, None
        if live and agent_id:
            row = activity.get(agent_id)
            last = _iso((row or {}).get("last_activity"))
            if agent_id in busy:
                status, current = PROCESSING, busy[agent_id]
            elif int((row or {}).get("pending_authorizations") or 0) > 0:
                status = WAITING_APPROVAL
        agents.append({"name": item["name"], "role": item.get("role") or (spec.title if spec else item["name"]), "status": status, "current_query": current,
                       "last_activity": last, "live": live})
    return {"agents": agents}


# ----------------------------------------------------------------------------------------------------------------------- GET /api/system/pulse
@router.get("/api/system/pulse")
async def system_pulse(x_internal_founder_key: str | None = Header(default=None)):
    limited = _gate(x_internal_founder_key, require_founder_key, FOUNDER_LIMIT_KEY)
    if limited is not None:
        return limited
    common.require_database("System pulse")
    now = _utc_now()
    try:
        today, month, episodic = await console_store.pulse_numbers(_day_start(now), _day_start(now).replace(day=1))
    except Exception as exc:  # a zero here would say "nothing was used", so a read problem is a 503
        raise common.unavailable("System pulse", exc) from exc
    learned = await asyncio.to_thread(_learned_state)
    mode = optimization_engine.mode()
    return {
        "active_queries": boardroom.active_count() + council.active_sessions(),
        "token_usage_today": today,
        "token_usage_month": month,
        "gaussian_optimizer": {"status": "active" if mode == "on" else mode, "last_tune": learned["last_tune"], "parameters_adjusted": learned["adjusted"]},
        "memory_controller": {"episodic_count": episodic, "predictions_pending": learned["pending"], "predictions_resolved": learned["resolved"]},
        "boardroom_sessions": boardroom_counts(now),
    }


# ----------------------------------------------------------------------------------------------------------------------- GET /api/audit/recent
@router.get("/api/audit/recent")
async def audit_recent(limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT), x_internal_founder_key: str | None = Header(default=None)):
    limited = _gate(x_internal_founder_key, require_founder_key, FOUNDER_LIMIT_KEY)
    if limited is not None:
        return limited
    common.require_database("Audit log")
    try:
        rows = await console_store.recent_events(limit)
    except Exception as exc:
        raise common.unavailable("Audit log", exc) from exc
    events = []
    for row in rows:
        tokens = _int_or_none(row.get("d_final_tokens"))
        if tokens is None and (row.get("d_input_tokens") is not None or row.get("d_output_tokens") is not None):
            tokens = (_int_or_none(row.get("d_input_tokens")) or 0) + (_int_or_none(row.get("d_output_tokens")) or 0)
        events.append({"id": row["id"], "timestamp": _iso(row.get("timestamp")), "action": row["action"], "agent": _agent_label(row.get("actorId"), row.get("targetType"), row.get("targetId")),
                       "user_tier": row.get("d_tier"), "tokens_used": tokens, "status": row.get("d_status")})
    return {"events": events}


# ----------------------------------------------------------------------------------------------------------------------- GET /api/boardroom/pending
@router.get("/api/boardroom/pending")
async def boardroom_pending(x_internal_ceo_key: str | None = Header(default=None)):
    limited = _gate(x_internal_ceo_key, require_ceo_key, CEO_LIMIT_KEY)
    if limited is not None:
        return limited
    waiting = [job for job in list(boardroom.boardroom_jobs.values()) if job.status == boardroom.PENDING_APPROVAL]
    waiting.sort(key=lambda job: (job.created_at, job.job_id))  # the one that has waited longest first
    return {"jobs": [{"job_id": job.job_id, "query": _preview(job.query, JOB_QUERY_CHARS), "user_id": pseudonym(job.user_id), "created_at": _iso(job.created_at),
                      "status": job.status, "final_report_preview": _preview(job.draft_report, REPORT_PREVIEW_CHARS)} for job in waiting]}

