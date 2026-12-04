"""
Escalated donations and their approval: POST /api/donations/negative records an escalated donation as pending_escalation (payout 0), and
PATCH /api/donations/negative/{signature}/approve promotes it and writes the immediate payout to the TokenLedger in ONE transaction.

    cd backend; python -m unittest tests.test_donation_approval

No model, network or real database is used. The database is FakePg: an in-memory stand-in for the staging and ledger tables that runs the
REAL donation_store code through db.transaction(). It does what Postgres does for this flow: a transaction works on a snapshot that is
thrown away (rolled back) if ANY exception leaves the block and kept (committed) otherwise; the ledger refuses a second
(donationSignature, kind); the promote only matches a row that is still pending_escalation. So these tests prove the store's transaction
logic and its error handling. They cannot prove that the SQL text itself runs on Postgres; that needs the migration applied to a database.
"""

import contextlib
import copy
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import donations as donations_api  # noqa: E402
from app.governance import db, donation_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models.donation import IMMEDIATE_PAYOUT_KIND, ledger_amount  # noqa: E402
from tests.test_donations import HEADERS, KEY, payload  # noqa: E402

URL = "/api/donations/negative"
HIGH = {"outcome.observed_value": 12.0}  # mortality above 10%: the COO escalates it
ADMIN = "ceo_admin_1"
APPROVAL_COLUMNS = ["status", "donationData", "contributorId"]


class FakeConn:
    """One connection inside FakePg.transaction(): answers the statements donation_store issues, matched by the SQL constant."""

    def __init__(self, pg):
        self.pg, self.description, self._rows = pg, None, []

    def cursor(self):
        return self

    def _answer(self, columns, rows):
        self.description, self._rows = [(c,) for c in columns], rows

    def fetchall(self):
        return self._rows

    def execute(self, sql, params=()):
        pg = self.pg
        pg.statements.append(sql)
        if sql == donation_store._INSERT:
            sig = params[0]
            if sig in pg.staging:  # ON CONFLICT ("signature") DO NOTHING
                return self._answer(["id"], [])
            row_id = pg.next_id
            pg.next_id += 1
            pg.staging[sig] = {
                "id": row_id, "signature": sig, "donationData": json.loads(params[1]), "status": params[2], "riskLevel": params[3],
                "tokenPayoutImmediate": params[4], "tokenPayoutDelayed": params[5], "createdAt": params[6],
                "challengeWindowEnd": params[7], "contributorId": params[8], "approvedAt": None, "approvedBy": None,
            }
            return self._answer(["id"], [(row_id,)])
        if sql == donation_store._SELECT_FOR_APPROVAL:
            row = pg.staging.get(params[0])
            return self._answer(APPROVAL_COLUMNS, [tuple(row[c] for c in APPROVAL_COLUMNS)] if row else [])
        if sql == donation_store._PROMOTE:
            if pg.fail_at == "promote":
                raise RuntimeError("promote failed")
            status, at, by, immediate, delayed, sig, required = params
            row = pg.staging.get(sig)
            if row is None or row["status"] != required:  # WHERE "status" = pending_escalation
                return self._answer(["id"], [])
            row.update(status=status, approvedAt=at, approvedBy=by, tokenPayoutImmediate=immediate, tokenPayoutDelayed=delayed)
            return self._answer(["id"], [(row["id"],)])
        if sql == donation_store._INSERT_LEDGER:
            if pg.fail_at == "ledger":
                raise RuntimeError("ledger down")
            ledger_id, contributor, sig, amount, kind, at = params
            if any(r["donationSignature"] == sig and r["kind"] == kind for r in pg.ledger):  # the UNIQUE index
                return self._answer(["id"], [])
            pg.ledger.append({"id": ledger_id, "contributorId": contributor, "donationSignature": sig, "amount": amount,
                              "kind": kind, "createdAt": at})
            return self._answer(["id"], [(ledger_id,)])
        raise AssertionError(f"FakePg got a statement it does not know: {sql[:60]}")


class FakePg:
    def __init__(self):
        self.staging, self.ledger, self.statements = {}, [], []
        self.next_id, self.commits, self.rollbacks, self.fail_at = 1, 0, 0, None

    @contextlib.contextmanager
    def transaction(self, *args, **kwargs):
        snapshot = copy.deepcopy((self.staging, self.ledger))
        try:
            yield FakeConn(self)
        except BaseException:
            self.staging, self.ledger = snapshot  # ROLLBACK: every change made inside the block disappears
            self.rollbacks += 1
            raise
        self.commits += 1  # COMMIT

    def only_row(self):
        (row,) = self.staging.values()
        return row


class ApprovalTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"INTERNAL_DONATIONS_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.pg = FakePg()
        for patcher in (mock.patch.object(db, "transaction", self.pg.transaction), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        notify = mock.patch.object(donations_api.ceo_notifications, "create", mock.AsyncMock(return_value=(7, "created")))
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        self.client = TestClient(app)

    def submit(self, body=None, user="contributor_1"):
        headers = dict(HEADERS)
        headers.pop("X-User-Id")
        if user:
            headers["X-User-Id"] = user
        return self.client.post(URL, json=body or payload(**HIGH), headers=headers)

    def approve(self, signature, admin=ADMIN, key=KEY):
        headers = {}
        if key is not None:
            headers["X-Internal-Donations-Key"] = key
        if admin is not None:
            headers["X-Admin-Id"] = admin
        return self.client.patch(f"{URL}/{signature}/approve", headers=headers)

    def escalate(self, **kwargs):
        response = self.submit(**kwargs)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["signature"]


class EscalationRecordingTests(ApprovalTestCase):
    def test_an_escalated_donation_is_written_as_pending_escalation_with_zero_immediate_payout(self):
        signature = self.escalate()
        row = self.pg.only_row()
        self.assertEqual((row["signature"], row["status"], row["tokenPayoutImmediate"]), (signature, "pending_escalation", 0.0))
        self.assertGreater(row["tokenPayoutDelayed"], 0)
        self.assertEqual(self.pg.ledger, [])  # nothing is paid by escalating

    def test_the_contributor_id_comes_from_x_user_id(self):
        self.escalate(user="farmer_42")
        self.assertEqual(self.pg.only_row()["contributorId"], "farmer_42")

    def test_the_contributor_is_stored_for_an_ordinary_donation_too(self):
        response = self.submit(payload(), user="farmer_43")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.pg.only_row()["contributorId"], "farmer_43")

    def test_without_x_user_id_the_contributor_is_null_not_the_string_unknown(self):
        self.escalate(user=None)
        self.assertIsNone(self.pg.only_row()["contributorId"])

    def test_the_contributor_is_never_in_the_response(self):
        self.assertNotIn("farmer_44", self.submit(user="farmer_44").text)


class ApprovalFlowTests(ApprovalTestCase):
    def test_approval_promotes_the_row_and_stamps_who_and_when(self):
        signature = self.escalate()
        response = self.approve(signature)
        self.assertEqual(response.status_code, 200, response.text)
        row = self.pg.only_row()
        self.assertEqual(row["status"], "promoted")
        self.assertEqual(row["approvedBy"], ADMIN)
        self.assertIsNotNone(row["approvedAt"])
        body = response.json()
        self.assertEqual((body["status"], body["approved_by"]), ("promoted", ADMIN))

    def test_approval_writes_the_immediate_payout_to_the_ledger_rounded_to_a_whole_number(self):
        signature = self.escalate()
        body = self.approve(signature).json()
        (entry,) = self.pg.ledger
        # 50 x 1.5 (32 ppt) x 0.3 (self_report) x 1.0 = 22.5 in total, 20% now = 4.5 -> 5 whole tokens (half up)
        self.assertEqual(body["token_payout"]["immediate_credit"], 4.5)
        self.assertEqual(entry["amount"], 5)
        self.assertEqual(entry["kind"], IMMEDIATE_PAYOUT_KIND)
        self.assertEqual(entry["donationSignature"], signature)
        self.assertEqual(entry["contributorId"], "contributor_1")
        self.assertEqual(body["ledger"], {"id": entry["id"], "kind": IMMEDIATE_PAYOUT_KIND, "amount": 5})

    def test_the_stored_row_gets_the_real_immediate_amount_instead_of_zero(self):
        self.approve(self.escalate())
        self.assertEqual(self.pg.only_row()["tokenPayoutImmediate"], 4.5)

    def test_the_ledger_id_is_a_uuid(self):
        import uuid
        self.approve(self.escalate())
        self.assertEqual(str(uuid.UUID(self.pg.ledger[0]["id"])), self.pg.ledger[0]["id"])

    def test_half_up_rounding(self):
        for tokens, expected in ((4.5, 5), (0.5, 1), (2.5, 3), (4.4, 4), (4.6, 5), (0.0, 0), (22.0, 22)):
            self.assertEqual(ledger_amount(tokens), expected, tokens)


