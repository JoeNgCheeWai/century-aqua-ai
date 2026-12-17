"""Automates the Walled Garden proposal routing (Phase 1: COO-only)."""
from __future__ import annotations
import asyncio
import logging
import os
from typing import Any

from fastapi import HTTPException

from app.agents import coo_agent as coo_module 
from app.governance import internal_rag_approval as approval
from app.api.security import require_agent_active

logger = logging.getLogger(__name__)

PENDING_COO = "pending_co_review"
POLL_INTERVAL = int(os.getenv("PROPOSAL_AUTOMATOR_POLL_INTERVAL", "10"))
MAX_ATTEMPTS = int(os.getenv("PROPOSAL_AUTOMATOR_MAX_ATTEMPTS", "2"))

_attempts: dict[str, int] = {}

async def _process_proposal(proposal_id: str) -> None:
    try:
        # Check kill switch. If inactive, require_agent_active raises HTTPException 503.
        try:
            await require_agent_active("coo")
        except HTTPException:
            logger.warning(f"proposal_automator: COO is inactive (kill switch), skipping {proposal_id}")
            return
        
        message = f"Please review internal RAG proposal {proposal_id}. Read the document, then decide whether to approve or reject it on the merits. Record your decision with the review_internal_document tool."
        
        result = await coo_module.get_coo_result(
            query=message,
            history=[],
            user_id="proposal_automator",
            user_tier="internal",
        )
        
        proposal = approval.get_proposal(proposal_id, include_content=False)
        new_status = proposal.get("status") if proposal else None
        
        if new_status and new_status != PENDING_COO:
            print(f"proposal_automator: {proposal_id} moved from {PENDING_COO} to {new_status}", flush=True)
            _attempts.pop(proposal_id, None)
            history = proposal.get("history") or []
            last = history[-1] if history and isinstance(history[-1], dict) else {}
            print(f"proposal_automator: {proposal_id} COO decision={last.get('decision')} comments={str(last.get('comments') or '')[:500]!r}", flush=True)
        else:
            logger.warning(f"proposal_automator: {proposal_id} still {PENDING_COO} after COO call")
            _attempts[proposal_id] = _attempts.get(proposal_id, 0) + 1
            if _attempts[proposal_id] >= MAX_ATTEMPTS:
                logger.error(f"proposal_automator: {proposal_id} hit max attempts ({MAX_ATTEMPTS}), leaving for human review")
    except Exception as exc:
        logger.error(f"proposal_automator: failed to process {proposal_id}: {type(exc).__name__}: {exc}")
        _attempts[proposal_id] = _attempts.get(proposal_id, 0) + 1

async def _poll_loop() -> None:
    print(f"proposal_automator: starting poll loop (interval={POLL_INTERVAL}s)", flush=True)
    while True:
        try:
            pending = approval.list_pending("COO")
            for p in pending:
                proposal_id = p["proposal_id"]
                if _attempts.get(proposal_id, 0) >= MAX_ATTEMPTS:
                    continue
                await _process_proposal(proposal_id)
                break 
        except Exception as exc:
            logger.error(f"proposal_automator: poll loop error: {type(exc).__name__}: {exc}")
        await asyncio.sleep(POLL_INTERVAL)

_task: asyncio.Task | None = None

def start_automator() -> None:
    global _task
    if os.getenv("PROPOSAL_AUTOMATOR_ENABLED", "false").lower() != "true":
        print("proposal_automator: disabled (set PROPOSAL_AUTOMATOR_ENABLED=true to enable)", flush=True)
        return
    if _task and not _task.done():
        print("proposal_automator: already running", flush=True)
        return
    _task = asyncio.create_task(_poll_loop())
    print("proposal_automator: background task started", flush=True)

def stop_automator() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        print("proposal_automator: background task stopped", flush=True)