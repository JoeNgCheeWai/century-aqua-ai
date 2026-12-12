"""
GET /api/admin/emotional-memory/{user_id}: what the Conscious Layer (app/orchestration/conscious_layer.py) has learned about one user's tone, so the CEO can see how the system is adapting to them.

Gated by INTERNAL_ADMIN_KEY (header X-Internal-Admin-Key), exactly like every other GET /api/admin/* read: checked FIRST, before the user id is looked at. 503 until the key is set on the server, 401 for
a missing or wrong key. No agent key opens it. It only READS.

    GET /api/admin/emotional-memory/alice@example.com

    {user_id, found, tracked, sentiment_patterns, tone_preferences, feedback_signals, how_it_adapts, notes}

WHAT IT SHOWS: counts and labels the layer derived (how often the user sounded frustrated, the recent sentiments, the tone preferences code inferred, recent feedback signals and the layout of the answer
each reacted to) and ``how_it_adapts``: the tone instructions the CURRENT memory alone would add to a neutral message (so you can see what the user's history changes). It NEVER shows a message: none is stored.
``found`` is False when nothing is stored for this id; ``tracked`` is False for an id the layer does not track (a shared bucket such as "unknown"), which is not the same as "no data yet". A database
problem is a genuine 503 (app.api.admin.common.unavailable), never an empty profile: an empty body would read as "nothing is known", which may not be true.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Path

from app.api.admin import common
from app.api.security import require_admin_key
from app.governance import emotional_memory_store
from app.models.conscious import SentimentAnalysis
from app.orchestration import tone_adjuster

logger = logging.getLogger(__name__)
router = APIRouter()

WHAT = "Emotional memory"
NOTES = ("Counts, labels and timestamps only: no message is stored. Preferences are inferred by code from the counts and the feedback after enough messages, and are only a guide to tone. "
         "The layer only adapts style and length, never the substance of an answer.")


def _how_it_adapts(memory) -> dict:
    """What the user's HISTORY alone changes: the tone profile for a neutral message with this memory (it is the neutral tone, plus the preference lines, if any)."""
    profile = tone_adjuster.get_tone_profile(SentimentAnalysis("neutral", 1.0, "history only"), memory)
    return {"applies": bool(profile.tone_instructions), "tone_instructions": profile.tone_instructions, "max_word_count": profile.max_word_count, "format_preference": profile.format_preference,
            "needs_messages": tone_adjuster.MIN_MESSAGES, "messages_so_far": memory.messages}


@router.get("/emotional-memory/{user_id}")
async def get_emotional_memory(user_id: str = Path(..., max_length=emotional_memory_store.MAX_USER_ID_CHARS), x_internal_admin_key: str | None = Header(default=None)):
    require_admin_key(x_internal_admin_key)  # before anything else
    if not common.TARGET_ID.match(user_id):  # the same id format every request header and admin target uses (letters, digits and _ . : @ + -, at most 100): anything else cannot be a real user id
        raise HTTPException(status_code=422, detail="user_id is not valid.")
    if not emotional_memory_store.is_trackable(user_id):
        memory = emotional_memory_store.to_memory(user_id, emotional_memory_store.blank_state())
        return {**memory.as_dict(), "found": False, "tracked": False, "how_it_adapts": _how_it_adapts(memory),
                "notes": [NOTES, "This id is a shared bucket (for example 'unknown'), so the layer does not keep a profile for it."]}
    common.require_database(WHAT)
    try:
        memory = await emotional_memory_store.get_emotional_memory_async(user_id)
    except Exception as exc:
        raise common.unavailable(WHAT, exc) from exc
    found = bool(memory.sentiment_patterns or memory.tone_preferences or memory.feedback_signals)
    return {**memory.as_dict(), "found": found, "tracked": True, "how_it_adapts": _how_it_adapts(memory), "notes": [NOTES]}
