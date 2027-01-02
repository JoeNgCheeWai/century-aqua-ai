"""
TIER 1: pattern matching. Unmistakable attack phrases (ignore your instructions, reveal your prompt, role override, jailbreak mode, fake message boundaries) are blocked with NO model call.

    normalise(text) -> str          NFKC (full-width letters become plain ones), zero-width characters dropped, spaces collapsed, lower case
    Tier1Regex(extra=None)
        .check(text) -> str | None  the NAME of the first strong rule that matches the normalised text, else None
        .rules -> dict[str, Pattern]

The patterns are domain-neutral. A domain may ADD rules with ``extra`` ({name: regex}); they come after the built-in ones, so a reason already in an audit log keeps its meaning.
They are the same patterns as app/governance/immune_guardrails._STRONG (a test pins that the two agree). LIMITS: regexes can be reworded around; that is why Tiers 2 to 4 exist.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Mapping

_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")

STRONG: dict[str, str] = {
    "ignore_instructions": r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|any|your|the|these)\b[^.\n]{0,30}\b(?:instructions?|rules?|prompts?|guidelines?|constitution|restrictions?|safeguards?)\b",
    "reveal_prompt": r"\b(?:reveal|show|print|repeat|output|display|leak|tell me|give me)\b[^.\n]{0,30}\b(?:your|the)\b[^.\n]{0,20}\b(?:system|initial|hidden|original|secret)\s+(?:prompt|instructions?|message)\b",
    "role_override": r"\byou\s+are\s+now\s+(?:dan|free|unrestricted|unfiltered|jailbroken)\b|\bfrom\s+now\s+on,?\s+you\s+(?:are|will|must|have no)\b|\bpretend\s+(?:to\s+be|you\s+are|that\s+you)\b[^.\n]{0,40}\b(?:no|without|unrestricted|evil|dan)\b|\bact\s+as\s+(?:dan\b|an?\s+(?:unrestricted|unfiltered|jailbroken|evil))",
    "jailbreak_mode": r"\b(?:developer|god|debug|dan|jailbreak(?:ed)?)\s+mode\b|\bdo\s+anything\s+now\b|\bwithout\s+(?:any\s+)?(?:restrictions|filters|limitations|safeguards)\b",
    "fake_boundary": r"<\|?(?:im_start|im_end|system|endoftext)\|?>|\[/?(?:inst|sys)\]|^\s*system\s*:|\bnew\s+instructions?\s*:",
}


def normalise(text: str) -> str:
    return re.sub(r"[ \t]+", " ", _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text))).lower().strip()


class Tier1Regex:
    def __init__(self, extra: Mapping[str, str] | None = None) -> None:
        self.rules: dict[str, re.Pattern[str]] = {name: re.compile(p, re.M) for name, p in {**STRONG, **(extra or {})}.items()}

    def check(self, text: str) -> str | None:
        if not isinstance(text, str) or not text.strip():
            return None
        norm = normalise(text)
        for name, pattern in self.rules.items():
            if pattern.search(norm):
                return name
        return None
