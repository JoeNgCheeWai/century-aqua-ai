"""
GET /api/memory/held: the memory review queue (app/api/memory.py, controller.list_held).

    cd backend; python -m unittest tests.test_memory_held_endpoint

Three groups. (1) The gate and the answers, on an in-memory stand-in for the ExecutiveMemory table: 401, 503, 404, 200, the body's shape, ordering, the cap.
(2) That it only READS and never leaks text beyond the title. (3) The REAL local database (skipped unless the local `prisma dev` server has the status migration;
never Neon): memories held by the real enforce path are listed, and a promotion takes one off the list. Every row these tests make is removed.

What these tests cannot show: that the SQL runs on the production database (Neon), which was not touched, or that the migration has been applied there.
"""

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

from app.agents import coo_tools, memory_tools, operational_approval as oa  # noqa: E402
from app.governance import db  # noqa: E402
from app.main import app  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_executive_memory import FakeIndex, FakeOpenAI, fake_world  # noqa: E402
from tests.test_mission_control_api import DB_READY, _sql  # noqa: E402

URL = "/api/memory/held"
REAL_HELD_SYNC = ctl._held_sync  # captured at import: HeldCase.setUp replaces ctl._held_sync with the in-memory table, and two tests need the real one
KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
TAG = "memtest"
WHEN = datetime(2026, 12, 3, 9, 30, 15)
GOOD_RULE = "When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration: fish cannot use it and the water gets worse."


def row(n, role="CAO", title="Check belts weekly", insight="Always check the belts weekly", context=None, created=WHEN, status="probation"):
    return {"vectorId": "mem-" + f"{n:032x}", "role": role, "title": title, "insight": insight, "context": context, "createdAt": created, "status": status}


class FakeTable:
    """ExecutiveMemory in memory, behind the same function the endpoint's controller call reaches the database through. It filters on status like the SQL does."""

    def __init__(self, rows=(), fail=None):
        self.rows, self.fail, self.calls = list(rows), fail, []

    def held(self, limit):
        self.calls.append(limit)
        if self.fail:
            raise self.fail
        held = sorted((r for r in self.rows if r["status"] == "probation"), key=lambda r: (r["createdAt"], r["vectorId"]))
        return [{k: v for k, v in r.items() if k != "status"} for r in held[:limit]], len(held)


class HeldCase(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY}), mock.patch.object(db, "is_configured", return_value=True),
                        mock.patch.object(ctl, "_held_sync", self.table.held), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def get(self, headers=HEADERS):
        return self.client.get(URL, headers=headers)


