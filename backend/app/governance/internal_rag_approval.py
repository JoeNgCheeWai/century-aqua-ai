"""
THE APPROVAL WORKFLOW OF THE CENTURY INTERNAL RAG: nothing reaches the proprietary knowledge base (internal_rag_ingestor.py) without passing these gates, in this order.

    CSO  propose_internal_document(content, metadata, proposed_by)                -> pending_co_review
    COO  coo_review(proposal_id, approved, comments, actor_role=)                 -> pending_cao_validation | rejected     (curates: is it ours to keep, is the IP protected)
    CAO  cao_validate(proposal_id, validated, comments, actor_role=)              -> pending_ceo_approval (sensitivity high) | approved (medium, low) | rejected   (accuracy)
    CEO  ceo_approve(proposal_id, approved, comments, actor_role=)                -> approved | rejected                   (final authority; high sensitivity only)

Every function returns ``{"proposal_id", "status", "error"}`` and NEVER RAISES. ``approved`` means the document WAS INGESTED: the last decision and the ingestion are one step. If the ingestion
fails (Pinecone down, embedding failure) the proposal stays at the status it was in, the history records the failure and the same approver can decide again: never "approved" and missing.

THE RULES, ALL IN CODE
  * WHO IS ACTING IS ALWAYS STATED. Each decision takes a keyword-only ``actor_role`` and refuses (fails CLOSED) when it is missing or is not the role of that step. There is no default: a caller that
    forgets cannot approve. The role is the CALLER's: the agents' tool handlers pass the agent's own id, never a tool argument.
  * THE PROPOSER CANNOT APPROVE ITSELF. ``approved_by`` and ``date_ingested`` in the proposed metadata are DISCARDED; they are set here when the last gate passes (``approved_by`` is "CEO" for a
    high-sensitivity document and "CAO" otherwise: the role that gave the final approval).
  * HIGH SENSITIVITY ALWAYS NEEDS THE CEO. Medium and low stop at the CAO.
  * A STEP RUNS ONLY FROM ITS OWN STATUS: no skipping a gate, no deciding twice, no deciding while another decision on the same proposal is still running (the ingestion awaits).
  * ENABLE_INTERNAL_RAG (internal_rag_ingestor.enabled) switches the whole workflow: off, every step is refused.
  * EVERYTHING IS AUDITED, REFUSALS TOO: one ``internal_rag_approval`` row per attempt (routing_audit.record_internal_rag_approval): who, which step, the decision, the status before and after, the
    sensitivity, the LENGTH of the comments and a reason code. Never the content or the comments. A successful ingestion also writes its own ``internal_rag_ingestion`` row (the ingestor does that).
  * PRIVACY. The content and the comments are kept in memory only (the content is dropped once a proposal is approved or rejected) and are never logged.

STORE. A plain module-level dict, in memory: lost on a restart, shared by every request of ONE process and NOT shared between workers. A database-backed store is a later step; the functions here
are the only door to it. Bounded by MAX_PROPOSALS (finished proposals are evicted first; a store full of open ones refuses new proposals).
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app.governance import internal_rag_ingestor, routing_audit

logger = logging.getLogger(__name__)

PENDING_COO = "pending_co_review"  # (sic) the brief's name for the COO's queue
PENDING_CAO = "pending_cao_validation"
PENDING_CEO = "pending_ceo_approval"
APPROVED = "approved"
REJECTED = "rejected"
STATUSES = (PENDING_COO, PENDING_CAO, PENDING_CEO, APPROVED, REJECTED)
TERMINAL = (APPROVED, REJECTED)

PROPOSER_ROLE, COO_ROLE, CAO_ROLE, CEO_ROLE = "CSO", "COO", "CAO", "CEO"
STEP_PROPOSE, STEP_COO, STEP_CAO, STEP_CEO, STEP_VIEW = "propose", "coo_review", "cao_validate", "ceo_approve", "view"

MAX_PROPOSALS = 1000
MAX_COMMENT_CHARS = 2000
PLACEHOLDER_APPROVER = "pending"  # lets the ingestor's metadata check run at proposal time; never stored
_WORKFLOW_FIELDS = ("approved_by", "date_ingested")  # set by this module only

_PROPOSALS: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------------------------------- small helpers
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _role(value: Any) -> str:
    return value.strip().upper() if isinstance(value, str) else ""


def _comments(value: Any) -> str:
    return " ".join(value.split())[:MAX_COMMENT_CHARS] if isinstance(value, str) else ""


def _answer(proposal_id: str, status: str, error: Optional[str]) -> dict[str, Any]:
    return {"proposal_id": proposal_id, "status": status, "error": error}


def _audit(step: str, proposal_id: str, actor: str, decision: str, from_status: str, to_status: str, sensitivity: str, comment_chars: int, reason: str = "") -> None:
    try:
        routing_audit.record_internal_rag_approval(proposal_id, step, actor, decision, from_status, to_status, sensitivity, comment_chars, reason)
    except Exception as exc:  # record_* never raises; belt and braces, because a decision must not fail on its audit
        logger.error("internal_rag_approval: the audit failed (%s)", type(exc).__name__)


def reset_store() -> None:
    """Empty the in-memory store. For tests and for an operator who wants a clean slate."""
    _PROPOSALS.clear()


def get_proposal(proposal_id: str, include_content: bool = False) -> Optional[dict[str, Any]]:
    """A COPY of one proposal (status, metadata, history, document_id once ingested), or None. The content is left out unless ``include_content``. Never raises."""
    try:
        proposal = _PROPOSALS.get(proposal_id) if isinstance(proposal_id, str) else None
        if proposal is None:
            return None
        view = copy.deepcopy({key: value for key, value in proposal.items() if key not in ("content", "busy")})
        if include_content:
            view["content"] = proposal.get("content")
        return view
    except Exception as exc:
        logger.error("internal_rag_approval: get_proposal failed (%s)", type(exc).__name__)
        return None


def _make_room() -> bool:
    """True when there is room for one more proposal, evicting FINISHED ones first. A store full of open proposals is full."""
    if len(_PROPOSALS) < MAX_PROPOSALS:
        return True
    for key in [k for k, p in _PROPOSALS.items() if p["status"] in TERMINAL and not p["busy"]]:
        del _PROPOSALS[key]
        if len(_PROPOSALS) < MAX_PROPOSALS:
            return True
    return False


# ---------------------------------------------------------------------------------------------- step 1: the CSO proposes
async def propose_internal_document(content: str, metadata: dict, proposed_by: str) -> dict:
    """
    The CSO proposes a document. ``proposed_by`` must be "CSO". The metadata needs source, classification and sensitivity (high, medium or low); ``approved_by`` and ``date_ingested`` are ignored
    (the workflow sets them). Creates the proposal at ``pending_co_review``. Returns ``{"proposal_id", "status", "error"}``; on a refusal the proposal_id and status are "". NEVER RAISES.
    """
    actor = _role(proposed_by)
    sensitivity = ""
    proposal_id = ""
    try:
        refusal = None
        if not internal_rag_ingestor.enabled():
            refusal = ("disabled", "The internal RAG is switched off (ENABLE_INTERNAL_RAG).")
        elif actor != PROPOSER_ROLE:
            refusal = ("wrong_role", f"Only the {PROPOSER_ROLE} may propose an internal document.")
        elif not isinstance(content, str) or not content.strip():
            refusal = ("invalid", "content must be a non-empty string.")
        elif len(content) > internal_rag_ingestor.MAX_CONTENT_CHARS:
            refusal = ("too_long", f"content is longer than {internal_rag_ingestor.MAX_CONTENT_CHARS} characters: split the document first.")
        elif not isinstance(metadata, dict):
            refusal = ("invalid", "metadata must be a dict.")
        if refusal is not None:
            _audit(STEP_PROPOSE, "", actor, "propose", "", "", "", 0, refusal[0])
            return _answer("", "", refusal[1])

        proposed = {key: value for key, value in metadata.items() if key not in _WORKFLOW_FIELDS}
        ignored = sorted(key for key in _WORKFLOW_FIELDS if metadata.get(key) not in (None, ""))
        trial = {**proposed, "proposed_by": PROPOSER_ROLE, "approved_by": PLACEHOLDER_APPROVER, "date_ingested": _now()}
        clean, error = internal_rag_ingestor.validate_metadata(trial, PROPOSER_ROLE)
        if clean is None:
            _audit(STEP_PROPOSE, "", actor, "propose", "", "", "", 0, "invalid_metadata")
            return _answer("", "", error or "Invalid metadata.")
        sensitivity = clean["sensitivity"]
        for key in _WORKFLOW_FIELDS:
            clean.pop(key, None)
        if not _make_room():
            _audit(STEP_PROPOSE, "", actor, "propose", "", "", sensitivity, 0, "store_full")
            return _answer("", "", "Too many proposals are open; decide some before proposing more.")
        proposal_id = str(uuid.uuid4())
        now = _now()
        _PROPOSALS[proposal_id] = {
            "proposal_id": proposal_id, "content": content, "metadata": clean, "status": PENDING_COO, "proposed_by": PROPOSER_ROLE, "sensitivity": sensitivity, "document_id": None,
            "created_at": now, "busy": False,
            "history": [{"action": STEP_PROPOSE, "actor": PROPOSER_ROLE, "decision": "propose", "from_status": "", "to_status": PENDING_COO, "timestamp": now, "comments": "",
                         "ignored_fields": ignored}],
        }
    except Exception as exc:  # only the TYPE: the text can carry the document
        logger.error("internal_rag_approval: propose failed (%s)", type(exc).__name__)
        return _answer("", "", f"The proposal could not be created ({type(exc).__name__}).")
    _audit(STEP_PROPOSE, proposal_id, actor, "propose", "", PENDING_COO, sensitivity, 0)
    return _answer(proposal_id, PENDING_COO, None)



# ---------------------------------------------------------------------------------------------- steps 2 to 4: one core, three doors
def _next_status(step: str, approve: bool, sensitivity: str) -> str:
    """The status a decision leads to. Pure. A rejection is always final; an approval moves one gate on; the last gate for the sensitivity is APPROVED."""
    if not approve:
        return REJECTED
    if step == STEP_COO:
        return PENDING_CAO
    if step == STEP_CAO:
        return PENDING_CEO if sensitivity == "high" else APPROVED
    return APPROVED


# step -> (the role that decides it, the status it may run from)
_GATES = {STEP_COO: (COO_ROLE, PENDING_COO), STEP_CAO: (CAO_ROLE, PENDING_CAO), STEP_CEO: (CEO_ROLE, PENDING_CEO)}


def _history(proposal: dict[str, Any], step: str, actor: str, decision: str, from_status: str, to_status: str, comments: str, **extra: Any) -> None:
    proposal["history"].append({"action": step, "actor": actor, "decision": decision, "from_status": from_status, "to_status": to_status, "timestamp": _now(), "comments": comments, **extra})


async def _decide(step: str, proposal_id: Any, approve: Any, comments: Any, actor_role: Any) -> dict[str, Any]:
    """The one implementation behind coo_review, cao_validate and ceo_approve. See the module note for the rules. NEVER RAISES."""
    actor = _role(actor_role)
    required_role, required_status = _GATES[step]
    note = _comments(comments)
    pid = proposal_id if isinstance(proposal_id, str) else ""
    proposal = _PROPOSALS.get(pid) if pid else None
    sensitivity = proposal["sensitivity"] if proposal else ""
    current = proposal["status"] if proposal else ""
    decision = "approve" if approve is True else ("reject" if approve is False else "invalid")

    def refuse(reason: str, message: str) -> dict[str, Any]:
        _audit(step, pid, actor, decision, current, current, sensitivity, len(note), reason)
        return _answer(pid, current, message)

    try:
        if not internal_rag_ingestor.enabled():
            return refuse("disabled", "The internal RAG is switched off (ENABLE_INTERNAL_RAG).")
        if actor != required_role:  # BEFORE the proposal is judged, so a wrong role learns nothing about which proposals exist
            return refuse("wrong_role", f"Only the {required_role} may take this step.")
        if decision == "invalid":
            return refuse("invalid", "The decision must be true (approve) or false (reject).")
        if proposal is None:
            return refuse("not_found", "No such proposal.")
        if current != required_status:
            return refuse("wrong_status", f"This proposal is {current}, not {required_status}: this step cannot run on it now.")
        if proposal["busy"]:
            return refuse("busy", "Another decision on this proposal is still being processed.")

        target = _next_status(step, approve is True, sensitivity)
        if target != APPROVED:  # a hand-over to the next gate, or a final rejection: nothing is ingested
            _history(proposal, step, actor, decision, current, target, note)
            proposal["status"] = target
            if target == REJECTED:
                proposal["content"] = None  # a rejected document is not kept
            _audit(step, pid, actor, decision, current, target, sensitivity, len(note))
            return _answer(pid, target, None)

        # The final approval: the decision and the ingestion are ONE step. ``busy`` stops a second decision from racing the await below.
        proposal["busy"] = True
        try:
            metadata = {**proposal["metadata"], "proposed_by": proposal["proposed_by"], "approved_by": actor if step == STEP_CEO else CAO_ROLE, "date_ingested": _now()}
            result = await internal_rag_ingestor.ingest_internal_document(proposal["content"], metadata, proposal["proposed_by"])
        finally:
            proposal["busy"] = False
        if not result.get("success"):
            _history(proposal, step, actor, "ingestion_failed", current, current, note)
            _audit(step, pid, actor, decision, current, current, sensitivity, len(note), "ingestion_failed")
            return _answer(pid, current, f"Approved, but the document could not be ingested, so the proposal stays {current}: {result.get('error') or 'unknown error'}")
        _history(proposal, step, actor, decision, current, APPROVED, note, document_id=result["document_id"])
        proposal["status"], proposal["document_id"], proposal["content"] = APPROVED, result["document_id"], None
        _audit(step, pid, actor, decision, current, APPROVED, sensitivity, len(note))
        return _answer(pid, APPROVED, None)
    except Exception as exc:  # only the TYPE: the text can carry the document
        logger.error("internal_rag_approval: %s failed (%s)", step, type(exc).__name__)
        if proposal is not None:
            proposal["busy"] = False
        return _answer(pid, proposal["status"] if proposal else "", f"The step failed unexpectedly ({type(exc).__name__}); the proposal was not changed.")



async def coo_review(proposal_id: str, approved: bool, comments: str, *, actor_role: str = "") -> dict:
    """The COO curates (is the document ours to keep and is the IP protected). Needs ``pending_co_review``. Approved: ``pending_cao_validation``. Rejected: ``rejected``. NEVER RAISES.
    ``actor_role`` must be "COO" (keyword-only, no default: an unstated actor is refused)."""
    return await _decide(STEP_COO, proposal_id, approved, comments, actor_role)


async def cao_validate(proposal_id: str, validated: bool, comments: str, *, actor_role: str = "") -> dict:
    """The CAO validates the biological and operational accuracy. Needs ``pending_cao_validation``. Validated: ``pending_ceo_approval`` for a HIGH-sensitivity document, otherwise ``approved``
    and the document is ingested. Rejected: ``rejected``. NEVER RAISES. ``actor_role`` must be "CAO"."""
    return await _decide(STEP_CAO, proposal_id, validated, comments, actor_role)


async def ceo_approve(proposal_id: str, approved: bool, comments: str, *, actor_role: str = "") -> dict:
    """The CEO's final authority over a HIGH-sensitivity document. Needs ``pending_ceo_approval``. Approved: ``approved`` and the document is ingested. Rejected: ``rejected``. NEVER RAISES.
    ``actor_role`` must be "CEO"."""
    return await _decide(STEP_CEO, proposal_id, approved, comments, actor_role)


# ---------------------------------------------------------------------------------------------- reading, for the reviewer whose turn it is
_REVIEWER_STATUS = {COO_ROLE: PENDING_COO, CAO_ROLE: PENDING_CAO, CEO_ROLE: PENDING_CEO}  # who may read a proposal's content, and only while it waits for them


def list_pending(actor_role: str) -> list[dict[str, Any]]:
    """The proposals waiting for ``actor_role`` (the COO, CAO or CEO; anyone else gets []): id, sensitivity, classification, source, created_at. No content. Newest first. Never raises."""
    try:
        waiting = _REVIEWER_STATUS.get(_role(actor_role), "")
        if not waiting or not internal_rag_ingestor.enabled():
            return []
        rows = sorted((p for p in _PROPOSALS.values() if p["status"] == waiting), key=lambda p: p["created_at"], reverse=True)
        return [{"proposal_id": p["proposal_id"], "sensitivity": p["sensitivity"], "classification": p["metadata"].get("classification"), "source": p["metadata"].get("source"),
                 "created_at": p["created_at"]} for p in rows]
    except Exception as exc:
        logger.error("internal_rag_approval: list_pending failed (%s)", type(exc).__name__)
        return []


def view_proposal(proposal_id: str, actor_role: str) -> dict[str, Any]:
    """
    One proposal WITH its content, for the reviewer whose turn it is and nobody else: the COO while it is ``pending_co_review``, the CAO while ``pending_cao_validation``, the CEO while
    ``pending_ceo_approval``. Returns ``{"proposal_id", "status", "error", "proposal"}`` (``proposal`` is None on a refusal). Every attempt is audited (step ``view``). NEVER RAISES.
    """
    actor = _role(actor_role)
    pid = proposal_id if isinstance(proposal_id, str) else ""
    try:
        proposal = _PROPOSALS.get(pid) if pid else None
        current = proposal["status"] if proposal else ""
        sensitivity = proposal["sensitivity"] if proposal else ""
        reason, message = "", ""
        if not internal_rag_ingestor.enabled():
            reason, message = "disabled", "The internal RAG is switched off (ENABLE_INTERNAL_RAG)."
        elif actor not in _REVIEWER_STATUS:
            reason, message = "wrong_role", "Only the COO, CAO or CEO may read a proposal."
        elif proposal is None:
            reason, message = "not_found", "No such proposal."
        elif current != _REVIEWER_STATUS[actor]:
            reason, message = "wrong_status", f"This proposal is {current}: it is not waiting for you."
        if reason:
            _audit(STEP_VIEW, pid, actor, "view", current, current, sensitivity, 0, reason)
            return {**_answer(pid, current, message), "proposal": None}
        _audit(STEP_VIEW, pid, actor, "view", current, current, sensitivity, 0)
        return {**_answer(pid, current, None), "proposal": get_proposal(pid, include_content=True)}
    except Exception as exc:
        logger.error("internal_rag_approval: view failed (%s)", type(exc).__name__)
        return {**_answer(pid, "", f"The proposal could not be read ({type(exc).__name__})."), "proposal": None}

