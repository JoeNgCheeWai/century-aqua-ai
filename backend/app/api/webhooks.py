"""
POST /api/webhooks/github: the GitHub webhook receiver of the Audited Documentation Automator (backlog B-073, Part 1; the logic is orchestration/doc_automator.py).

    200  the flag ENABLE_DOC_AUTOMATOR is off (the default): NOTHING happens. No signature check, no audit row, no task, no log of the body.
         Also: a delivery that is signed correctly but is not a merged pull request (a ping, a push, an unmerged close, a PR from another repository, a documentation sync) is ignored.
    202  a correctly signed, merged pull request: the draft is made in a background task, after this answer.
    400  the body is not valid JSON (checked only AFTER the signature).
    403  the signature is missing or wrong. One ``doc_automator_webhook_auth_failed`` row is written (the caller's address and what the header looked like, never its value).
    503  ENABLE_DOC_AUTOMATOR is on but GITHUB_WEBHOOK_SECRET is not set: nothing is processed (fails closed).

SECURITY. The only key is GitHub's own signature: X-Hub-Signature-256 = sha256=HMAC-SHA256(GITHUB_WEBHOOK_SECRET, the RAW body). It is checked on the raw bytes BEFORE the JSON is read, in constant time. The body is
never logged and never stored. Nothing in this module reads, changes or opens a pull request: that is Part 3.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.orchestration import doc_automator

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 2_000_000  # GitHub caps a webhook payload at 25 MB; a pull_request event is a few KB, so a larger body is refused unread


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post("/api/webhooks/github")
async def github_webhook(request: Request):
    if not doc_automator.enabled():
        return JSONResponse(status_code=200, content={"processed": False, "reason": "disabled"})  # the flag is off: absolutely nothing else happens
    secret = doc_automator.webhook_secret()
    if not secret:
        logger.error("doc_automator: ENABLE_DOC_AUTOMATOR is on but GITHUB_WEBHOOK_SECRET is not set; the delivery was refused")
        return JSONResponse(status_code=503, content={"detail": "The webhook secret is not configured."})
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        await doc_automator.record_auth_failure(_ip(request), request.headers.get("x-hub-signature-256"))  # too big to be a real delivery: treated as unauthenticated, never read
        return JSONResponse(status_code=403, content={"detail": "Invalid signature."})
    body = await request.body()
    signature = request.headers.get("x-hub-signature-256")
    if len(body) > MAX_BODY_BYTES or not doc_automator.verify_signature(secret, body, signature):
        await doc_automator.record_auth_failure(_ip(request), signature)
        return JSONResponse(status_code=403, content={"detail": "Invalid signature."})
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return JSONResponse(status_code=400, content={"detail": "The body is not valid JSON."})
    pr, reason = doc_automator.parse_event(request.headers.get("x-github-event"), payload)
    if pr is None:
        return JSONResponse(status_code=200, content={"processed": False, "reason": reason})
    task = doc_automator.start_pipeline(pr)
    if task is None:
        return JSONResponse(status_code=200, content={"processed": False, "reason": "busy: too many drafts are running, replay this delivery later"})
    return JSONResponse(status_code=202, content={"processed": True, "pr_number": pr.number})