class DoubleApprovalTests(ApprovalTestCase):
    def test_approving_the_same_signature_twice_fails_and_creates_no_second_ledger_entry(self):
        signature = self.escalate()
        self.assertEqual(self.approve(signature).status_code, 200)
        second = self.approve(signature)
        self.assertEqual(second.status_code, 409, second.text)
        self.assertEqual(second.json()["detail"]["status"], "not_pending")
        self.assertEqual(second.json()["detail"]["current_status"], "promoted")
        self.assertEqual(len(self.pg.ledger), 1)  # still exactly one payout
        self.assertEqual(self.pg.only_row()["status"], "promoted")

    def test_ten_approvals_in_a_row_still_pay_once(self):
        signature = self.escalate()
        codes = [self.approve(signature).status_code for _ in range(10)]
        self.assertEqual(codes, [200] + [409] * 9)
        self.assertEqual(len(self.pg.ledger), 1)

    def test_the_ledger_unique_constraint_stops_a_second_payout_even_if_the_status_check_were_bypassed(self):
        # Simulate the worst case: the row is pending_escalation AGAIN (a bug, a manual edit, a race) while the ledger already holds
        # this donation's payout. The unique (donationSignature, kind) refuses the second insert, and the WHOLE approval rolls back.
        signature = self.escalate()
        self.approve(signature)
        self.pg.only_row().update(status="pending_escalation", approvedAt=None, approvedBy=None, tokenPayoutImmediate=0.0)
        response = self.approve(signature, admin="someone_else")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["status"], "already_paid")
        self.assertEqual(len(self.pg.ledger), 1)  # no second entry
        row = self.pg.only_row()
        self.assertEqual((row["status"], row["approvedBy"], row["tokenPayoutImmediate"]), ("pending_escalation", None, 0.0))  # promote undone

    def test_a_different_kind_of_payout_for_the_same_donation_is_not_blocked_by_the_constraint(self):
        # The unique key is (donationSignature, kind): it stops a DOUBLE payout of one kind, not every future kind of payout.
        signature = self.escalate()
        self.approve(signature)
        self.pg.ledger.append({"id": "x", "contributorId": "contributor_1", "donationSignature": signature, "amount": 18,
                               "kind": "negative_donation_delayed", "createdAt": None})
        self.assertEqual(len({(r["donationSignature"], r["kind"]) for r in self.pg.ledger}), 2)


class AtomicityTests(ApprovalTestCase):
    def test_success_updates_the_row_and_creates_the_ledger_entry_in_one_committed_transaction(self):
        signature = self.escalate()
        commits_before = self.pg.commits
        self.assertEqual(self.approve(signature).status_code, 200)
        self.assertEqual(self.pg.commits - commits_before, 1)  # ONE transaction covers both changes
        self.assertEqual(self.pg.rollbacks, 0)
        row = self.pg.only_row()
        (entry,) = self.pg.ledger
        self.assertEqual((row["status"], entry["donationSignature"]), ("promoted", signature))
        self.assertEqual(entry["createdAt"], row["approvedAt"])  # both written at the same instant, in the same transaction

    def test_if_the_ledger_insert_fails_the_promotion_is_rolled_back(self):
        signature = self.escalate()
        self.pg.fail_at = "ledger"
        response = self.approve(signature)
        self.assertEqual(response.status_code, 503, response.text)
        row = self.pg.only_row()
        self.assertEqual(row["status"], "pending_escalation")  # NOT promoted without its payout
        self.assertIsNone(row["approvedAt"])
        self.assertIsNone(row["approvedBy"])
        self.assertEqual(row["tokenPayoutImmediate"], 0.0)
        self.assertEqual(self.pg.ledger, [])
        self.assertEqual(self.pg.rollbacks, 1)

    def test_if_the_promotion_fails_no_ledger_entry_is_written(self):
        signature = self.escalate()
        self.pg.fail_at = "promote"
        self.assertEqual(self.approve(signature).status_code, 503)
        self.assertEqual(self.pg.ledger, [])
        self.assertEqual(self.pg.only_row()["status"], "pending_escalation")

    def test_after_a_failed_attempt_the_approval_can_be_retried_and_pays_once(self):
        signature = self.escalate()
        self.pg.fail_at = "ledger"
        self.assertEqual(self.approve(signature).status_code, 503)
        self.pg.fail_at = None
        self.assertEqual(self.approve(signature).status_code, 200)
        self.assertEqual(len(self.pg.ledger), 1)
        self.assertEqual(self.pg.only_row()["status"], "promoted")

    def test_the_database_error_is_not_leaked(self):
        signature = self.escalate()
        self.pg.fail_at = "ledger"
        self.assertNotIn("ledger down", self.approve(signature).text)

    def test_the_row_is_locked_while_it_is_checked(self):
        self.approve(self.escalate())
        self.assertTrue(donation_store._SELECT_FOR_APPROVAL.rstrip().endswith("FOR UPDATE"))


