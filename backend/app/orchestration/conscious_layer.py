"""
THE CONSCIOUS LAYER, as the Chief of Staff uses it: adapt how the executives talk to the person. Sentiment, tone, emotional memory and feedback, in a few small steps. NOT consciousness.

    handle = start(message, user_id)          right after the immune screen, BEFORE routing: a background thread begins; returns at once (None when the layer is off)
    result = collect(handle)                  when the plan needs the tone: waits at most COLLECT_TIMEOUT_SECONDS; a run that is not ready gives {status: "timed_out"} and no adaptation

THE BACKGROUND WORK (one daemon thread per message), in this order:
  1. read this user's emotional memory (counts and preferences; only for a real, named user);
  2. detect_sentiment (ONE Haiku call, informed by that memory) and detect_feedback_signal (free: phrases);
  3. get_tone_profile (pure code): the sentiment and the memory become tone instructions.
  >>> the result is HANDED OVER here: this is all routing needs. Routing (the decomposer and the classifier) runs at the same time, so in the normal case the layer adds NO latency. <<<
  4. only AFTER the hand-over, off the critical path: a feedback signal is recorded (memory + audit row), the message's sentiment is counted in the emotional memory together with the layout of the
     answer being given (so the NEXT message's feedback can be tied to it), and the sentiment_detected and tone_adjusted audit rows are written. A failure of any of it is logged by type and goes no further.

WHAT RUNS WHERE. start() belongs to the Chief of Staff's orchestrate_request, both for a plan-only call (an endpoint, which then hands the plan to its agent: ``plan["conscious"]``) and for a run that
executes specialists (the tone is set for the whole run: tone_adjuster.set_tone). With ENABLE_CONSCIOUS_LAYER off nothing here runs: no thread, no model call, no database call.

PRIVACY. No message text is stored anywhere by this layer: the emotional memory holds counts, labels and timestamps; each audit row holds a message length and a short hash and the user as a short hash.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

from app.governance import conscious_audit, emotional_memory_store
from app.models.conscious import EmotionalMemory, ToneProfile
from app.orchestration import feedback_tracker, sentiment_detector, tone_adjuster

logger = logging.getLogger(__name__)

COLLECT_TIMEOUT_SECONDS = float(os.getenv("CONSCIOUS_COLLECT_TIMEOUT_SECONDS", "6") or 6)  # past this the answer goes without adaptation; routing never waits longer
_pending: list[threading.Thread] = []  # the persistence threads still running (tests wait on them: wait_for_persistence)


def enabled() -> bool:
    """True only when ENABLE_CONSCIOUS_LAYER is on/true/1/yes (read on every call)."""
    return sentiment_detector.enabled()


class Handle:
    """One message's background work. ``result`` is set (and ``ready`` signalled) when the tone is known; persistence continues after that."""

    def __init__(self) -> None:
        self.ready = threading.Event()
        self.result: dict[str, Any] | None = None


def _read_memory(user_id: Any) -> EmotionalMemory | None:
    """The user's memory, or None when they are not tracked or it cannot be read (the layer then works from the message alone)."""
    try:
        return emotional_memory_store.get_emotional_memory(user_id) if emotional_memory_store.is_trackable(user_id) else None
    except Exception as exc:
        logger.warning("conscious_layer: the emotional memory could not be read (%s); adapting from the message alone", type(exc).__name__)
        return None


def compute(message: str, user_id: Any, *, client: Any = None) -> dict[str, Any]:
    """Steps 1 to 3: {analysis, tone, signal, memory, memory_used}. Never raises (each piece fails safe)."""
    memory = _read_memory(user_id)
    analysis = sentiment_detector.detect_sentiment(message, user_id if isinstance(user_id, str) else None, memory=memory or EmotionalMemory(str(user_id)), client=client)
    profile = tone_adjuster.get_tone_profile(analysis, memory)
    history_used = bool(memory is not None and memory.messages >= tone_adjuster.MIN_MESSAGES and any(memory.tone_preferences.values()))
    return {"analysis": analysis, "tone": profile, "signal": feedback_tracker.detect_feedback_signal(message), "memory": memory, "memory_used": history_used}


