"""
Writes to the staging table for negative-outcome donations (``NegativeDonationStaging``) and to the payout ledger (``TokenLedger``).

Every function is synchronous (run with ``db.run`` so the event loop is never blocked) with an async wrapper, like the other governance
stores. Any database problem RAISES (the API answers 503); it is never swallowed, because a lost donation or a lost payout must be visible.

* ``save_staging``      INSERT ... ON CONFLICT ("signature") DO NOTHING. The signature is UNIQUE, so two simultaneous submissions of the
                        same donation cannot both be stored: the loser gets DuplicateSignatureError.
* ``approve_escalated`` ONE database transaction (the backend's equivalent of a Prisma $transaction: ``db.transaction()`` commits when the
                        block finishes and rolls EVERYTHING back on any exception):
                          a. lock the row and verify it is ``pending_escalation``;
                          b. set it ``promoted`` with ``approvedAt`` / ``approvedBy`` and the real payout amounts;
                          c. insert the immediate payout into ``TokenLedger``.
                        (donationSignature, kind) is UNIQUE in the ledger, so a second payout of the same kind is impossible; if the
                        insert conflicts, the whole transaction (including step b) is rolled back.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from app.governance import db
from app.models.donation import (
    ENUM_NAME,
    IMMEDIATE_PAYOUT_KIND,
    LEDGER_TABLE,
    TABLE_NAME,
    NegativeDonationStaging,
    StagingStatus,
    ledger_amount,
    utc_now,
)

logger = logging.getLogger(__name__)

_INSERT = (
    f'INSERT INTO "{TABLE_NAME}" ("signature","donationData","status","riskLevel","tokenPayoutImmediate",'
    f'"tokenPayoutDelayed","createdAt","challengeWindowEnd","contributorId") '
    f'VALUES (%s, CAST(%s AS jsonb), CAST(%s AS "{ENUM_NAME}"), %s, %s, %s, %s, %s, %s) '
    f'ON CONFLICT ("signature") DO NOTHING RETURNING "id"'
)
_SELECT_FOR_APPROVAL = (
    f'SELECT "status","donationData","contributorId" FROM "{TABLE_NAME}" WHERE "signature"=%s FOR UPDATE'
)
# The WHERE status = pending_escalation is a second guard on top of the locked read: the row can only ever be promoted from that state.
_PROMOTE = (
    f'UPDATE "{TABLE_NAME}" SET "status"=CAST(%s AS "{ENUM_NAME}"), "approvedAt"=%s, "approvedBy"=%s, '
    f'"tokenPayoutImmediate"=%s, "tokenPayoutDelayed"=%s '
    f'WHERE "signature"=%s AND "status"=CAST(%s AS "{ENUM_NAME}") RETURNING "id"'
)
_INSERT_LEDGER = (
    f'INSERT INTO "{LEDGER_TABLE}" ("id","contributorId","donationSignature","amount","kind","createdAt") '
    f'VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT ("donationSignature","kind") DO NOTHING RETURNING "id"'
)


class DuplicateSignatureError(Exception):
    """A donation with this structured signature is already in the staging table."""


class SignatureNotFoundError(Exception):
    """No staged donation has this signature."""


class NotPendingError(Exception):
    """The donation is not waiting for approval (it was already approved, staged normally, or rejected)."""

    def __init__(self, current_status: str):
        super().__init__(current_status)
        self.current_status = current_status


class NoContributorError(Exception):
    """The donation has no contributor id, so there is nobody to pay and a ledger row (contributorId NOT NULL) cannot be written."""


class AlreadyPaidError(Exception):
    """The ledger already holds a payout of this kind for this donation (the unique constraint refused a second one)."""


@dataclass(frozen=True)
class Approval:
    signature: str
    status: str
    approved_at: datetime
    approved_by: str
    contributor_id: str
    token_payout_immediate: float
    token_payout_delayed: float
    ledger_id: str
    ledger_amount: int
    ledger_kind: str


def _insert_sync(record: NegativeDonationStaging) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            _INSERT,
            (
                record.signature,
                db.json_param(record.donation_data),
                record.status.value,
                record.risk_level,
                record.token_payout_immediate,
                record.token_payout_delayed,
                db.naive_utc(record.created_at),
                db.naive_utc(record.challenge_window_end),
                record.contributor_id,
            ),
        )
        rows = db.fetch_all(cur)
        if not rows:
            raise DuplicateSignatureError(record.signature)
        return int(rows[0]["id"])


async def save_staging(record: NegativeDonationStaging) -> NegativeDonationStaging:
    """Insert the row and return it with its id. Raises DuplicateSignatureError or the database error."""
    new_id = await db.run(_insert_sync, record)
    return dataclasses.replace(record, id=new_id)


def _approve_sync(signature: str, approver: str, payout_for: Callable[[dict[str, Any]], tuple[float, float]]) -> Approval:
    """
    The whole approval in ONE transaction. Raises SignatureNotFoundError, NotPendingError, NoContributorError or AlreadyPaidError; on ANY
    exception nothing is changed (db.transaction rolls back), so the row is never promoted without its ledger entry, nor the reverse.

    ``payout_for(donation_data)`` returns the (immediate, delayed) payout. It runs on the donation as stored, under the row lock, because
    an escalated row holds an immediate payout of 0 (nothing was owed when it was recorded) and the real amount is only owed from now.
    """
    with db.transaction() as conn:
        cur = conn.cursor()
        # a. Lock the row (a second approval waits here, then sees "promoted") and verify it is waiting for approval.
        cur.execute(_SELECT_FOR_APPROVAL, (signature,))
        rows = db.fetch_all(cur)
        if not rows:
            raise SignatureNotFoundError(signature)
        row = rows[0]
        current = str(row["status"])
        if current != StagingStatus.PENDING_ESCALATION.value:
            raise NotPendingError(current)
        contributor = row.get("contributorId")
        if not contributor:
            raise NoContributorError(signature)
        data = row["donationData"]
        immediate, delayed = payout_for(json.loads(data) if isinstance(data, (str, bytes)) else data)
        amount = ledger_amount(immediate)
        now = db.naive_utc(utc_now())

        # b. Promote it, stamped with who approved it and when.
        cur.execute(
            _PROMOTE,
            (StagingStatus.PROMOTED.value, now, approver, immediate, delayed, signature, StagingStatus.PENDING_ESCALATION.value),
        )
        if not db.fetch_all(cur):
            raise NotPendingError("changed while approving")

        # c. The immediate payout, in the same transaction. (donationSignature, kind) is UNIQUE: a conflict means it was already paid,
        #    and raising rolls back step b as well.
        ledger_id = str(uuid.uuid4())
        cur.execute(_INSERT_LEDGER, (ledger_id, contributor, signature, amount, IMMEDIATE_PAYOUT_KIND, now))
        if not db.fetch_all(cur):
            raise AlreadyPaidError(signature)

        return Approval(signature, StagingStatus.PROMOTED.value, now, approver, contributor, immediate, delayed,
                        ledger_id, amount, IMMEDIATE_PAYOUT_KIND)


async def approve_escalated(signature: str, approver: str, payout_for: Callable[[dict[str, Any]], tuple[float, float]]) -> Approval:
    """Approve an escalated donation: promote it and write its immediate payout to the ledger, atomically. See _approve_sync."""
    return await db.run(_approve_sync, signature, approver, payout_for)