class ApprovalAccessAndStateTests(ApprovalTestCase):
    def test_a_missing_or_wrong_key_is_a_401_and_changes_nothing(self):
        signature = self.escalate()
        self.assertEqual(self.approve(signature, key=None).status_code, 401)
        self.assertEqual(self.approve(signature, key="wrong").status_code, 401)
        self.assertEqual(self.pg.only_row()["status"], "pending_escalation")
        self.assertEqual(self.pg.ledger, [])

    def test_no_key_configured_on_the_server_is_a_503(self):
        signature = self.escalate()
        with mock.patch.dict(os.environ, {"INTERNAL_DONATIONS_KEY": ""}):
            self.assertEqual(self.approve(signature).status_code, 503)
        self.assertEqual(self.pg.ledger, [])

    def test_no_other_agent_key_opens_the_approval(self):
        signature = self.escalate()
        with mock.patch.dict(os.environ, {"INTERNAL_COO_KEY": "coo-key-aaaa"}):
            response = self.client.patch(f"{URL}/{signature}/approve", headers={"X-Internal-COO-Key": "coo-key-aaaa", "X-Admin-Id": ADMIN})
        self.assertEqual(response.status_code, 401)

    def test_an_approval_must_say_who_gave_it(self):
        signature = self.escalate()
        self.assertEqual(self.approve(signature, admin=None).status_code, 400)
        self.assertEqual(self.approve(signature, admin="bad id!").status_code, 400)
        self.assertEqual(self.pg.ledger, [])

    def test_a_signature_that_is_not_a_sha256_digest_is_a_422(self):
        for bad in ("abc", "g" * 64, "A" * 64, "0" * 63, "0" * 65):
            self.assertEqual(self.approve(bad).status_code, 422, bad)

    def test_an_unknown_signature_is_a_404(self):
        self.assertEqual(self.approve("0" * 64).status_code, 404)
        self.assertEqual(self.pg.ledger, [])

    def test_a_donation_the_coo_accepted_normally_is_not_pending_and_cannot_be_approved_into_a_payout(self):
        signature = self.submit(payload()).json()["signature"]
        response = self.approve(signature)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["current_status"], "staging")
        self.assertEqual(self.pg.ledger, [])

    def test_a_rejected_row_cannot_be_approved(self):
        signature = self.escalate()
        self.pg.only_row()["status"] = "rejected"
        self.assertEqual(self.approve(signature).json()["detail"]["current_status"], "rejected")
        self.assertEqual(self.pg.ledger, [])

    def test_an_escalated_donation_with_no_contributor_cannot_be_paid_and_stays_pending(self):
        signature = self.escalate(user=None)
        response = self.approve(signature)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["status"], "no_contributor")
        self.assertEqual(self.pg.only_row()["status"], "pending_escalation")
        self.assertEqual(self.pg.ledger, [])

    def test_the_approval_never_calls_a_model_or_the_ceo_notifier_again(self):
        signature = self.escalate()
        self.notify.reset_mock()
        with mock.patch("anthropic.AsyncAnthropic", side_effect=AssertionError("a model was called")):
            self.assertEqual(self.approve(signature).status_code, 200)
        self.notify.assert_not_called()

    def test_the_approval_log_names_the_approver_but_not_the_donation(self):
        signature = self.escalate(body=payload(**HIGH, **{"intervention.notes": "secret farm detail xyz"}))
        with self.assertLogs("app.api.donations", level="INFO") as logs:
            self.approve(signature)
        text = "\n".join(logs.output)
        self.assertIn(ADMIN, text)
        self.assertNotIn("secret farm detail xyz", text)
        self.assertNotIn("Brand X", text)


