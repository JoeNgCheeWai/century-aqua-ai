"""
FEEDBACK TRACKER: did the user's NEXT message say the last answer helped or missed?

    signal = detect_feedback_signal("thanks, that helped")     -> "positive" | "negative" | None      (pure code: no model, no database, free)
    await record_feedback(user_id, signal, "detailed")         -> the audit id, or None               (emotional memory + one AdminAuditLog row; never raises)

PHRASES, NOT WORDS. A feedback signal is a short reaction to the previous answer, so detection looks for specific phrases ("thanks", "that helped", "perfect", "exactly"; "that's not what I meant",
"wrong", "try again") and is deliberately cautious: a bare "no" counts only when it IS the message or is followed by punctuation ("No, ..."), because "no ammonia was detected" is a farm fact, not a verdict on an answer. A
message with BOTH kinds, or one that is a long question that merely contains "thanks" at the end, is not a signal at all: the two cancel, or the reaction is not the point. LIMITS: it is a phrase list, so
sarcasm ("great, thanks a lot") reads as positive, and a polite negative ("not quite what I needed") may be missed.

WHAT IS RECORDED. The signal type and the LAYOUT of the answer it reacted to (``context``, e.g. "detailed"), never the message: the emotional memory learns "this user pushes back on detailed answers",
and the audit row (action feedback_recorded) holds the message's length and hash only.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.governance import conscious_audit, emotional_memory_store
from app.models.conscious import SIGNALS

logger = logging.getLogger(__name__)

MAX_SIGNAL_WORDS = 25  # a longer message is a new question, not a reaction to the last answer
BARE_NEGATIVE_WORDS = 6  # a message that OPENS with "no" counts only when it is this short
POSITIVE = re.compile(r"\b(?:thanks|thank you|thx|that helped|this helped|it helped|that worked|that works|worked (?:perfectly|great)|perfect|exactly|spot on|great answer|that'?s (?:great|helpful|what i needed|exactly what i)|"
                      r"very helpful|much appreciated|appreciate it|nailed it|makes sense now|got it)\b", re.I)
NEGATIVE = re.compile(r"\b(?:that'?s not what i (?:meant|asked|wanted)|not what i (?:meant|asked|wanted)|that'?s wrong|that is wrong|(?:is|are|was) wrong|wrong answer|you'?re wrong|try again|"
                      r"that didn'?t help|that doesn'?t help|that did not help|not helpful|doesn'?t make sense|didn'?t answer|did not answer|you misunderstood|misunderstood)\b|^\s*wrong\b", re.I)
_BARE_NO = re.compile(r"^\s*(?:no|nope|nah)\s*[,.!:;-]", re.I)  # "No, ..." / "No. ..." / "Nope!": the punctuation after it is what makes it an answer ("no mortality since Tuesday" is a fact)
_BARE_NO_ONLY = re.compile(r"^\s*(?:no|nope|nah)\s*[.!]*\s*$", re.I)


def detect_feedback_signal(message: str) -> str | None:
    """"positive", "negative" or None. Cautious by design (see the module note). Never raises."""
    if not isinstance(message, str) or not message.strip() or len(message.split()) > MAX_SIGNAL_WORDS:
        return None
    positive = bool(POSITIVE.search(message))
    negative = bool(NEGATIVE.search(message)) or bool(_BARE_NO_ONLY.match(message)) or (bool(_BARE_NO.match(message)) and len(message.split()) <= BARE_NEGATIVE_WORDS)
    if positive == negative:  # neither, or both: they cancel
        return None
    return "positive" if positive else "negative"


async def record_feedback(user_id: str, signal: str, context: str = "", message: str = "") -> str | None:
    """
    Record one feedback signal: in the user's emotional memory (the ``context`` is the layout of the answer it reacted to) and as ONE AdminAuditLog row (feedback_recorded, message length and hash
    only). Returns the audit id, or None. NEVER RAISES: a failure in either place is logged by type and the other still happens.
    """
    if signal not in SIGNALS:
        return None
    recorded = False
    try:
        recorded = await asyncio.to_thread(emotional_memory_store.update_emotional_memory, user_id, None, signal) is not None
    except Exception as exc:
        logger.error("feedback_tracker: the emotional memory could not be updated (%s)", type(exc).__name__)
    return await conscious_audit.log_event(conscious_audit.FEEDBACK_ACTION, {"signal": signal, "context": context, "recorded_in_memory": recorded}, message, user_id)
