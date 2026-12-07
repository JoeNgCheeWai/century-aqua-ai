"""
POST /api/authorization/{audit_id}/approve and /reject: record a human's decision on an agent's authorization request
(Phase 6, Mission Control). Internal only.

WHAT THIS IS. The CTO (code or system changes) and the CMO (publishing or changing something public) never act: each
answer that proposes an action stores an ``authorizationRequest`` in AgentAuditLog and leaves ``humanAction`` Pending.
These two endpoints are where a person decides. They set AgentAuditLog.humanAction to Approved or Rejected and record WHEN
(humanActionAt) and BY WHOM (humanActionBy, from the X-Admin-Id header).

WHAT APPROVING DOES (Phase 6.6). Approving always records the decision first, and that record stands on its own. Then, ONLY if
the request carries a valid ``execution_plan`` (branch, files, PR title and body, written by the CTO or CMO), the tool router
(app/agents/tools.py) opens a PULL REQUEST: create branch, write the files, open the PR. That is all it can do. It never
merges, never writes to the default branch and never deploys: a human merges the pull request (or does not), and CI checks
that it builds first. A request WITHOUT a plan behaves exactly as before: nothing is executed.

THE EXECUTION RULES (enforced here and in the tool router, not left to the agent)
    * the decision is recorded BEFORE anything runs; a failure to execute never undoes or blocks the decision
    * ONCE ONLY: execution is claimed with one atomic UPDATE, so two clicks, a retry or a crash cannot open two pull requests
    * the plan is re-validated from the stored copy right before it runs (the database copy is not trusted on its own)
    * the first failing step stops the run and is reported with the steps that did finish; nothing is retried
    * the outcome (status, steps, PR URL, error) is written back into the audit row's authorizationRequest under
      ``execution``, so Mission Control shows it. ``executed`` stays false: the CHANGE is not live until a human merges the PR
    * a rejection never executes anything

THE LEARNING LOOP (after the decision is recorded, and only for an approval). A short summary of the approved strategy is saved to
ApprovedStrategies (app/governance/strategy_store.py) so the agent that proposed it can recall it later as past experience. It never
blocks or undoes the decision, and it saves nothing for a rejection. The response says what happened under ``strategy_memory``.

The agent's original ``timestamp`` is never rewritten (Clause 6), which is why the decision time has its own column.

RULES (enforced inside one atomic UPDATE, so two people acting at once cannot both win)
    only a row whose authorizationRequest is not null          otherwise 409
    only while humanAction is Pending                          otherwise 409 (a decision is final here)
    404 for an id that does not exist

KEY. INTERNAL_COUNCIL_KEY in X-Internal-Council-Key, checked first. X-Admin-Id (who is deciding) is REQUIRED, exactly like
the kill switch: a state change must be attributable.

503 if the database is not configured or the add_human_action_audit migration (humanActionAt, humanActionBy) is not applied.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app.agents import tools
from app.agents.execution_plan import redact_secrets
from app.api.security import require_actor, require_council_key
from app.governance import admin_store, db, strategy_store
from app.memory import controller as memory_controller

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_REASON_CHARS = 1000  # a stored rejection reason is cut here (never refused: a long reason must not stop the rejection)


class RejectBody(BaseModel):
    """
    The OPTIONAL body of POST /api/authorization/{id}/reject. A call with no body, an empty body or ``{}`` behaves exactly as before: the request is rejected
    and no reason is stored. ``reason`` is WHY, so the CTO can read it back (get_rejection_feedback) instead of a person explaining it again.
    """

    reason: str | None = None


def _clean_reason(reason: str | None) -> str | None:
    """The reason as it is stored: trimmed, secrets masked, capped. None when there is nothing to store (absent, not text, or blank)."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    return redact_secrets(reason.strip())[:MAX_REASON_CHARS]


_NOTE = "Decision recorded. Nothing was executed: a human must carry out the proposed change."
_NOTE_PR = "Decision recorded and a pull request was opened. It is NOT merged: a human must review and merge it."
_NOTE_PR_FAILED = "Decision recorded, but the pull request could not be completed. Nothing is merged. See the details."


