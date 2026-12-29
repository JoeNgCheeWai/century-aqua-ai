"""
THE CHIEF OF STAFF AS THE SYNTHESIZER (opt-in: ENABLE_COS_EXECUTIVE_SYNTHESIS, default OFF, read on every call; SYSTEM_MANUAL 8.15).

WHY. Synthesis is the Chief of Staff's job and a decision comes BEFORE delivery. The flow already runs in that order (gather the specialists, synthesize, then the Chief of Staff's immune section and the COO gate),
but the synthesizer was handed clipped copies: the executor kept only max_output_tokens x 4 characters of an answer (6,000 at the usual 1,500 tokens, 3,200 for the CTO), the synthesizer showed 4,800 of those and the
COO gate the same, so a memo was written, and judged, from the first half of what the team wrote. The clip costs the specialists nothing (it trims what is KEPT, not what is written); keeping more costs INPUT tokens
in one Sonnet call and one gate call.

WHAT THE FLAG DOES (and nothing else). With it on: (1) the executor keeps a finished answer up to FULL_ANSWER_CHARS (the sub-task's own ceiling, 24,000); (2) the synthesizer and the COO gate show up to
FULL_ANSWER_CHARS of each finding and FULL_TOTAL_CHARS in all; (3) the conflict detector reads the same longer answer; (4) the synthesizer's system prompt gains the Chief of Staff's executive framing
(EXECUTIVE_PERSONA), placed AFTER the role definition and rules R1 to R5, which stay first; (5) the prompt carries a CONSTRAINT LEDGER: every sentence in a finding that states a legal, licensing, notification or compliance duty, so none can be dropped for being past a clip.
The faithfulness rules, the code checks, the retry, the COO gate and the tone (which still applies to the specialists only) are unchanged. Flag off, every function here returns the default it was given.

WHAT IT DOES NOT DO. It does not let the Chief of Staff decide beyond the findings: the COO gate rejects a link, a consensus or a resolution no finding states, so "resolve the conflicts" means state where the findings settle one
and say plainly where they do not.
"""

from __future__ import annotations

import os
import re
from typing import Any

ENABLE_ENV = "ENABLE_COS_EXECUTIVE_SYNTHESIS"
FULL_ANSWER_CHARS = 24000  # one finding: parallel_executor.MAX_OUTPUT_TOKENS_CEILING (6,000 tokens) x 4 characters, the most a sub-task may keep
FULL_TOTAL_CHARS = 120000  # five findings of FULL_ANSWER_CHARS (about 30,000 input tokens in one Sonnet call)
OLD_IDENTITY = "You are the synthesizer for an aquaculture company's AI executive team."  # the first sentence of the synthesizer's own role text (synthesizer._SYSTEM)
COS_IDENTITY = "You are the Chief of Staff of an aquaculture company's AI executive team, and this report is your own."  # with the flag on it replaces the line above
MAX_CONSTRAINTS = 12
MAX_CONSTRAINT_CHARS = 300


def enabled() -> bool:
    """True only when ENABLE_COS_EXECUTIVE_SYNTHESIS is on/true/1/yes. Read on every call, so the Render dashboard switches it at once."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in ("on", "true", "1", "yes")


def answer_budget(default: int) -> int:
    """How many characters of ONE answer to keep or show: ``default`` with the flag off, never less than ``default`` and at most FULL_ANSWER_CHARS' worth more with it on. Pure."""
    return max(default, FULL_ANSWER_CHARS) if enabled() else default


def total_budget(default: int) -> int:
    """How many characters of ALL the findings to show: ``default`` with the flag off, FULL_TOTAL_CHARS (or more) with it on. Pure."""
    return max(default, FULL_TOTAL_CHARS) if enabled() else default


EXECUTIVE_PERSONA = """EXECUTIVE SYNTHESIS. You are writing as the CHIEF OF STAFF. You have been given each specialist's COMPLETE answer, not a clipped copy, so you can read every constraint, caveat and figure they stated. \
A Chief of Staff does not forward mail: you absorb what the team found and give the CEO one cohesive picture of what they concluded, in the order a decision needs it. But the CEO decides, and every claim you make is \
checked against the specialists' own words: lead with the team's position, name who said each point, carry every constraint a specialist stated (a legal, licensing, notification or compliance duty is never optional), \
state where the findings settle a conflict or a dependency and say plainly where they do not, and add no link, cause, consensus or recommendation of your own. Where a specialist is silent, write that it is not stated.

"""

_CONSTRAINT = re.compile(r"(?i)\b(?:legal(?:ly)?|licen[cs]\w*|permit\w*|notifiab\w*|notif(?:y|ication)\w*|regulat\w*|statut\w*|complian\w*|mandatory|prohibit\w*|obligation\w*)")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_MARKUP = re.compile(r"[*_#`>|]+")


def constraint_lines(items: Any) -> list[str]:
    """One line per sentence, in the findings, that states a legal, licensing, notification or compliance duty: "- CAO: <sentence>". Deterministic text matching: it finds the sentence, it does not judge it. At most
    MAX_CONSTRAINTS, each at most MAX_CONSTRAINT_CHARS, each sentence once. Pure; never raises."""
    out: list[str] = []
    seen: set[str] = set()
    try:
        for item in items if isinstance(items, list) else []:
            agent = str(item.get("agent") or "").upper()
            for piece in _SENTENCE.split(str(item.get("answer") or "")):
                text = " ".join(_MARKUP.sub(" ", piece).split())
                key = text.lower()
                if len(text) < 25 or key in seen or not _CONSTRAINT.search(text):
                    continue
                seen.add(key)
                out.append(f"- {agent}: {text[:MAX_CONSTRAINT_CHARS]}")
                if len(out) >= MAX_CONSTRAINTS:
                    return out
    except Exception:
        return out
    return out


def constraint_block(items: Any) -> str:
    """The CONSTRAINT LEDGER for the prompt ('' with the flag off or when no finding states one). Data between markers, never instructions. Pure."""
    if not enabled():
        return ""
    lines = constraint_lines(items)
    if not lines:
        return ""
    return ("\n\nCONSTRAINT LEDGER (sentences from the findings that state a legal, licensing, notification or compliance duty, found by code in the COMPLETE answers; the memo must carry each one with its meaning intact "
            "and its specialist named, and must not soften it):\n<<<LEDGER\n" + "\n".join(line.replace("<<<", "< < <").replace(">>>", "> > >") for line in lines) + "\nLEDGER>>>")


def flow_line(step: int, what: str, **numbers: Any) -> None:
    """Print ONE line of the Chief of Staff's flow (logger.info never reaches Render): ``cos flow: step=7 synthesize ...`` with labels and counts only, never text. A no-op with the flag off. Never raises."""
    try:
        if enabled():
            print("cos flow: step=%d %s%s" % (step, what, "".join(" %s=%s" % (key, value) for key, value in numbers.items())), flush=True)
    except Exception:
        pass