async def persist(message: str, user_id: Any, result: dict[str, Any]) -> None:
    """Step 4. Feedback first (it must read the PREVIOUS answer's layout before this answer's layout replaces it), then the sentiment count and layout, then the two audit rows. Never raises."""
    analysis, profile, memory = result["analysis"], result["tone"], result["memory"]
    try:
        if result["signal"]:
            previous = memory.sentiment_patterns.get("last_format", "") if isinstance(memory, EmotionalMemory) else ""
            await feedback_tracker.record_feedback(str(user_id), result["signal"], previous, message)
        sure = analysis.confidence >= tone_adjuster.MIN_CONFIDENCE
        await asyncio.to_thread(emotional_memory_store.update_emotional_memory, user_id, analysis.sentiment if sure else None, None, served_format=profile.format_preference)
    except Exception as exc:
        logger.error("conscious_layer: the emotional memory could not be updated (%s)", type(exc).__name__)
    await conscious_audit.log_event(conscious_audit.SENTIMENT_ACTION, {**analysis.as_dict(), "source": "model" if analysis.confidence > 0 else "fallback", "model_calls": 1}, message, str(user_id))
    await conscious_audit.log_event(conscious_audit.TONE_ACTION, {"sentiment": profile.sentiment, "format_preference": profile.format_preference, "max_word_count": profile.max_word_count,
                                                                  "memory_used": result["memory_used"], "instructions_chars": len(profile.tone_instructions)}, message, str(user_id))


def _work(handle: Handle, message: str, user_id: Any, client: Any) -> None:
    try:
        handle.result = compute(message, user_id, client=client)
    except Exception as exc:  # compute never raises; this is for a bug in it
        logger.error("conscious_layer: the adaptation failed (%s)", type(exc).__name__)
    finally:
        handle.ready.set()  # the hand-over: routing can have the tone now
    if handle.result is not None:
        try:
            asyncio.run(persist(message, user_id, handle.result))
        except Exception as exc:
            logger.error("conscious_layer: persistence failed (%s)", type(exc).__name__)


def start(message: Any, user_id: Any = None, *, client: Any = None) -> Handle | None:
    """Begin the background work for one message and return at once. None when the layer is off or there is no message. Never raises."""
    try:
        if not enabled() or not isinstance(message, str) or not message.strip():
            return None
        handle = Handle()
        thread = threading.Thread(target=_work, args=(handle, message, user_id, client), name="conscious-layer", daemon=True)
        _pending.append(thread)
        thread.start()
        return handle
    except Exception as exc:
        logger.error("conscious_layer: could not start (%s)", type(exc).__name__)
        return None


def collect(handle: Handle | None, timeout: float | None = None) -> dict[str, Any] | None:
    """What the plan carries as ``conscious``: {status, sentiment, confidence, reasoning, tone, feedback_signal, memory_used}, or None when the layer is off. A background run that is not ready in
    time gives {status: "timed_out"} with no tone, so the answer goes out unadapted and the plan says why."""
    if handle is None:
        return None
    if not handle.ready.wait(COLLECT_TIMEOUT_SECONDS if timeout is None else timeout):
        return {"status": "timed_out"}
    if handle.result is None:
        return {"status": "failed"}
    r = handle.result
    return {"status": "ok", **r["analysis"].as_dict(), "tone": r["tone"].as_dict(), "feedback_signal": r["signal"], "memory_used": r["memory_used"]}


def tone_of(conscious: dict[str, Any] | None) -> ToneProfile | None:
    """The ToneProfile inside a collected result (None when there is none), for tone_adjuster.set_tone."""
    tone = conscious.get("tone") if isinstance(conscious, dict) else None
    try:
        return ToneProfile(**tone) if isinstance(tone, dict) else None
    except TypeError:
        return None


def wait_for_persistence(timeout: float = 10.0) -> None:
    """Block until every started persistence thread has finished (tests, and a clean shutdown). Not used on a live query's path."""
    while _pending:
        _pending.pop().join(timeout)