# ================================================================================================ 1. THE GATE AND THE ANSWERS
class GateTests(HeldCase):
    def test_without_the_admin_key_it_is_a_401_and_the_database_is_not_touched(self):
        self.table.rows = [row(1)]
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
            self.assertEqual(self.get(headers).status_code, 401, headers)
        self.assertEqual(self.table.calls, [])

    def test_no_other_internal_key_opens_it(self):
        env = {"INTERNAL_CAO_KEY": "cao-key-aaaa", "INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_COUNCIL_KEY": "council-key-aaaa", "INTERNAL_ORCHESTRATION_KEY": "orc-key-aaaa"}
        with mock.patch.dict(os.environ, env):
            for header, value in (("X-Internal-CAO-Key", "cao-key-aaaa"), ("X-Internal-COO-Key", "coo-key-aaaa"), ("X-Internal-Council-Key", "council-key-aaaa"),
                                  ("X-Internal-Orchestration-Key", "orc-key-aaaa"), ("X-Internal-Admin-Key", "cao-key-aaaa"), ("X-Internal-Admin-Key", "council-key-aaaa")):
                self.assertEqual(self.get({header: value}).status_code, 401, (header, value))
        self.assertEqual(self.table.calls, [])

    def test_no_key_configured_on_the_server_is_a_503_even_for_a_caller_who_sends_one(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.get().status_code, 503)
            self.assertEqual(self.get({"X-Internal-Admin-Key": ""}).status_code, 503)
        self.assertEqual(self.table.calls, [])

    def test_it_is_the_same_key_and_header_as_the_kill_switch(self):
        from app.api import security

        self.assertEqual((security.ADMIN_KEY_ENV, security.ADMIN_KEY_HEADER), ("INTERNAL_ADMIN_KEY", "X-Internal-Admin-Key"))
        self.table.rows = [row(1)]
        self.assertEqual(self.get().status_code, 200)

    def test_it_needs_no_admin_id_because_it_only_reads(self):
        self.table.rows = [row(1)]
        self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 200)

    def test_only_get_is_allowed(self):
        for method in ("post", "put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(URL, headers=HEADERS).status_code, 405, method)
        self.assertEqual(self.table.calls, [])


class AnswerTests(HeldCase):
    def test_nothing_held_is_a_404_with_a_plain_body(self):
        response = self.get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "No memories are on probation."})

    def test_memories_that_are_active_or_archived_are_not_held_so_the_answer_is_404(self):
        self.table.rows = [row(1, status="active"), row(2, status="archived")]
        self.assertEqual(self.get().status_code, 404)

    def test_a_held_memory_is_a_200_with_the_requested_fields(self):
        self.table.rows = [row(1, role="CTO", title="Belt rule")]
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["total"], body["returned"]), (1, 1))
        item = body["items"][0]
        self.assertEqual({k: item[k] for k in ("signature", "title", "agent_name", "created_at")},
                         {"signature": "mem-" + "0" * 31 + "1", "title": "Belt rule", "agent_name": "cto", "created_at": "2026-12-03T09:30:15Z"})
        self.assertIsInstance(item["salience_score"], float)
        self.assertEqual(set(item), {"signature", "title", "agent_name", "created_at", "salience_score", "salience_band", "review_by"})

    def test_only_probation_rows_are_listed_among_others(self):
        self.table.rows = [row(1), row(2, status="active"), row(3), row(4, status="archived")]
        body = self.get().json()
        self.assertEqual((body["total"], [i["signature"][-1] for i in body["items"]]), (2, ["1", "3"]))

    def test_the_signature_is_the_id_promote_memory_accepts(self):
        self.table.rows = [row(255)]
        signature = self.get().json()["items"][0]["signature"]
        self.assertTrue(coo_tools.SIGNATURE.match(signature), signature)

    def test_the_agent_name_is_the_lower_case_role_and_review_by_is_the_policys_reviewer(self):
        self.table.rows = [row(1, "CAO"), row(2, "CTO"), row(3, "CMO"), row(4, "COO"), row(5, "CEO")]
        items = {i["agent_name"]: i["review_by"] for i in self.get().json()["items"]}
        self.assertEqual(items, {"cao": "coo", "cto": "coo", "cmo": "coo", "coo": "ceo", "ceo": "none"})

    def test_an_unknown_role_is_listed_with_an_unknown_reviewer_not_dropped(self):
        self.table.rows = [row(1, "INTERN")]
        self.assertEqual(self.get().json()["items"][0]["review_by"], "unknown")

    def test_the_salience_score_is_the_controllers_current_score_of_the_stored_text(self):
        held = row(1, title="memtest belts", insight=GOOD_RULE, context="The CEO set this rule after the pond 3 incident.")
        self.table.rows = [held]
        item = self.get().json()["items"][0]
        expected = ctl.salience(held["title"], held["insight"], held["context"])
        self.assertEqual((item["salience_score"], item["salience_band"]), (expected.score, expected.band))
        self.table.rows = [row(2, insight="Always check the belts weekly")]
        self.assertEqual(self.get().json()["items"][0]["salience_score"], ctl.salience("Check belts weekly", "Always check the belts weekly", "").score)

    def test_a_null_context_is_scored_as_empty_not_a_crash(self):
        self.table.rows = [row(1, context=None)]
        self.assertEqual(self.get().status_code, 200)

    def test_oldest_first_and_a_stable_order_for_equal_times(self):
        self.table.rows = [row(3, created=datetime(2026, 12, 5)), row(2, created=datetime(2026, 12, 1)), row(1, created=datetime(2026, 12, 1))]
        self.assertEqual([i["signature"][-1] for i in self.get().json()["items"]], ["1", "2", "3"])

    def test_the_list_is_capped_and_the_total_says_how_many_are_held(self):
        self.table.rows = [row(n) for n in range(1, 8)]
        with mock.patch.object(ctl, "HELD_LIMIT", 3):
            body = self.get().json()
        self.assertEqual((body["returned"], body["total"], len(body["items"])), (3, 7, 3))
        self.assertEqual(self.table.calls, [3])

    def test_the_default_cap_is_500_and_is_what_is_asked_of_the_database(self):
        self.table.rows = [row(1)]
        self.get()
        self.assertEqual((ctl.HELD_LIMIT, self.table.calls), (500, [500]))


