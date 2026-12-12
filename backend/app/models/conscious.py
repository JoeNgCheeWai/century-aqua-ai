"""
The records of the CONSCIOUS LAYER (user experience adaptation): how the executives adapt their tone to the person they are talking to. NOT consciousness: a small, rule-driven adaptation.

  * ``SentimentAnalysis``  what one message sounds like (one of SENTIMENTS), how sure the classifier was, and a few words on why (never a quote of the message);
  * ``ToneProfile``        how to answer that message: instructions injected into an agent's system prompt, an optional word limit and a layout preference. Changes style and length only;
  * ``EmotionalMemory``    what has been learned about ONE user over time: counts of how they have sounded, the tone they seem to prefer, and their recent feedback signals.

These are plain records: no behaviour beyond a JSON-ready view. What a sentiment IS is decided by Haiku (orchestration/sentiment_detector.py); everything after that (the tone text, the preferences, the
counts) is decided by code. No message text is ever stored in any of them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SENTIMENTS = ("neutral", "frustrated", "confused", "urgent", "positive", "excited")
FORMATS = ("concise", "step_by_step", "detailed", "action_first")
SIGNALS = ("positive", "negative")  # the feedback signals feedback_tracker can detect


@dataclass
class SentimentAnalysis:
    sentiment: str  # one of SENTIMENTS
    confidence: float  # 0.0 to 1.0, as the classifier stated it (0.0 when nothing could be classified)
    reasoning: str  # a few words, never a quote of the message

    def as_dict(self) -> dict[str, Any]:
        return {"sentiment": self.sentiment, "confidence": self.confidence, "reasoning": self.reasoning}


@dataclass
class ToneProfile:
    sentiment: str
    tone_instructions: str  # injected into the agent's system prompt; "" means no adaptation
    max_word_count: int | None  # a limit the instructions ask for; it is asked, not enforced
    format_preference: str  # one of FORMATS

    def as_dict(self) -> dict[str, Any]:
        return {"sentiment": self.sentiment, "tone_instructions": self.tone_instructions, "max_word_count": self.max_word_count, "format_preference": self.format_preference}


@dataclass
class EmotionalMemory:
    user_id: str
    sentiment_patterns: dict[str, Any] = field(default_factory=dict)  # {"frustrated_count": 3, "messages": 9, "avg_session_sentiment": "neutral", "recent": [...]}
    tone_preferences: dict[str, Any] = field(default_factory=dict)  # {"prefers_concise": True, "prefers_step_by_step": False, "dislikes_long_explanations": True}
    feedback_signals: list[dict[str, Any]] = field(default_factory=list)  # newest last: [{"signal": "positive", "at": "...Z", "context": "prior_answer"}]

    @property
    def messages(self) -> int:
        value = self.sentiment_patterns.get("messages", 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def as_dict(self) -> dict[str, Any]:
        return {"user_id": self.user_id, "sentiment_patterns": dict(self.sentiment_patterns), "tone_preferences": dict(self.tone_preferences), "feedback_signals": list(self.feedback_signals)}
