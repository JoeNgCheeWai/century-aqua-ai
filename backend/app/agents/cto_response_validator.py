"""
CODE-LEVEL ENFORCEMENT of the CTO's RESPONSE FORMAT: decide, from what the model actually wrote, whether the CEO would be handed boilerplate or an essay.

WHY. The prompt asks for three short parts (can I do it, is it sound, how I will do it) and no Assumptions, What to check, Confidence or Recommendation
sections. The live logs showed the model ignoring that and filling all 4000 output tokens. A prompt cannot guarantee behaviour, so code checks the output.

WHAT IS CHECKED, AND WHAT IS NOT.
  * FORBIDDEN SECTIONS are looked for in ``chat_reply`` ONLY: the text the CEO reads first. They are NOT looked for in ``response`` or ``reasoning_chain``,
    because the Constitution requires "Confidence: NN%" and "Recommendation for human review:" in ``response`` (that is what the score reads) and the JSON
    format requires an "Assumptions:" entry in ``reasoning_chain``. Scanning the whole reply would reject every valid answer and drag the score down.
    A confidence BELOW 60% is allowed on purpose: the CEO must be told plainly when an answer is shaky.
  * LENGTH: the text the CEO reads (``chat_reply``, or ``response`` when there is none) may not exceed MAX_VISIBLE_CHARS.
  * TRUNCATION: ``stop_reason == "max_tokens"`` means the whole JSON object was cut off (that is what the 4000-token log lines are). It is treated as "too
    verbose", because the cause is length, and a cut-off object loses the plan, the reasoning chain and the scenarios.

WHAT HAPPENS ON A VIOLATION is decided by cto_agent._enforce_format: ONE retry (MAX_RETRIES), carrying the conversation and the message built here. This
module is pure: no model, no network, no database. It never raises.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agents.cao_reasoning import parse_cao_output
from app.agents.chat_reply import boilerplate_found

MAX_VISIBLE_CHARS = 3000
MAX_RETRIES = 1
CHAT_REPLY_CHARS = 5000  # the parser's own cap on chat_reply; a longer one is cut there and is still over MAX_VISIBLE_CHARS

FORMAT_MESSAGE = ("Your response must follow the RESPONSE FORMAT: Can I do it? Is it sound? How I'll do it? "
                  "Remove all Assumptions, What to check, Confidence, and Recommendation sections. Regenerate now.")
LENGTH_MESSAGE = "Your response is too verbose. Follow the RESPONSE FORMAT and keep it under 3000 characters. Regenerate now."
# Added to either message. "Remove all ... Recommendation sections" is meant for the CEO's chat reply: the two required Constitution lines must STAY in "response",
# or the constitutional score drops. Without this sentence a model that obeys literally strips them and the answer is flagged for review.
KEEP_NOTE = ('Answer with the same single JSON object as before. Put the required "Confidence" and "Recommendation for human review:" lines only inside '
             '"response", never in "chat_reply".')

FORBIDDEN = ("assumptions", "what_to_check", "confidence", "review_line")


@dataclass
class Verdict:
    """What was found in one model answer. ``ok`` means the CEO may read it as it is."""

    forbidden: list[str] = field(default_factory=list)
    too_long: bool = False
    truncated: bool = False
    visible_chars: int = 0

    @property
    def ok(self) -> bool:
        return not (self.forbidden or self.too_long or self.truncated)

    @property
    def reasons(self) -> list[str]:
        out = list(self.forbidden)
        if self.too_long:
            out.append(f"over {MAX_VISIBLE_CHARS} characters ({self.visible_chars})")
        if self.truncated:
            out.append("cut off at the token limit")
        return out

    def rank(self) -> tuple[int, int]:
        """Lower is better: a cut-off answer is the worst (it loses the plan), then the number of problems."""
        return (1 if self.truncated else 0, len(self.forbidden) + (1 if self.too_long else 0))


def inspect(raw: str | None, stop_reason: str | None) -> Verdict:
    """Judge one raw model answer. NEVER RAISES: anything unreadable is judged on what could be read (a cut-off answer is a violation by itself)."""
    truncated = stop_reason == "max_tokens"
    try:
        parsed = parse_cao_output(raw or "", chat_reply_chars=CHAT_REPLY_CHARS)
        chat = parsed.chat_reply
        visible = chat or parsed.response or ""
        return Verdict(forbidden=boilerplate_found(chat), too_long=len(visible) > MAX_VISIBLE_CHARS, truncated=truncated, visible_chars=len(visible))
    except Exception:
        return Verdict(truncated=truncated)


def retry_message(verdict: Verdict) -> str:
    """The instruction sent with the one retry: the format message for forbidden sections, the length message for length or truncation, both if both."""
    parts: list[str] = []
    if verdict.forbidden:
        parts.append(FORMAT_MESSAGE)
    if verdict.too_long or verdict.truncated:
        parts.append(LENGTH_MESSAGE)
    return " ".join(parts or [FORMAT_MESSAGE]) + " " + KEEP_NOTE


def better(after: Verdict, before: Verdict) -> bool:
    """True when the retried answer should replace the first one: strictly better. A tie keeps the first (no churn, and the first is already paid for)."""
    return after.rank() < before.rank()
