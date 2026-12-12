"""
The records of Epistemic Memory's CROSS-AGENT CONFLICT DETECTION (app/orchestration/conflict_detector.py).

When several specialists (CAO, CMO, COO, CSO, ...) answer parts of one question, their answers can disagree: one says a market is viable, another says the biology
is not. A ``Claim`` is one statement taken out of an agent's answer; a ``Conflict`` is two claims from DIFFERENT agents that cannot both stand; a ``ConflictReport`` is
everything found for one run. These are plain records: no behaviour beyond a JSON-ready view. What counts as a conflict, its type and its severity are decided in
conflict_detector.py (the type and severity by CODE from the claims, only the "do these two disagree" judgement by a model).

A report FLAGS conflicts, it never resolves them and never blocks a response.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CLAIM_TYPES = ("fact", "recommendation", "prediction")
CONFLICT_TYPES = ("direct_contradiction", "incompatible_recommendation", "divergent_prediction")
SEVERITIES = ("low", "medium", "high")  # in rising order: SEVERITIES.index(x) compares two
REPORT_STATUSES = ("checked", "partial", "skipped", "unavailable")


@dataclass
class Claim:
    agent_role: str  # cao, cmo, coo, cso (any specialist the Chief of Staff routed to)
    claim_type: str  # "fact", "recommendation", "prediction"
    content: str
    confidence: float  # 0.0 to 1.0, as the agent stated or hedged it
    source_evidence: str  # what the agent pointed to for it ("" or "none cited" when nothing)

    def as_dict(self) -> dict[str, Any]:
        return {"agent_role": self.agent_role, "claim_type": self.claim_type, "content": self.content,
                "confidence": self.confidence, "source_evidence": self.source_evidence}


@dataclass
class Conflict:
    claim_a: Claim
    claim_b: Claim
    conflict_type: str  # "direct_contradiction", "incompatible_recommendation", "divergent_prediction"
    severity: str  # "low", "medium", "high"
    explanation: str

    def as_dict(self) -> dict[str, Any]:
        return {"conflict_type": self.conflict_type, "severity": self.severity, "explanation": self.explanation,
                "agents": [self.claim_a.agent_role, self.claim_b.agent_role],
                "claim_a": self.claim_a.as_dict(), "claim_b": self.claim_b.as_dict()}


@dataclass
class ConflictReport:
    conflicts: list[Conflict]
    summary: str
    has_conflicts: bool
    audit_id: str | None = None  # the AdminAuditLog row id, once the report has been logged
    # Added to the brief's fields (default "checked", so a report built the brief's way is unchanged): WHY there may be no conflicts. "no conflicts" and "the check could
    # not run" must never look alike. checked = ran fully; partial = some comparisons failed; skipped = nothing to compare or switched off; unavailable = the model could not be reached.
    status: str = "checked"
    agent_roles: list[str] = field(default_factory=list)  # the specialists whose answers were compared

    def as_dict(self) -> dict[str, Any]:
        return {"has_conflicts": self.has_conflicts, "summary": self.summary, "status": self.status, "audit_id": self.audit_id,
                "agent_roles": list(self.agent_roles), "conflicts": [c.as_dict() for c in self.conflicts]}