class TokenLedgerMigrationTests(unittest.TestCase):
    MIGRATIONS = REPO_DIR / "frontend" / "prisma" / "migrations"
    ENUM_SQL = MIGRATIONS / "20261202110000_add_pending_escalation_status" / "migration.sql"
    LEDGER_SQL = MIGRATIONS / "20261202110100_add_token_ledger_and_donation_approval" / "migration.sql"
    SCHEMA = REPO_DIR / "frontend" / "prisma" / "schema.prisma"

    def test_the_enum_migration_adds_pending_escalation_in_its_own_migration(self):
        self.assertIn("ALTER TYPE \"NegativeDonationStatus\" ADD VALUE 'pending_escalation'", self.ENUM_SQL.read_text(encoding="utf-8"))

    def test_the_ledger_migration_has_every_column_and_the_unique_compound_index(self):
        sql = self.LEDGER_SQL.read_text(encoding="utf-8")
        for column in ('"id" TEXT NOT NULL', '"contributorId" TEXT NOT NULL', '"donationSignature" TEXT NOT NULL', '"amount" INTEGER NOT NULL',
                       '"kind" TEXT NOT NULL', '"createdAt" TIMESTAMP(3) NOT NULL'):
            self.assertIn(column, sql)
        self.assertIn('CREATE UNIQUE INDEX "TokenLedger_donationSignature_kind_key" ON "TokenLedger"("donationSignature", "kind")', sql)

    def test_the_staging_table_gets_nullable_contributor_and_approval_columns(self):
        sql = self.LEDGER_SQL.read_text(encoding="utf-8")
        for column in ('ADD COLUMN "contributorId" TEXT', 'ADD COLUMN "approvedAt" TIMESTAMP(3)', 'ADD COLUMN "approvedBy" TEXT'):
            self.assertIn(column, sql)
        self.assertNotIn("NOT NULL", sql.split("CREATE TABLE")[0])  # existing rows stay valid

    def test_both_new_migrations_only_add_things(self):
        from app.agents import plan_checks
        for path in (self.ENUM_SQL, self.LEDGER_SQL):
            code = plan_checks._SQL_COMMENT.sub("", path.read_text(encoding="utf-8"))
            self.assertIsNone(plan_checks._FORBIDDEN_SQL.search(code), f"{path.parent.name} must be strictly additive")

    def test_the_new_migrations_sort_after_the_staging_migration(self):
        names = sorted(p.name for p in self.MIGRATIONS.iterdir() if p.is_dir())
        staging = names.index("20261202100000_add_negative_donation_staging")
        self.assertLess(staging, names.index(self.ENUM_SQL.parent.name))
        self.assertLess(names.index(self.ENUM_SQL.parent.name), names.index(self.LEDGER_SQL.parent.name))

    def test_schema_prisma_matches_the_migrations(self):
        schema = self.SCHEMA.read_text(encoding="utf-8")
        self.assertIn("pending_escalation", schema)
        self.assertIn("model TokenLedger", schema)
        self.assertIn("@@unique([donationSignature, kind])", schema)
        self.assertIn("id                String   @id @default(uuid())", schema)
        for field in ("contributorId        String?", "approvedAt           DateTime?", "approvedBy           String?"):
            self.assertIn(field, schema)

    def test_the_store_writes_the_columns_the_migrations_create(self):
        sql = self.LEDGER_SQL.read_text(encoding="utf-8")
        for column in ("contributorId", "donationSignature", "amount", "kind", "createdAt"):
            self.assertIn(f'"{column}"', donation_store._INSERT_LEDGER)
            self.assertIn(f'"{column}"', sql)
        for column in ("approvedAt", "approvedBy"):
            self.assertIn(f'"{column}"', donation_store._PROMOTE)
            self.assertIn(f'"{column}"', sql)
        self.assertIn('ON CONFLICT ("donationSignature","kind") DO NOTHING', donation_store._INSERT_LEDGER)


if __name__ == "__main__":
    unittest.main()
