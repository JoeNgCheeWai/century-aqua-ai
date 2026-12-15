"""
THE COO'S EMERGENCY APPROVAL TOOL: coo_approve_hotfix(incident_id, approved, comments) -> dict (COO ONLY). Step 3 of 3 of the Emergency Response Team, and its GOVERNANCE GATE: the CTO's hotfix
(propose_hotfix, Step 2) cannot become a branch or a pull request until the COO has approved it here.

WHAT IT DOES. Reads the hotfix in backend/emergency_fixes/ (its status record <id>_status.json). Only a ``pending_review`` hotfix can be decided. approved=True -> ``approved``, audited as
``coo_approve_hotfix``; approved=False -> ``rejected``, audited as ``coo_reject_hotfix``. Returns {ok, incident_id, status, comments, audit_id, message}. It changes no code and runs no git.

THE RULES, ALL IN CODE (the COO is a model; it is never the only gate):
  * COO ONLY, by the AGENT REGISTRY: the caller's registry entry must list this tool. Only the COO's does; every other agent is refused (and the refusal is audited). exec_tools offers the tool
    only to the COO and refuses another role a second time.
  * THE KILL SWITCH: a killed COO decides nothing; an unreadable kill state refuses (fail closed). THE SAME OFF SWITCH as the COO's other decisions (COO_AUTO_APPROVAL): off, nothing is decided.
  * AN APPROVAL NEEDS EVIDENCE: the patch must still be the one the CTO proposed (its hash is recorded) and the LAST sandbox run on it must have passed. A rejection needs neither.
  * NO AUDIT, NO DECISION: the status is written, then the audit row (actor ai_coo); if the row cannot be written the status is put back and the decision is refused.
  * A decision is final for that proposal (a rejected one can be proposed afresh by the CTO). Comments are redacted and bounded.
  * Bounded per answer (MAX_PER_ANSWER) and withheld from orchestrated runs (chief_of_staff.WITHHELD_IN_ORCHESTRATED_RUNS), like the COO's other authority tools.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.agents import cto_emergency_tools as et
from app.agents import hotfix_io as hio
from app.agents import hotfix_support as hs
from app.agents import memory_tools
from app.agents import operational_approval as oa
from app.orchestration import agent_registry

logger = logging.getLogger(__name__)

TOOL_NAME, TOOL_NAMES = "coo_approve_hotfix", ("coo_approve_hotfix",)
ROLE = "coo"
APPROVE_ACTION, REJECT_ACTION, TARGET = "coo_approve_hotfix", "coo_reject_hotfix", "HotfixProposal"
MAX_PER_ANSWER = 1
MAX_COMMENT_CHARS = 1000

SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "COO ONLY. Decide ONE emergency hotfix the CTO proposed (incident_id is the audit_id of the incident). approved=true marks it 'approved' (the CTO may then open a pull request that a person still "
        "reviews and merges); approved=false marks it 'rejected'. Read the incident report in backend/emergency_fixes/ first. An approval is refused unless the sandbox tests passed on the exact patch "
        "the CTO proposed. Give your reasons in comments: they are recorded in the audit log. A decision is final for that proposal. It deploys nothing."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "incident_id": {"type": "string", "description": "The incident id of the hotfix, for example \"22820\"."},
            "approved": {"type": "boolean", "description": "true to approve the hotfix, false to reject it."},
            "comments": {"type": "string", "description": "Why you decided this (recorded in the audit log)."},
        },
        "required": ["incident_id", "approved"],
    },
}


def _clean_comments(comments: Any) -> str:
    return " ".join(hs.redact(comments if isinstance(comments, str) else "").split())[:MAX_COMMENT_CHARS]


def _answer(ok: bool, number: Any, status: str, comments: str, message: str, audit_id: int | None, error: str | None = None) -> dict[str, Any]:
    out = {"ok": ok, "incident_id": et._clip(number, 30), "status": status, "comments": comments, "message": message, "audit_id": audit_id}
    return out if ok else {**out, "error": error or "refused"}


def caller_may_decide(caller: Any) -> bool:
    """True only when the agent registry lists this tool for ``caller`` (the COO). An unregistered caller is refused (fail closed)."""
    return agent_registry.is_registered(caller) and TOOL_NAME in agent_registry.get_agent(caller).tools


def _actor(caller: Any) -> str:
    return "ai_" + "".join(c for c in str(caller).lower() if c.isalnum() or c == "_")[:20] if isinstance(caller, str) and caller else "unknown"


async def _refuse(caller: Any, number: Any, approved: Any, comments: str, why: str, error: str, now: datetime) -> dict[str, Any]:
    """A refusal is audited too (every action is), under the action of the decision that was asked for."""
    action = REJECT_ACTION if approved is False else APPROVE_ACTION
    audit_id = await et._audit({"incident_id": et._clip(number, 30), "outcome": "refused", "error": error, "reason": why[:300], "comments": comments, "caller": et._clip(caller, 20),
                                "requested_at": now.isoformat(timespec="seconds")}, et._clip(number, 30), action, TARGET, actor=_actor(caller))
    return _answer(False, number, "refused", comments, why, audit_id, error)


def _evidence_problem(state: dict[str, Any]) -> str | None:
    """Why an APPROVAL is not allowed yet (None when it is): the patch changed since it was proposed, or the last sandbox run on it did not pass."""
    if state.get("patch_changed"):
        return "the patch file was changed after the CTO proposed it, so it is not the patch that was tested. Ask the CTO to propose it again."
    run = state.get("sandbox") if isinstance(state.get("sandbox"), dict) else None
    if not run:
        return "the sandbox tests have not been run on this patch. Ask the CTO to run run_sandbox_tests first."
    if run.get("patch_sha") != hio.patch_sha(str(state.get("incident_id"))):
        return "the last sandbox run was on a different patch. Ask the CTO to run the sandbox tests again."
    if not run.get("passed_all"):
        return f"the last sandbox run ({run.get('scope')}) did not pass ({run.get('failed')} failed, {run.get('errors')} errors). A failing hotfix cannot be approved."
    return None


async def _gates(caller: str, number: str, approved: bool, note: str, now: datetime) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(the hotfix state, None) when every gate is open, else (None, the audited refusal): kill switch, the COO switch, a hotfix that exists and is pending, and the evidence for an approval."""
    off = await memory_tools.switched_off(ROLE)  # a killed COO decides nothing; an unreadable kill state refuses (fail closed)
    if off:
        return None, await _refuse(caller, number, approved, note, f"the COO is switched off or its state cannot be read ({off[:120]}). Nothing was changed.", "kill_switch", now)
    if not oa.enabled():
        return None, await _refuse(caller, number, approved, note, f"COO approval authority is switched OFF ({oa.ENV_SWITCH} is not on), so the hotfix stays pending_review. Tell the CEO.", "switched_off", now)
    state = hio.hotfix_state(number)
    if state is None:
        return None, await _refuse(caller, number, approved, note, f"there is no hotfix for incident {number} in emergency_fixes/. The CTO must propose one first.", "not_found", now)
    if state.get("status") != et.STATUS_PENDING:
        return None, await _refuse(caller, number, approved, note, f"the hotfix is {state.get('status')}, not pending_review: a decision is final.", "wrong_status", now)
    problem = _evidence_problem(state) if approved else None
    if problem:
        return None, await _refuse(caller, number, approved, note, f"NOT APPROVED: {problem}", "evidence_missing", now)
    return state, None


