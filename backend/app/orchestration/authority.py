"""
THE AUTHORITY LAYER (opt-in: ENABLE_USER_AUTHORITY, default OFF, read on every call; SYSTEM_MANUAL 8.18). Who leads, who audits and who decides.

    The Chief of Staff LEADS: it plans, coordinates and owns the team's work. Every specialist answers to it.
    The COO AUDITS a deliverable the user will read: it flags what it finds and says why, and the user is shown that. It does not veto a business decision.
    The USER DECIDES (the CEO, or a subscriber who is their own CEO): a recommendation is not a decree. They accept it, reject it or ask for it to be refined.

TWO TRACKS, and only the second changes.
  TRACK A, INTERNAL SYSTEM ACTIONS (a memory write or promotion, a code deployment or hotfix, a RAG ingestion): the COO is the HARD gatekeeper (Doctrine Law 5). Nothing here touches those modules
  (agents/operational_approval, agents/coo_emergency_tools, agents/coo_tools.promote_memory, governance/internal_rag_approval). A test pins that none of them imports this module.
  TRACK B, EXTERNAL USER DELIVERABLES (the boardroom report): with the switch ON a COO model REJECTION no longer fails the job. It becomes AUDIT NOTES the user reads beside the recommendation, and the
  report waits in ``pending_approval`` for the user's decision. What stays a hard stop even with the switch on: no verdict was reached (``error``: nothing was audited), no report was made, the session
  timed out, and a CODE check failed (a specialist that did not answer is not named: the user would be deciding on an incomplete team, and that is a fact, not a judgement).

WHAT THE SWITCH OFF MEANS: every function here returns what the caller passed in, so the boardroom is exactly what it was.

WHAT THIS DOES NOT DO. It does not make the audit better; it makes it visible and non-binding. A user who accepts a report with serious audit notes is told, in code-written words, what the notes were.
It does not rerun the team on ``refine``: it records the request. It changes no specialist's reasoning and no content.
"""

from __future__ import annotations

import os
from typing import Any

ENABLE_ENV = "ENABLE_USER_AUTHORITY"
DECISIONS = ("accept", "reject", "refine")
ACCEPTED, REJECTED, REFINE_REQUESTED = "accepted", "rejected_by_user", "refinement_requested"
HARD_STOP_STATUSES = ("error",)  # a verdict that was never reached: there is nothing to put in front of the user
HARD_STOP_DECIDERS = ("code",)  # a code check (a specialist is missing from the report) is a fact about the report, not a judgement of it
MAX_NOTE_CHARS = 300
MAX_NOTES = 8
RECOMMENDATION_HEADING = "## Recommendation for your decision"
AUDIT_HEADING = "### COO audit notes"


def enabled() -> bool:
    """True only when ENABLE_USER_AUTHORITY is on/true/1/yes. Read on every call, so the Render dashboard switches it at once."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in ("on", "true", "1", "yes")


def say(what: str, **numbers: Any) -> None:
    """Print ONE line of the authority flow (logger.info never reaches Render): ``authority: <what> k=v ...``, labels and counts only, never report or violation text. A no-op with the switch off. Never raises."""
    try:
        if enabled():
            print("authority: %s%s" % (what, "".join(" %s=%s" % (key, value) for key, value in numbers.items())), flush=True)
    except Exception:
        pass

# ----------------------------------------------------------------------------------------------------------- Track B: what a COO verdict means for the user's report
def is_hard_stop(gate: Any) -> bool:
    """Does this gate result still STOP the report with the switch on? Yes when there is no verdict (``error``: nothing was audited) or CODE decided (a specialist is missing from the report). A COO MODEL
    rejection is NOT a hard stop here: it is an audit the user reads. Anything that is not a gate dict is a hard stop (fail closed). Pure; never raises."""
    try:
        if not isinstance(gate, dict):
            return True
        return gate.get("status") in HARD_STOP_STATUSES or (gate.get("status") == "rejected" and gate.get("decided_by") in HARD_STOP_DECIDERS) or gate.get("status") not in ("passed", "rejected")
    except Exception:
        return True


def audit_notes(gate: Any) -> dict[str, Any] | None:
    """The COO's audit as the user will see it: {status, decided_by, reason, notes: [{type, note}], note_count}. ``status`` is ``clear`` (the COO found nothing) or ``flagged`` (it listed issues). None for
    anything that is not a usable verdict. The text is the COO's own words, clipped; nothing is added. Pure; never raises."""
    try:
        if not isinstance(gate, dict) or gate.get("status") not in ("passed", "rejected"):
            return None
        notes = [{"type": str(v.get("type") or "other")[:40], "note": str(v.get("detail") or "")[:MAX_NOTE_CHARS]} for v in (gate.get("violations") or []) if isinstance(v, dict) and str(v.get("detail") or "").strip()][:MAX_NOTES]
        return {"status": "flagged" if gate.get("status") == "rejected" or notes else "clear", "decided_by": gate.get("decided_by"), "reason": str(gate.get("reason") or "")[:MAX_NOTE_CHARS],
                "notes": notes, "note_count": len(notes)}
    except Exception:
        return None


