from pydantic import BaseModel, Field, field_validator
from typing import List, Optional, Literal
import hashlib

class ContextData(BaseModel):
    species: str = Field(..., description="e.g., 'Oreochromis sp. (marine tilapia)'")
    system_type: str = Field(..., description="e.g., 'coastal_sea_cage', 'biofloc'")
    salinity_ppt: float = Field(..., ge=0, le=50, description="Salinity in parts per thousand")
    temp_c: float = Field(..., ge=15, le=40, description="Water temperature in Celsius")
    stocking_density_kg_m3: float = Field(..., ge=0, le=100)
    volume_m3: float = Field(..., gt=0)
    cycle_day: int = Field(..., ge=0, le=365)

class InterventionData(BaseModel):
    type: str = Field(..., description="e.g., 'feed_switch'")
    target: str = Field(..., description="e.g., 'Brand X feed'")
    duration_days: int = Field(..., gt=0)
    notes: Optional[str] = None

class OutcomeData(BaseModel):
    metric: str = Field(..., description="e.g., 'mortality'")
    baseline_value: float = Field(..., description="Value before intervention")
    observed_value: float = Field(..., description="Value after intervention")
    time_to_effect_days: int = Field(..., gt=0)
    measured_by: str = Field(..., description="e.g., 'manual_count'")

class NegativeDonationSchema(BaseModel):
    donation_type: Literal["negative_outcome"] = "negative_outcome"
    context: ContextData
    intervention: InterventionData
    outcome: OutcomeData
    confounders: List[str] = Field(..., min_length=1)
    evidence_type: Literal["sensor_timeseries", "photo", "logbook", "self_report"] = "self_report"
    operator_confidence: Literal["low", "medium", "high"] = "medium"
    consent_timestamp: str

    @field_validator('confounders')
    @classmethod
    def validate_confounders(cls, v):
        if not v or v == [""]:
            raise ValueError("Confounders cannot be empty.")
        return v

def generate_structured_signature(donation: NegativeDonationSchema) -> str:
    sig_str = f"{donation.context.species}|{donation.context.system_type}|{donation.context.salinity_ppt}|{donation.context.temp_c}|{donation.intervention.type}|{donation.intervention.target}|{donation.outcome.metric}|{donation.outcome.observed_value}"
    return hashlib.sha256(sig_str.encode('utf-8')).hexdigest()

def automated_screener(donation: NegativeDonationSchema) -> dict:
    if donation.context.salinity_ppt > 45 or donation.context.temp_c > 35:
        return {"status": "rejected", "reason": "Plausibility bound exceeded"}
    # A blank entry such as ["  "] passes the schema but names no confounder.
    if not donation.confounders or not any(c and c.strip() for c in donation.confounders):
        return {"status": "rejected", "reason": "Missing confounders"}
    return {"status": "passed", "signature": generate_structured_signature(donation)}
