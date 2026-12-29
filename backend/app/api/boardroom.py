"""
THE BOARDROOM EXECUTION PATH (Tier 4 Consultation): an ASYNC endpoint that runs the executive team on one strategic question, checks the report with the COO, and delivers it. A COMMERCIAL caller
(consultation) is their own CEO: the report is theirs as soon as the COO gate passes. Only an INTERNAL caller's report is held for OUR CEO (Century Aqua AI's own use).

    POST /api/boardroom                    {query, user_tier, user_id}  ->  202 {job_id, status: "queued"} at once. The session runs in the background (asyncio.create_task).
    GET  /api/boardroom/{job_id}           the job's status; the report once it is delivered (consultation) or approved (internal).
    POST /api/boardroom/{job_id}/approve   the CEO's key (and X-Admin-Id): releases an INTERNAL job's report. A consultation job is never waiting for it (409).

LIFECYCLE   consultation:  queued -> running -> delivered                      (or failed, from running)
            internal:      queued -> running -> pending_approval -> approved   (or failed, from running)
  * queued / running       no report.
  * delivered              (consultation) the COO quality gate passed: final_report is returned at once. No CEO of ours is involved; the subscriber decides whether it satisfies them.
  * pending_approval       (internal) the session finished AND the COO quality gate passed. The caller sees the status and "Report is awaiting CEO review." and NO report.
  * approved               (internal) the CEO released it: final_report is returned. Who needs the CEO is decided in ONE place, needs_ceo_approval(job.tier), and it FAILS CLOSED: only a named
                           commercial tier skips the CEO; an internal, unknown or blank tier is held. THE COO GATE IS THE SAME FOR EVERY TIER and a report that fails it is not delivered (the one exception is the opt-in auto-approval rule below).
  * failed                 an error, a refusal, a gate that did not pass, or the 240 s timeout. The user gets a plain error and no report.
  The CEO's own key (X-Internal-CEO-Key) on GET also returns the DRAFT and the gate's verdict of a job that is pending_approval (to review it) or failed at the gate (to see why).

WHAT THE SESSION IS. ``chief_of_staff.orchestrate_request(query, "consultation", [], user_id=..., execute=True)``: classify, decompose into sub-tasks, make a Shared Context, run the executives in
parallel (parallel_executor), synthesize (the existing Sonnet synthesizer; no model change here). Then the COO QUALITY GATE judges the synthesis. Only a "passed" verdict is delivered (consultation) or reaches the CEO (internal).

THE COO QUALITY GATE reuses the consultation gate's own pieces (consult_quality_gate.GATE_SYSTEM_PROMPT and parse_gate_verdict, one council.call_model call per memo) and keeps its fail-closed rule:
approval needs a well-formed verdict with no violation; a rejection, a malformed reply, a timeout or a budget stop is NOT a pass. It does NOT reuse that gate's four-heading format check: the Chief of
Staff's synthesizer writes a different format, which that check would always reject. Code still checks, first and for free, that every executive that did not contribute is named in the report.

VERIFY AND RETRY (opt-in: ENABLE_SYNTHESIS_RETRY, default off; SYSTEM_MANUAL 8.13). When the COO MODEL rejects the memo with at least one violation, the synthesizer writes it ONCE more with those violations in its
prompt as things not to repeat and the same gate judges the new memo. At most one retry (the synthesizer refuses a second request for a run); the LATEST verdict is the one delivered or reported; with less than
RETRY_MIN_REMAINING_SECONDS left of the 240 s the retry is not started, and a printed line says why; a started retry is bounded by what is left. The gate is shown the same finding headers and the same clip as the memo writer (domain_blocks). Auto-approval, below, then judges the LATEST rejection.

AUTO-APPROVAL RULES (opt-in: ENABLE_GATE_AUTO_APPROVAL, default off; SYSTEM_MANUAL 8.8). When the COO MODEL rejects a report and every violation it listed is MINOR by orchestration/auto_approval_rules (a logical
inference, an over-generalisation, narrative smoothing), the rejection is overridden and the report goes on as if the gate had passed, with a note in it and the original verdict kept in the job's gate. Anything else stays
rejected: a major or unplaceable violation, a code check, an error, a rejection that lists no violation. EVERY decision is one AdminAuditLog row (``auto_approval_decision``); if that row cannot be written the report is NOT approved.

SECURITY. POST and GET are gated by INTERNAL_BOARDROOM_KEY (the platform's own server holds it; user_tier and user_id are THAT server's claims, as for the executives' endpoints): without a key a caller
could start Sonnet sessions with a self-declared tier. Only user_tier "consultation" is accepted (anything else is 403). A job is readable only by the user it was made for (X-User-Id), else 404.
Approval (an internal job only) needs INTERNAL_CEO_KEY, a different key, and X-Admin-Id to record who approved. Each key fails closed (503 until set).

HONEST LIMITS. (1) Jobs live in this process's memory: a restart loses them, and N instances would not share them (Render runs one). (2) The 240 s timeout marks the job failed and stops WAITING; the
Chief of Staff call is synchronous and runs in a worker thread that cannot be killed, so a session that overruns keeps running (and spending) in the background and its result is dropped. (3) The CTO is
not on the consultation roster: the live registry gates it at the internal tier. (4) Tokens: only the gate's call reports real tokens; the agents' own are in their AgentAuditLog rows, so the session
total is an ESTIMATE (characters / 4) and says so.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.api import cos_gateway
from app.api.security import require_actor, require_boardroom_key, require_ceo_key
from app.governance import db
from app.orchestration import authority, cos_synthesis, synthesizer
from app.orchestration import orchestration_ledger as cost_ledger
from app.orchestration.auto_approval_rules import AutoApprovalRules
from app.orchestration.auto_approval_rules import enabled as auto_approval_enabled

router = APIRouter()
logger = logging.getLogger(__name__)

REQUIRED_TIER = "consultation"  # the tier the PIPELINE runs at (the Chief of Staff decomposes and synthesizes only for enterprise and consultation), whoever the caller is
ALLOWED_TIERS = ("consultation", "internal")  # the callers POST /api/boardroom accepts: a subscriber (delivered at once) and Century Aqua AI's own staff (held for the CEO)
COMMERCIAL_TIERS = frozenset({"pro", "enterprise", "consultation"})  # the founder's directive: a paying subscriber is their own CEO, so none of OUR staff stands between them and their report
SESSION_TIMEOUT_SECONDS = 240.0
MAX_ACTIVE_JOBS = 3  # queued + running at once: each session is several Sonnet calls
MAX_JOBS = 500  # jobs kept in memory; the oldest finished ones go first
MAX_QUERY_CHARS = 4000  # council.MAX_QUERY_CHARS, the pipeline's own limit
AUDIT_QUERY_CHARS = 1000
AUDIT_ACTION, APPROVAL_ACTION = "boardroom_session", "boardroom_approval"
DELIVERED_ACTION, AWAITING_ACTION = "boardroom_delivered", "boardroom_awaiting_ceo_approval"  # the decision row written after the session row: who has the report now
COST_ESTIMATE_ACTION = "boardroom_cost_estimate"  # one row per launch attempt when cost tracking is on: the estimate, the budget and whether the session was let through
MAX_COST_ENV, DEFAULT_MAX_COST_USD = "BOARDROOM_MAX_COST", 5.0  # dollars one session may be ESTIMATED to cost before it is refused with HTTP 402
AUTO_APPROVAL_ACTION = "auto_approval_decision"  # one row per COO REJECTION the auto-approval rules looked at (ENABLE_GATE_AUTO_APPROVAL): counts, violation types and the decision; never the violations' text
AUDIT_ACTOR, AUDIT_TARGET = "ai_boardroom", "BoardroomJob"
AUDIT_TIMEOUT_SECONDS = 3.0
CHARS_PER_TOKEN = 4
PENDING_NOTE = "Report is awaiting CEO review."
FAILED_GENERIC = "The boardroom session could not produce a report. No report was delivered."
QUEUED, RUNNING, PENDING_APPROVAL, APPROVED, DELIVERED, FAILED = "queued", "running", "pending_approval", "approved", "delivered", "failed"
ACTIVE = (QUEUED, RUNNING)
USER_REJECTED, REFINEMENT_REQUESTED = "rejected_by_user", "refinement_requested"  # the user's decisions on a recommendation (ENABLE_USER_AUTHORITY)
DECISION_ACTION = "boardroom_user_decision"
MISSING_USER_ID = {"error": "missing_user_id", "message": "Send the job owner's user_id in the X-User-Id HTTP header, not in the request body."}  # the 400 body of /decision when the header is absent: a developer's first instinct is the body, which is ignored
RECOMMENDATION_PENDING_NOTE = "This is a recommendation, not a decision. Read it with the COO audit notes, then accept, reject or ask for refinement."
RELEASED = (APPROVED, DELIVERED)  # the two states in which the report is the owner's to read
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass
class Job:
    job_id: str
    user_id: str
    query: str
    status: str = QUEUED
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None  # a plain, safe sentence: never an exception's text
    draft_report: str | None = None  # the synthesis: visible to the CEO key only, until (and unless) it is approved
    final_report: str | None = None  # set ONLY by approval
    gate: dict[str, Any] | None = None
    plan: dict[str, Any] = field(default_factory=dict)
    token_count: dict[str, Any] = field(default_factory=dict)
    audit_id: int | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    audit_notes: dict[str, Any] | None = None  # ENABLE_USER_AUTHORITY: the COO's audit as the user reads it (None when the switch is off or no usable verdict)
    decision: str | None = None  # the user's decision on the recommendation, once made
    decided_at: str | None = None
    tier: str = "internal"  # the CALLER's tier: it alone decides whether our CEO must release the report. The DEFAULT is the held one, so a Job made without a tier fails closed


boardroom_jobs: dict[str, Job] = {}  # in-memory for now (a restart loses it); Redis or a table later
_tasks: set[asyncio.Task] = set()  # a strong reference to every running session: the loop keeps only a WEAK one, so an unreferenced task can be collected mid-run


def needs_ceo_approval(tier: Any) -> bool:
    """Must OUR CEO release this caller's report? FAIL CLOSED: only a tier named in COMMERCIAL_TIERS skips the CEO. Internal, unknown, blank or not-text tiers are held. Pure."""
    return not (isinstance(tier, str) and tier.strip().lower() in COMMERCIAL_TIERS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def active_count() -> int:
    return sum(1 for j in boardroom_jobs.values() if j.status in ACTIVE)


def _evict() -> None:
    """Keep at most MAX_JOBS: drop the OLDEST finished jobs first. A job still queued or running is never dropped."""
    while len(boardroom_jobs) >= MAX_JOBS:
        done = [j for j in boardroom_jobs.values() if j.status not in ACTIVE]
        if not done:
            return
        del boardroom_jobs[min(done, key=lambda j: j.created_at).job_id]


# ----------------------------------------------------------------------------------------------------------------------- the audit trail (AdminAuditLog)
def _insert_audit_sync(action: str, actor: str, target_id: str, details: dict[str, Any]) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING id',
                    (actor, action, AUDIT_TARGET, target_id[:60], db.json_param(details)))
        return int(cur.fetchone()[0])


