"""
The records of PREDICTIVE SCENARIO MODELING (app/orchestration/scenario_modeler.py).

A what-if question ("what if ammonia spikes to 2.0 ppm?", "what if the price drops 15%?") becomes a small model:
  * ``ScenarioVariable``  a measurable quantity the question turns on (ammonia, price change %), with its normal value (``baseline``);
  * ``Scenario``          one named version of how the what-if could play out, with a triangular range (low, mode, high) for the variables it moves and a ``likelihood``;
  * ``OutcomeEvent``      a decision-relevant threshold on ONE variable ("ammonia >= 1.0 mg/L") and what it means for the farm;
  * ``EventResult``       the PROBABILITY of an event, found by Monte Carlo sampling (code, never a model), with its sampling error;
  * ``ScenarioResult``    one scenario's variable summaries and event probabilities;
  * ``ScenarioReport``    everything for one run: the results per scenario, the probability-WEIGHTED outcomes across scenarios, the assumptions, the written analysis.

These are plain records: no behaviour beyond a JSON-ready view. What the scenarios and thresholds ARE is proposed by a model; every number that comes out of them is computed by code.
A report is an ESTIMATE from stated assumptions. It is not a forecast and is never stored as a tracked prediction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

OPERATORS = (">", ">=", "<", "<=")
REPORT_STATUSES = ("modeled", "partial", "skipped", "unavailable")  # modeled = ran fully; partial = the numbers are there but the written analysis is not; skipped = nothing to model; unavailable = could not run
SOURCES = ("chief_of_staff", "agent_tool", "script")  # who asked for the run


@dataclass
class ScenarioVariable:
    name: str
    unit: str
    baseline: float  # the normal value now (0 for a percentage CHANGE)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "unit": self.unit, "baseline": self.baseline}


@dataclass
class Scenario:
    name: str
    description: str
    likelihood: float  # normalised across the run's scenarios: they sum to 1
    ranges: dict[str, tuple[float, float, float]] = field(default_factory=dict)  # variable name -> (low, mode, high), a triangular distribution; a variable not listed stays at its baseline

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "likelihood": self.likelihood,
                "ranges": {k: {"low": v[0], "mode": v[1], "high": v[2]} for k, v in self.ranges.items()}}


@dataclass
class OutcomeEvent:
    label: str
    variable: str
    operator: str  # one of OPERATORS
    threshold: float
    impact: str  # what it means for the farm, one sentence

    def as_dict(self) -> dict[str, Any]:
        return {"label": self.label, "variable": self.variable, "operator": self.operator, "threshold": self.threshold, "impact": self.impact}


@dataclass
class EventResult:
    event: OutcomeEvent
    probability: float  # 0.0 to 1.0
    margin: float  # the 95% half-width from sampling error alone (it says nothing about whether the assumptions are right)

    def as_dict(self) -> dict[str, Any]:
        return {**self.event.as_dict(), "probability": self.probability, "margin_95": self.margin}


@dataclass
class VariableSummary:
    name: str
    unit: str
    mean: float
    p5: float
    p50: float
    p95: float

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "unit": self.unit, "mean": self.mean, "p5": self.p5, "p50": self.p50, "p95": self.p95}


@dataclass
class ScenarioResult:
    scenario: Scenario
    variables: list[VariableSummary]
    events: list[EventResult]

    def as_dict(self) -> dict[str, Any]:
        return {**self.scenario.as_dict(), "variables": [v.as_dict() for v in self.variables], "events": [e.as_dict() for e in self.events]}


@dataclass
class ScenarioReport:
    status: str  # one of REPORT_STATUSES
    summary: str  # one plain sentence; for a run that did not happen, WHY
    results: list[ScenarioResult] = field(default_factory=list)
    weighted: list[EventResult] = field(default_factory=list)  # each event's probability weighted by the scenarios' likelihoods
    variables: list[ScenarioVariable] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    analysis: str = ""  # the Sonnet prose; empty when it could not be written
    samples: int = 0  # per scenario
    seed: int | None = None  # the same spec and seed always give the same numbers
    source: str = "script"
    llm_calls: int = 0
    reason: str | None = None
    related_predictions: list[dict[str, Any]] = field(default_factory=list)  # OPEN tracked predictions on the same metric (read from the Prediction table, never written)
    calibration: dict[str, Any] | None = None  # the tracked predictions' resolved record: informational only
    audit_id: str | None = None  # the AdminAuditLog row id, once the report has been logged

    @property
    def has_results(self) -> bool:
        return self.status in ("modeled", "partial") and bool(self.results)

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "summary": self.summary, "reason": self.reason, "source": self.source, "samples": self.samples, "seed": self.seed, "llm_calls": self.llm_calls,
                "variables": [v.as_dict() for v in self.variables], "scenarios": [r.as_dict() for r in self.results], "weighted_outcomes": [e.as_dict() for e in self.weighted],
                "assumptions": list(self.assumptions), "analysis": self.analysis, "related_predictions": list(self.related_predictions), "calibration": self.calibration,
                "audit_id": self.audit_id}
