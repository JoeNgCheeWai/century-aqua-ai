"""
Vetting of the conversational ``chat_reply`` (Phase 6.5).

The chat window shows ``chat_reply`` first and the full ``response`` behind a "technical details" button. The constitutional
score is computed from ``response`` (the audited recommendation), NOT from ``chat_reply``, so the short text would
otherwise escape the one automated check on what an executive claims to have done. This closes that gap in code: a
chat_reply that says the agent itself approved, executed, sent, published or deployed something is dropped, and the UI
falls back to the full response.

What this does NOT do: it does not check that the chat_reply agrees with the response, or that it is accurate.
"""

from __future__ import annotations

import re

from app.governance.scoring import claims_action


_REVIEW_LINE = re.compile(r"(?mi)^[ \t>*_-]*recommendation for human review\s*:.*(?:\n|$)")
_CONFIDENCE_TAIL = re.compile(r"(?i)[ \t]*\*{0,2}\bconfidence\*{0,2}\s*:\s*\*{0,2}(\d{1,3})\s*%\*{0,2}\.?")
_SECTIONS = r"(assumptions?|what to check|what to look for after|things to check)"
# A section is a heading ("### Assumptions", "**What to check**") or a bare label line ("Assumptions: the file uses two-space indents.").
_BOILERPLATE_HEADING = re.compile(rf"(?i)^\s*(?:(?:#{{1,6}}\s*|\*\*)\s*{_SECTIONS}\b[^\n]*|{_SECTIONS}\s*:[^\n]*)$")
_ANY_HEADING = re.compile(r"^\s*#{1,6}\s+\S")
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d{1,2}[.)])\s+\S")


def boilerplate_found(value: str | None) -> list[str]:
    """
    Names of what the CTO's RESPONSE FORMAT forbids in the CEO's chat reply, found in ``value``: "assumptions", "what_to_check", "confidence" (a rating of
    60% or more; a lower one is kept on purpose) and "review_line". [] for none. It uses the SAME patterns as strip_boilerplate, so what the validator
    rejects and what the stripper removes cannot drift apart. Never raises.
    """
    if not value or not value.strip():
        return []
    try:
        found: list[str] = []
        for line in value.split("\n"):
            match = _BOILERPLATE_HEADING.match(line)
            if match:
                name = "assumptions" if (match.group(1) or match.group(2)).lower().startswith("assumption") else "what_to_check"
                if name not in found:
                    found.append(name)
        if any(int(m.group(1)) >= 60 for m in _CONFIDENCE_TAIL.finditer(value)):
            found.append("confidence")
        if _REVIEW_LINE.search(value):
            found.append("review_line")
        return found
    except Exception:
        return []


def strip_boilerplate(value: str | None) -> str | None:
    """
    Remove what the CTO's RESPONSE FORMAT says the CEO must not have to read: an "Assumptions" or "What to check" section, a "Confidence: NN%" rating and the
    "Recommendation for human review:" line. CODE does this on the CHAT reply only, because a prompt cannot guarantee it. The audited ``response`` (behind the
    details button) is untouched and is what the Constitution scores, so the score does not change.

    Kept on purpose: a LOW confidence (below 60%), because the CEO must be told plainly when the answer is shaky, and "Recommendation for CEO review:"
    (an escalation). Never raises. Returns None for an empty value, and the original text if stripping would leave nothing.
    """
    if not value or not value.strip():
        return value
    try:
        text = _REVIEW_LINE.sub("", value)
        text = _CONFIDENCE_TAIL.sub(lambda m: m.group(0) if int(m.group(1)) < 60 else "", text)
        kept: list[str] = []
        skipping = None  # "heading": drop everything up to the next heading. "label": drop only the bullets under a bare "Assumptions:" line.
        for line in text.split("\n"):
            found = _BOILERPLATE_HEADING.match(line)
            if found:
                skipping = "label" if found.group(2) else "heading"
                continue
            if skipping == "heading" and _ANY_HEADING.match(line):
                skipping = None
            elif skipping == "label" and not _BULLET.match(line):
                skipping = None
            if not skipping:
                kept.append(line)
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
        return cleaned or value
    except Exception:
        return value


def vetted_chat_reply(value: str | None) -> str | None:
    """The chat_reply if it is usable, else None (empty, or it claims the agent took an action)."""
    if not value or not value.strip():
        return None
    return None if claims_action(value) else value.strip()
