"""
The Negative Design Space data-donation flow.

POST /api/donations/negative
    1. automated_screener()          (app/data/data_collection.py)  rejected -> 400 with the reason
    2. evaluate_negative_donation()  (app/governance/coo_governance.py)
         "pending_ceo_approval" -> the donation is RECORDED with status pending_escalation and an immediate payout of 0, the CEO is
                                   notified, and the answer is 202 with the escalation details. Nothing is paid.
         "accepted_to_staging"  -> saved with status staging and its payout -> 201 with the token payout
         anything else          -> 500 (fail closed: an unknown COO verdict is never treated as an acceptance)
    An optional X-User-Id header is stored as the contributor (contributorId) so an approved donation can be paid.

PATCH /api/donations/negative/{signature}/approve
    Approves an escalated donation. ONE database transaction: verify it is pending_escalation, promote it (approvedAt, approvedBy) and
    write the immediate payout to the TokenLedger. The ledger's unique (donationSignature, kind) makes a second payout impossible.
    404 unknown signature | 409 not pending (already approved, or never escalated) | 409 no contributor to pay | 503 database problem.

A body that does not match NegativeDonationSchema is a 422 before any of this runs. A signature that is already recorded is a 409 and pays
nothing. A database problem is a 503, never a silent success. NO MODEL IS CALLED: raw donation data never reaches an LLM.

Both endpoints are gated by the SAME key, INTERNAL_DONATIONS_KEY (header X-Internal-Donations-Key), checked first and failing closed (503)
when unset. The approval also needs X-Admin-Id (who approved it), like every other state change. The donation itself is never logged.
"""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse

from app.api.security import require_actor, require_donations_key
from app.data.data_collection import NegativeDonationSchema, automated_screener
from app.governance import ceo_notifications, db, donation_store
from app.governance.coo_governance import evaluate_negative_donation
from app.models.donation import NegativeDonationStaging, iso_utc

logger = logging.getLogger(__name__)
router = APIRouter()

# There is no reputation system yet, and a reputation the caller could set in the body would let anyone multiply their own payout.
# Until one exists every contributor is evaluated at the neutral 1.0.
DEFAULT_USER_REPUTATION = 1.0
_SIGNATURE = re.compile(r"^[0-9a-f]{64}$")  # generate_structured_signature() is a SHA-256 hex digest


def _short(signature: str) -> str:
    return signature[:12]


def _payout_for(donation_data: dict) -> tuple[float, float]:
    """The (immediate, delayed) payout for a stored donation, from the COO's own rules. Used at approval time."""
    payout = evaluate_negative_donation(NegativeDonationSchema(**donation_data), DEFAULT_USER_REPUTATION)["token_payout"]
    return float(payout["immediate_credit"]), float(payout["delayed_credit"])


async def _notify_ceo(signature: str, coo_result: dict) -> bool:
    """Tell the CEO (in-app) that a donation needs them. Best effort: ceo_notifications.create never raises. True if notified."""
    notification_id, message = await ceo_notifications.create(
        None,
        "coo",
        "Negative-outcome donation needs your approval",
        f"A negative-outcome donation (signature {_short(signature)}) was escalated by the COO. It is recorded as pending_escalation and "
        f"nothing has been paid. {coo_result.get('coo_reasoning', '')}",
        "Approve it (PATCH /api/donations/negative/<signature>/approve) to promote it and pay the immediate credit.",
        coo_result.get("risk_level"),
    )
    if notification_id is None:
        logger.error("donations: the CEO could NOT be notified of %s (%s)", _short(signature), message)
    return notification_id is not None


