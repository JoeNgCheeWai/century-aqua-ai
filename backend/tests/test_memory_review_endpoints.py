"""
The CEO's probation review path (app/api/memory.py: GET /api/memory/probation and POST /api/memory/{signature}/promote; controller.review_promote).

    cd backend; python -m unittest tests.test_memory_review_endpoints

Enforce mode puts a borderline memory on probation. Until now only the COO's tool (for the CAO, CTO and CMO) or a hand-made database edit could release one, and a held COO
memory had no way out. These endpoints give the CEO that way, on INTERNAL_CEO_KEY.

Three groups. (1) The gate and the answers, on an in-memory stand-in for the ExecutiveMemory table (the SQL is replaced, the endpoint, the key check and the controller are real).
(2) The SQL of the real helper, driven through a recording connection: one locked read, an UPDATE and an audit row in the same transaction, only for a row on probation.
(3) The REAL local database (skipped unless the local `prisma dev` server has the status migration; never Neon): a memory held by the real enforce path is listed, promoted over
HTTP, then served. Every row these tests make is removed.

What these tests cannot show: that the SQL runs on the production database (Neon), or that the CEO key on Render has the value the caller holds.
"""

import asyncio
import contextlib
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import memory_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.main import app  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_executive_memory import FakeIndex, FakeOpenAI, fake_world  # noqa: E402
from tests.test_mission_control_api import DB_READY, _sql  # noqa: E402

LIST_URL = "/api/memory/probation"
CEO_KEY = "ceo-key-aaaaaaaa"
HEADERS = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "joe"}
TAG = "memreview"
WHEN = datetime(2026, 12, 3, 9, 30, 15)


def sig(n):
    return "mem-" + f"{n:032x}"


def promote_url(signature):
    return f"/api/memory/{signature}/promote"


def row(n, role="CAO", title="Check belts weekly", insight="Always check the belts weekly", context=None, created=WHEN, status="probation"):
    return {"vectorId": sig(n), "role": role, "title": title, "insight": insight, "context": context, "createdAt": created, "status": status}


class FakeTable:
    """ExecutiveMemory in memory, behind the two functions the endpoints reach the database through (_held_sync for the list, _review_promote_sync for the change)."""

    def __init__(self, rows=(), fail=None):
        self.rows, self.fail, self.list_calls, self.promote_calls, self.audit = list(rows), fail, [], [], []

    def held(self, limit):
        self.list_calls.append(limit)
        if self.fail:
            raise self.fail
        held = sorted((r for r in self.rows if r["status"] == "probation"), key=lambda r: (r["createdAt"], r["vectorId"]))
        return [{k: v for k, v in r.items() if k != "status"} for r in held[:limit]], len(held)

    def promote(self, signature, actor, reason):
        self.promote_calls.append((signature, actor, reason))
        if self.fail:
            raise self.fail
        found = next((r for r in self.rows if r["vectorId"] == signature), None)
        if found is None:
            return {"ok": False, "reason": "not_found"}
        if found["status"] == "active":
            return {"ok": True, "changed": False, "previous": "active", "status": "active"}
        if found["status"] != "probation":
            return {"ok": False, "reason": "not_on_probation", "status": found["status"]}
        found["status"] = "active"
        self.audit.append({"actor": actor, "signature": signature, "from": "probation", "to": "active", "reason": reason})
        return {"ok": True, "changed": True, "previous": "probation", "status": "active"}


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO_KEY}), mock.patch.object(db, "is_configured", return_value=True),
                        mock.patch.object(ctl, "_held_sync", self.table.held), mock.patch.object(ctl, "_review_promote_sync", self.table.promote), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def list(self, headers=HEADERS):
        return self.client.get(LIST_URL, headers=headers)

    def promote(self, signature, headers=HEADERS):
        return self.client.post(promote_url(signature), headers=headers)

