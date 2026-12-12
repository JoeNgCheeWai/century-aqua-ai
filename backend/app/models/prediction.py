"""
The record for one forecast an executive logged through ``record_prediction`` (app/agents/prediction_tools.py), tracked durably in Postgres
(table ``Prediction``) so it survives a Render redeploy -- replacing the pre-Dec-11-2026 storage in backend/var/orchestration_params.json's
"predictions" section, which did not. Source reliability factors and distilled rules are UNCHANGED: they stay in that JSON file (see
app/orchestration/memory_controller.py, which still owns ALL the business logic -- validation, tier gating, scoring, calibration -- and now
PERSISTS only the predictions themselves through app/governance/prediction_store.py).

THIS IS THE ROW SHAPE, not the richer business-layer ENTRY memory_controller.py works with (claim text, tolerance, the condition, which sources
were used, the user id and tier, the query id...). That extra detail lives verbatim, as one JSON object, in ``context``: memory_controller.py's own
mapping functions build the typed columns (for filtering and the admin stats endpoint) FROM the entry and store the entry itself as ``context``, so
the shape its OWN callers (get_prediction, due_predictions) already return never had to change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

TABLE_NAME = "Prediction"

OPEN = "open"
RESOLVED_CORRECT = "resolved_correct"
RESOLVED_INCORRECT = "resolved_incorrect"
EXPIRED = "expired"
STATUSES = (OPEN, RESOLVED_CORRECT, RESOLVED_INCORRECT, EXPIRED)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds") + "Z"


@dataclass(frozen=True)
class Prediction:
    """One row. ``id``, ``created_at`` and ``updated_at`` are set by the writer (prediction_store.record_prediction) when they are not given."""

    agent_role: str  # cao, coo, cmo, cso or cto
    prediction_type: str  # "threshold" (an inequality, no tolerance) or "target" (an "=" outcome with a tolerance)
    metric: str  # the metric's slug, e.g. "ammonia" or "harvest_weight"
    predicted_value: float  # the threshold/target number; 0.0 for the rare non-numeric (label) prediction -- the real value is always in context
    target_date: datetime  # when the forecast can be checked
    unit: str | None = None
    threshold: float | None = None  # only for prediction_type "threshold": the same number as predicted_value, under the admin-facing column name
    status: str = OPEN
    actual_value: float | None = None  # the measured value, once resolved (None for a non-numeric actual too; see context)
    resolved_at: datetime | None = None
    confidence: float | None = None  # the finished answer's OWN stated confidence (0-100), tagged in after the fact; never set by the tool call itself
    context: dict[str, Any] | None = None  # the full business-layer entry (claim, tolerance, condition, sources, user id, tier, query id...)
    id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def as_response(self) -> dict[str, Any]:
        """A plain, JSON-ready view (for an admin read or a direct API response)."""
        return {
            "id": self.id,
            "agent_role": self.agent_role,
            "prediction_type": self.prediction_type,
            "metric": self.metric,
            "predicted_value": self.predicted_value,
            "unit": self.unit,
            "threshold": self.threshold,
            "target_date": iso_utc(self.target_date),
            "status": self.status,
            "actual_value": self.actual_value,
            "resolved_at": iso_utc(self.resolved_at),
            "confidence": self.confidence,
            "context": self.context or {},
            "created_at": iso_utc(self.created_at),
            "updated_at": iso_utc(self.updated_at),
        }
