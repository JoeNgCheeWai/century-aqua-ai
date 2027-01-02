"""
TONE POLISHER: rewrite an answer into plain, friendly language with ONE model call, and CHECK the rewrite in code before using it. On any problem the ORIGINAL comes back (fail-open).

    validate_rewrite(original, polished, truncated=False) -> str | None    the reason to reject the rewrite, or None when it is safe to use
    TonePolisher(rewrite=None)
        .polish(text, role="agent", is_report=False) -> str               NEVER RAISES

A rewrite is rejected when it is empty or cut off; a number of the original is missing; it invents a figure (two or more digits, or a decimal); a link or a code block is not kept exactly;
or it is under 40% or over 200% of the original's length. LIMIT: the check sees numbers, links and code, not meaning: a dropped sentence with no number in it passes.
``rewrite(text, role) -> (polished_text, truncated)`` is the model call, injected (the reference host (app/) has one: governance/tone_polisher). Reports (``is_report=True``) and very long texts are left as written.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import re
from typing import Callable

MAX_CHARS = 12000
MIN_RATIO, MAX_RATIO = 0.4, 2.0
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_LINK = re.compile(r"https?://\S+")
_CODE = re.compile(r"```.*?```|`[^`\n]+`", re.S)


def _figures(text: str) -> set[str]:
    return set(_NUMBER.findall(text))


def validate_rewrite(original: str, polished: str, truncated: bool = False) -> str | None:
    if not polished or not polished.strip():
        return "empty"
    if truncated:
        return "cut off by the token limit"
    if not _figures(original) <= _figures(polished):
        return "a number of the original is missing"
    invented = {n for n in _figures(polished) - _figures(original) if "." in n or "," in n or len(n) >= 2}
    if invented:
        return "an invented figure"
    for kind, pattern in (("link", _LINK), ("code", _CODE)):
        if any(item not in polished for item in pattern.findall(original)):
            return f"a {kind} was not kept exactly"
    ratio = len(polished) / max(1, len(original))
    if ratio < MIN_RATIO or ratio > MAX_RATIO:
        return "length changed too much"
    return None


class TonePolisher:
    def __init__(self, rewrite: Callable[[str, str], tuple[str, bool]] | None = None) -> None:
        self.rewrite = rewrite
        self.last_rejection: str | None = None

    def polish(self, text: str, role: str = "agent", is_report: bool = False) -> str:
        self.last_rejection = None
        if not isinstance(text, str) or not text.strip() or is_report or len(text) > MAX_CHARS or self.rewrite is None:
            return text
        try:
            polished, truncated = self.rewrite(text, role)
        except Exception as exc:  # only the TYPE: the text can carry request data
            self.last_rejection = type(exc).__name__
            return text
        reason = validate_rewrite(text, polished, truncated)
        if reason:
            self.last_rejection = reason
            return text
        return polished.strip()