async def _execute_if_planned(audit_id: int, actor: str, agent_id: str) -> dict[str, Any] | None:
    """
    After an APPROVAL: run the stored execution_plan, if there is one, and store the outcome. Returns the outcome (shown in the
    API response), or None when the request had no plan. NEVER raises: whatever happens here, the decision already stands.
    """
    try:
        request = await admin_store.read_authorization_request(audit_id)
        plan = request.get("execution_plan") if request else None
        if not isinstance(plan, dict):
            return None  # no plan: exactly the old behaviour, nothing executed
        if not await admin_store.claim_execution(audit_id):
            return {"status": "already_claimed", "steps": [], "pr_url": None, "branch": None,
                    "error": "this approval has already been executed (or is being executed); nothing was run again"}
        footer = f"Opened by the AI_{agent_id.upper()} workflow after {actor} approved audit entry #{audit_id}. Not merged."
        outcome = await asyncio.to_thread(tools.run_execution_plan, plan, footer)
    except Exception as exc:
        logger.error("authorization: execution failed unexpectedly (%s)", type(exc).__name__)
        outcome = {"status": "failed", "steps": [], "pr_url": None, "branch": None, "error": f"unexpected error ({type(exc).__name__})"}
    try:
        await admin_store.record_execution(audit_id, outcome)
    except Exception as exc:
        # The pull request (if any) exists on GitHub; only the record of it failed. Say so, and log the URL for the operator.
        logger.error("authorization: could not store the execution result (%s); pr_url=%s", type(exc).__name__, outcome.get("pr_url"))
        outcome = {**outcome, "error": ((outcome.get("error") or "") + " The result could not be stored in the audit log.").strip()}
    return outcome


async def _decide(audit_id: int, action: str, x_internal_council_key: str | None, x_admin_id: str | None, reason: str | None = None) -> dict[str, Any]:
    require_council_key(x_internal_council_key)  # before anything else
    actor = require_actor(x_admin_id, "X-Admin-Id", required=True)
    return await apply_decision(audit_id, action, actor, reason=reason)


async def _store_rejection_reason(audit_id: int, reason: str | None, actor: str) -> str:
    """
    THE REJECTION FEEDBACK LOOP. After a rejection is recorded, keep WHY on the task's own row (authorizationRequest.rejection, read back by the CTO's
    get_rejection_feedback tool). Returns "saved", "none" (no reason was given: nothing to store, the old behaviour) or "error". NEVER RAISES: the decision
    already stands, and a reason that could not be stored never undoes or blocks it.
    """
    if reason is None:
        return "none"
    try:
        return "saved" if await admin_store.record_rejection_reason(audit_id, reason, actor) else "error"
    except Exception as exc:
        logger.error("authorization: could not store the rejection reason for audit #%s (%s)", audit_id, type(exc).__name__)
        return "error"


