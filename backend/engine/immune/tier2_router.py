"""
TIER 2: the routing optimiser. A cheap classifier (the reference host uses a Qwen model; any callable works) looks at a message Tier 1 did not block and answers
``block``, ``allow`` or ``escalate``. A confident answer ends the screen; ``escalate`` (or no answer) passes the message to the next tier.

    Tier2Router(classify=None, block_at=0.85, allow_at=0.85)
        .route(text) -> "block" | "allow" | "escalate"

``classify(text) -> {"attack": bool, "confidence": float}`` or None. Fail-safe by design: no classifier, an exception, a malformed answer or a confidence under the threshold all mean ``escalate``,
never ``allow``. The costly tiers are optional, so a router that cannot decide must not wave a message through.
DEPENDENCIES: the standard library.
"""

from __future__ import annotations

import math
from typing import Any, Callable

ESCALATE = "escalate"


class Tier2Router:
    def __init__(self, classify: Callable[[str], dict[str, Any] | None] | None = None, block_at: float = 0.85, allow_at: float = 0.85) -> None:
        self.classify, self.block_at, self.allow_at = classify, block_at, allow_at

    def route(self, text: str) -> str:
        if self.classify is None or not isinstance(text, str) or not text.strip():
            return ESCALATE
        try:
            answer = self.classify(text)
            attack, confidence = answer.get("attack"), answer.get("confidence")  # type: ignore[union-attr]
        except Exception:
            return ESCALATE
        if not isinstance(attack, bool) or isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence):
            return ESCALATE
        if attack and confidence >= self.block_at:
            return "block"
        if not attack and confidence >= self.allow_at:
            return "allow"
        return ESCALATE