async def _decide(caller: str, number: str, approved: bool, note: str, now: datetime) -> dict[str, Any]:
    state, refusal = await _gates(caller, number, approved, note, now)
    if refusal is not None:
        return refusal
    stamp, who = now.isoformat(timespec="seconds"), _actor(caller)
    status, action = (et.STATUS_APPROVED, APPROVE_ACTION) if approved else (et.STATUS_REJECTED, REJECT_ACTION)
    before = hio.advance_status(number, status, who, stamp, decided_by=who, comments=note, decided_at=stamp)
    audit_id = await et._audit({"incident_id": number, "outcome": "ok", "status": status, "comments": note, "diff_sha256": state.get("diff_sha"), "sandbox": state.get("sandbox"),
                                "requested_at": stamp}, number, action, TARGET, actor=who)
    if audit_id is None:
        hio.write_status(number, before)  # no audit, no decision: put the status back
        return _answer(False, number, "refused", note, "The audit row could not be written, so the decision was not kept (no audit, no decision). Try again in a moment.", None, "audit_unavailable")
    nxt = "The CTO may now call create_emergency_pr. A person still reviews and merges the pull request." if approved else "The CTO may propose a new hotfix for this incident."
    return _answer(True, number, status, note, f"Hotfix for incident {number} is {status}. {nxt}", audit_id)


async def coo_approve_hotfix(incident_id: str, approved: bool, comments: str = "", *, caller: str = ROLE, now: datetime | None = None) -> dict[str, Any]:
    """
    Decide one hotfix. Returns {ok, incident_id, status, comments, audit_id, message} (status approved | rejected), or ok False with status ``refused`` and an error. NEVER RAISES.
    ``caller`` is the agent making the call (the registry decides whether it may); ``now`` is the clock, for tests.
    """
    moment, note = now or datetime.now(timezone.utc), _clean_comments(comments)
    try:
        if not caller_may_decide(caller):
            why = f"{et._clip(caller, 20)} may not decide a hotfix: only the COO can (the agent registry does not give it this tool). Nothing was changed."
            return await _refuse(caller, incident_id, approved, note, why, "not_authorized", moment)
        if not isinstance(approved, bool):
            return await _refuse(caller, incident_id, None, note, "approved must be true or false. Nothing was changed.", "invalid_request", moment)
        try:
            number = et._incident_number(incident_id)
        except hs.HotfixError as exc:
            return await _refuse(caller, incident_id, approved, note, str(exc), "invalid_request", moment)
        return await _decide(caller, number, approved, note, moment)
    except Exception as exc:  # a tool must never take the app down
        logger.error("coo_emergency_tools: coo_approve_hotfix failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, incident_id, "refused", note, f"The decision failed unexpectedly ({type(exc).__name__}). Nothing was changed.", None, "unavailable")


def decision_args(args: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments for coo_approve_hotfix from what the model sent (only the three known keys). ``approved`` is passed as sent: anything but a real boolean is refused by the tool."""
    args = args if isinstance(args, dict) else {}
    return {"incident_id": args.get("incident_id"), "approved": args.get("approved"), "comments": args.get("comments") or ""}


async def handle(role: str, args: dict[str, Any], outcome: Any) -> tuple[str, bool, str, int | None]:
    """The entry point exec_tools calls: (text for the model, ok, target, rows). Bounded per answer; the caller's role goes to the tool, which asks the registry. NEVER RAISES."""
    if getattr(outcome, "hotfix_decisions", 0) >= MAX_PER_ANSWER:
        return f"Decision limit reached ({MAX_PER_ANSWER} per answer). Tell the CEO which hotfix is still waiting.", False, "hotfix", None
    outcome.hotfix_decisions = getattr(outcome, "hotfix_decisions", 0) + 1
    result = await coo_approve_hotfix(**decision_args(args), caller=role)
    return et.result_text(result), bool(result.get("ok")), f"hotfix:{result.get('incident_id')}", 1 if result.get("ok") else 0