async def _audit(action: str, actor: str, job_id: str, details: dict[str, Any]) -> int | None:
    """One AdminAuditLog row. Returns its id, or None when the database is not configured or the write failed. NEVER RAISES and never waits more than AUDIT_TIMEOUT_SECONDS."""
    if not db.is_configured():
        logger.warning("boardroom: no database, so the %s row for %s was not written", action, job_id)
        return None
    try:
        return await asyncio.wait_for(db.run(_insert_audit_sync, action, actor, job_id, details), timeout=AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.error("boardroom: the %s row for %s could not be written (%s)", action, job_id, type(exc).__name__)
        return None


# ----------------------------------------------------------------------------------------------------------------------- the COO quality gate
def _label(agent: Any) -> str:
    return str(agent or "").upper()


def check_gaps_disclosed(report: str, parallel: dict[str, Any]) -> list[dict[str, str]]:
    """One violation for every executive that did NOT contribute (not completed) and is not named in the report. A COMPLETED agent needs no mention. Pure; code, no model."""
    text = (report or "").casefold()
    out: list[dict[str, str]] = []
    for result in (parallel or {}).get("results") or []:
        if not isinstance(result, dict) or result.get("status") == "completed":
            continue
        agent = str(result.get("assigned_agent") or "")
        if agent and not re.search(rf"\b{re.escape(agent.casefold())}\b", text):
            out.append({"type": "gap_not_disclosed", "detail": f"the report never mentions {_label(agent)}, which did not contribute ({result.get('status')})"})
    return out


def domain_blocks(parallel: dict[str, Any]) -> list[str]:
    """The executives' answers as the gate's DATA blocks (the same <domain_answer> shape the consultation gate reads), scrubbed so no answer can close or forge a block. Each block carries the SAME
    header line and the SAME clip the memo writer was shown (synthesizer.finding_header and per_finding_chars), INCOMPLETE and CLIPPED included, so the gate judges the memo against what the writer
    saw and a sentence the header supports is not an invention to it. Pure."""
    from app.agents import consult_synthesis as synthesis
    from app.orchestration import synthesizer

    items = synthesizer.items_from_parallel(parallel)
    per_finding = synthesizer.per_finding_chars(len(items))
    blocks = []
    for item in items:
        domain = synthesis._scrub(str(item.get("description") or ""))[:200]
        header = synthesis._scrub(synthesizer.finding_header(item, per_finding))
        blocks.append(f'<domain_answer agent="{_label(item.get("agent"))}" domain="{domain}">\nHEADER: {header}\n{synthesis._scrub(item["answer"][:per_finding])}\n</domain_answer>')
    return blocks


HEADER_NOTE = ("Each domain answer starts with a HEADER line, written by code and also shown to the memo writer. In it, INCOMPLETE means the answer was cut at a length limit and CLIPPED means only the first part "
               "of a longer answer was shown. A memo that says so about a finding is faithful when the header says so, and a memo that says a finding was cut off when its header does not say INCOMPLETE is not.")


def gate_prompt(query: str, blocks: list[str], parallel: dict[str, Any], report: str) -> str:
    """The user message for the COO: the question, the executives' answers (each with its header), who did not answer, and the report. Pure."""
    from app.agents import consult_quality_gate as gate
    from app.agents import consult_synthesis as synthesis

    uncovered = [f"- {_label(r.get('assigned_agent'))}: {r.get('status')}" for r in (parallel or {}).get("results") or [] if isinstance(r, dict) and r.get("status") != "completed"]
    return "\n\n".join([f"QUESTION:\n{synthesis._scrub(query)}", "DOMAIN ANSWERS:\n" + HEADER_NOTE + "\n\n" + "\n\n".join(blocks), "DOMAINS NOT COVERED:\n" + ("\n".join(uncovered) if uncovered else "none"),
                        f"MEMO TO REVIEW:\n<memo>\n{gate._scrub_memo(report)}\n</memo>",
                        "Check the memo against the domain answers now, following your instructions, and return the JSON verdict only."])


def _gate_result(status: str, reason: str, *, violations: list | None = None, decided_by: str | None = None, reply: Any = None, error: str | None = None) -> dict[str, Any]:
    tokens_in, tokens_out = getattr(reply, "input_tokens", 0) or 0, getattr(reply, "output_tokens", 0) or 0
    return {"status": status, "reason": reason, "violations": violations or [], "decided_by": decided_by, "error": error, "calls": 1 if reply is not None else 0,
            "input_tokens": tokens_in, "output_tokens": tokens_out, "total_tokens": tokens_in + tokens_out}


async def coo_quality_gate(query: str, parallel: dict[str, Any], report: str) -> dict[str, Any]:
    """
    THE COO QUALITY GATE, fail closed: {status: passed | rejected | error, reason, violations, decided_by (code | coo_model), calls, tokens}. Only "passed" reaches the CEO.
    Code checks first (free, no model call); then ONE council.call_model call with the consultation gate's own prompt and strict verdict parser. This function never retries: the ONE optional retry of the MEMO (ENABLE_SYNTHESIS_RETRY) is _retry_once. NEVER RAISES.
    """
    from app.agents import consult_quality_gate as gate
    from app.agents import council

    if not isinstance(report, str) or not report.strip():
        return _gate_result("error", "there is no report to review", error="no report")
    defects = check_gaps_disclosed(report, parallel)
    if defects:
        return _gate_result("rejected", "the report failed a code check, so it was not sent to the COO: " + "; ".join(d["detail"] for d in defects)[:300], violations=defects, decided_by="code")
    blocks = domain_blocks(parallel)
    if not blocks:
        return _gate_result("error", "the quality gate could not reach a verdict: no executive answers to compare the report with", error="no executive answers")
    try:
        reply = await council.call_model(gate.GATE_SYSTEM_PROMPT, gate_prompt(query, blocks, parallel, report), max_tokens=gate.GATE_MAX_TOKENS, budget=council.Budget(), keep=0,
                                         timeout=council.CALL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return _gate_result("error", "the quality gate could not reach a verdict: the call timed out", error="timeout")
    except council.BudgetExceeded:
        return _gate_result("error", "the quality gate could not reach a verdict: budget", error="budget")
    except Exception as exc:  # only the type: the provider's text can carry request data
        return _gate_result("error", f"the quality gate could not reach a verdict: call failed ({type(exc).__name__})", error=type(exc).__name__)
    if reply.truncated or reply.stop_reason == "refusal" or not (reply.text or "").strip():
        return _gate_result("error", "the quality gate could not reach a verdict: the reply was cut off, refused or empty", reply=reply, error="unusable reply")
    verdict = gate.parse_gate_verdict(reply.text)
    if verdict.failure:  # no usable verdict is never an approval
        return _gate_result("error", f"the quality gate could not reach a verdict: {verdict.failure}", reply=reply, error=verdict.failure)
    if verdict.approved:
        return _gate_result("passed", verdict.reason, decided_by="coo_model", reply=reply)
    return _gate_result("rejected", verdict.reason, violations=verdict.violations, decided_by="coo_model", reply=reply)


# ----------------------------------------------------------------------------------------------------------------------- the session
def estimate_tokens(text: str) -> int:
    return max(0, len(text or "")) // CHARS_PER_TOKEN


def token_count(query: str, parallel: dict[str, Any], report: str, gate: dict[str, Any] | None) -> dict[str, Any]:
    """The session's token count. The GATE's tokens are the API's own; the agents' and the synthesizer's are ESTIMATED from the text (characters / 4): their real counts are in each agent's
    AgentAuditLog row, and the synthesizer reports none. So ``total`` is an estimate and ``basis`` says so."""
    outputs = sum(estimate_tokens(str(r.get("output") or "")) for r in (parallel or {}).get("results") or [] if isinstance(r, dict))
    synth_out, gate_total = estimate_tokens(report or ""), int((gate or {}).get("total_tokens") or 0)
    return {"estimated_input": estimate_tokens(query), "estimated_agent_output": outputs, "estimated_synthesis_output": synth_out, "gate_total": gate_total,
            "total": estimate_tokens(query) + outputs + synth_out + gate_total,
            "basis": "estimate: the gate's tokens are the API's own; everything else is characters / 4 (the agents' real counts are in their AgentAuditLog rows)"}


def _plan_facts(plan: dict[str, Any]) -> dict[str, Any]:
    """The plan's facts for the job and the audit row: ids, statuses and counts. No query, no answer, no routing notes (they can carry request text)."""
    parallel = plan.get("parallel_execution") if isinstance(plan.get("parallel_execution"), dict) else {}
    return {"status": plan.get("status"), "query_type": plan.get("query_type"), "execution_mode": plan.get("execution_mode"), "selected_agents": list(plan.get("selected_agents") or [])[:8],
            "parallel_status": parallel.get("status"), "sub_task_count": parallel.get("sub_task_count"), "completed_count": parallel.get("completed_count"),
            "agents": [{"agent": r.get("assigned_agent"), "status": r.get("status")} for r in parallel.get("results") or [] if isinstance(r, dict)][:8],
            "synthesis_status": (plan.get("synthesis") or {}).get("status") if isinstance(plan.get("synthesis"), dict) else None}


def _orchestrate(query: str, user_id: str) -> dict[str, Any]:
    """The Chief of Staff's full run: orchestrate_request(query, "consultation", history=[], user_id, execute=True). Synchronous (it blocks on the SDK), so it is called from a worker
    thread. Imported here, so a failed import is a failed job, not a failed app."""
    from app.orchestration.chief_of_staff import orchestrate_request

    return orchestrate_request(query, REQUIRED_TIER, history=[], user_id=user_id, execute=True)


async def _finish(job: Job, details: dict[str, Any]) -> None:
    """Write the session's AdminAuditLog row (query, job_id, final token count) and remember its id. Never raises."""
    gate = {k: job.gate.get(k) for k in ("status", "decided_by", "calls", "total_tokens")} if job.gate else None
    row = {"job_id": job.job_id, "query": job.query[:AUDIT_QUERY_CHARS], "user_id": job.user_id, "tier": job.tier, "status": job.status, "error": job.error,
           "final_token_count": job.token_count.get("total"), "token_count": job.token_count, "gate": ({**gate, "retry": job.gate["retry"]} if gate and isinstance(job.gate, dict) and job.gate.get("retry") else gate), "plan": job.plan, "started_at": job.started_at, "finished_at": job.finished_at, **details}
    job.audit_id = await _audit(AUDIT_ACTION, AUDIT_ACTOR, job.job_id, row)


async def _decision(job: Job, action: str) -> None:
    """The delivery decision, as its own AdminAuditLog row (after the session row): ``boardroom_delivered`` (the subscriber has the report) or ``boardroom_awaiting_ceo_approval`` (an internal report is held).
    Ids, a tier, a status and the gate's verdict: never the report. Never raises."""
    await _audit(action, AUDIT_ACTOR, job.job_id, {"job_id": job.job_id, "user_id": job.user_id, "tier": job.tier, "status": job.status, "requires_ceo_approval": job.status == PENDING_APPROVAL,
                                                    "gate_status": (job.gate or {}).get("status"), "gate_decided_by": (job.gate or {}).get("decided_by"), "session_audit_id": job.audit_id})


async def _fail(job: Job, why: str, *, details: dict[str, Any]) -> None:
    job.status, job.error, job.finished_at = FAILED, why, _now()
    job.final_report = None  # a failed job never carries a deliverable
    await _finish(job, details)


def _elapsed(began: float) -> float:
    return round(time.monotonic() - began, 1)


RETRY_MIN_REMAINING_SECONDS = 60.0  # was 150: a first verdict after ~90 s (the usual case: decompose, five specialists, conflict check, synthesis, gate) then never retried, and said nothing. A synthesis is typically 20-60 s and a gate call ~10 s; the retry is ALSO bounded by what is left (RETRY_SAFETY_SECONDS), so starting it cannot cost a finished first verdict
RETRY_SAFETY_SECONDS = 5.0
RETRY_ACTION = "synthesis_retry"


def _retry_skip_reason(gate: dict[str, Any], began: float) -> str | None:
    """None when the memo should be retried ONCE; else a short fixed reason it is not (a label, never text). Retry only when ENABLE_SYNTHESIS_RETRY is on, the COO MODEL rejected the memo with at least one
    violation (not a code check, an error or a pass) and at least RETRY_MIN_REMAINING_SECONDS of the session limit are left. Pure."""
    try:
        if gate.get("status") != "rejected":
            return "gate_not_rejected"
        if not synthesizer.retry_enabled():
            return "flag_off"
        if gate.get("decided_by") != "coo_model":
            return "decided_by_%s" % gate.get("decided_by")
        if not gate.get("violations"):
            return "no_violations"
        left = SESSION_TIMEOUT_SECONDS - (time.monotonic() - began)
        return None if left >= RETRY_MIN_REMAINING_SECONDS else "time_left_%ds_under_%ds" % (max(0, int(left)), int(RETRY_MIN_REMAINING_SECONDS))
    except Exception:
        return "check_failed"


def _should_retry(gate: dict[str, Any], began: float) -> bool:
    return _retry_skip_reason(gate, began) is None


def _with_retry_facts(gate: dict[str, Any], first: dict[str, Any], *, regenerated: bool) -> dict[str, Any]:
    """The gate dict of a retried session: the LAST verdict, its token counts added to the first call's, and a ``retry`` record of counts and violation TYPES only (never their text)."""
    keys = ("input_tokens", "output_tokens", "total_tokens", "calls")
    summed = {k: int(first.get(k) or 0) + int(gate.get(k) or 0) for k in keys}
    return {**gate, **summed, "retry": {"attempted": True, "regenerated": regenerated, "first_status": first.get("status"), "first_violation_count": len(first.get("violations") or []),
                                        "first_violation_types": [str(v.get("type")) for v in first.get("violations") or [] if isinstance(v, dict)][:8]}}


async def _retry_once(job: Job, parallel: dict[str, Any], report: str, first: dict[str, Any], run_id: Any) -> tuple[str, dict[str, Any]]:
    """
    THE ONE RETRY. The synthesizer writes the memo again with the gate's violations as things not to repeat (synthesizer.resynthesize, which can run once per run), and the SAME COO gate judges
    it. Returns (report, gate) of the LATEST attempt: a retry that passes is delivered; one that fails is the rejection, so a retried memo is never delivered on the strength of the first verdict.
    If nothing could be regenerated the first memo and its rejection stand. There is no third attempt: no loop. NEVER RAISES.
    """
    try:
        again = await synthesizer.resynthesize(run_id, first.get("violations"))
        if again is None or not isinstance(again.get("text"), str) or not again["text"].strip():
            print("boardroom retry: job=%s regenerated=False (the first rejection stands)" % job.job_id, flush=True)
            return report, _with_retry_facts(first, {}, regenerated=False)
        second = await coo_quality_gate(job.query, parallel, again["text"])
        print("boardroom retry: job=%s regenerated=True first_violations=%d second_status=%s second_violations=%d"
              % (job.job_id, len(first.get("violations") or []), second.get("status"), len(second.get("violations") or [])), flush=True)
        return again["text"], _with_retry_facts(second, first, regenerated=True)
    except Exception as exc:  # only the type
        logger.error("boardroom %s: the synthesis retry failed (%s); the first rejection stands", job.job_id, type(exc).__name__)
        return report, first


async def _retry_bounded(job: Job, parallel: dict[str, Any], report: str, first: dict[str, Any], run_id: Any, began: float) -> tuple[str, dict[str, Any]]:
    """_retry_once under what is LEFT of the session limit (less RETRY_SAFETY_SECONDS). Out of time, the first memo and its rejection stand and the retry is recorded as not regenerated. The model call runs in a
    worker thread that cannot be killed, so it may finish in the background and its result is dropped. NEVER RAISES."""
    left = max(1.0, SESSION_TIMEOUT_SECONDS - (time.monotonic() - began) - RETRY_SAFETY_SECONDS)
    try:
        return await asyncio.wait_for(_retry_once(job, parallel, report, first, run_id), timeout=left)
    except asyncio.TimeoutError:
        print("boardroom retry: job=%s regenerated=False (out of time after %.0f s; the first rejection stands)" % (job.job_id, left), flush=True)
        return report, _with_retry_facts(first, {}, regenerated=False)


async def _run_and_gate(job: Job, began: float) -> tuple[dict[str, Any], str, dict[str, Any]] | None:
    """The session proper: the Chief of Staff run, then the COO gate. Returns (parallel, report, gate), or None after failing the job (no report was produced)."""
    plan = await asyncio.to_thread(_orchestrate, job.query, job.user_id)
    plan = plan if isinstance(plan, dict) else {}
    job.plan = _plan_facts(plan)
    parallel = plan.get("parallel_execution") if isinstance(plan.get("parallel_execution"), dict) else {}
    report = plan.get("final_response")
    if plan.get("status") != "ready" or not isinstance(report, str) or not report.strip():
        job.token_count = token_count(job.query, parallel, "", None)
        await _fail(job, FAILED_GENERIC, details={"reason": "no_report", "elapsed_seconds": _elapsed(began)})
        return None
    if cos_synthesis.enabled():
        print("boardroom flow: specialists gathered, executive synthesis done (chars=%d); the COO gate reviews it next" % len(report), flush=True)
    run_id = (plan.get("synthesis") or {}).get("orchestration_run_id") if isinstance(plan.get("synthesis"), dict) else None
    try:
        gate = await coo_quality_gate(job.query, parallel, report)
        if gate.get("status") == "rejected":  # printed either way (logger.info never reaches Render): a retry that did not happen must say why
            why = _retry_skip_reason(gate, began)
            if why is not None:
                print("boardroom retry: job=%s skipped (%s) elapsed=%.0fs violations=%d" % (job.job_id, why, time.monotonic() - began, len(gate.get("violations") or [])), flush=True)
            else:
                report, gate = await _retry_bounded(job, parallel, report, gate, run_id, began)
    finally:
        synthesizer.forget(run_id)  # the remembered findings are for this one retry only
    cos_synthesis.flow_line(8, "coo gate", status=gate.get("status"), decided_by=gate.get("decided_by"), violations=len(gate.get("violations") or []), retried=bool(gate.get("retry")))
    return parallel, report, gate


_REVIEW_LINE = re.compile(r"(?mi)^[ \t>*_-]*recommendation for human review\s*:.*$")


def _auto_flag(gate: dict[str, Any] | None) -> dict[str, Any]:
    """{"auto_approved": True} for the session row of a job the auto-approval rules released, else {}: the audit trail then says which delivered reports the COO had rejected."""
    return {"auto_approved": True} if isinstance(gate, dict) and gate.get("auto_approved") else {}


def _with_auto_approval_note(report: str, minor_count: int) -> str:
    """The report with the auto-approval note put BEFORE its closing "Recommendation for human review:" line (Clause 0: that line stays last), or at the end when there is none. The note says how many
    issues the COO raised, that the rules called them all minor, and that the classification is a heuristic. It carries none of the violations' text."""
    note = (f"---\n**Note:** This report was auto-approved despite a COO rejection. The COO raised {minor_count} issue(s), and the automatic rules classed every one as minor (a logical inference, an over-generalisation "
            "or a paraphrase) and none as a fabrication. That classification is a heuristic, not a check: read the report with that in mind.")
    matches = list(_REVIEW_LINE.finditer(report))
    if not matches:
        return report.rstrip() + "\n\n" + note
    at = matches[-1].start()
    return report[:at].rstrip() + "\n\n" + note + "\n\n" + report[at:]


async def _apply_auto_approval(job: Job, gate: dict[str, Any], report: str) -> tuple[dict[str, Any], str]:
    """
    The auto-approval rules, applied to a COO REJECTION. Returns (gate, report): unchanged unless the rejection is overridden. Eligible only when ENABLE_GATE_AUTO_APPROVAL is on, the gate's status is
    "rejected", the COO MODEL made the decision (not a code check) and it listed at least one violation. It then writes ONE ``auto_approval_decision`` row, and the report is approved only when every violation
    is minor AND that row was written (no audit, no approval). NEVER RAISES: any error here leaves the rejection as it was.
    """
    try:
        violations = gate.get("violations") if isinstance(gate, dict) else None
        if (not auto_approval_enabled() or gate.get("status") != "rejected" or gate.get("decided_by") != "coo_model" or not isinstance(violations, list) or not violations):
            return gate, report
        approve, reason, meta = AutoApprovalRules.should_auto_approve(violations)
        row = {"job_id": job.job_id, "tier": job.tier, "coo_status": gate.get("status"), "auto_approved": approve, "reason": reason, "major_count": meta["major_count"],
               "minor_count": meta["minor_count"], "violation_types": meta["violation_types"], "kinds": meta["kinds"]}
        audit_id = await _audit(AUTO_APPROVAL_ACTION, AUDIT_ACTOR, job.job_id, row)
        if not approve:
            logger.warning("boardroom %s: COO rejected, NOT auto-approved (%d major violation(s))", job.job_id, meta["major_count"])
            return gate, report
        if audit_id is None:  # every auto-approval is audited, or it does not happen
            logger.error("boardroom %s: COO rejected with minor violations only, but the audit row could not be written, so it was NOT auto-approved", job.job_id)
            return gate, report
        logger.info("boardroom %s: COO rejected, auto-approved (%d minor violation(s), 0 major)", job.job_id, meta["minor_count"])
        released = {**gate, "status": "passed", "decided_by": "auto_approval_rules", "reason": f"auto_approved: {reason}", "auto_approved": True, "original_status": gate.get("status"),
                    "auto_approval_audit_id": audit_id}
        return released, _with_auto_approval_note(report, meta["minor_count"])
    except Exception as exc:  # only the type: the violations' text is model text
        logger.error("boardroom %s: the auto-approval check failed (%s); the rejection stands", job.job_id, type(exc).__name__)
        return gate, report


async def _session(job: Job) -> None:
    """
    The background task: run the session under ONE 240 s limit (the Chief of Staff run AND the gate share it), and leave the job in a terminal or waiting state.
    NEVER RAISES (an uncaught error becomes a failed job with a plain message, never a job stuck on "running").
    """
    job.status, job.started_at = RUNNING, _now()
    began = time.monotonic()
    try:
        try:
            out = await asyncio.wait_for(_run_and_gate(job, began), timeout=SESSION_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            job.token_count = token_count(job.query, {}, "", None)
            logger.error("boardroom %s: timed out after %.0f s", job.job_id, SESSION_TIMEOUT_SECONDS)
            await _fail(job, f"The boardroom session did not finish within {SESSION_TIMEOUT_SECONDS:.0f} seconds, so it was stopped. No report was delivered.",
                        details={"reason": "timeout", "timeout_seconds": SESSION_TIMEOUT_SECONDS, "elapsed_seconds": _elapsed(began)})
            return
        if out is None:  # _run_and_gate already failed the job
            return
        parallel, report, gate = out
        gate, report = await _apply_auto_approval(job, gate, report)  # a no-op unless ENABLE_GATE_AUTO_APPROVAL is on and the COO model rejected with violations
        job.gate, job.token_count, job.draft_report = gate, token_count(job.query, parallel, report, gate), report  # the draft is for the CEO's eyes only
        if authority.enabled():  # TRACK B (a deliverable for the user): the COO audits, the user decides
            if authority.is_hard_stop(gate):  # no verdict, or a code check failed: nothing sound to put in front of the user
                authority.say("hard stop", status=gate.get("status"), decided_by=gate.get("decided_by"), job=job.job_id)
                await _fail(job, FAILED_GENERIC, details={"reason": f"quality_gate_{gate['status']}", "elapsed_seconds": _elapsed(began)})
                return
            job.audit_notes = authority.audit_notes(gate)
            job.draft_report = authority.recommendation_text(report, job.audit_notes)  # the user reads a RECOMMENDATION with the COO's notes, never a bare report
            authority.say("coo audited, user decides", audit=(job.audit_notes or {}).get("status"), notes=(job.audit_notes or {}).get("note_count"), blocked=False, job=job.job_id)
            job.status, job.finished_at = PENDING_APPROVAL, _now()
            await _finish(job, {"reason": "awaiting_user_decision", "elapsed_seconds": _elapsed(began), "audit_status": (job.audit_notes or {}).get("status"), "audit_note_count": (job.audit_notes or {}).get("note_count"), **_auto_flag(gate)})
            await _decision(job, AWAITING_ACTION)
            return
        if gate["status"] != "passed":  # fail closed: a rejection or no verdict never reaches the CEO as a deliverable
            await _fail(job, FAILED_GENERIC, details={"reason": f"quality_gate_{gate['status']}", "elapsed_seconds": _elapsed(began)})
            return
        if needs_ceo_approval(job.tier):  # an INTERNAL caller (or any tier we do not recognise as a subscriber): the gate passed, now OUR CEO
            job.status, job.finished_at = PENDING_APPROVAL, _now()
            cos_synthesis.flow_line(9, "held for the CEO", tier=job.tier)
            await _finish(job, {"reason": "awaiting_ceo_approval", "elapsed_seconds": _elapsed(began), **_auto_flag(gate)})
            await _decision(job, AWAITING_ACTION)
        else:  # a SUBSCRIBER is their own CEO: the COO gate passed, so the report is theirs now
            job.status, job.final_report, job.finished_at = DELIVERED, report, _now()
            cos_synthesis.flow_line(9, "delivered", tier=job.tier, report_chars=len(report))
            await _finish(job, {"reason": "delivered", "elapsed_seconds": _elapsed(began), **_auto_flag(gate)})
            await _decision(job, DELIVERED_ACTION)
    except asyncio.CancelledError:
        job.status, job.error, job.finished_at = FAILED, "The boardroom session was cancelled. No report was delivered.", _now()
        raise
    except Exception as exc:  # only the type is kept: the text can carry the query
        logger.error("boardroom %s: the session failed (%s)", job.job_id, type(exc).__name__)
        await _fail(job, FAILED_GENERIC, details={"reason": "error", "error_type": type(exc).__name__, "elapsed_seconds": _elapsed(began)})


# ----------------------------------------------------------------------------------------------------------------------- the pre-launch cost check
# Doctrine 1.3 Law 3. ENABLE_ORCHESTRATION_COST_TRACKING (default OFF, read on every call) turns it on; with it off nothing here runs and a launch is exactly what it was.
def max_cost_usd() -> float:
    """The most one session may be ESTIMATED to cost: BOARDROOM_MAX_COST dollars, default 5.00. Unset, not a number, not finite or not above zero is the default (a typo never lifts the limit). Read on every call."""
    try:
        value = float(os.getenv(MAX_COST_ENV, "").strip())
    except ValueError:
        return DEFAULT_MAX_COST_USD
    return value if math.isfinite(value) and value > 0 else DEFAULT_MAX_COST_USD


def session_estimate() -> dict[str, Any]:
    """
    The ESTIMATED cost of one session, made BEFORE it starts and with NO model call. The real plan does not exist yet (the decomposer is a model call inside the run), so this prices the FULL TEAM the
    consultation tier can reach: every specialist the decomposer may name, at the limits code gives a sub-task by default, then the synthesis. It is an upper-ish estimate of the plan the decomposer
    proposes (it may name fewer), from the ledger's PROVISIONAL allowances (orchestration_ledger.ESTIMATE_*). It leaves out the COO gate's one small call. Not a measured price and not an invoice.
    """
    from app.orchestration.chief_of_staff import _constraints_for, _decomposer_agents  # imported when used, like _orchestrate: a failed import is a skipped check, never a failed app
    from app.orchestration.parallel_executor import MAX_SUB_TASKS

    agents = _decomposer_agents(REQUIRED_TIER)[:MAX_SUB_TASKS]
    plan = [{"sub_task_id": f"st-{index}", "assigned_agent": agent, "dependencies": [], "constraints": _constraints_for(agent)} for index, agent in enumerate(agents, 1)]
    return cost_ledger.estimate_plan_cost(plan, synthesize=True, tier=REQUIRED_TIER)


async def check_launch_cost(query: str, job_id: str) -> None:
    """
    The pre-launch cost check. With cost tracking on: estimate the session, compare it with max_cost_usd(), write ONE AdminAuditLog row (action ``boardroom_cost_estimate``: the numbers, the decision and the
    question only as a length and a short hash), and RAISE HTTPException 402 with the estimate when it is over the budget. With it off: a no-op. If the estimate itself cannot be made (a bug, never a user
    error) the failure is logged and the session goes ahead: whether that should refuse instead is an owner decision (SYSTEM_MANUAL 10.5). The audit write never raises and never blocks the launch.
    """
    if not cost_ledger.cost_tracking_enabled():
        return
    try:
        estimate, budget = session_estimate(), max_cost_usd()
    except Exception as exc:
        logger.error("boardroom: the pre-launch cost estimate failed (%s); the session goes ahead", type(exc).__name__)
        return
    total = estimate["projected_run_usd"]
    allowed = total <= budget
    text = query if isinstance(query, str) else ""
    await _audit(COST_ESTIMATE_ACTION, AUDIT_ACTOR, job_id, {
        "job_id": job_id, "decision": "allowed" if allowed else "refused", "tier": REQUIRED_TIER, "budget_usd": budget, "estimated_usd": total, "specialists_usd": estimate["specialists_usd"],
        "synthesis_usd": estimate["synthesis_usd"], "sub_task_count": estimate["sub_task_count"], "agents": [row["agent"] for row in estimate["sub_tasks"]], "tokens_total": estimate["tokens_total"],
        "basis": estimate["basis"], "query_chars": len(text), "query_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None})
    if not allowed:
        raise HTTPException(status_code=402, detail={"message": f"This boardroom session is estimated at ${total:.4f}, over the ${budget:.2f} budget for one session. No model call was made.",
                                                     "estimated_cost_usd": total, "budget_usd": budget, "estimate": estimate})


def enqueue_session(query: str, user_id: str, job_id: str | None = None, *, tier: str) -> Job:
    """Make the job, remember it and start its background session. The one place a session is queued (POST /api/boardroom and a consultation request to POST /api/cos both call it)."""
    _evict()
    job = Job(job_id=job_id or str(uuid.uuid4()), user_id=user_id, query=query.strip(), created_at=_now(), tier=tier)
    boardroom_jobs[job.job_id] = job
    task = asyncio.create_task(_session(job))
    _tasks.add(task)  # the loop holds only a weak reference to a task
    task.add_done_callback(_tasks.discard)
    return job


async def launch_session(query: str, user_id: str) -> Job:
    """
    Queue one session on behalf of ANOTHER endpoint (POST /api/cos, for a consultation caller: every consultation-tier question goes through this module's governance). The same capacity limit and
    the same pre-launch cost check as POST /api/boardroom. RAISES HTTPException 429 (busy) or 402 (over budget). The caller has already screened the question (the immune system) and checked its key.
    """
    if active_count() >= MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail="The boardroom is busy with other sessions. Try again shortly.", headers={"Retry-After": "60"})
    job_id = str(uuid.uuid4())
    await check_launch_cost(query, job_id)
    return enqueue_session(query, user_id, job_id, tier=REQUIRED_TIER)  # POST /api/cos hands over consultation callers only: a subscriber


# ----------------------------------------------------------------------------------------------------------------------- the endpoints
class BoardroomRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_CHARS)  # the strategic question
    user_tier: str = Field(..., min_length=1, max_length=32)  # must be "consultation"
    user_id: str = Field(..., pattern=r"^[A-Za-z0-9_.:@+\-]{1,100}$")  # who owns the job (the same id format as every actor header)


def _view(job: Job, *, ceo: bool) -> dict[str, Any]:
    """What a caller may see. final_report exists ONLY once the report is released: delivered at once (consultation) or approved by the CEO (internal). The CEO's own key also sees the draft and the gate's verdict."""
    out: dict[str, Any] = {"job_id": job.job_id, "status": job.status, "final_report": job.final_report if job.status in RELEASED else None, "audit_id": job.audit_id,
                           "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at}
    if job.status == PENDING_APPROVAL:
        out["note"] = RECOMMENDATION_PENDING_NOTE if (authority.enabled() and job.audit_notes is not None) else PENDING_NOTE
    if authority.enabled() and job.audit_notes is not None:
        out["audit_notes"] = job.audit_notes  # the COO's findings, transparent to the user
        if job.status in (PENDING_APPROVAL, USER_REJECTED, REFINEMENT_REQUESTED):
            out["recommendation"] = job.draft_report  # the user reads it BEFORE deciding
        if job.decision:
            out["decision"], out["decided_at"] = job.decision, job.decided_at
    if job.status == FAILED:
        out["error"] = job.error
    if job.status == APPROVED:
        out["approved_at"] = job.approved_at
    if ceo:
        out.update({"draft_report": job.draft_report, "gate": job.gate, "token_count": job.token_count, "user_id": job.user_id, "approved_by": job.approved_by})
    return out


def _job_or_404(job_id: str) -> Job:
    job = boardroom_jobs.get(job_id) if _UUID.match(job_id or "") else None
    if job is None:
        raise HTTPException(status_code=404, detail="No such boardroom job.")
    return job


@router.post("/api/boardroom", status_code=202)
async def start_boardroom(request: BoardroomRequest, x_internal_boardroom_key: str | None = Header(default=None)):
    """Queue one boardroom session and answer AT ONCE with {job_id, status: "queued"}. The session runs in the background."""
    require_boardroom_key(x_internal_boardroom_key)  # before anything else: no key, no session, no model call
    tier = request.user_tier.strip().lower()
    if tier not in ALLOWED_TIERS:
        raise HTTPException(status_code=403, detail=f"The boardroom is available to the {REQUIRED_TIER} tier only.")  # (internal staff may call it too; the message is the subscriber-facing one)
    if not request.query.strip():
        raise HTTPException(status_code=422, detail="query must not be blank.")
    if active_count() >= MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail="The boardroom is busy with other sessions. Try again shortly.", headers={"Retry-After": "60"})
    # IMMUNE SYSTEM (Doctrine Part 5.2): the prompt-injection screen, before a job is queued and before any model call: a blocked question never takes one of the MAX_ACTIVE_JOBS slots.
    # A no-op while ENABLE_IMMUNE_SYSTEM is off (cos_gateway.immune_blocked). The full run screens again (orchestrate_request, execute=True): the second look is defence in depth.
    if await cos_gateway.immune_blocked(request.query.strip(), REQUIRED_TIER):
        raise HTTPException(status_code=400, detail=cos_gateway.IMMUNE_BLOCK_DETAIL)
    job_id = str(uuid.uuid4())
    await check_launch_cost(request.query.strip(), job_id)  # Law 3: the estimate against the budget, BEFORE a job is made or a model is called (a no-op unless cost tracking is on)
    job = enqueue_session(request.query.strip(), request.user_id, job_id, tier=tier)
    return {"job_id": job.job_id, "status": QUEUED}


@router.get("/api/boardroom/{job_id}")
async def boardroom_status(job_id: str, x_internal_boardroom_key: str | None = Header(default=None), x_internal_ceo_key: str | None = Header(default=None),
                           x_user_id: str | None = Header(default=None)):
    """The job's status. The owner (the Boardroom key plus X-User-Id) sees the report once it is released (delivered, or approved for an internal job); the CEO's key sees the draft too."""
    if x_internal_ceo_key is not None:
        require_ceo_key(x_internal_ceo_key)
        return _view(_job_or_404(job_id), ceo=True)
    require_boardroom_key(x_internal_boardroom_key)
    owner = require_actor(x_user_id, "X-User-Id", required=True)
    job = _job_or_404(job_id)
    if job.user_id != owner:  # another user's job looks exactly like one that does not exist
        raise HTTPException(status_code=404, detail="No such boardroom job.")
    return _view(job, ceo=False)


class DecisionRequest(BaseModel):
    decision: str = Field(..., min_length=1, max_length=16)  # accept | reject | refine
    comment: str | None = Field(default=None, max_length=1000)  # the user's own words; kept as a LENGTH in the audit row, never the text


@router.post("/api/boardroom/{job_id}/decision")
async def decide_boardroom(job_id: str, request: DecisionRequest, x_internal_boardroom_key: str | None = Header(default=None), x_user_id: str | None = Header(default=None)):
    """
    THE USER'S DECISION on a recommendation (ENABLE_USER_AUTHORITY; 404 with the switch off, so nothing is exposed that is not live). The owner (the Boardroom key plus X-User-Id) says ``accept`` (the
    recommendation is released as the final report), ``reject`` (closed; no report is released) or ``refine`` (recorded as a request: nothing is rerun here). Only a job in pending_approval can be decided,
    once (409 otherwise), and only by the user it was made for (another user's job looks like one that does not exist). Audited: ids, the decision and the audit status, never the report or the comment. A missing X-User-Id is a 400 whose body says to send it in the header, not the body (MISSING_USER_ID); a wrong or unknown owner is still a 404.
    """
    if not authority.enabled():
        raise HTTPException(status_code=404, detail="Not found.")
    require_boardroom_key(x_internal_boardroom_key)  # the key first: a caller without it learns nothing, not even what header to send
    if not x_user_id:
        raise HTTPException(status_code=400, detail=dict(MISSING_USER_ID))  # only an ABSENT header: a malformed one still gets require_actor's answer below, and a WRONG owner is still a 404
    owner = require_actor(x_user_id, "X-User-Id", required=True)
    job = _job_or_404(job_id)
    if job.user_id != owner:
        raise HTTPException(status_code=404, detail="No such boardroom job.")
    choice = authority.validate_decision(request.decision)
    if choice is None:
        raise HTTPException(status_code=422, detail="decision must be accept, reject or refine.")
    if job.status != PENDING_APPROVAL or not job.draft_report or job.audit_notes is None:
        raise HTTPException(status_code=409, detail=f"The job is {job.status}; only a recommendation in {PENDING_APPROVAL} can be decided.")
    job.decided_at = _now()  # no await between the check and the change: two decisions cannot both pass
    if choice == "accept":
        job.status, job.final_report, job.decision, job.approved_by, job.approved_at = APPROVED, job.draft_report, authority.ACCEPTED, owner, job.decided_at
    elif choice == "reject":
        job.status, job.decision, job.final_report = USER_REJECTED, authority.REJECTED, None
    else:
        job.status, job.decision, job.final_report = REFINEMENT_REQUESTED, authority.REFINE_REQUESTED, None
    authority.say("user decided", decision=choice, audit=(job.audit_notes or {}).get("status"), notes=(job.audit_notes or {}).get("note_count"), job=job.job_id)
    audit_id = await _audit(DECISION_ACTION, owner, job.job_id, {"job_id": job.job_id, "user_id": job.user_id, "decision": choice, "status": job.status, "audit_status": (job.audit_notes or {}).get("status"),
                                                                  "audit_note_count": (job.audit_notes or {}).get("note_count"), "comment_chars": len(request.comment or ""), "session_audit_id": job.audit_id})
    return {"job_id": job.job_id, "status": job.status, "decision": job.decision, "decided_at": job.decided_at, "final_report": job.final_report, "decision_audit_id": audit_id}


@router.post("/api/boardroom/{job_id}/approve")
async def approve_boardroom(job_id: str, x_internal_ceo_key: str | None = Header(default=None), x_admin_id: str | None = Header(default=None)):
    """The CEO releases an INTERNAL report that PASSED the COO gate. Only a job in pending_approval can be approved: the CEO key cannot release a failed or still-running one, and a consultation job is already delivered (409)."""
    require_ceo_key(x_internal_ceo_key)
    approver = require_actor(x_admin_id, "X-Admin-Id", required=True)
    job = _job_or_404(job_id)
    if job.status != PENDING_APPROVAL or not job.draft_report:
        raise HTTPException(status_code=409, detail=f"The job is {job.status}; only a job in {PENDING_APPROVAL} can be approved.")
    job.status, job.final_report, job.approved_by, job.approved_at = APPROVED, job.draft_report, approver, _now()  # no await since the check: two approvals cannot both pass
    audit_id = await _audit(APPROVAL_ACTION, approver, job.job_id, {"job_id": job.job_id, "user_id": job.user_id, "approved_by": approver, "approved_at": job.approved_at,
                                                                     "session_audit_id": job.audit_id, "gate_status": (job.gate or {}).get("status")})
    return {"job_id": job.job_id, "status": APPROVED, "ready_for_delivery": True, "approved_by": approver, "approved_at": job.approved_at, "approval_audit_id": audit_id}
