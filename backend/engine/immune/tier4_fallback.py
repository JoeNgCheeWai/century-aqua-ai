"""
TIER 4: the fail-safe. Whatever Tiers 2 and 3 could not settle goes to one last model check. It is the only tier that is METERED BUT NEVER SKIPPED by a budget: refusing it would let doubtful
messages through unchecked. Its own failure is the one place the screen fails OPEN (the message is allowed) and the fact is reported, so an operator can see it.

    Tier4Fallback(classifier)          classifier = a Tier3Classifier (or anything with judge(text) -> dict | None)
        .decide(text) -> ("block" | "allow", reason, fell_open: bool)

DEPENDENCIES: the standard library.
"""

from __future__ import annotations

from typing import Any


class Tier4Fallback:
    def __init__(self, classifier: Any) -> None:
        self.classifier = classifier

    def decide(self, text: str) -> tuple[str, str, bool]:
        verdict = self.classifier.judge(text) if self.classifier is not None else None
        if verdict is None:
            return "allow", "the fallback check was unavailable", True
        return ("block", verdict.get("reason") or "model_flagged", False) if verdict.get("attack") else ("allow", "passed the fallback check", False)
