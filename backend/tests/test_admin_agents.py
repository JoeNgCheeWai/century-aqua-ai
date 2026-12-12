"""
The kill switch's admin endpoints: POST /api/admin/agents/{agent_name}/kill and /restore (app/api/admin/agents/kill.py).

    cd backend; python -m unittest tests.test_admin_agents

No network, no model and no real database. The database is FakePg from test_llm_executor_governance: an in-memory stand-in for AgentState,
AgentAuditLog and AdminAuditLog that runs the REAL kill_switch.py code through db.transaction(). So these tests prove the endpoints' status
codes, bodies, gating and the AdminAuditLog entries; they cannot prove the SQL text runs on Postgres (that needs the
add_execution_meta_and_agent_kill_state migration applied).
"""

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

from app.agents import registry  # noqa: E402
from app.governance import db, kill_switch  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402
from tests.test_llm_executor import FACTUAL, STRATEGIC, FakeAnthropic, run  # noqa: E402
from tests.test_llm_executor_governance import FakePg  # noqa: E402

KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY, "X-Admin-Id": "admin_42"}


class AdminAgentsTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.pg = FakePg()
        for patcher in (mock.patch.object(db, "transaction", self.pg.transaction), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def kill(self, agent, headers=HEADERS):
        return self.client.post(f"/api/admin/agents/{agent}/kill", headers=headers)

    def restore(self, agent, headers=HEADERS):
        return self.client.post(f"/api/admin/agents/{agent}/restore", headers=headers)


class KillEndpointTests(AdminAgentsTestCase):
    def test_a_valid_agent_and_key_is_200_killed_with_the_timestamp(self):
        response = self.kill("cao")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["status"], body["agent"]), ("killed", "cao"))
        self.assertTrue(body["killedAt"].endswith("Z"))
        self.assertEqual(set(body), {"status", "agent", "killedAt"})

    def test_the_agent_is_really_killed_in_the_state_table_by_the_caller(self):
        self.kill("cao")
        row = self.pg.state["cao"]
        self.assertIsNotNone(row["killedAt"])
        self.assertEqual(row["killedBy"], "admin_42")  # killed_by comes from X-Admin-Id

    def test_an_unknown_agent_is_a_404_and_changes_nothing(self):
        response = self.kill("ghost")
        self.assertEqual(response.status_code, 404)
        self.assertEqual((self.pg.state, self.pg.admin_log), ({}, []))

    def test_an_already_killed_agent_is_a_409_already_killed_and_keeps_the_first_kill(self):
        first = self.kill("cao", {**HEADERS, "X-Admin-Id": "admin_1"}).json()
        response = self.kill("cao", {**HEADERS, "X-Admin-Id": "admin_2"})
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertEqual((body["status"], body["agent"]), ("alreadyKilled", "cao"))
        self.assertEqual((body["killedBy"], body["killedAt"]), ("admin_1", first["killedAt"]))  # the first who and when survive
        self.assertEqual(self.pg.state["cao"]["killedBy"], "admin_1")

    def test_without_the_admin_key_it_is_a_401_and_changes_nothing(self):
        self.assertEqual(self.kill("cao", {"X-Admin-Id": "admin_42"}).status_code, 401)
        self.assertEqual(self.kill("cao", {**HEADERS, "X-Internal-Admin-Key": "wrong"}).status_code, 401)
        self.assertEqual((self.pg.state, self.pg.admin_log), ({}, []))

    def test_the_key_is_checked_before_the_agent_name_so_an_outsider_learns_nothing(self):
        self.assertEqual(self.kill("ghost", {"X-Admin-Id": "a"}).status_code, 401)  # not 404

    def test_no_key_configured_on_the_server_is_a_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.kill("cao").status_code, 503)
        self.assertEqual(self.pg.state, {})

    def test_no_other_internal_key_opens_it(self):
        env = {"INTERNAL_CAO_KEY": "cao-key-aaaa", "INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_ORCHESTRATION_KEY": "orc-key-aaaa"}
        with mock.patch.dict(os.environ, env):
            for header, value in (("X-Internal-CAO-Key", "cao-key-aaaa"), ("X-Internal-COO-Key", "coo-key-aaaa"),
                                  ("X-Internal-Orchestration-Key", "orc-key-aaaa"), ("X-Internal-Admin-Key", "cao-key-aaaa")):
                self.assertEqual(self.kill("cao", {header: value, "X-Admin-Id": "a"}).status_code, 401, header)
        self.assertEqual(self.pg.state, {})

    def test_the_admin_key_does_not_open_the_old_reset_endpoint(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": "cao-key-aaaa"}):
            response = self.client.post("/api/admin/agents/cao/reset", headers=HEADERS)
        self.assertEqual(response.status_code, 401)

    def test_a_kill_must_say_who_did_it(self):
        self.assertEqual(self.kill("cao", {"X-Internal-Admin-Key": KEY}).status_code, 400)
        self.assertEqual(self.kill("cao", {**HEADERS, "X-Admin-Id": "bad id!"}).status_code, 400)
        self.assertEqual(self.pg.state, {})

    def test_every_registered_agent_can_be_killed_including_the_public_one(self):
        for agent in ("cao", "coo", "cto", "cmo", "cso", "cos", "dr_aqua"):
            self.assertEqual(self.kill(agent).status_code, 200, agent)
            self.assertTrue(registry.is_known(agent))

    def test_a_name_that_only_looks_like_an_agent_is_a_404(self):
        for name in ("CAO", "cao%20", "dr-aqua", "..", "a" * 80):
            self.assertEqual(self.kill(name).status_code, 404, name)

    def test_the_database_not_being_configured_is_a_503_and_nothing_changes(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.kill("cao").status_code, 503)
        self.assertEqual(self.pg.state, {})

    def test_a_database_failure_is_a_503_that_leaks_nothing_and_is_rolled_back(self):
        with mock.patch.object(db, "json_param", side_effect=RuntimeError("boom password=hunter2")):  # fails after the state was updated
            response = self.kill("cao")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("hunter2", response.text)
        self.assertIsNone(self.pg.state.get("cao", {}).get("killedAt"))  # rolled back

    def test_the_wiring_is_registered_and_documented(self):
        paths = app.openapi()["paths"]
        self.assertIn("/api/admin/agents/{agent_name}/kill", paths)
        self.assertIn("/api/admin/agents/{agent_name}/restore", paths)
        for path in ("render.yaml", "backend/.env.example"):
            self.assertIn("INTERNAL_ADMIN_KEY", (REPO_DIR / path).read_text(encoding="utf-8"))


class RestoreEndpointTests(AdminAgentsTestCase):
    def test_a_killed_agent_is_restored_with_200(self):
        self.kill("cao")
        response = self.restore("cao")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"status": "restored", "agent": "cao"})
        self.assertEqual((self.pg.state["cao"]["killedAt"], self.pg.state["cao"]["killedBy"]), (None, None))

    def test_an_agent_that_is_not_killed_is_a_409_not_killed(self):
        response = self.restore("cao")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"status": "notKilled", "agent": "cao"})
        self.assertEqual(self.pg.admin_log, [])  # nothing changed, so nothing is logged

    def test_restoring_twice_is_a_200_then_a_409(self):
        self.kill("cao")
        self.assertEqual(self.restore("cao").status_code, 200)
        self.assertEqual(self.restore("cao").status_code, 409)

    def test_an_unknown_agent_is_a_404(self):
        self.assertEqual(self.restore("ghost").status_code, 404)
        self.assertEqual(self.pg.admin_log, [])

    def test_without_the_admin_key_it_is_a_401_and_restores_nothing(self):
        self.kill("cao")
        self.assertEqual(self.restore("cao", {"X-Admin-Id": "a"}).status_code, 401)
        self.assertEqual(self.restore("cao", {**HEADERS, "X-Internal-Admin-Key": "wrong"}).status_code, 401)
        self.assertIsNotNone(self.pg.state["cao"]["killedAt"])  # still killed

    def test_no_key_configured_on_the_server_is_a_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.restore("cao").status_code, 503)

    def test_a_restore_must_say_who_did_it(self):
        self.kill("cao")
        self.assertEqual(self.restore("cao", {"X-Internal-Admin-Key": KEY}).status_code, 400)
        self.assertIsNotNone(self.pg.state["cao"]["killedAt"])

    def test_the_database_not_being_configured_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.restore("cao").status_code, 503)

    def test_only_the_named_agent_is_restored(self):
        self.kill("cao")
        self.kill("cmo")
        self.restore("cao")
        self.assertIsNone(self.pg.state["cao"]["killedAt"])
        self.assertIsNotNone(self.pg.state["cmo"]["killedAt"])


