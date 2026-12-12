"""
EMOTIONAL MEMORY STORE: what the Conscious Layer has learned about ONE user's tone, kept in the EXISTING episodic memory table (Postgres ``ExecutiveMemory``), one row per user.

    memory = get_emotional_memory(user_id)                                            -> EmotionalMemory   (empty when nothing is stored; RAISES on a database problem)
    memory = update_emotional_memory(user_id, "frustrated", "negative", served_format="detailed")   -> EmotionalMemory, or None when this user is not tracked

WHAT A ROW IS. role "EMOTIONAL"; vectorId "emotional-" + a hash of the user id (the raw id is never stored); title "emotional profile"; insight = a small JSON object {sentiment_patterns, tone_preferences,
feedback_signals}: counts, labels and timestamps. NEVER a message, a quote or the model's reasoning. There is no Pinecone vector, so no search can ever surface it.

WHY THE ROW LOOKS LIKE THIS. ExecutiveMemory is read by code that must NOT see these rows: the consolidation pool (active rows of sourceType user_interaction: it would distil a person's mood into shared
executive rules), the dedup window (every non-archived row), and the founder pulse's count of active memories. So the row is sourceType "system_observation" and status "archived" (the one status every
existing reader skips): invisible to all of them, and not a lifecycle claim; the status here only means "not a servable memory". Both columns need their migrations: without them the write FAILS (an
error, nothing written) rather than leave a row those readers would pick up.

WHICH USERS. Only a real, named user: not "unknown", "anonymous" or the orchestrator's own id (they are shared buckets, and one mood for everyone is worse than none). ``is_trackable``.

LEARNED PREFERENCES are derived by code from the counts and the feedback (``derive_preferences``): someone who is often frustrated or urgent (>= 40% of their last 5-10 messages) is treated as preferring
concise answers; often confused (>= 30%): step by step; two or more NEGATIVE signals after a long answer: dislikes long explanations; two POSITIVE signals after a short or step-by-step one: prefers it.
An update is one transaction (the row is locked while it is read, changed and written), so two messages at once cannot lose each other's count.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from app.governance import db
from app.models.conscious import SENTIMENTS, SIGNALS, EmotionalMemory

TABLE, ROLE, SOURCE_TYPE, STATUS, TITLE = "ExecutiveMemory", "EMOTIONAL", "system_observation", "archived", "emotional profile"
KEY_PREFIX = "emotional-"
SHARED_IDS = frozenset({"unknown", "anonymous", "chief_of_staff", "none", "null", "undefined"})
MAX_USER_ID_CHARS = 100
MAX_RECENT, MAX_SIGNALS, MAX_CONTEXT_CHARS = 10, 10, 40
MIN_WINDOW, HURRY_SHARE, CONFUSED_SHARE, REPEAT_SIGNALS = 5, 0.4, 0.3, 2
HURRY, LONG_FORMATS, SHORT_FORMATS = ("frustrated", "urgent"), ("detailed", "step_by_step"), ("concise", "action_first")


def is_trackable(user_id: Any) -> bool:
    """True for a real, named user (see the module note). Anything else is not tracked."""
    return isinstance(user_id, str) and 0 < len(user_id.strip()) <= MAX_USER_ID_CHARS and user_id.strip().lower() not in SHARED_IDS


def memory_key(user_id: str) -> str:
    """The row's vectorId: a hash of the user id, so the raw id is never stored in this table."""
    return KEY_PREFIX + hashlib.sha256(("emotional:" + str(user_id).strip()).encode("utf-8")).hexdigest()[:32]


def _label(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_CONTEXT_CHARS]


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


# ----------------------------------------------------------------------------------------------------------- the state (pure)
def blank_state() -> dict[str, Any]:
    return {"sentiment_patterns": {}, "tone_preferences": {}, "feedback_signals": []}


def parse_state(raw: Any) -> dict[str, Any]:
    """The stored JSON as a state dict. Anything unreadable is a blank state (never raises)."""
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    state = blank_state()
    for key in ("sentiment_patterns", "tone_preferences"):
        state[key] = data.get(key) if isinstance(data.get(key), dict) else {}
    signals = data.get("feedback_signals")
    state["feedback_signals"] = [s for s in signals if isinstance(s, dict)][-MAX_SIGNALS:] if isinstance(signals, list) else []
    return state


def derive_preferences(patterns: dict[str, Any], signals: list[dict[str, Any]]) -> dict[str, bool]:
    """The tone preferences the counts and feedback support (see the module note). Pure code."""
    recent = [s for s in patterns.get("recent", []) if s in SENTIMENTS] if isinstance(patterns.get("recent"), list) else []
    window = len(recent) >= MIN_WINDOW

    def after(signal: str, formats: tuple[str, ...]) -> int:
        return sum(1 for s in signals if s.get("signal") == signal and s.get("context") in formats)

    return {"prefers_concise": (window and sum(recent.count(s) for s in HURRY) / len(recent) >= HURRY_SHARE) or after("positive", SHORT_FORMATS) >= REPEAT_SIGNALS,
            "prefers_step_by_step": (window and recent.count("confused") / len(recent) >= CONFUSED_SHARE) or after("positive", ("step_by_step",)) >= REPEAT_SIGNALS,
            "dislikes_long_explanations": after("negative", LONG_FORMATS) >= REPEAT_SIGNALS}