def recommendation_text(report: str, audit: dict[str, Any] | None) -> str:
    """The report framed as a RECOMMENDATION: a code-written heading and a plain statement that the decision is the reader's, the COO's audit notes (or that it found none), then the report as it is. The
    report's own text is never edited, and its closing "Recommendation for human review:" line stays last. Pure; never raises."""
    try:
        lines = [RECOMMENDATION_HEADING, "This is a recommendation prepared by your Chief of Staff and its team. It is not a decision: you accept it, reject it or ask for it to be refined."]
        if audit is None:
            lines += ["", "The COO audit could not be completed for this recommendation."]
        elif audit["status"] == "clear":
            lines += ["", f"{AUDIT_HEADING}", "The COO audited this recommendation against the specialists' answers and listed no issues."]
        else:
            lines += ["", f"{AUDIT_HEADING}", "The COO audited this recommendation against the specialists' answers and flagged the following. They are the COO's findings, shown to you unedited; the decision is yours."]
            lines += [f"- [{n['type']}] {n['note']}" for n in audit["notes"]] or ["- (the COO rejected the recommendation without listing a specific issue)"]
        return "\n".join(lines) + "\n\n" + str(report or "")
    except Exception:
        return str(report or "")


def validate_decision(decision: Any) -> str | None:
    """The decision, lower-cased and trimmed, or None when it is not one of DECISIONS. Pure."""
    value = decision.strip().lower() if isinstance(decision, str) else ""
    return value if value in DECISIONS else None


def chief_of_staff_block(agent_id: str) -> str:
    """The static block that tells a specialist who leads: the Chief of Staff coordinates the team and the specialist answers to it, and the CEO decides. A statement of the reporting line; it asks the
    specialist to change no analysis and no format. Appended AFTER the cached prefix by the five executives for a boardroom sub-task only. Pure."""
    role = str(agent_id or "").upper() or "SPECIALIST"
    return ("CHIEF OF STAFF AUTHORITY. The Chief of Staff leads this team: it plans the work, assigns your part of it and coordinates the answers, and you report to it. "
            f"As the {role}, answer your assigned part in your own domain as you normally would; the Chief of Staff and, above it, the CEO decide what to do with it. "
            "You advise; you do not decide, approve or deliver anything yourself. This changes nothing about how you analyse or what you write.")


def with_reporting_line(system: Any, agent_id: str, *, audit: Any = True) -> Any:
    """
    The specialist's system prompt with the CHIEF OF STAFF AUTHORITY block added AFTER the cached prefix (the same place the novelty and memory blocks go, so the prompt cache is not broken). Only with the
    switch on, only for a boardroom sub-task (the executor set a tier: boardroom_memory.current_tier) and never for a cross-check (``audit`` false). Otherwise ``system`` comes back as it was, object for
    object. The block names the reporting line and changes no analysis (chief_of_staff_block). Printed once per call (labels only). NEVER RAISES.
    """
    try:
        if not enabled() or not audit:
            return system
        from app.orchestration import boardroom_memory  # imported when used: this module must not pull the memory layer in at import

        if boardroom_memory.current_tier() is None:
            return system
        block = chief_of_staff_block(agent_id)
        say("specialist acknowledges the chief of staff", agent=str(agent_id or "").lower())
        if isinstance(system, str):
            return system + "\n\n" + block
        return system  # only a string prompt is extended: the executives call this BEFORE llm_cache.cacheable, which needs a string
    except Exception:
        return system
