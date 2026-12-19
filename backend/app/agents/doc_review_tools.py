"""
THE COO'S DOCUMENTATION REVIEW TOOL: review_documentation_draft(draft_id, action, reasoning) -> dict (COO ONLY). Part 2 of the Audited Documentation Automator (backlog B-073).

WHAT IT DOES. The AI_CTO's draft of a documentation update (orchestration/doc_automator.py, kept in orchestration/doc_proposal_store.py at ``pending_coo_review``) is decided here by the COO:
action "approve" -> ``approved``, audited as ``coo_approve_doc_update``; action "reject" -> ``rejected``, audited as ``coo_reject_doc_update``. The audit row holds ``pr_number``, ``draft_id`` and the
COO's ``reasoning``. It changes no file, opens no branch and no pull request (that is Part 3).

NOT THE INTERNAL RAG'S TOOL. It is a different tool, a different store and a different workflow from ``review_internal_document`` (internal_rag_tools.py, the CSO / COO / CAO / CEO proposals of the
Walled Garden): it imports nothing from internal_rag_*, never reaches a vector index, and an approval here can NEVER ingest anything. A test pins both.

THE RULES, ALL IN CODE (the COO is a model; it is never the only gate)
  * COO ONLY, by the AGENT REGISTRY: the caller's registry entry must list this tool. exec_tools offers it to the COO only and refuses another role a second time.
  * SWITCHES: while ENABLE_DOC_AUTOMATOR is not on nothing is decided. A killed COO decides nothing; an unreadable kill state refuses (fail closed).
  * ONLY A PENDING DRAFT: an unknown draft_id, a draft that is already approved or rejected (a decision is final) and an action that is not exactly "approve" or "reject" are refused with a clear
    message, and NOTHING is written (no audit row, no change to the draft). Reasoning is required.
  * NO AUDIT, NO DECISION: the status is changed, then the audit row is written (actor ai_coo); if the row cannot be written the draft is put back at pending_coo_review and the decision is refused.
  * THE REASONING IS NOT MASKED. A documentation review names environment variables (ENABLE_X, GITHUB_PAT) and file paths, which the Internal RAG's secret masking would mangle, so the text is kept as
    the COO wrote it (whitespace collapsed, cut to MAX_REASONING_CHARS). It is REFUSED, not masked, only when it contains a real key in a known secret format (the patterns the CTO's draft is checked
    against): a variable's NAME is not a secret, a key's VALUE is.
  * Bounded per answer (MAX_PER_ANSWER) and withheld from orchestrated runs (chief_of_staff.WITHHELD_IN_ORCHESTRATED_RUNS): only the automator's own COO call decides a draft.
NEVER RAISES: every failure is an ``ok False`` answer with a short ``error`` code, like the COO's other tools (coo_emergency_tools).
"""

from __future__ import annotations

import logging
from typing import Any

from app.agents import execution_plan as plan_rules
from app.orchestration import agent_registry
from app.orchestration import doc_proposal_store as store

logger = logging.getLogger(__name__)

TOOL_NAME, TOOL_NAMES = "review_documentation_draft", ("review_documentation_draft",)
ROLE = "coo"
APPROVE_ACTION, REJECT_ACTION = "coo_approve_doc_update", "coo_reject_doc_update"
ACTIONS = {"approve": APPROVE_ACTION, "reject": REJECT_ACTION}
TARGET_TYPE, ACTOR = "DocUpdate", "ai_coo"  # the same target type the automator's own rows use: one DocUpdate trail per pull request
MAX_PER_ANSWER = 1
MAX_REASONING_CHARS = store.MAX_DECISION_REASONING_CHARS
_DECISION_STATUS = {"approve": store.APPROVED, "reject": store.REJECTED}

SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "COO ONLY. Decide ONE documentation draft the CTO wrote after a pull request was merged (draft_id is given in your message). action 'approve' accepts the draft; action 'reject' refuses it. "
        "Check the draft against the pull request's diff: is every statement true, does it add only what the diff shows, does it invent nothing (no number, version or date the diff does not give)? "
        "Give your reasons in `reasoning`: they are recorded in the audit log. A decision is final for that draft. It changes no file and opens nothing: it only records your decision."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "draft_id": {"type": "string", "description": "The draft's id, exactly as given in your message."},
            "action": {"type": "string", "enum": ["approve", "reject"], "description": "approve or reject the draft."},
            "reasoning": {"type": "string", "description": "Why you decided this, in plain words (recorded in the audit log)."},
        },
        "required": ["draft_id", "action", "reasoning"],
    },
}


def _answer(ok: bool, draft_id: Any, status: str, message: str, *, pr_number: Any = None, audit_id: int | None = None, error: str | None = None) -> dict[str, Any]:
    out = {"ok": ok, "draft_id": draft_id[:60] if isinstance(draft_id, str) else "", "status": status, "pr_number": pr_number, "audit_id": audit_id, "message": message}
    return out if ok else {**out, "error": error or "refused"}


def caller_may_decide(caller: Any) -> bool:
    """True only when the agent registry lists this tool for ``caller`` (the COO). An unregistered caller is refused (fail closed)."""
    return agent_registry.is_registered(caller) and TOOL_NAME in agent_registry.get_agent(caller).tools


def clean_reasoning(value: Any) -> str:
    """The reasoning as the COO wrote it: whitespace collapsed, cut to MAX_REASONING_CHARS. NOT masked (see the module note)."""
    return " ".join(value.split())[:MAX_REASONING_CHARS] if isinstance(value, str) else ""


