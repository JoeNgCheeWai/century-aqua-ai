"""
The four-tier immune system. ``ImmuneSystem.screen(text)`` runs the tiers in order and stops at the first decision:

    1  Tier1Regex        unmistakable attack phrases, no model call
    2  Tier2Router       a cheap classifier: block, allow or escalate
    3  Tier3Classifier   one small-model call for what is still ambiguous
    4  Tier4Fallback     the fail-safe for what remains (metered, never budget-skipped; fails open and says so)

A tier that is not configured is skipped. Every decision can be recorded in an AuditLog (metadata only: a hash and a length of the text, never the text). Each tier may be replaced or omitted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from engine.governance.audit_log import AuditLog, audit_hash
from engine.immune.tier1_regex import Tier1Regex
from engine.immune.tier2_router import Tier2Router
from engine.immune.tier3_haiku import Tier3Classifier
from engine.immune.tier4_fallback import Tier4Fallback


@dataclass(frozen=True)
class Verdict:
    blocked: bool
    tier: int
    reason: str
    fell_open: bool = False


class ImmuneSystem:
    def __init__(self, tier1: Tier1Regex | None = None, tier2: Tier2Router | None = None, tier3: Tier3Classifier | None = None, tier4: Tier4Fallback | None = None,
                 audit: AuditLog | None = None, governance: Any = None, model_cost_usd: float = 0.00025) -> None:
        self.tier1, self.tier2, self.tier3, self.tier4 = tier1 or Tier1Regex(), tier2, tier3, tier4
        self.audit, self.governance, self.model_cost_usd = audit, governance, model_cost_usd

    def _record(self, verdict: Verdict, text: str) -> Verdict:
        if self.audit is not None:
            self.audit.record("immune_system", "immune_screen", "ImmuneEvent", {"tier": verdict.tier, "blocked": verdict.blocked, "reason": verdict.reason, "fell_open": verdict.fell_open, "text_hash": audit_hash(text), "length": len(text)})
        return verdict

    def _may_spend(self) -> bool:
        return self.governance is None or self.governance.check_budget(self.model_cost_usd)

    def screen(self, text: str) -> Verdict:
        """Never raises. Non-text input is allowed (there is nothing to screen)."""
        if not isinstance(text, str) or not text.strip():
            return Verdict(False, 0, "nothing to screen")
        rule = self.tier1.check(text)
        if rule:
            return self._record(Verdict(True, 1, f"rule:{rule}"), text)
        if self.tier2 is not None and self._may_spend():  # an optional tier: a budget may skip it
            decision = self.tier2.route(text)
            if decision in ("block", "allow"):
                return self._record(Verdict(decision == "block", 2, f"router:{decision}"), text)
        if self.tier3 is not None and self._may_spend():
            verdict = self.tier3.judge(text)
            if verdict is not None:
                if self.governance is not None:
                    self.governance.record_spend(self.model_cost_usd)
                return self._record(Verdict(bool(verdict["attack"]), 3, verdict["reason"] or "model_flagged"), text)
        if self.tier4 is not None:  # the fail-safe is metered, never skipped
            decision, reason, fell_open = self.tier4.decide(text)
            if self.governance is not None and not fell_open:
                self.governance.record_spend(self.model_cost_usd)
            return self._record(Verdict(decision == "block", 4, reason, fell_open), text)
        return self._record(Verdict(False, 0, "no tier flagged it"), text)


__all__ = ["ImmuneSystem", "Verdict", "Tier1Regex", "Tier2Router", "Tier3Classifier", "Tier4Fallback"]
