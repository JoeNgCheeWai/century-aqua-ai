from __future__ import annotations

from typing import TYPE_CHECKING, Dict, Any

# Only used in annotations. It was a runtime `from backend.app...` import, which cannot work in the deployed
# image (only app/ is copied, so there is no `backend` package) and would load a second copy of the schema class.
if TYPE_CHECKING:
    from app.data.data_collection import NegativeDonationSchema

MULTIPLIERS = {
    "verification": {"sensor_timeseries": 1.0, "photo": 0.6, "logbook": 0.5, "self_report": 0.3},
    "confidence": {"high": 1.2, "medium": 1.0, "low": 0.8},
    "base_token_reward": 50
}

def evaluate_negative_donation(donation: NegativeDonationSchema, user_reputation: float) -> Dict[str, Any]:
    scarcity_score = 1.5 if donation.context.salinity_ppt > 30 else 1.0
    novelty_score = 1.0
    info_gain = scarcity_score * novelty_score
    
    verification_mult = MULTIPLIERS["verification"].get(donation.evidence_type, 0.3)
    confidence_mult = MULTIPLIERS["confidence"].get(donation.operator_confidence, 1.0)
    raw_payout = MULTIPLIERS["base_token_reward"] * info_gain * verification_mult * confidence_mult * user_reputation
    
    risk_level = "medium"
    escalation_required = False
    
    if donation.outcome.metric == "mortality" and donation.outcome.observed_value > 10.0:
        risk_level = "high"
        escalation_required = True

    return {
        "status": "pending_ceo_approval" if escalation_required else "accepted_to_staging",
        "risk_level": risk_level,
        "token_payout": {
            "immediate_credit": round(raw_payout * 0.2, 2),
            "delayed_credit": round(raw_payout * 0.8, 2),
            "challenge_window_days": 30
        },
        "coo_reasoning": "Escalation triggered due to high mortality." if escalation_required else "Valid, novel negative outcome. Approved for staging."
    }