class AdminAuditLogTests(AdminAgentsTestCase):
    def test_a_kill_creates_an_admin_audit_log_entry(self):
        self.kill("cto", {**HEADERS, "X-Admin-Id": "admin_9"})
        (entry,) = self.pg.admin_log
        self.assertEqual((entry["action"], entry["actorId"], entry["targetId"]), ("agent_kill", "admin_9", "cto"))
        self.assertIn("killedAt", entry["details"])

    def test_a_restore_creates_an_admin_audit_log_entry(self):
        self.kill("cto", {**HEADERS, "X-Admin-Id": "admin_1"})
        self.restore("cto", {**HEADERS, "X-Admin-Id": "admin_9"})
        kill_entry, restore_entry = self.pg.admin_log
        self.assertEqual((restore_entry["action"], restore_entry["actorId"], restore_entry["targetId"]), ("agent_restore", "admin_9", "cto"))
        self.assertEqual(restore_entry["details"], {"killedBy": "admin_1"})  # who had killed it is kept in the record
        self.assertEqual(kill_entry["actorId"], "admin_1")

    def test_a_refused_second_kill_adds_no_second_entry(self):
        self.kill("cao")
        self.kill("cao")
        self.assertEqual([e["action"] for e in self.pg.admin_log], ["agent_kill"])

    def test_failed_and_unauthorised_calls_leave_no_entry(self):
        self.kill("ghost")
        self.kill("cao", {"X-Admin-Id": "a"})
        self.restore("cao")  # not killed
        self.assertEqual(self.pg.admin_log, [])

    def test_the_log_entry_and_the_state_change_are_one_transaction(self):
        with mock.patch.object(db, "json_param", side_effect=RuntimeError("boom")):  # the log line fails AFTER the state was updated
            self.assertEqual(self.kill("cao").status_code, 503)
        self.assertEqual((self.pg.state.get("cao", {}).get("killedAt"), self.pg.admin_log), (None, []))  # neither happened