async def _save(record: NegativeDonationStaging, signature: str) -> NegativeDonationStaging:
    """Save a row or raise the HTTP error for it: 503 when there is no database or it failed, 409 for a duplicate signature."""
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Donations unavailable: the governance database is not configured.")
    try:
        return await donation_store.save_staging(record)
    except donation_store.DuplicateSignatureError:
        logger.info("donations: duplicate %s refused", _short(signature))
        raise HTTPException(
            status_code=409,
            detail={"status": "duplicate", "reason": "A donation with this signature has already been submitted.", "signature": signature},
        )
    except Exception as exc:
        logger.error("donations: could not save %s (%s)", _short(signature), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Donations unavailable: the donation could not be saved.") from exc


@router.post("/api/donations/negative")
async def donate_negative_outcome(
    donation: NegativeDonationSchema,
    x_internal_donations_key: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    require_donations_key(x_internal_donations_key)  # before anything else
    contributor = require_actor(x_user_id, "X-User-Id", required=False)  # optional: 'unknown' when absent
    contributor_id = None if contributor == "unknown" else contributor

    # 1. The automated screener.
    screened = automated_screener(donation)
    if screened.get("status") != "passed":
        reason = screened.get("reason") or "Rejected by the automated screener."
        logger.info("donations: rejected by the screener (%s) for %s", reason, contributor)
        raise HTTPException(status_code=400, detail={"status": "rejected", "reason": reason})
    signature = screened["signature"]

    # 2. The COO's evaluation.
    try:
        coo_result = evaluate_negative_donation(donation, DEFAULT_USER_REPUTATION)
    except Exception as exc:
        logger.error("donations: COO evaluation of %s failed (%s)", _short(signature), type(exc).__name__)
        raise HTTPException(status_code=500, detail="The COO could not evaluate this donation.") from exc

    verdict = coo_result.get("status")

    # 3a. Escalated: RECORD it as pending_escalation with an immediate payout of 0, then tell the CEO. Nothing is paid until approval.
    if verdict == "pending_ceo_approval":
        record = NegativeDonationStaging.from_escalation(donation, signature, coo_result, contributor_id)
        saved = await _save(record, signature)  # recorded BEFORE the CEO is told, so a notification never points at nothing
        notified = await _notify_ceo(signature, coo_result)
        logger.warning("donations: %s escalated to the CEO as #%s (risk %s, CEO notified: %s)", _short(signature), saved.id,
                       coo_result.get("risk_level"), notified)
        return JSONResponse(
            status_code=202,
            content={
                "status": "pending_ceo_approval",
                "signature": signature,
                "risk_level": coo_result.get("risk_level"),
                "escalation": {
                    "approver": "ceo",
                    "reason": coo_result.get("coo_reasoning"),
                    "ceo_notified": notified,
                    "staged": True,
                    "staging_status": saved.status.value,
                    "tokens_credited": False,
                    "token_payout_immediate": saved.token_payout_immediate,
                },
            },
        )

    # An unknown verdict is never treated as an acceptance.
    if verdict != "accepted_to_staging":
        logger.error("donations: the COO returned an unexpected status %r for %s", verdict, _short(signature))
        raise HTTPException(status_code=500, detail="The COO returned an unexpected decision for this donation.")

    # 3b. Accepted: save to the staging table.
    saved = await _save(NegativeDonationStaging.from_evaluation(donation, signature, coo_result, contributor_id), signature)
    logger.info("donations: staged %s as #%s (risk %s)", _short(signature), saved.id, saved.risk_level)
    return JSONResponse(
        status_code=201,
        content={
            **saved.as_response(),
            # "status" is the COO's verdict; the row's own state (always "staging" here) is staging_status. The verdict is
            # spread LAST so the row cannot overwrite it.
            "staging_status": saved.status.value,
            "status": "accepted_to_staging",
            "coo_reasoning": coo_result.get("coo_reasoning"),
        },
    )


@router.patch("/api/donations/negative/{signature}/approve")
async def approve_escalated_donation(
    signature: str,
    x_internal_donations_key: str | None = Header(default=None),
    x_admin_id: str | None = Header(default=None),
):
    require_donations_key(x_internal_donations_key)  # before anything else
    approver = require_actor(x_admin_id, "X-Admin-Id", required=True)  # an approval must say who gave it
    if not _SIGNATURE.match(signature):
        raise HTTPException(status_code=422, detail="signature is not valid.")
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Donations unavailable: the governance database is not configured.")

    try:
        approval = await donation_store.approve_escalated(signature, approver, _payout_for)
    except donation_store.SignatureNotFoundError:
        raise HTTPException(status_code=404, detail="No donation has this signature.")
    except donation_store.NotPendingError as exc:
        logger.info("donations: approval of %s refused (status %s)", _short(signature), exc.current_status)
        raise HTTPException(
            status_code=409,
            detail={"status": "not_pending", "reason": "This donation is not waiting for approval.", "current_status": exc.current_status},
        )
    except donation_store.AlreadyPaidError:
        logger.error("donations: %s was already paid; the approval was rolled back", _short(signature))
        raise HTTPException(status_code=409, detail={"status": "already_paid", "reason": "The immediate payout was already made."})
    except donation_store.NoContributorError:
        raise HTTPException(
            status_code=409,
            detail={"status": "no_contributor", "reason": "This donation has no contributor to pay (it was submitted without an X-User-Id)."},
        )
    except Exception as exc:
        logger.error("donations: could not approve %s (%s)", _short(signature), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Donations unavailable: the approval could not be saved.") from exc

    logger.warning("donations: %s approved by %s and paid %s tokens (ledger %s)", _short(signature), approver, approval.ledger_amount,
                   approval.ledger_id)
    return {
        "status": "promoted",
        "signature": signature,
        "approved_by": approval.approved_by,
        "approved_at": iso_utc(approval.approved_at),
        "token_payout": {"immediate_credit": approval.token_payout_immediate, "delayed_credit": approval.token_payout_delayed},
        "ledger": {"id": approval.ledger_id, "kind": approval.ledger_kind, "amount": approval.ledger_amount},
    }
