"""
The staging record for the Negative Design Space pipeline (table ``NegativeDonationStaging``) and the payout rules around it.

A donation that passed the automated screener waits here. Two ways in:

* the COO ACCEPTED it  -> status ``staging``, the immediate and delayed payouts recorded, for its challenge window (30 days);
* the COO ESCALATED it -> status ``pending_escalation`` with ``token_payout_immediate = 0``: it is recorded (so the CEO can find it and
  it cannot be submitted twice) but nothing is owed. Approving it (PATCH /api/donations/negative/{signature}/approve) promotes it and
  writes the immediate payout to the TokenLedger in the same transaction.

The tables are created by the Prisma migrations under frontend/prisma/migrations (``..._add_negative_donation_staging``,
``..._add_pending_escalation_status`` and ``..._add_token_ledger_and_donation_approval``); the backend has no ORM and writes through the
pg8000 helpers in app/governance/db.py (see governance/donation_store.py). Times are naive UTC, like every column the backend writes.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.data.data_collection import NegativeDonationSchema

TABLE_NAME = "NegativeDonationStaging"
ENUM_NAME = "NegativeDonationStatus"
LEDGER_TABLE = "TokenLedger"
CHALLENGE_WINDOW_DAYS = 30
IMMEDIATE_PAYOUT_KIND = "negative_donation_immediate"


class StagingStatus(str, enum.Enum):
    STAGING = "staging"
    PROMOTED = "promoted"
    REJECTED = "rejected"
    PENDING_ESCALATION = "pending_escalation"


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds") + "Z"


def ledger_amount(tokens: float) -> int:
    """
    Whole tokens for the ledger (an Int column), rounded HALF UP: 4.5 -> 5, 0.5 -> 1.

    Not Python's round(), which rounds halves to the nearest EVEN number (round(4.5) == 4) and would quietly underpay contributors.
    Goes through str() so 4.5 is the decimal 4.5 and not a binary approximation of it.
    """
    return int(Decimal(str(tokens)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class NegativeDonationStaging:
    signature: str
    donation_data: dict[str, Any]
    status: StagingStatus
    risk_level: str
    token_payout_immediate: float
    token_payout_delayed: float
    created_at: datetime
    challenge_window_end: datetime
    id: int | None = None
    contributor_id: str | None = None
    approved_at: datetime | None = None
    approved_by: str | None = None

    @classmethod
    def _build(cls, donation, signature, coo_result, status, immediate, contributor_id, now) -> "NegativeDonationStaging":
        created_at = now or utc_now()
        payout = coo_result["token_payout"]
        days = payout.get("challenge_window_days")
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            days = CHALLENGE_WINDOW_DAYS
        return cls(
            signature=signature,
            donation_data=donation.model_dump(mode="json"),
            status=status,
            risk_level=coo_result["risk_level"],
            token_payout_immediate=immediate,
            token_payout_delayed=float(payout["delayed_credit"]),
            created_at=created_at,
            challenge_window_end=created_at + timedelta(days=days),
            contributor_id=contributor_id or None,
        )

    @classmethod
    def from_evaluation(
        cls,
        donation: "NegativeDonationSchema",
        signature: str,
        coo_result: dict[str, Any],
        contributor_id: str | None = None,
        now: datetime | None = None,
    ) -> "NegativeDonationStaging":
        """The row for a donation the screener passed and the COO accepted to staging (the payout is recorded as evaluated)."""
        immediate = float(coo_result["token_payout"]["immediate_credit"])
        return cls._build(donation, signature, coo_result, StagingStatus.STAGING, immediate, contributor_id, now)

    @classmethod
    def from_escalation(
        cls,
        donation: "NegativeDonationSchema",
        signature: str,
        coo_result: dict[str, Any],
        contributor_id: str | None = None,
        now: datetime | None = None,
    ) -> "NegativeDonationStaging":
        """The row for a donation the COO escalated to the CEO: pending_escalation, and NOTHING is owed yet (immediate payout 0)."""
        return cls._build(donation, signature, coo_result, StagingStatus.PENDING_ESCALATION, 0.0, contributor_id, now)

    def as_response(self) -> dict[str, Any]:
        """What the API returns for a staged donation. The donation itself and the contributor are not echoed back."""
        return {
            "id": self.id,
            "signature": self.signature,
            "status": self.status.value,
            "risk_level": self.risk_level,
            "token_payout": {
                "immediate_credit": self.token_payout_immediate,
                "delayed_credit": self.token_payout_delayed,
                "challenge_window_days": (self.challenge_window_end - self.created_at).days,
            },
            "created_at": iso_utc(self.created_at),
            "challenge_window_end": iso_utc(self.challenge_window_end),
        }