def apply_update(state: dict[str, Any], sentiment: str | None, feedback_signal: str | None = None, served_format: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The state after one more message: its sentiment counted, a feedback signal (about the PREVIOUS answer, whose layout was ``last_format``) recorded, preferences re-derived. Pure code."""
    patterns, signals = dict(state["sentiment_patterns"]), list(state["feedback_signals"])
    previous_format = patterns.get("last_format")
    if sentiment in SENTIMENTS:
        patterns["messages"] = _count(patterns.get("messages")) + 1
        patterns[f"{sentiment}_count"] = _count(patterns.get(f"{sentiment}_count")) + 1
        patterns["recent"] = ([s for s in patterns.get("recent", []) if s in SENTIMENTS] + [sentiment])[-MAX_RECENT:]
        counts = Counter(patterns["recent"])
        tied = [s for s in SENTIMENTS if counts[s] == max(counts.values())]
        patterns["avg_session_sentiment"] = "neutral" if "neutral" in tied else tied[0]
    if served_format:
        patterns["last_format"] = _label(served_format)
    if feedback_signal in SIGNALS:
        moment = (now or datetime.now(timezone.utc)).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"
        signals.append({"signal": feedback_signal, "at": moment, "context": _label(previous_format) or "unknown"})
    signals = signals[-MAX_SIGNALS:]
    return {"sentiment_patterns": patterns, "tone_preferences": derive_preferences(patterns, signals), "feedback_signals": signals}


def to_memory(user_id: str, state: dict[str, Any]) -> EmotionalMemory:
    return EmotionalMemory(user_id=user_id, sentiment_patterns=state["sentiment_patterns"], tone_preferences=state["tone_preferences"], feedback_signals=state["feedback_signals"])


# ----------------------------------------------------------------------------------------------------------- the database
def _read_sync(key: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT "insight" FROM "{TABLE}" WHERE "vectorId" = %s AND "role" = %s', (key, ROLE))
        rows = db.fetch_all(cur)
    return parse_state(rows[0]["insight"]) if rows else None


def get_emotional_memory(user_id: str) -> EmotionalMemory:
    """What is stored for this user, or an EMPTY memory when there is nothing (or the user is not tracked). RAISES on a database problem, so an outage is never read as 'nothing is known'."""
    state = _read_sync(memory_key(user_id)) if is_trackable(user_id) and db.is_configured() else None
    return to_memory(str(user_id), state or blank_state())


def _update_sync(key: str, sentiment: str | None, feedback_signal: str | None, served_format: str | None, now: datetime | None) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'INSERT INTO "{TABLE}" ("id","vectorId","role","title","insight","sourceType","status") VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT ("vectorId") DO NOTHING',
                    (str(uuid.uuid4()), key, ROLE, TITLE, json.dumps(blank_state()), SOURCE_TYPE, STATUS))
        cur.execute(f'SELECT "insight" FROM "{TABLE}" WHERE "vectorId" = %s AND "role" = %s FOR UPDATE', (key, ROLE))
        rows = db.fetch_all(cur)
        if not rows:
            raise LookupError("the emotional profile row is not there")  # the key exists under another role: never touch someone else's row
        state = apply_update(parse_state(rows[0]["insight"]), sentiment, feedback_signal, served_format, now)
        cur.execute(f'UPDATE "{TABLE}" SET "insight" = %s WHERE "vectorId" = %s AND "role" = %s', (json.dumps(state, separators=(",", ":")), key, ROLE))
    return state


async def get_emotional_memory_async(user_id: str) -> EmotionalMemory:
    return await db.run(get_emotional_memory, user_id)


def update_emotional_memory(user_id: str, sentiment: str | None, feedback_signal: str | None = None, *, served_format: str | None = None, now: datetime | None = None) -> EmotionalMemory | None:
    """
    Count one message's sentiment (None counts nothing), record a feedback signal and/or the layout of the answer just served (``served_format``) for this user, in ONE locked transaction. Returns
    the new memory, or None when the user is not tracked, the database is not configured, or there is nothing to record. RAISES on a database problem (the callers log the type and go on).
    """
    if not is_trackable(user_id) or not db.is_configured() or (sentiment not in SENTIMENTS and feedback_signal not in SIGNALS and not served_format):
        return None
    return to_memory(str(user_id), _update_sync(memory_key(user_id), sentiment, feedback_signal, served_format, now))
