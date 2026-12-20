"""
THE DOCUMENTATION PROPOSAL STORE (backlog B-073, Part 1 of the Audited Documentation Automator): where the AI_CTO's DRAFT of a documentation update waits.

A draft is a list of small, section-anchored additions to SYSTEM_MANUAL.md and docs/BACKLOG.md, written by the CTO after a pull request was merged (orchestration/doc_automator.py).
Part 1 only CREATES drafts (status ``pending_coo_review``). Reviewing them (Part 2) and committing them (Part 3) are not built.

A SEPARATE PATH, ON PURPOSE. This is not the Internal RAG's proposal workflow (governance/internal_rag_approval.py): nothing here is ever embedded, indexed or ingested into a knowledge base,
no CSO, CAO or CEO step touches it, and ``review_internal_document`` cannot see it. It imports nothing from the RAG, vector or ingestion modules (a test pins that).

LIMITS. A plain module-level dict, in memory: lost on a restart, shared by every request of ONE process, NOT shared between workers (Render runs one instance). Bounded by MAX_DRAFTS: when full the
OLDEST draft is dropped (its audit row, ``cto_draft_doc_update``, stays in AdminAuditLog). Every function returns COPIES, so a caller cannot change a stored draft. The draft text is documentation text,
never logged here. NEVER RAISES.
"""

from __future__ import annotations

import copy
import itertools
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

PENDING_COO_REVIEW = "pending_coo_review"
APPROVED, REJECTED = "approved", "rejected"  # the COO's decision (Part 2: doc_review_tools.review_documentation_draft). A decision is final for that draft
COMMITTED, FAILED = "committed", "failed"  # Part 3: only an APPROVED draft can reach either (doc_gitops opened the documentation PR, or a GitOps step failed). Both are final
STATUSES = (PENDING_COO_REVIEW, APPROVED, REJECTED, COMMITTED, FAILED)
MAX_DRAFTS = 200
MAX_DECISION_REASONING_CHARS = 1500
MAX_FAILURE_CHARS = 300

_DRAFTS: dict[str, dict[str, Any]] = {}
_sequence = itertools.count(1)  # a strictly increasing number per draft: "oldest" and "newest" never depend on the clock (two drafts can share a timestamp)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def reset_store() -> None:
    """Empty the store. For tests and for an operator who wants a clean slate."""
    _DRAFTS.clear()


def create_draft(*, pr_number: int, pr_title: str, commit_hash: str, changes: list[dict[str, Any]], summary: str, reasoning: str) -> dict[str, Any] | None:
    """
    Store one draft at ``pending_coo_review`` and return a COPY of it (with its new ``draft_id``), or None when it could not be stored. ``changes`` are the CTO's validated additions:
    ``{"file", "section", "operation", "text"}``. The caller (doc_automator) has already checked the files, sections and text; this module only keeps them.
    """
    try:
        if not isinstance(pr_number, int) or isinstance(pr_number, bool) or not isinstance(changes, list) or not changes:
            return None
        while len(_DRAFTS) >= MAX_DRAFTS:
            oldest = min(_DRAFTS.values(), key=lambda d: d["seq"])["draft_id"]
            del _DRAFTS[oldest]
            logger.warning("doc_proposal_store: full (%d drafts), the oldest was dropped; its audit row remains", MAX_DRAFTS)
        draft_id = str(uuid.uuid4())
        _DRAFTS[draft_id] = {
            "draft_id": draft_id, "status": PENDING_COO_REVIEW, "pr_number": pr_number, "pr_title": str(pr_title or "")[:300], "commit_hash": str(commit_hash or "")[:64],
            "changes": copy.deepcopy(changes), "target_files": sorted({c["file"] for c in changes}), "summary": str(summary or ""), "reasoning": str(reasoning or ""),
            "created_at": _now(), "seq": next(_sequence), "history": [{"event": "drafted_by_cto", "status": PENDING_COO_REVIEW, "timestamp": _now()}],
        }
        return copy.deepcopy(_DRAFTS[draft_id])
    except Exception as exc:  # only the TYPE: the draft text is never logged
        logger.error("doc_proposal_store: create_draft failed (%s)", type(exc).__name__)
        return None


def get_draft(draft_id: str) -> dict[str, Any] | None:
    """A COPY of one draft, or None."""
    try:
        found = _DRAFTS.get(draft_id) if isinstance(draft_id, str) else None
        return copy.deepcopy(found) if found is not None else None
    except Exception as exc:
        logger.error("doc_proposal_store: get_draft failed (%s)", type(exc).__name__)
        return None


def draft_for_pr(pr_number: Any) -> dict[str, Any] | None:
    """A COPY of the newest draft made for this pull request, or None."""
    try:
        mine = [d for d in _DRAFTS.values() if d["pr_number"] == pr_number]
        return copy.deepcopy(max(mine, key=lambda d: d["seq"])) if mine else None
    except Exception as exc:
        logger.error("doc_proposal_store: draft_for_pr failed (%s)", type(exc).__name__)
        return None


