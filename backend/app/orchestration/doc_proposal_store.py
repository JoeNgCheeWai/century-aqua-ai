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
STATUSES = (PENDING_COO_REVIEW,)  # Part 2 adds the review outcomes
MAX_DRAFTS = 200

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


def discard_draft(draft_id: str) -> bool:
    """Remove a draft (used when its audit row could not be written: no draft may exist without its audit row). True when one was removed."""
    try:
        return _DRAFTS.pop(draft_id, None) is not None if isinstance(draft_id, str) else False
    except Exception as exc:
        logger.error("doc_proposal_store: discard_draft failed (%s)", type(exc).__name__)
        return False
