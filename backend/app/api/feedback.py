"""
POST /api/feedback: an end user's thumbs up or thumbs down on ONE answer. The user half of Law 7 (Learning): the CEO's approvals already calibrate memories, this lets the people the
answers were given to do the same. See SYSTEM_MANUAL.md section 6.11.

    headers  X-Internal-CAO-Key: <INTERNAL_CAO_KEY>    the platform's own server holds it (no new key, no new variable); checked FIRST, before the user and before the body
             X-User-Id: <the signed-in user>           required; 'unknown' and 'pool' are refused (feedback belongs to a person)
    body     {"run_id": "7", "rating": "up" | "down", "comment": "optional, at most 1000 characters"}
             run_id is the ``audit_id`` the answer came back with (a string of digits; a JSON number is accepted too). rating is EXACTLY "up" or "down" (lower case): anything else is 422.
    201      {"status": "recorded", "feedback_id", "run_id" (canonical), "rating"}
    401/503  a missing or wrong key / INTERNAL_CAO_KEY not set        400  no usable X-User-Id        422  the body is not valid
    404      no such answer for THIS user (an answer that does not exist and one that is somebody else's look the same)
    409      feedback for this answer already exists (one per answer, whoever sent it; the first one stands)
    503      the database is not configured, is slow, or the migration is not applied

WHAT HAPPENS AFTER THE RESPONSE (it never delays it: a FastAPI background task runs once the 201 has been sent). memory/controller.calibrate_for_user_feedback moves the calibrationScore of the
memories that bear on the question by +1 (up) or -1 (down), and saves the comment, if there is one, as a memory of that user's own. It never raises; if it fails the feedback row is still there.
WHO MAY RATE WHAT: only the user an answer was given to (the audit row's userId). An answer given to nobody in particular ('unknown') cannot be rated.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agents import memory_tools
from app.agents.execution_plan import redact_secrets
from app.api.security import require_actor, require_internal_key
from app.governance import feedback_store
from app.memory import controller as memory_controller



class NoEchoRoute(APIRoute):
    """FastAPI's default 422 repeats each bad value under ``input``. For this route that value can be a comment with a key in it, so the 422 keeps where and why (``loc``, ``msg``, ``type``) and drops what was sent."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                kept = [{key: value for key, value in error.items() if key in ("type", "loc", "msg")} for error in exc.errors()]
                return JSONResponse(status_code=422, content={"detail": jsonable_encoder(kept)})

        return guarded


router = APIRouter(route_class=NoEchoRoute)

MAX_COMMENT_CHARS = 1000
_RUN_ID = re.compile(r"[0-9]{1,10}")  # ASCII digits only ([0-9], not \d: int() would read Arabic-Indic digits too)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # every control character except tab and newline (Postgres refuses NUL outright)
UNAVAILABLE = {
    "database_not_configured": "Feedback is unavailable: the governance database is not configured.",
    "migration_missing": "Feedback is unavailable: the UserFeedback migration has not been applied.",
    "timeout": "Feedback is unavailable: the database did not answer in time. Try again.",
    "database_error": "Feedback is unavailable: the database could not store it. Try again.",
}


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt field is an error, never a silently dropped one

    run_id: str
    rating: Literal["up", "down"]  # strict: "UP", "Up", "thumbs_up", "" and null are all 422
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_CHARS)

    @field_validator("run_id", mode="before")
    @classmethod
    def _canonical_run_id(cls, value: Any) -> str:
        """The answer's audit id as canonical digits: "7", " 7", "07" and the number 7 are one answer, so none of them can be a way round the one-per-answer rule."""
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("run_id must be the audit_id of the answer, as a string of digits")
        text = str(value).strip()
        if not _RUN_ID.fullmatch(text):
            raise ValueError("run_id must be the audit_id of the answer, as a string of digits")
        return str(int(text))


class FeedbackResponse(BaseModel):
    status: Literal["recorded"] = "recorded"
    feedback_id: str
    run_id: str
    rating: Literal["up", "down"]


def clean_comment(text: str | None) -> str | None:
    """The comment as it is stored and remembered: control characters gone (newlines and tabs stay), anything that looks like a key or token masked, ends trimmed. None if nothing is left."""
    if text is None:
        return None
    kept = redact_secrets(_CONTROL.sub(" ", text)).strip()
    return kept or None


def require_feedback_key(x_internal_cao_key: str | None = Header(default=None)) -> None:
    """The gate as a dependency, so it runs before the body is validated: an unauthenticated caller learns nothing about the body's shape (401, or 503 when INTERNAL_CAO_KEY is not set)."""
    require_internal_key(x_internal_cao_key)


def feedback_user(x_user_id: str | None = Header(default=None)) -> str:
    """The signed-in user the platform's server names. Required, and it must be a person: 'unknown' and 'pool' mean nobody in particular, and feedback is tied to whom the answer was given."""
    who = require_actor(x_user_id, "X-User-Id", required=True)
    if memory_tools.owner_of(who) is None:
        raise HTTPException(status_code=400, detail="X-User-Id must name a signed-in user: feedback belongs to the person the answer was given to.")
    return who


@router.post("/api/feedback", status_code=201, response_model=FeedbackResponse)
async def submit_feedback(
    request: FeedbackRequest,
    background: BackgroundTasks,
    _: None = Depends(require_feedback_key),  # first: these two dependencies are solved before the body is looked at
    user_id: str = Depends(feedback_user),
):
    comment = clean_comment(request.comment)
    try:
        saved = await feedback_store.record(request.run_id, request.rating, comment, user_id)
    except feedback_store.FeedbackUnavailable as exc:
        print(f"feedback: could not store ({exc.reason}); answering 503", flush=True)  # printed: this app configures no root logger, so logger.* never reaches Render's log
        raise HTTPException(status_code=503, detail=UNAVAILABLE.get(exc.reason, UNAVAILABLE["database_error"])) from exc
    if saved.status == "not_found":
        raise HTTPException(status_code=404, detail="There is no answer with that run_id for this user.")
    if saved.status == "duplicate":
        raise HTTPException(status_code=409, detail="Feedback for this answer has already been recorded.")
    # Only the request that WON the insert gets here, so calibration runs once per answer however many requests race. It runs after the 201 is sent.
    background.add_task(memory_controller.calibrate_for_user_feedback, int(request.run_id), request.rating, user_id, comment)
    return FeedbackResponse(feedback_id=saved.feedback_id, run_id=request.run_id, rating=request.rating)