# ================================================================================================ 1. THE GATE AND THE ANSWERS
class GateTests(ReviewCase):
    def test_without_the_ceo_key_both_endpoints_are_a_401_and_the_database_is_not_touched(self):
        self.table.rows = [row(1)]
        for headers in ({}, {"X-Internal-CEO-Key": "wrong", "X-Admin-Id": "joe"}, {"X-Internal-CEO-Key": "", "X-Admin-Id": "joe"}):
            self.assertEqual(self.list(headers).status_code, 401, headers)
            self.assertEqual(self.promote(sig(1), headers).status_code, 401, headers)
        self.assertEqual((self.table.list_calls, self.table.promote_calls), ([], []))
        self.assertEqual(self.table.rows[0]["status"], "probation")

    def test_no_other_key_opens_them_not_even_the_admin_key_or_an_agents(self):
        env = {"INTERNAL_ADMIN_KEY": "admin-key-aaaa", "INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_CAO_KEY": "cao-key-aaaa", "INTERNAL_COUNCIL_KEY": "council-key-aaaa"}
        self.table.rows = [row(1)]
        with mock.patch.dict(os.environ, env):
            for header, value in (("X-Internal-Admin-Key", "admin-key-aaaa"), ("X-Internal-COO-Key", "coo-key-aaaa"), ("X-Internal-CAO-Key", "cao-key-aaaa"),
                                  ("X-Internal-Council-Key", "council-key-aaaa"), ("X-Internal-CEO-Key", "admin-key-aaaa"), ("X-Internal-CEO-Key", "coo-key-aaaa")):
                headers = {header: value, "X-Admin-Id": "joe"}
                self.assertEqual(self.list(headers).status_code, 401, (header, value))
                self.assertEqual(self.promote(sig(1), headers).status_code, 401, (header, value))
        self.assertEqual((self.table.list_calls, self.table.promote_calls), ([], []))

    def test_the_existing_held_list_still_wants_the_admin_key_and_not_the_ceo_key(self):
        self.table.rows = [row(1)]
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": "admin-key-aaaa"}):
            self.assertEqual(self.client.get("/api/memory/held", headers={"X-Internal-CEO-Key": CEO_KEY}).status_code, 401)
            self.assertEqual(self.client.get("/api/memory/held", headers={"X-Internal-Admin-Key": "admin-key-aaaa"}).status_code, 200)

    def test_no_key_configured_on_the_server_is_a_503_even_for_a_caller_who_sends_one(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": ""}):
            self.assertEqual(self.list().status_code, 503)
            self.assertEqual(self.promote(sig(1)).status_code, 503)
        self.assertEqual((self.table.list_calls, self.table.promote_calls), ([], []))

    def test_it_is_the_ceo_key_and_header_the_boardroom_uses(self):
        from app.api import security

        self.assertEqual((security.CEO_KEY_ENV, security.CEO_KEY_HEADER), ("INTERNAL_CEO_KEY", "X-Internal-CEO-Key"))

    def test_the_key_is_checked_before_the_signature_is_looked_at(self):
        self.assertEqual(self.promote("not-a-signature", {"X-Admin-Id": "joe"}).status_code, 401)

    def test_promote_needs_an_admin_id_so_the_change_is_attributed(self):
        self.table.rows = [row(1)]
        for headers in ({"X-Internal-CEO-Key": CEO_KEY}, {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "bad id!"}, {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": ""}):
            self.assertEqual(self.promote(sig(1), headers).status_code, 400, headers)
        self.assertEqual(self.table.promote_calls, [])
        self.assertEqual(self.table.rows[0]["status"], "probation")

    def test_the_list_needs_no_admin_id_because_it_only_reads(self):
        self.table.rows = [row(1)]
        self.assertEqual(self.list({"X-Internal-CEO-Key": CEO_KEY}).status_code, 200)

    def test_only_the_documented_methods_are_allowed(self):
        for method in ("post", "put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(LIST_URL, headers=HEADERS).status_code, 405, method)
        for method in ("get", "put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(promote_url(sig(1)), headers=HEADERS).status_code, 405, method)

    def test_both_routes_are_registered_and_documented(self):
        paths = app.openapi()["paths"]
        self.assertIn("get", paths[LIST_URL])
        self.assertIn("post", paths["/api/memory/{signature}/promote"])
        self.assertIn("INTERNAL_CEO_KEY", (BACKEND_DIR.parent / "render.yaml").read_text(encoding="utf-8"))


class ListTests(ReviewCase):
    def test_nothing_held_is_a_200_with_an_empty_list_not_a_404(self):
        response = self.list()
        self.assertEqual((response.status_code, response.json()), (200, {"items": [], "total": 0, "returned": 0}))

    def test_active_and_archived_memories_are_not_listed(self):
        self.table.rows = [row(1, status="active"), row(2, status="archived")]
        self.assertEqual(self.list().json()["items"], [])

    def test_a_held_memory_has_the_same_fields_as_the_admin_list(self):
        self.table.rows = [row(1, role="COO", title="Belt rule")]
        body = self.list().json()
        self.assertEqual((body["total"], body["returned"]), (1, 1))
        item = body["items"][0]
        self.assertEqual({k: item[k] for k in ("signature", "title", "agent_name", "created_at", "review_by")},
                         {"signature": sig(1), "title": "Belt rule", "agent_name": "coo", "created_at": "2026-12-03T09:30:15Z", "review_by": "ceo"})
        self.assertEqual(set(item), {"signature", "title", "agent_name", "created_at", "salience_score", "salience_band", "review_by"})

    def test_the_coos_own_held_memory_is_listed_with_the_ceo_as_its_reviewer(self):
        self.table.rows = [row(1, "CAO"), row(2, "COO")]
        self.assertEqual({i["agent_name"]: i["review_by"] for i in self.list().json()["items"]}, {"cao": "coo", "coo": "ceo"})

    def test_the_body_holds_the_title_but_never_the_insight_or_the_context(self):
        self.table.rows = [row(1, title="Belt rule", insight="THE-SECRET-INSIGHT-TEXT Always check the belts", context="THE-PRIVATE-CONTEXT-TEXT for the pond")]
        text = self.list().text
        self.assertIn("Belt rule", text)
        self.assertNotIn("THE-SECRET-INSIGHT-TEXT", text)
        self.assertNotIn("THE-PRIVATE-CONTEXT-TEXT", text)

    def test_oldest_first_and_capped_with_the_true_total(self):
        self.table.rows = [row(n, created=datetime(2026, 12, 10 - n)) for n in range(1, 6)]
        with mock.patch.object(ctl, "HELD_LIMIT", 2):
            body = self.list().json()
        self.assertEqual((body["returned"], body["total"], [i["signature"] for i in body["items"]]), (2, 5, [sig(5), sig(4)]))

    def test_it_matches_the_admin_list_item_for_item(self):
        self.table.rows = [row(1), row(2, "CTO"), row(3, "COO")]
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": "admin-key-aaaa"}):
            admin = self.client.get("/api/memory/held", headers={"X-Internal-Admin-Key": "admin-key-aaaa"}).json()
        self.assertEqual(self.list().json(), admin)

    def test_it_changes_nothing(self):
        self.table.rows = [row(1)]
        with mock.patch.object(ctl, "_review_promote_sync", side_effect=AssertionError("changed a memory")), mock.patch.object(ctl, "_log_sync", side_effect=AssertionError("wrote a log row")):
            self.assertEqual(self.list().status_code, 200)
        self.assertEqual(self.table.rows[0]["status"], "probation")


class PromoteTests(ReviewCase):
    def test_a_held_memory_is_promoted_and_the_audit_names_who_did_it(self):
        self.table.rows = [row(1)]
        response = self.promote(sig(1))
        self.assertEqual((response.status_code, response.json()), (200, {"signature": sig(1), "status": "active", "changed": True}))
        self.assertEqual(self.table.rows[0]["status"], "active")
        self.assertEqual(self.table.audit, [{"actor": "joe", "signature": sig(1), "from": "probation", "to": "active", "reason": "ceo_review"}])

    def test_a_promoted_memory_leaves_the_probation_list(self):
        self.table.rows = [row(1), row(2)]
        self.promote(sig(1))
        self.assertEqual([i["signature"] for i in self.list().json()["items"]], [sig(2)])

    def test_promoting_one_does_not_touch_another(self):
        self.table.rows = [row(1), row(2)]
        self.promote(sig(1))
        self.assertEqual([r["status"] for r in self.table.rows], ["active", "probation"])

    def test_a_coo_memory_can_be_promoted_because_the_ceo_is_its_reviewer(self):
        self.table.rows = [row(1, "COO")]
        self.assertEqual(self.promote(sig(1)).status_code, 200)

    def test_promoting_an_active_memory_is_a_no_op_that_says_so(self):
        self.table.rows = [row(1, status="active")]
        response = self.promote(sig(1))
        self.assertEqual((response.status_code, response.json()["changed"], response.json()["status"]), (200, False, "active"))
        self.assertEqual(self.table.audit, [])

    def test_promoting_twice_changes_it_once_and_writes_one_audit_row(self):
        self.table.rows = [row(1)]
        self.assertTrue(self.promote(sig(1)).json()["changed"])
        self.assertFalse(self.promote(sig(1)).json()["changed"])
        self.assertEqual(len(self.table.audit), 1)

    def test_an_archived_memory_is_refused_with_a_409_and_stays_archived(self):
        self.table.rows = [row(1, status="archived")]
        response = self.promote(sig(1))
        self.assertEqual(response.status_code, 409)
        self.assertIn("archived", response.json()["detail"])
        self.assertEqual((self.table.rows[0]["status"], self.table.audit), ("archived", []))

    def test_an_unknown_signature_is_a_404(self):
        self.table.rows = [row(1)]
        self.assertEqual(self.promote(sig(99)).status_code, 404)
        self.assertEqual(self.table.rows[0]["status"], "probation")

    def test_a_malformed_signature_is_a_400_and_the_database_is_not_touched(self):
        for bad in ("abc", "mem-123", "MEM-" + "0" * 32, "mem-" + "G" * 32, "mem-" + "0" * 33, "mem-" + "A" * 32, " " + sig(1), sig(1) + "%0A", "mem-%27%3B--"):
            self.assertEqual(self.promote(bad).status_code, 400, bad)
        self.assertEqual(self.table.promote_calls, [])

    def test_the_signature_is_the_id_the_list_gives_and_the_coos_tool_takes(self):
        from app.agents import coo_tools

        self.table.rows = [row(255)]
        signature = self.list().json()["items"][0]["signature"]
        self.assertTrue(coo_tools.SIGNATURE.match(signature))
        self.assertEqual(self.promote(signature).status_code, 200)

    def test_the_reason_recorded_is_fixed_by_code_never_taken_from_the_request(self):
        self.table.rows = [row(1)]
        self.client.post(promote_url(sig(1)) + "?reason=because%20I%20say%20so", headers=HEADERS, json={"reason": "x"})
        self.assertEqual(self.table.audit[0]["reason"], "ceo_review")


class FailureTests(ReviewCase):
    """A database problem is a 503 and never looks like an empty queue or a missing memory."""

    def test_the_database_not_configured_is_a_503_for_both(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            listed, promoted = self.list(), self.promote(sig(1))
        self.assertEqual((listed.status_code, promoted.status_code), (503, 503))
        self.assertIn("not configured", listed.json()["detail"])
        self.assertIn("not configured", promoted.json()["detail"])

    def test_a_missing_status_column_is_a_503_that_says_so(self):
        self.table.fail = ctl.StatusColumnMissing()
        for response in (self.list(), self.promote(sig(1))):
            self.assertEqual(response.status_code, 503)
            self.assertIn("add_executive_memory_status", response.json()["detail"])
        self.assertIn("does not mean nothing is held", self.list().json()["detail"])

    def test_a_database_error_is_a_503_that_never_repeats_the_error_text(self):
        self.table.fail = RuntimeError("boom postgres://admin:secretpw@db.example.com:5432/app password=hunter2")
        with self.assertLogs("app.api.memory", level="ERROR") as logs:
            responses = (self.list(), self.promote(sig(1)))
        for response in responses:
            self.assertEqual(response.status_code, 503)
            for leak in ("secretpw", "hunter2", "postgres://"):
                self.assertNotIn(leak, response.text)
        for leak in ("secretpw", "hunter2", "postgres://"):
            self.assertNotIn(leak, " ".join(logs.output))
        self.assertIn("RuntimeError", " ".join(logs.output))

# ================================================================================================ 2. THE SQL OF THE REAL HELPER
class RecordingConnection:
    """A connection that records every statement and answers the locked read with one row. Stands in for db.transaction() so the real _review_promote_sync runs."""

    def __init__(self, found=None, fail_with=None):
        self.found, self.fail_with, self.statements, self.committed = found, fail_with, [], False
        self.description = None
        self._rows = []

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.statements.append((" ".join(sql.split()), tuple(params)))
        if sql.lstrip().upper().startswith("SELECT"):
            if self.fail_with:
                raise self.fail_with
            self.description = [("id",), ("vectorId",), ("status",)]
            self._rows = [self.found] if self.found else []

    def fetchall(self):
        return self._rows


def real_helper(found, fail_with=None):
    conn = RecordingConnection(found, fail_with)

    @contextlib.contextmanager
    def transaction():
        yield conn
        conn.committed = True

    with mock.patch.object(db, "transaction", transaction):
        result = ctl._review_promote_sync(sig(1), "joe", "ceo_review")
    return result, conn


class RealHelperSqlTests(unittest.TestCase):
    def test_a_probation_row_is_read_locked_then_updated_then_audited_in_one_transaction(self):
        result, conn = real_helper(("row-id", sig(1), "probation"))
        self.assertEqual(result, {"ok": True, "changed": True, "previous": "probation", "status": "active"})
        kinds = [sql.split()[0] for sql, _ in conn.statements]
        self.assertEqual(kinds, ["SELECT", "UPDATE", "INSERT"])
        self.assertIn("FOR UPDATE", conn.statements[0][0])
        self.assertEqual(conn.statements[1][1], ("active", "row-id"))
        self.assertEqual(conn.statements[2][1][:4], ("joe", "memory_status_change", "ExecutiveMemory", sig(1)))
        self.assertTrue(conn.committed)

    def test_the_audit_row_records_from_to_and_the_reason_and_no_text(self):
        import json

        _, conn = real_helper(("row-id", sig(1), "probation"))
        details = json.loads(conn.statements[2][1][4])
        self.assertEqual(details, {"from": "probation", "to": "active", "reason": "ceo_review"})

    def test_an_active_row_is_a_no_op_with_no_write_and_no_audit_row(self):
        result, conn = real_helper(("row-id", sig(1), "active"))
        self.assertEqual(result, {"ok": True, "changed": False, "previous": "active", "status": "active"})
        self.assertEqual([sql.split()[0] for sql, _ in conn.statements], ["SELECT"])

    def test_an_archived_row_is_refused_with_no_write_and_no_audit_row(self):
        result, conn = real_helper(("row-id", sig(1), "archived"))
        self.assertEqual(result, {"ok": False, "reason": "not_on_probation", "status": "archived"})
        self.assertEqual([sql.split()[0] for sql, _ in conn.statements], ["SELECT"])

    def test_a_missing_row_is_not_found_with_no_write(self):
        result, conn = real_helper(None)
        self.assertEqual(result, {"ok": False, "reason": "not_found"})
        self.assertEqual([sql.split()[0] for sql, _ in conn.statements], ["SELECT"])

    def test_the_signature_is_a_bound_parameter_never_part_of_the_sql(self):
        _, conn = real_helper(("row-id", sig(1), "probation"))
        for sql, _ in conn.statements:
            self.assertNotIn(sig(1), sql)
        self.assertEqual(conn.statements[0][1], (sig(1),))

    def test_no_statement_is_a_delete(self):
        import inspect

        source = inspect.getsource(ctl._review_promote_sync).upper()
        self.assertNotIn("DELETE", source)
        self.assertNotIn("DROP", source)

    def test_postgres_42703_becomes_the_missing_column_error(self):
        with self.assertRaises(ctl.StatusColumnMissing):
            real_helper(None, fail_with=RuntimeError({"C": "42703", "M": 'column "status" does not exist'}))

    def test_any_other_database_error_is_not_mistaken_for_a_missing_column(self):
        with self.assertRaises(RuntimeError):
            real_helper(None, fail_with=RuntimeError({"C": "57P01", "M": "terminating connection"}))


class ReviewPromoteFunctionTests(unittest.TestCase):
    def call(self, signature, actor="joe", configured=True):
        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(ctl, "_review_promote_sync", side_effect=AssertionError("reached the database")) as sync:
            try:
                return asyncio.run(ctl.review_promote(signature, actor)), sync
            except AssertionError:
                return "reached", sync

    def test_a_bad_signature_never_reaches_the_database(self):
        for bad in (None, 7, "", "abc", "mem-" + "0" * 31, sig(1).upper(), sig(1) + "\n", "x" + sig(1)):
            result, sync = self.call(bad)
            self.assertEqual(result, {"ok": False, "reason": "bad_signature"}, repr(bad))
            sync.assert_not_called()

    def test_a_missing_actor_never_reaches_the_database(self):
        for bad in (None, "", "   ", 7):
            result, sync = self.call(sig(1), bad)
            self.assertEqual(result, {"ok": False, "reason": "actor_required"}, repr(bad))
            sync.assert_not_called()

    def test_an_unconfigured_database_is_reported_not_raised(self):
        result, sync = self.call(sig(1), configured=False)
        self.assertEqual(result, {"ok": False, "reason": "database_not_configured"})
        sync.assert_not_called()

    def test_the_actor_is_trimmed_and_bounded(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_review_promote_sync", return_value={"ok": True}) as sync:
            asyncio.run(ctl.review_promote(sig(1), "  " + "a" * 150 + "  "))
        self.assertEqual(sync.call_args.args[1], "a" * 100)

    def test_the_existing_promote_function_is_untouched_and_still_restores_an_archived_memory(self):
        # review_promote is the CEO endpoint's narrower rule. ctl.promote (the COO tool's path) keeps its own behaviour.
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_set_status_sync", return_value={"ok": True, "changed": True}) as sync:
            asyncio.run(ctl.promote(sig(1), "ai_coo", "x", by_vector_id=True))
        self.assertEqual(sync.call_args.args[2], "active")


# ================================================================================================ 3. THE REAL LOCAL DATABASE
NEEDS_DB = "needs the LOCAL prisma dev database with the add_executive_memory_status migration (never Neon)."
HELD_NOTE = {"title": f"{TAG} belts", "insight": "Always check the belts weekly", "context": ""}  # 0.45: held on probation in enforce mode
HELD_NOTE_2 = {"title": f"{TAG} ponds", "insight": "Always check the ponds daily", "context": ""}


def run(coro):
    return asyncio.run(coro)


class RealDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not DB_READY:
            raise unittest.SkipTest(NEEDS_DB)
        try:
            _sql('SELECT "status" FROM "ExecutiveMemory" LIMIT 1')
        except Exception:
            raise unittest.SkipTest(NEEDS_DB)

    def setUp(self):
        self.index, self.openai = FakeIndex(), FakeOpenAI()
        for patcher in (*fake_world(self.index, self.openai), mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO_KEY}), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        for reset in (memory_tools._reset_log_breaker, ctl._reset_log_breaker):
            reset()
            self.addCleanup(reset)
        self.first_log_id = _sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self._clean()
        self.addCleanup(self._clean)
        self.client = TestClient(app)

    def _clean(self):
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" IN (%s,%s,%s) AND "actorId" IN (%s,%s,%s,%s,%s)', (
            self.first_log_id, "executive_memory", "memory_decision", "memory_status_change", "ai_cao", "ai_coo", "ai_cto", "ai_cmo", "memreview_ceo"))

    def save(self, mode, role, note):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: mode}):
            run(ctl.handle(role, "save_memory", dict(note), SimpleNamespace(memory_saves=0, memory_searches=0)))

    def status_of(self, title):
        return _sql('SELECT "status" FROM "ExecutiveMemory" WHERE "title" = %s', (title,))[0]["status"]

    def search(self):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "enforce"}):
            return run(ctl.handle("cao", "search_memory", {"query": "check the belts weekly"}, SimpleNamespace(memory_saves=0, memory_searches=0)))[0]

    def test_a_held_memory_is_listed_promoted_over_http_and_then_served(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        self.save("enforce", "cao", HELD_NOTE)
        self.assertEqual(self.status_of(HELD_NOTE["title"]), "probation")
        self.assertNotIn(HELD_NOTE["title"], self.search())  # held back from readers
        listed = self.client.get(LIST_URL, headers=headers).json()
        self.assertEqual((listed["total"], listed["items"][0]["title"]), (1, HELD_NOTE["title"]))
        signature = listed["items"][0]["signature"]
        response = self.client.post(promote_url(signature), headers=headers)
        self.assertEqual((response.status_code, response.json()["changed"]), (200, True), response.text)
        self.assertEqual(self.status_of(HELD_NOTE["title"]), "active")
        self.assertIn(HELD_NOTE["title"], self.search())  # now served
        self.assertEqual(self.client.get(LIST_URL, headers=headers).json()["items"], [])

    def test_the_real_audit_row_names_the_reviewer_and_holds_no_text(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        self.save("enforce", "cao", HELD_NOTE)
        signature = self.client.get(LIST_URL, headers=headers).json()["items"][0]["signature"]
        self.client.post(promote_url(signature), headers=headers)
        # the enforce-mode hold wrote its own memory_status_change row (actor ai_cao); the CEO's promotion is the one under the reviewer's id
        rows = _sql('SELECT "actorId","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s AND "actorId" = %s', (self.first_log_id, "memory_status_change", "memreview_ceo"))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actorId"], rows[0]["targetId"]), ("memreview_ceo", signature))
        self.assertEqual({k: rows[0]["details"][k] for k in ("from", "to", "reason")}, {"from": "probation", "to": "active", "reason": "ceo_review"})
        self.assertNotIn(HELD_NOTE["insight"], repr(rows))

    def test_a_held_coo_memory_has_a_way_out_now(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        self.save("enforce", "coo", HELD_NOTE_2)
        item = self.client.get(LIST_URL, headers=headers).json()["items"][0]
        self.assertEqual((item["agent_name"], item["review_by"]), ("coo", "ceo"))
        self.assertEqual(self.client.post(promote_url(item["signature"]), headers=headers).status_code, 200)
        self.assertEqual(self.status_of(HELD_NOTE_2["title"]), "active")

    def test_an_archived_memory_is_refused_and_stays_archived(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        self.save("enforce", "cao", HELD_NOTE)
        signature = self.client.get(LIST_URL, headers=headers).json()["items"][0]["signature"]
        run(ctl.archive(signature, "memreview_ceo", "archived by hand", by_vector_id=True))
        self.assertEqual(self.client.post(promote_url(signature), headers=headers).status_code, 409)
        self.assertEqual(self.status_of(HELD_NOTE["title"]), "archived")

    def test_an_unknown_signature_is_a_404_and_nothing_is_written(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        count = _sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"]
        self.assertEqual(self.client.post(promote_url(sig(0xDEADBEEF)), headers=headers).status_code, 404)
        self.assertEqual(_sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"], count)

    def test_the_real_listing_changes_nothing(self):
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "memreview_ceo"}
        self.save("enforce", "cao", HELD_NOTE)
        before = _sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        count = _sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"]
        self.client.get(LIST_URL, headers=headers)
        self.assertEqual(_sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",)), before)
        self.assertEqual(_sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"], count)


if __name__ == "__main__":
    unittest.main()
