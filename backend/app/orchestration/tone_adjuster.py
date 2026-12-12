"""
TONE ADJUSTER: turns a message's sentiment (and, when there is one, what is known about this user) into a ToneProfile: instructions the agent's system prompt carries.

    profile = get_tone_profile(sentiment, emotional_memory)      -> ToneProfile       (pure code: no model, no database)
    system  = apply_tone(system, execution_plan)                 -> str               (what each agent calls just before it sends its prompt)

CODE WRITES THE TEXT. The model only chose the sentiment LABEL; every word of the instructions comes from the fixed table below, so a message cannot smuggle text into an agent's prompt through this layer.
THE SIX RULES (the request listed none, so these are this module's own; edit them here): neutral changes nothing; frustrated skips background and leads with actions (under 200 words); confused goes step
by step in plain language; urgent leads with the one most important action (under 150 words); positive keeps the warmth and stays brief; excited matches the energy but stays calibrated.
WITH MEMORY (>= MIN_MESSAGES of history), code adds the user's learned preferences: someone who keeps wanting short answers gets a brevity line and a lower word limit, even on a neutral message.

STYLE ONLY, NEVER SUBSTANCE. The block that reaches the prompt (render_tone_block) says it changes tone, order and length only, and that every safety warning, caveat, confidence statement, source and
required section or closing line still stays; the Executive Constitution still wins. A word limit is ASKED for in the prompt, not enforced: the model can still run over it.

WHERE IT GOES. APPENDED to the end of the system prompt, AFTER the part Anthropic's prompt cache keys on (the constitution plus role prompt), so the cached prefix is untouched. Two sources, in order: the
per-query CONTEXT VARIABLE the Chief of Staff sets while it runs specialists (set_tone), else the plan an endpoint was handed (``execution_plan["conscious"]``). With neither, apply_tone returns the
prompt exactly as it was, so the layer being off changes no byte of any prompt.
"""

from __future__ import annotations

import contextvars
from typing import Any

from app.models.conscious import FORMATS, SENTIMENTS, EmotionalMemory, SentimentAnalysis, ToneProfile

MIN_CONFIDENCE = 0.5  # below this the classifier was guessing: the message is treated as neutral and the tone is not adapted
MIN_MESSAGES = 3  # a user's history counts for tone only once there are at least this many of their messages
CONCISE_WORDS = 200
MAX_INSTRUCTION_CHARS = 700
STYLE_ONLY = ("This changes only tone, order and length. Every safety warning, caveat, confidence statement, source and required section or closing line you would normally give still stays, "
              "and the Executive Constitution still wins.")

# sentiment -> (instructions, max_word_count, format_preference). "" means no adaptation at all.
RULES: dict[str, tuple[str, int | None, str]] = {
    "neutral": ("", None, "detailed"),
    "frustrated": ("User is frustrated. Skip background. Lead with action items. Keep under 200 words. Acknowledge the problem in one short sentence, without apologising at length.", 200, "action_first"),
    "confused": ("User seems confused. Use plain language and define any technical term the first time it appears. Go step by step, one idea per step. Give one short concrete example.", 350, "step_by_step"),
    "urgent": ("User needs this now. Put the single most important immediate action in the first sentence. Skip background. Keep under 150 words, but never leave out a safety-critical step.", 150, "action_first"),
    "positive": ("User is positive. Keep the friendly tone: confirm briefly what worked, then give the next step. Do not pad the answer.", None, "concise"),
    "excited": ("User is excited. Match the warmth in a sentence, but stay accurate and calibrated: name the risks and limits plainly and promise nothing you cannot support.", None, "detailed"),
}
assert set(RULES) == set(SENTIMENTS) and all(rule[2] in FORMATS for rule in RULES.values())

_tone: contextvars.ContextVar[ToneProfile | None] = contextvars.ContextVar("conscious_tone", default=None)


def get_tone_profile(sentiment: SentimentAnalysis, emotional_memory: EmotionalMemory | None = None) -> ToneProfile:
    """The tone for this message. Pure code. An unknown sentiment, or one the classifier was not sure of (confidence below MIN_CONFIDENCE), is neutral. With enough history, the user's learned
    preferences are layered on (see the module note)."""
    sure = isinstance(sentiment, SentimentAnalysis) and isinstance(sentiment.confidence, (int, float)) and sentiment.confidence >= MIN_CONFIDENCE
    label = sentiment.sentiment if sure and sentiment.sentiment in RULES else "neutral"
    text, words, layout = RULES[label]
    extra = []
    if isinstance(emotional_memory, EmotionalMemory) and emotional_memory.messages >= MIN_MESSAGES:
        prefs = emotional_memory.tone_preferences
        if prefs.get("prefers_concise") and layout != "action_first":
            extra.append("This user has often wanted short answers: be brief and put the answer first.")
            words, layout = min(words or CONCISE_WORDS, CONCISE_WORDS), "concise"
        if prefs.get("prefers_step_by_step") and layout in ("detailed", "concise"):
            extra.append("This user has often needed things explained step by step: number the steps.")
            layout = "step_by_step"
        if prefs.get("dislikes_long_explanations") and not extra:
            extra.append("This user has pushed back on long explanations: keep it short.")
            words = min(words or CONCISE_WORDS, CONCISE_WORDS)
    return ToneProfile(sentiment=label, tone_instructions=" ".join([text, *extra]).strip()[:MAX_INSTRUCTION_CHARS], max_word_count=words, format_preference=layout)


def render_tone_block(instructions: Any) -> str:
    """The block appended to a system prompt for these instructions, or '' when there are none."""
    text = " ".join(instructions.split())[:MAX_INSTRUCTION_CHARS] if isinstance(instructions, str) else ""
    return f"COMMUNICATION STYLE (how to say it, never what is true)\n{text}\n{STYLE_ONLY}" if text else ""


def set_tone(profile: ToneProfile | None) -> Any:
    """Make ``profile`` the tone of every agent call made from this context (asyncio tasks and to_thread calls inherit it). Returns a token for reset_tone."""
    return _tone.set(profile)


def reset_tone(token: Any) -> None:
    if token is not None:
        _tone.reset(token)


def _instructions_for(execution_plan: Any) -> str:
    profile = _tone.get()
    if profile is not None:
        return profile.tone_instructions
    conscious = execution_plan.get("conscious") if isinstance(execution_plan, dict) else None
    tone = conscious.get("tone") if isinstance(conscious, dict) else None
    return tone.get("tone_instructions", "") if isinstance(tone, dict) else ""


def apply_tone(system: Any, execution_plan: Any = None) -> Any:
    """``system`` with the tone block appended, or UNCHANGED (the very same object) when there is no tone to apply or ``system`` is not a string. Never raises."""
    try:
        block = render_tone_block(_instructions_for(execution_plan))
        return system + "\n\n" + block if block and isinstance(system, str) else system
    except Exception:
        return system