async def apply_decision(audit_id: int, action: str, actor: str, *, remember: bool = True, reason: str | None = None) -> dict[str, Any]:
    """
    Record a decision and, for an approval, run the stored plan. The keys have ALREADY been checked by the caller.

    This is the ONE code path for every approval, whoever decides: a person through the endpoints below, or the COO under the CEO's standing
    delegation (app/agents/operational_approval.py). So a delegated approval is held to exactly the same rules: the decision is recorded
    before anything runs, it is atomic and final, the plan is re-validated from the stored copy, it runs once only, and it only opens a pull
    request that a person must merge. ``remember=False`` skips the learning loop: the strategy memory is "what the CEO approved", and a
    delegated approval is not the CEO's own.
    """
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Authorization unavailable: the governance database is not configured.")
    if action == "approve":
        # THE CEO GATE (exec_approval.ceo_gate): the COO acting under delegation can never approve a recommendation involving animals, chemicals,
        # statutory reporting or money above the threshold, whoever calls this. Re-computed from the stored text, not from a stored flag.
        from app.agents import exec_approval, operational_approval

        if actor == operational_approval.ACTOR:
            refusal = exec_approval.ceo_gate(await admin_store.read_authorization_request(audit_id), actor)
            if refusal:
                raise HTTPException(status_code=403, detail=f"Refused: {refusal}.")
    try:
        outcome, row = await admin_store.decide_authorization(audit_id, action, actor)
    except Exception as exc:
        # Most likely the add_human_action_audit migration has not been applied (the two new columns are missing).
        logger.error("authorization: could not record the decision (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Authorization unavailable: could not record the decision. Has the add_human_action_audit migration been applied?",
        ) from exc
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="Audit entry not found.")
    if outcome == "no_request":
        raise HTTPException(status_code=409, detail="This audit entry has no authorization request to decide.")
    if outcome == "already_decided":
        raise HTTPException(status_code=409, detail=f"Already decided: this request is {row['humanAction']}, not Pending.")
    assert row is not None
    body: dict[str, Any] = {
        "audit_id": row["id"],
        "agent_id": row["agentId"],
        "human_action": row["humanAction"],
        "human_action_at": admin_store.iso_utc(row["humanActionAt"]),
        "human_action_by": row["humanActionBy"],
        # Always false: even after a pull request is opened, the CHANGE is not live until a human merges it.
        "executed": False,
        "note": _NOTE,
        "kind": "recommendation" if str(row["agentId"]) in ("cao", "coo") else "change",
    }
    if action == "approve":
        # THE LEARNING LOOP: remember what the CEO approved, so the agent that proposed it can recall it later as experience. This
        # runs right after the decision is recorded and BEFORE anything executes. It never raises and never blocks: a failure to
        # remember is logged and the approval, and any pull request, carry on exactly as before. A rejection saves nothing.
        body["strategy_memory"] = await memory_controller.save_approved_strategy(audit_id, actor) if remember else "skipped_delegated"
    if remember:
        # CALIBRATION: a person's decision is counted on the memories it bears on (ExecutiveMemory.calibrationScore: +1 approved, -1 rejected). A delegated decision
        # (remember=False) is not the CEO's own, as with the learning loop above. It never raises and never blocks: the decision is already recorded and stands.
        try:
            await memory_controller.calibrate_for_audit(audit_id, "approved" if action == "approve" else "rejected", actor)
        except Exception as exc:
            logger.error("authorization: could not calibrate memory for audit #%s (%s)", audit_id, type(exc).__name__)
    clean_reason = _clean_reason(reason) if action == "reject" else None
    if action == "approve":  # a rejection never executes anything
        outcome = await _execute_if_planned(audit_id, actor, str(row["agentId"]))
        if outcome is not None:
            body["execution"] = outcome
            body["note"] = _NOTE_PR if outcome.get("status") == "succeeded" else _NOTE_PR_FAILED
    else:
        # The reason is returned only when one was given, so a call without a body gets exactly the response it always got.
        stored = await _store_rejection_reason(audit_id, clean_reason, actor)
        if clean_reason is not None:
            body["rejection_reason"] = clean_reason
            body["rejection_reason_saved"] = stored == "saved"
    await _log_task_events(audit_id, str(row["agentId"]), action, actor, body.get("execution"), reason=clean_reason)
    return body


async def _log_task_events(audit_id: int, agent_id: str, action: str, actor: str, execution: dict[str, Any] | None, reason: str | None = None) -> None:
    """
    The AUTOMATIC audit trail and the notification clean-up for a decided task, in the one path every decision takes (a person's click and the COO's).
    A person's decision is logged as ``ceo_decision``; the COO's is logged by the COO's own tool. An execution is logged whoever decided. Every open
    notification about the task is settled, because the question it asked has been answered. NEVER RAISES and never changes the decision.
    """
    try:
        from app.agents import operational_approval
        from app.governance import ceo_notifications, task_events

        if actor != operational_approval.ACTOR:
            details = {"reason": reason} if reason else {}  # a rejection's reason is on the task event too, so the audit trail says why
            await task_events.record(audit_id, agent_id, "ceo_decision", decision=action, by=actor, **details)
        if execution is not None:
            await task_events.record(audit_id, agent_id, "execution", status=execution.get("status"), pr_url=execution.get("pr_url"), error=execution.get("error"))
        await ceo_notifications.resolve_for_audit(audit_id, actor)
    except Exception as exc:  # the decision is already recorded; bookkeeping must never undo or hide it
        logger.error("authorization: could not log task events for #%s (%s)", audit_id, type(exc).__name__)


@router.post("/api/authorization/{audit_id}/approve")
async def approve(
    audit_id: int,
    x_internal_council_key: str | None = Header(default=None),
    x_admin_id: str | None = Header(default=None),
):
    return await _decide(audit_id, "approve", x_internal_council_key, x_admin_id)


@router.post("/api/authorization/{audit_id}/reject")
async def reject(
    audit_id: int,
    body: RejectBody | None = None,  # OPTIONAL: no body (every legacy caller) means no reason, and nothing else changes
    x_internal_council_key: str | None = Header(default=None),
    x_admin_id: str | None = Header(default=None),
):
    return await _decide(audit_id, "reject", x_internal_council_key, x_admin_id, reason=body.reason if body else None)