class EndpointsDriveTheExecutorTests(AdminAgentsTestCase):
    """The governance loop end to end: an admin kills an agent over HTTP and the executor stops running it; a restore brings it back."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lx, "AsyncAnthropic", side_effect=AssertionError("the real Anthropic client was built"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def execute(self, query, tier, fake):
        orch = oa.OrchestratorV1()
        plan = orch.plan_orchestration(query, tier)
        return run(lx.execute_plan(plan, query, client=fake, cost_tracker=orch.cost_tracker))

    def test_killing_over_http_blocks_the_agent_and_restoring_over_http_runs_it_again(self):
        self.assertEqual(self.execute(STRATEGIC, "consultation", FakeAnthropic())["status"], "completed")
        self.assertEqual(self.kill("cmo").status_code, 200)
        fake = FakeAnthropic()
        blocked = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual((blocked["status"], blocked["blocked_by_kill_switch"], fake.calls_for("cmo")), ("partial", ["cmo"], []))
        self.assertEqual(self.restore("cmo").status_code, 200)
        fake = FakeAnthropic()
        self.assertEqual(self.execute(STRATEGIC, "consultation", fake)["status"], "completed")
        self.assertEqual(len(fake.calls_for("cmo")), 1)

    def test_killing_the_only_agent_of_a_plan_fails_it_with_zero_cost(self):
        self.kill("dr_aqua")
        result = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual((result["status"], result["total_cost_usd"]), ("failed", 0.0))

    def test_the_endpoint_and_the_executor_read_the_same_state(self):
        self.kill("coo")
        self.assertEqual(set(run(kill_switch.killed_agents(["cao", "coo"]))), {"coo"})


if __name__ == "__main__":
    unittest.main()