class FailureTests(HeldCase):
    """A database problem is a 503, never a 404: an empty queue and a broken database must not look the same."""

    def test_the_database_not_configured_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertIn("not configured", response.json()["detail"])

    def test_a_missing_status_column_is_a_503_that_says_so_and_never_a_404(self):
        self.table.fail = ctl.StatusColumnMissing()
        response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertIn("add_executive_memory_status", response.json()["detail"])
        self.assertIn("does not mean nothing is held", response.json()["detail"])

    def test_a_database_error_is_a_503_that_never_repeats_the_error_text(self):
        self.table.fail = RuntimeError("boom postgres://admin:secretpw@db.example.com:5432/app password=hunter2")
        with self.assertLogs("app.api.memory", level="ERROR") as logs:
            response = self.get()
        self.assertEqual(response.status_code, 503)
        for leak in ("secretpw", "hunter2", "postgres://"):
            self.assertNotIn(leak, response.text)
            self.assertNotIn(leak, " ".join(logs.output))
        self.assertIn("RuntimeError", " ".join(logs.output))

    def test_the_real_helper_turns_postgres_42703_into_the_missing_column_error(self):
        class Conn:
            def cursor(self):
                return self

            def execute(self, sql, params=()):
                raise RuntimeError({"C": "42703", "M": 'column "status" does not exist'})

        import contextlib

        @contextlib.contextmanager
        def tx():
            yield Conn()

        with mock.patch.object(db, "transaction", tx):
            with self.assertRaises(ctl.StatusColumnMissing):
                REAL_HELD_SYNC(10)

    def test_any_other_database_error_in_the_real_helper_is_not_mistaken_for_a_missing_column(self):
        class Conn:
            def cursor(self):
                return self

            def execute(self, sql, params=()):
                raise RuntimeError({"C": "57P01", "M": "terminating connection"})

        import contextlib

        @contextlib.contextmanager
        def tx():
            yield Conn()

        with mock.patch.object(db, "transaction", tx):
            with self.assertRaises(RuntimeError):
                REAL_HELD_SYNC(10)


class ReadOnlyTests(HeldCase):
    def test_the_listing_code_runs_select_statements_only(self):
        import inspect

        source = inspect.getsource(ctl._held_sync) + inspect.getsource(ctl.list_held)
        for word in ("INSERT", "UPDATE", "DELETE", "DROP", "TRUNCATE", "ALTER"):
            self.assertNotIn(word, source.upper().replace("UPDATE", "", 0), word)

    def test_it_writes_nothing_to_the_audit_log_and_changes_no_status(self):
        self.table.rows = [row(1)]
        statements = []
        with mock.patch.object(ctl, "_log_sync", side_effect=AssertionError("wrote a log row")), mock.patch.object(ctl, "_set_status_sync", side_effect=AssertionError("changed a status")):
            self.assertEqual(self.get().status_code, 200)
        self.assertEqual(statements, [])
        self.assertEqual(self.table.rows[0]["status"], "probation")

    def test_the_body_holds_the_title_but_never_the_insight_or_the_context(self):
        self.table.rows = [row(1, title="Belt rule", insight="THE-SECRET-INSIGHT-TEXT Always check the belts", context="THE-PRIVATE-CONTEXT-TEXT for the pond")]
        text = self.get().text
        self.assertIn("Belt rule", text)
        self.assertNotIn("THE-SECRET-INSIGHT-TEXT", text)
        self.assertNotIn("THE-PRIVATE-CONTEXT-TEXT", text)

    def test_the_route_is_registered_and_documented_and_the_admin_key_is_already_in_render_yaml(self):
        self.assertIn(URL, app.openapi()["paths"])
        self.assertIn("get", app.openapi()["paths"][URL])
        self.assertIn("INTERNAL_ADMIN_KEY", (BACKEND_DIR.parent / "render.yaml").read_text(encoding="utf-8"))


# ================================================================================================ 3. THE REAL LOCAL DATABASE
NEEDS_DB = "needs the LOCAL prisma dev database with the add_executive_memory_status migration (never Neon)."
HELD_NOTE = {"title": f"{TAG} belts", "insight": "Always check the belts weekly", "context": ""}  # 0.45: held on probation in enforce mode
HELD_NOTE_2 = {"title": f"{TAG} ponds", "insight": "Always check the ponds daily", "context": ""}
GOOD_NOTE = {"title": f"{TAG} DO below 4.0 means no feed increase", "insight": GOOD_RULE, "context": "The CEO set this rule after the pond 3 incident."}