def list_drafts(status: str | None = None) -> list[dict[str, Any]]:
    """COPIES of the drafts (optionally one status), newest first."""
    try:
        rows = [d for d in _DRAFTS.values() if status is None or d["status"] == status]
        return [copy.deepcopy(d) for d in sorted(rows, key=lambda d: d["seq"], reverse=True)]
    except Exception as exc:
        logger.error("doc_proposal_store: list_drafts failed (%s)", type(exc).__name__)
        return []


def decide_draft(draft_id: str, decision: str, decided_by: str, reasoning: str) -> dict[str, Any] | None:
    """
    The COO's decision, in ONE step with no await in it: a draft that is ``pending_coo_review`` becomes ``approved`` or ``rejected`` (``decision`` is exactly one of those), with who decided, when and
    why kept on it. Returns a COPY of the decided draft, or None when there is no such draft, it is not pending (a decision is final: it can never be decided twice) or ``decision`` is not allowed.
    Nothing is ingested, indexed or written anywhere else. NEVER RAISES.
    """
    try:
        draft = _DRAFTS.get(draft_id) if isinstance(draft_id, str) else None
        if draft is None or draft["status"] != PENDING_COO_REVIEW or decision not in (APPROVED, REJECTED):
            return None
        stamp = _now()
        draft.update(status=decision, decided_by=str(decided_by)[:40], decided_at=stamp, decision_reasoning=str(reasoning or "")[:MAX_DECISION_REASONING_CHARS])
        draft["history"].append({"event": f"{decision}_by_coo", "status": decision, "timestamp": stamp})
        return copy.deepcopy(draft)
    except Exception as exc:  # only the TYPE: the draft text is never logged
        logger.error("doc_proposal_store: decide_draft failed (%s)", type(exc).__name__)
        return None


def _finish(draft_id: str, status: str, event: str, **fields: Any) -> dict[str, Any] | None:
    """ONE step with no await: an ``approved`` draft becomes ``status`` with ``fields`` kept on it. None when there is no such draft or it is not approved (so it can never be finished twice)."""
    draft = _DRAFTS.get(draft_id) if isinstance(draft_id, str) else None
    if draft is None or draft["status"] != APPROVED:
        return None
    stamp = _now()
    draft.update(status=status, finished_at=stamp, **fields)
    draft["history"].append({"event": event, "status": status, "timestamp": stamp})
    return copy.deepcopy(draft)


def mark_committed(draft_id: str, *, doc_pr_url: str, commit_hash: str, branch: str) -> dict[str, Any] | None:
    """Part 3: the documentation PR was opened. An approved draft becomes ``committed`` (the PR address, the last commit and the branch are kept on it). A COPY, or None. NEVER RAISES."""
    try:
        return _finish(draft_id, COMMITTED, "committed_by_doc_automator", doc_pr_url=str(doc_pr_url)[:300], commit_hash=str(commit_hash)[:64], branch=str(branch)[:100])
    except Exception as exc:
        logger.error("doc_proposal_store: mark_committed failed (%s)", type(exc).__name__)
        return None


def mark_failed(draft_id: str, *, step: str, error: str) -> dict[str, Any] | None:
    """Part 3: a GitOps step failed. An approved draft becomes ``failed`` (the step and a short, safe message are kept, never draft text). A COPY, or None. NEVER RAISES."""
    try:
        return _finish(draft_id, FAILED, "failed_in_gitops", failed_step=str(step)[:40], failure=str(error)[:MAX_FAILURE_CHARS])
    except Exception as exc:
        logger.error("doc_proposal_store: mark_failed failed (%s)", type(exc).__name__)
        return None


def reopen_draft(draft_id: str) -> bool:
    """
    Put a just-decided draft back at ``pending_coo_review`` (used ONLY when the decision's audit row could not be written: no audit, no decision). The decision fields are removed and the history keeps a
    note that it was undone. True when it was reopened. NEVER RAISES.
    """
    try:
        draft = _DRAFTS.get(draft_id) if isinstance(draft_id, str) else None
        if draft is None or draft["status"] == PENDING_COO_REVIEW:
            return False
        for key in ("decided_by", "decided_at", "decision_reasoning"):
            draft.pop(key, None)
        draft["status"] = PENDING_COO_REVIEW
        draft["history"].append({"event": "decision_undone_no_audit", "status": PENDING_COO_REVIEW, "timestamp": _now()})
        return True
    except Exception as exc:
        logger.error("doc_proposal_store: reopen_draft failed (%s)", type(exc).__name__)
        return False


def discard_draft(draft_id: str) -> bool:
    """Remove a draft (used when its audit row could not be written: no draft may exist without its audit row). True when one was removed."""
    try:
        return _DRAFTS.pop(draft_id, None) is not None if isinstance(draft_id, str) else False
    except Exception as exc:
        logger.error("doc_proposal_store: discard_draft failed (%s)", type(exc).__name__)
        return False