async def review_documentation_draft(draft_id: Any, action: Any, reasoning: Any, *, caller: str = ROLE) -> dict[str, Any]:
    """
    Decide one documentation draft. Returns {ok, draft_id, status, pr_number, audit_id, message}; status is approved | rejected, or ``refused`` with an ``error`` code (not_authorized, switched_off,
    invalid_action, invalid_draft, no_reasoning, secret_in_reasoning, not_found, wrong_status, audit_unavailable, unavailable). A refusal writes NO audit row. NEVER RAISES.
    """
    try:
        if not caller_may_decide(caller):
            return _answer(False, draft_id, "refused", f"{str(caller)[:20]} may not review a documentation draft: only the COO can. Nothing was changed.", error="not_authorized")
        from app.agents import memory_tools  # lazy: keeps this module's import light and free of cycles
        from app.orchestration import doc_automator  # lazy: doc_automator reaches this module the same way, so neither imports the other at load time

        if not doc_automator.enabled():
            return _answer(False, draft_id, "refused", f"The documentation automator is switched off ({doc_automator.FLAG_ENV} is not on), so nothing is decided.", error="switched_off")
        off = await memory_tools.switched_off(ROLE)  # a killed COO decides nothing; an unreadable kill state refuses (fail closed)
        if off:
            return _answer(False, draft_id, "refused", f"The COO is switched off or its state cannot be read ({off[:120]}). Nothing was changed.", error="switched_off")
        if not isinstance(action, str) or action not in _DECISION_STATUS:  # a str check first: an unhashable value (a list) must be a plain refusal, not an error
            return _answer(False, draft_id, "refused", "action must be exactly \"approve\" or \"reject\". Nothing was changed.", error="invalid_action")
        if not isinstance(draft_id, str) or not draft_id.strip():
            return _answer(False, draft_id, "refused", "draft_id must be the draft's id, exactly as given. Nothing was changed.", error="invalid_draft")
        note = clean_reasoning(reasoning)
        if not note:
            return _answer(False, draft_id, "refused", "reasoning is required: say why you decided this. Nothing was changed.", error="no_reasoning")
        if plan_rules.redact_secrets(note) != note:
            return _answer(False, draft_id, "refused", "the reasoning contains something that looks like a real key or token. Say it without the value (a variable name is fine). Nothing was changed.",
                           error="secret_in_reasoning")
        draft = store.get_draft(draft_id.strip())
        if draft is None:
            return _answer(False, draft_id, "refused", "There is no such documentation draft (it may have been lost in a restart). Nothing was changed.", error="not_found")
        if draft["status"] != store.PENDING_COO_REVIEW:
            return _answer(False, draft_id, draft["status"], f"The draft is {draft['status']}, not pending_coo_review: a decision is final. Nothing was changed.", pr_number=draft["pr_number"], error="wrong_status")
        decided = store.decide_draft(draft["draft_id"], _DECISION_STATUS[action], ACTOR, note)  # one step, no await: a second call finds it decided
        if decided is None:
            return _answer(False, draft_id, "refused", "The draft could not be decided (another decision just reached it). Nothing was changed.", pr_number=draft["pr_number"], error="wrong_status")
        audit_id = await doc_automator.audit(ACTIONS[action], ACTOR, TARGET_TYPE, f"pr-{decided['pr_number']}", {"pr_number": decided["pr_number"], "draft_id": decided["draft_id"], "reasoning": note})
        if audit_id is None:
            store.reopen_draft(decided["draft_id"])  # no audit, no decision: put it back
            return _answer(False, draft_id, store.PENDING_COO_REVIEW, "The audit row could not be written, so the decision was not kept (no audit, no decision). Try again in a moment.",
                           pr_number=decided["pr_number"], error="audit_unavailable")
        verb = "approved" if action == "approve" else "rejected"
        return _answer(True, decided["draft_id"], decided["status"], f"The documentation draft for PR #{decided['pr_number']} is {verb}. Nothing was committed or opened: it is only recorded.",
                       pr_number=decided["pr_number"], audit_id=audit_id)
    except Exception as exc:  # a tool must never take the app down
        logger.error("doc_review_tools: review_documentation_draft failed unexpectedly (%s)", type(exc).__name__)
        return _answer(False, draft_id, "refused", f"The decision failed unexpectedly ({type(exc).__name__}). Nothing was changed.", error="unavailable")



def decision_args(args: Any) -> dict[str, Any]:
    """The keyword arguments for review_documentation_draft from what the model sent (only the three known keys, passed as sent: the tool validates them)."""
    args = args if isinstance(args, dict) else {}
    return {"draft_id": args.get("draft_id"), "action": args.get("action"), "reasoning": args.get("reasoning")}


async def handle(role: str, args: Any, outcome: Any) -> tuple[str, bool, str, int | None]:
    """The entry point exec_tools calls: (text for the model, ok, target, rows). Bounded per answer; the caller's role goes to the tool, which asks the registry. NEVER RAISES."""
    if getattr(outcome, "doc_decisions", 0) >= MAX_PER_ANSWER:
        return f"Decision limit reached ({MAX_PER_ANSWER} per answer). The draft is decided or still waiting; say which in your answer.", False, "doc_draft", None
    outcome.doc_decisions = getattr(outcome, "doc_decisions", 0) + 1
    result = await review_documentation_draft(**decision_args(args), caller=role)
    text = result["message"] if result.get("ok") else f"Refused ({result.get('error')}): {result['message']}"
    return text, bool(result.get("ok")), f"doc_draft:{result.get('draft_id')}", 1 if result.get("ok") else 0