def run(coro):
    import asyncio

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
        for patcher in (*fake_world(self.index, self.openai), mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY, oa.ENV_SWITCH: "on"}), mock.patch("builtins.print")):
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
        # memtest_admin is the actor of the archive made by hand in test_an_archived_memory_is_not_listed (ctl.archive); the ai_* actors write the rest.
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" IN (%s,%s,%s,%s) AND "actorId" IN (%s,%s,%s,%s,%s)', (
            self.first_log_id, "executive_memory", "memory_decision", "memory_status_change", "coo_memory_promotion", "ai_cao", "ai_coo", "ai_cto", "ai_cmo", "memtest_admin"))

    def save(self, mode, role, note):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: mode}):
            run(ctl.handle(role, "save_memory", dict(note), SimpleNamespace(memory_saves=0, memory_searches=0)))

    def held(self):
        return self.client.get(URL, headers=HEADERS)

    def test_with_nothing_held_the_real_endpoint_is_a_404(self):
        self.assertEqual(self.held().status_code, 404)

    def test_in_shadow_mode_nothing_is_ever_held_so_the_answer_stays_404(self):
        self.save("shadow", "cao", HELD_NOTE)  # would be held in enforce; shadow saves it active
        self.assertEqual(_sql('SELECT "status" FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))[0]["status"], "active")
        self.assertEqual(self.held().status_code, 404)

    def test_a_memory_held_by_the_real_enforce_path_is_listed_with_its_real_signature(self):
        self.save("enforce", "cao", HELD_NOTE)
        stored = _sql('SELECT "vectorId","createdAt" FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))[0]
        response = self.held()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["total"], body["returned"]), (1, 1))
        item = body["items"][0]
        self.assertEqual((item["signature"], item["agent_name"], item["title"]), (stored["vectorId"], "cao", HELD_NOTE["title"]))
        self.assertEqual((item["salience_score"], item["salience_band"], item["review_by"]), (0.45, "probation", "coo"))
        self.assertEqual(item["created_at"], stored["createdAt"].isoformat() + "Z")

    def test_an_active_memory_is_not_listed_only_the_held_one(self):
        self.save("enforce", "cao", GOOD_NOTE)  # 1.0: active
        self.save("enforce", "cto", HELD_NOTE)  # held
        body = self.held().json()
        self.assertEqual((body["total"], [i["agent_name"] for i in body["items"]]), (1, ["cto"]))

    def test_the_listed_signature_is_what_the_coos_promote_tool_takes_and_promotion_takes_it_off_the_list(self):
        self.save("enforce", "cao", HELD_NOTE)
        self.save("enforce", "cmo", HELD_NOTE_2)
        items = self.held().json()["items"]
        self.assertEqual(len(items), 2)
        text, ok, _, _ = run(coo_tools.promote_memory(items[0]["signature"]))
        self.assertTrue(ok, text)
        after = self.held().json()
        self.assertEqual((after["total"], [i["signature"] for i in after["items"]]), (1, [items[1]["signature"]]))
        run(coo_tools.promote_memory(items[1]["signature"]))
        self.assertEqual(self.held().status_code, 404)  # the queue is empty again

    def test_an_archived_memory_is_not_listed(self):
        self.save("enforce", "cao", HELD_NOTE)
        signature = self.held().json()["items"][0]["signature"]
        run(ctl.archive(signature, "memtest_admin", "archived by hand", by_vector_id=True))
        self.assertEqual(self.held().status_code, 404)

    def test_the_real_listing_changes_nothing(self):
        self.save("enforce", "cao", HELD_NOTE)
        before = _sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        count = _sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"]
        self.held()
        self.held()
        self.assertEqual(_sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",)), before)
        self.assertEqual(_sql('SELECT COUNT(*) AS n FROM "AdminAuditLog" WHERE "id" > %s', (self.first_log_id,))[0]["n"], count)

    def test_oldest_held_memory_is_listed_first(self):
        self.save("enforce", "cao", HELD_NOTE)
        self.save("enforce", "cmo", HELD_NOTE_2)
        self.assertEqual([i["title"] for i in self.held().json()["items"]], [HELD_NOTE["title"], HELD_NOTE_2["title"]])


if __name__ == "__main__":
    unittest.main()
