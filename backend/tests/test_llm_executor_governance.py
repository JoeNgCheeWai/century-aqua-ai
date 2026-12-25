"""
Governance of the Orchestrator's LLM executor: AUDIT (one AgentAuditLog row per agent, facts in executionMeta) and the KILL SWITCH
(AgentState.killedAt / killedBy, checked before any API call).

    cd backend; python -m unittest tests.test_llm_executor_governance

No network and no real model: the Anthropic API is the scripted FakeAnthropic from test_llm_executor. No real database either: FakePg is an
in-memory stand-in for AgentState, AgentAuditLog and AdminAuditLog that runs the REAL audit.py and kill_switch.py code through
db.transaction() (it answers each SQL statement by what it does). So these tests prove the logic, the field values and the error handling.
They cannot prove that the SQL text runs on Postgres: that needs the add_execution_meta_and_agent_kill_state migration applied to a database.
"""

import asyncio
import contextlib
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import audit, db, kill_switch  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402
from tests.test_llm_executor import (  # noqa: E402
    ANALYTICAL, CODE_EDIT, FACTUAL, STRATEGIC, VALID_CTO_JSON, FakeAnthropic, reply, run,
)


class FakeConn:
    """One connection inside FakePg.transaction(): answers the statements audit.py and kill_switch.py issue, matched by their SQL."""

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
        if sql == audit._INSERT_EXECUTION:
            if pg.fail_audit:
                raise RuntimeError("audit insert failed: password=hunter2")
            agent, user, query, response, score, _src, _chain, meta, human, at = params
            pg.audit_rows.append({"id": len(pg.audit_rows) + 1, "agentId": agent, "userId": user, "query": query, "response": response,
                                  "constitutionalScore": score, "executionMeta": json.loads(meta), "humanAction": human, "timestamp": at})
            return self._answer(["id"], [(len(pg.audit_rows),)])
        if sql.startswith('INSERT INTO "AgentState"'):
            pg.state.setdefault(params[0], {"killedAt": None, "killedBy": None})
            return self._answer(["x"], [])
        if sql.startswith('UPDATE "AgentState" SET "killedAt" = %s'):
            at, by, _upd, agent = params
            row = pg.state.get(agent)
            if row is None or row["killedAt"] is not None:
                return self._answer(["killedAt", "killedBy"], [])
            row.update(killedAt=at, killedBy=by)
            return self._answer(["killedAt", "killedBy"], [(at, by)])
        if sql.startswith('SELECT "killedAt","killedBy" FROM "AgentState"'):
            row = pg.state[params[0]]
            return self._answer(["killedAt", "killedBy"], [(row["killedAt"], row["killedBy"])])
        if sql.startswith('UPDATE "AgentState" SET "killedAt" = NULL'):
            _upd, agent = params
            row = pg.state.get(agent)
            if row is None or row["killedAt"] is None:
                return self._answer(["killedBy"], [])
            by, row["killedAt"], row["killedBy"] = row["killedBy"], None, None
            return self._answer(["killedBy"], [(by,)])
        if sql.startswith('INSERT INTO "AdminAuditLog"'):
            pg.admin_log.append({"actorId": params[0], "targetId": params[1], "details": json.loads(params[2]),
                                 "action": "agent_kill" if "agent_kill" in sql else "agent_restore"})
            return self._answer(["x"], [])
        if sql.startswith('SELECT "agentId","killedAt","killedBy" FROM "AgentState"'):
            if pg.fail_kill_read:
                raise pg.fail_kill_read
            asked = set(params)
            rows = [(a, r["killedAt"], r["killedBy"]) for a, r in pg.state.items() if a in asked and r["killedAt"] is not None]
            return self._answer(["agentId", "killedAt", "killedBy"], rows)
        raise AssertionError(f"FakePg got a statement it does not know: {sql[:70]}")


class FakePg:
    def __init__(self):
        self.state, self.audit_rows, self.admin_log, self.statements = {}, [], [], []
        self.fail_audit, self.fail_kill_read, self.commits, self.rollbacks = False, None, 0, 0

    @contextlib.contextmanager
    def transaction(self, *args, **kwargs):
        snapshot = copy.deepcopy((self.state, self.audit_rows, self.admin_log))
        try:
            yield FakeConn(self)
        except BaseException:
            self.state, self.audit_rows, self.admin_log = snapshot  # ROLLBACK
            self.rollbacks += 1
            raise
        self.commits += 1

    def rows_for(self, agent):
        return [r for r in self.audit_rows if r["agentId"] == agent]

    def meta(self, agent):
        (row,) = self.rows_for(agent)
        return row["executionMeta"]


class GovernanceTestCase(unittest.TestCase):
    """The real executor with the real audit.py and kill_switch.py, on FakePg. The Anthropic client is the scripted FakeAnthropic."""

    def setUp(self):
        patcher = mock.patch.object(lx, "AsyncAnthropic", side_effect=AssertionError("the real Anthropic client was built"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pg = FakePg()
        for patcher in (mock.patch.object(db, "transaction", self.pg.transaction), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def kill(self, agent, by="admin_1"):
        return run(kill_switch.kill_agent(agent, by))

    def execute(self, query, tier, fake, user_id="user_7", **constraint_edits):
        orch = oa.OrchestratorV1()
        plan = orch.plan_orchestration(query, tier)
        plan["execution_plan"]["constraints"].update(constraint_edits)
        result = run(lx.execute_plan(plan, query, client=fake, cost_tracker=orch.cost_tracker, user_id=user_id))
        return result, plan, orch


class KillAgentTests(GovernanceTestCase):
    def test_kill_agent_sets_killed_at_and_killed_by(self):
        result = self.kill("cao", "admin_42")
        row = self.pg.state["cao"]
        self.assertIsNotNone(row["killedAt"])
        self.assertEqual(row["killedBy"], "admin_42")
        self.assertEqual((result["agentId"], result["killedBy"], result["alreadyKilled"]), ("cao", "admin_42", False))
        self.assertTrue(result["killedAt"].endswith("Z"))

    def test_only_the_named_agent_is_killed(self):
        self.kill("cao")
        self.assertNotIn("cmo", self.pg.state)
        self.assertIsNone(self.pg.state.get("coo", {}).get("killedAt"))

    def test_the_kill_is_written_to_the_admin_audit_log_with_who(self):
        self.kill("cto", "admin_9")
        (entry,) = self.pg.admin_log
        self.assertEqual((entry["action"], entry["actorId"], entry["targetId"]), ("agent_kill", "admin_9", "cto"))

    def test_a_second_kill_keeps_the_first_who_and_when_and_says_so(self):
        first = self.kill("cao", "admin_1")
        second = self.kill("cao", "admin_2")
        self.assertTrue(second["alreadyKilled"])
        self.assertEqual((second["killedBy"], second["killedAt"]), ("admin_1", first["killedAt"]))
        self.assertEqual(self.pg.state["cao"]["killedBy"], "admin_1")
        self.assertEqual(len(self.pg.admin_log), 1)  # only the real change is logged

    def test_kill_agent_needs_a_known_agent_and_a_who_and_a_database(self):
        for bad in ("ghost", "", None, 5):
            with self.assertRaises(kill_switch.UnknownAgentError):
                self.kill(bad)
        for who in ("", "   ", None):
            with self.assertRaises(ValueError):
                self.kill("cao", who)
        with mock.patch.object(db, "is_configured", return_value=False):
            with self.assertRaises(db.GovernanceDBError):
                self.kill("cao")
        self.assertEqual((self.pg.state, self.pg.admin_log), ({}, []))  # nothing changed in any of those cases

    def test_a_kill_that_fails_is_rolled_back_and_leaks_nothing(self):
        with mock.patch.object(db, "json_param", side_effect=RuntimeError("boom password=hunter2")):  # fails AFTER the state was updated
            with self.assertRaises(db.GovernanceDBError) as ctx:
                self.kill("cao")
        self.assertNotIn("hunter2", str(ctx.exception))
        self.assertIsNone(self.pg.state.get("cao", {}).get("killedAt"))
        self.assertEqual(self.pg.rollbacks, 1)

    def test_the_public_agent_can_be_killed_too(self):
        self.assertEqual(self.kill("dr_aqua")["agentId"], "dr_aqua")


class RestoreAgentTests(GovernanceTestCase):
    def test_restore_agent_clears_killed_at_and_killed_by(self):
        self.kill("cao")
        result = run(kill_switch.restore_agent("cao", "admin_3"))
        self.assertTrue(result["restored"])
        self.assertEqual((self.pg.state["cao"]["killedAt"], self.pg.state["cao"]["killedBy"]), (None, None))

    def test_restore_is_logged_with_who_restored_and_who_had_killed(self):
        self.kill("cao", "admin_1")
        run(kill_switch.restore_agent("cao", "admin_3"))
        entry = self.pg.admin_log[-1]
        self.assertEqual((entry["action"], entry["actorId"], entry["details"]), ("agent_restore", "admin_3", {"killedBy": "admin_1"}))

    def test_restoring_an_agent_that_was_not_killed_changes_nothing(self):
        result = run(kill_switch.restore_agent("cao", "admin_3"))
        self.assertFalse(result["restored"])
        self.assertEqual(self.pg.admin_log, [])

    def test_restore_needs_a_known_agent_and_a_database(self):
        with self.assertRaises(kill_switch.UnknownAgentError):
            run(kill_switch.restore_agent("ghost", "a"))
        with mock.patch.object(db, "is_configured", return_value=False):
            with self.assertRaises(db.GovernanceDBError):
                run(kill_switch.restore_agent("cao", "a"))

    def test_an_agent_can_be_killed_again_after_a_restore_with_a_new_who(self):
        self.kill("cao", "admin_1")
        run(kill_switch.restore_agent("cao", "admin_2"))
        self.kill("cao", "admin_5")
        self.assertEqual(self.pg.state["cao"]["killedBy"], "admin_5")


class KilledAgentsReadTests(GovernanceTestCase):
    def test_it_lists_only_the_killed_agents_among_those_asked_about(self):
        self.kill("cao")
        self.kill("coo")
        found = run(kill_switch.killed_agents(["cao", "cmo", "coo"]))
        self.assertEqual(set(found), {"cao", "coo"})
        self.assertEqual(found["cao"]["killed_by"], "admin_1")

    def test_it_is_empty_when_nothing_is_killed_or_nothing_is_asked(self):
        self.assertEqual(run(kill_switch.killed_agents(["cao"])), {})
        self.assertEqual(run(kill_switch.killed_agents([])), {})

    def test_it_is_empty_when_the_database_is_not_configured(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(run(kill_switch.killed_agents(["cao"])), {})

    def test_a_missing_column_means_nobody_can_be_killed_yet(self):
        self.pg.fail_kill_read = RuntimeError({"C": "42703", "M": 'column "killedAt" does not exist'})
        self.assertEqual(run(kill_switch.killed_agents(["cao"])), {})

    def test_any_other_read_problem_is_raised_so_the_caller_can_fail_closed(self):
        self.pg.fail_kill_read = RuntimeError("connection reset")
        with self.assertRaises(kill_switch.KillSwitchUnavailable):
            run(kill_switch.killed_agents(["cao"]))


class ExecutorKillSwitchTests(GovernanceTestCase):
    def test_a_killed_agent_is_skipped_and_marked_blocked_by_kill_switch(self):
        self.kill("cmo")
        fake = FakeAnthropic()
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)  # cao, cmo, coo
        by_name = {a["name"]: a for a in result["agents"]}
        self.assertEqual(by_name["cmo"]["status"], "blocked_by_kill_switch")
        self.assertEqual(by_name["cmo"]["response"], "Agent blocked by the kill switch")
        self.assertEqual((by_name["cao"]["status"], by_name["coo"]["status"]), ("completed", "completed"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["blocked_by_kill_switch"], ["cmo"])

    def test_a_blocked_agent_makes_no_api_call_and_costs_nothing(self):
        self.kill("cmo")
        fake = FakeAnthropic()
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(fake.calls_for("cmo"), [])
        cmo = next(a for a in result["agents"] if a["name"] == "cmo")
        self.assertEqual((cmo["input_tokens"], cmo["output_tokens"], cmo["cost_usd"], cmo["attempts"]), (0, 0, 0.0, []))
        self.assertEqual(result["total_cost_usd"], 0.025)  # cao 0.01 + coo 0.005 + cto 0.01; the killed CMO costs nothing

    def test_the_other_agents_still_run_normally(self):
        self.kill("cao")
        fake = FakeAnthropic()
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual({c["agent"] for c in fake.calls}, {"cmo", "coo", "cto"})
        self.assertEqual(result["response"], "## CAO Analysis\nAgent blocked by the kill switch\n\n## CMO Analysis\nok\n\n## COO Analysis\nok\n\n## CTO Analysis\nok")

    def test_the_kill_switch_is_checked_before_any_api_call(self):
        order = []
        real = kill_switch.killed_agents

        async def spy(agents):
            order.append("kill check")
            return await real(agents)

        fake = FakeAnthropic()
        original = fake._create

        async def recording(**params):
            order.append("api call")
            return await original(**params)

        fake.messages = mock.Mock(create=recording)
        with mock.patch.object(kill_switch, "killed_agents", spy):
            self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(order[0], "kill check")
        self.assertEqual(order.count("kill check"), 1)  # asked once for the whole plan
        self.assertEqual(order.count("api call"), 4)

    def test_the_cost_tracker_counts_only_what_ran(self):
        self.kill("cmo")
        _, _, orch = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.025)

    def test_an_agent_the_plan_never_listed_does_not_matter(self):
        self.kill("dr_aqua")  # the plan below (cao, cmo, coo, cto) does not list Dr. Aqua
        result, _, _ = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(result["status"], "completed")


class AllAgentsBlockedTests(GovernanceTestCase):
    def test_all_agents_killed_returns_failed_with_zero_cost_and_zero_api_calls(self):
        for agent in ("cao", "cmo", "coo", "cto"):
            self.kill(agent)
        fake = FakeAnthropic()
        result, _, orch = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(fake.calls, [])
        self.assertEqual((result["total_input_tokens"], result["total_output_tokens"], result["total_cost_usd"]), (0, 0, 0.0))
        self.assertEqual(result["api_calls"], 0)
        self.assertEqual({a["status"] for a in result["agents"]}, {"blocked_by_kill_switch"})
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.0)  # the actual (zero) replaces the estimate

    def test_the_single_agent_of_a_plan_being_killed_fails_the_whole_run(self):
        self.kill("dr_aqua")
        fake = FakeAnthropic()
        result, _, _ = self.execute(FACTUAL, "free", fake)
        self.assertEqual((result["status"], result["total_cost_usd"], fake.calls), ("failed", 0.0, []))

    def test_the_cost_tracker_record_says_failed(self):
        self.kill("dr_aqua")
        _, _, orch = self.execute(FACTUAL, "free", FakeAnthropic())
        record = orch.cost_tracker.orchestrations[0]
        self.assertEqual((record.status, record.actual_cost_usd, record.actual_input_tokens), ("failed", 0.0, 0))

    def test_the_endpoint_answers_502_with_the_result_when_everything_is_blocked(self):
        from fastapi.testclient import TestClient
        from app.main import app
        self.kill("dr_aqua")
        env = {"INTERNAL_ORCHESTRATION_KEY": "orch-key-aaaa", "ANTHROPIC_API_KEY": "test-key-not-real"}
        with mock.patch.dict("os.environ", env), mock.patch.object(lx, "_client", FakeAnthropic()):
            response = TestClient(app).post("/api/orchestrate/execute", json={"query": FACTUAL, "user_tier": "free"},
                                            headers={"X-Internal-Orchestration-Key": "orch-key-aaaa"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual((response.json()["status"], response.json()["total_cost_usd"]), ("failed", 0.0))


class RestoredAgentTests(GovernanceTestCase):
    def test_a_restored_agent_can_execute_again(self):
        self.kill("cmo")
        first, _, _ = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(next(a for a in first["agents"] if a["name"] == "cmo")["status"], "blocked_by_kill_switch")
        run(kill_switch.restore_agent("cmo", "admin_2"))
        fake = FakeAnthropic()
        second, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(len(fake.calls_for("cmo")), 1)
        self.assertEqual(next(a for a in second["agents"] if a["name"] == "cmo")["response"], "ok")

    def test_restoring_one_agent_leaves_the_others_blocked(self):
        self.kill("cao")
        self.kill("cmo")
        run(kill_switch.restore_agent("cao", "admin_2"))
        result, _, _ = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(result["blocked_by_kill_switch"], ["cmo"])


class KillSwitchFailsClosedTests(GovernanceTestCase):
    def test_if_the_kill_state_cannot_be_read_every_agent_is_blocked_and_nothing_runs(self):
        self.pg.fail_kill_read = RuntimeError("connection reset by peer")
        fake = FakeAnthropic()
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual((result["status"], fake.calls, result["total_cost_usd"]), ("failed", [], 0.0))
        self.assertEqual({a["error"] for a in result["agents"]}, {"kill_switch_unreadable"})

    def test_a_kill_check_that_hangs_is_treated_as_on(self):
        async def hang(agents):
            await asyncio.sleep(60)

        fake = FakeAnthropic()
        with mock.patch.object(kill_switch, "killed_agents", hang), mock.patch.object(lx, "KILL_SWITCH_TIMEOUT_SECONDS", 0.05):
            result, _, _ = self.execute(FACTUAL, "free", fake)
        self.assertEqual((result["status"], fake.calls), ("failed", []))

    def test_without_a_database_nothing_can_be_killed_so_execution_runs(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["status"], "completed")

    def test_before_the_migration_runs_the_missing_column_does_not_block_anything(self):
        self.pg.fail_kill_read = RuntimeError({"C": "42703", "M": 'column "killedAt" does not exist'})
        result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["status"], "completed")


META_KEYS = {"orchestration_id", "status", "input_tokens", "output_tokens", "thinking_tokens", "cost_usd", "attempts", "error", "user_tier",
             "query_preview", "model", "attempt_log", "cache_creation_input_tokens", "cache_read_input_tokens", "cache_hit"}


class AuditEntryTests(GovernanceTestCase):
    def test_every_agent_call_creates_one_audit_row_with_the_specified_fields(self):
        fake = FakeAnthropic({"cao": [reply("cao says", tokens_in=1000, tokens_out=700)], "cmo": [reply(tokens_in=900, tokens_out=500)],
                              "coo": [reply(tokens_in=800, tokens_out=300)]})
        result, plan, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(sorted(r["agentId"] for r in self.pg.audit_rows), ["cao", "cmo", "coo", "cto"])
        meta = self.pg.meta("cao")
        self.assertEqual(set(meta), META_KEYS)
        self.assertEqual(meta["orchestration_id"], plan["orchestration_id"])
        self.assertEqual(meta["status"], "success")
        self.assertEqual((meta["input_tokens"], meta["output_tokens"]), (1000, 700))
        self.assertEqual((meta["cost_usd"], meta["attempts"], meta["error"]), (0.01, 1, None))
        self.assertEqual(meta["user_tier"], "consultation")
        self.assertEqual(meta["query_preview"], STRATEGIC[:50])
        self.assertEqual(len(meta["query_preview"]), 50)
        self.assertEqual(meta["model"], lx.tier_model("sonnet"))

    def test_the_audit_row_itself_carries_who_what_when_and_the_answer(self):
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": [reply("the answer")]}), user_id="farmer_3")
        (row,) = self.pg.audit_rows
        self.assertEqual((row["agentId"], row["userId"], row["query"], row["response"]), ("dr_aqua", "farmer_3", FACTUAL, "the answer"))
        self.assertEqual(row["humanAction"], "Pending")
        self.assertIsNotNone(row["timestamp"])  # the timestamp

    def test_the_user_id_defaults_to_unknown(self):
        self.execute(FACTUAL, "free", FakeAnthropic(), user_id=None)
        self.assertEqual(self.pg.audit_rows[0]["userId"], "unknown")

    def test_the_query_preview_is_the_first_50_characters_only(self):
        long_query = "What is the optimal salinity for marine tilapia? " + "x" * 200
        self.execute(long_query, "free", FakeAnthropic())
        self.assertEqual(self.pg.meta("dr_aqua")["query_preview"], long_query[:50])

    def test_the_audit_row_is_written_in_the_agents_own_name_and_not_as_a_violation(self):
        self.execute(FACTUAL, "free", FakeAnthropic(), user_id="u")
        self.assertEqual(self.pg.rows_for("dr_aqua")[0]["agentId"], "dr_aqua")
        self.assertFalse(any('"AgentState"' in s and "constitutionalViolations" in s for s in self.pg.statements))  # no buffer or counter touched

    def test_a_failed_agent_is_audited_as_failed_with_its_error_and_its_spend(self):
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens", tokens_in=10, tokens_out=7)] * 3})
        self.execute(STRATEGIC, "consultation", fake)
        meta = self.pg.meta("cmo")
        self.assertEqual((meta["status"], meta["error"], meta["attempts"]), ("failed", "max_tokens", 3))
        self.assertEqual((meta["input_tokens"], meta["output_tokens"], meta["cost_usd"]), (30, 21, 0.03))
        self.assertEqual(self.pg.rows_for("cmo")[0]["constitutionalScore"], 0)  # nothing was produced to score

    def test_an_api_error_is_audited_with_a_short_code_and_never_the_provider_text(self):
        fake = FakeAnthropic({"cao": [RuntimeError("boom: sk-ant-secret-123")]})
        self.execute(STRATEGIC, "consultation", fake)
        meta = self.pg.meta("cao")
        self.assertEqual((meta["status"], meta["error"], meta["attempts"], meta["cost_usd"]), ("failed", "api_error:RuntimeError", 0, 0.0))
        self.assertNotIn("sk-ant-secret-123", json.dumps(self.pg.audit_rows, default=str))

    def test_a_blocked_agent_is_audited_as_blocked_by_kill_switch(self):
        self.kill("cmo")
        self.execute(STRATEGIC, "consultation", FakeAnthropic())
        meta = self.pg.meta("cmo")
        self.assertEqual((meta["status"], meta["attempts"], meta["cost_usd"], meta["error"]), ("blocked_by_kill_switch", 0, 0.0, "blocked_by_kill_switch"))
        self.assertEqual(len(self.pg.audit_rows), 4)  # blocked agents are audited too

    def test_a_run_with_no_agent_to_run_writes_no_audit_rows(self):
        self.execute(STRATEGIC, "free", FakeAnthropic())  # refused
        self.assertEqual(self.pg.audit_rows, [])

    def test_an_audit_row_is_written_even_when_the_audit_is_the_only_thing_that_ran(self):
        self.kill("dr_aqua")
        self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(len(self.pg.audit_rows), 1)


class AuditRetryTests(GovernanceTestCase):
    def test_a_retried_then_successful_agent_records_every_api_call_in_attempts(self):
        fake = FakeAnthropic({"cto": [reply("cut", stop="max_tokens", tokens_in=500, tokens_out=800),
                                      reply("{oops", tokens_in=510, tokens_out=400), reply(VALID_CTO_JSON, tokens_in=520, tokens_out=300)]})
        self.execute(CODE_EDIT, "internal", fake)
        meta = self.pg.meta("cto")
        self.assertEqual((meta["status"], meta["attempts"]), ("success", 3))
        self.assertEqual((meta["input_tokens"], meta["output_tokens"]), (1530, 1500))  # all three calls are billed and counted
        self.assertEqual(meta["cost_usd"], 0.03)
        self.assertIsNone(meta["error"])  # it ended well, so there is no error

    def test_the_attempt_log_shows_each_retry_its_token_cap_and_why_it_was_retried(self):
        fake = FakeAnthropic({"cto": [reply("cut", stop="max_tokens"), reply("{oops"), reply(VALID_CTO_JSON)]})
        self.execute(CODE_EDIT, "internal", fake)
        log = self.pg.meta("cto")["attempt_log"]
        self.assertEqual([a["attempt"] for a in log], [1, 2, 3])
        self.assertEqual([a["max_tokens"] for a in log], [800, 640, 512])  # each retry takes 20% off
        self.assertEqual([a["problem"] for a in log], ["max_tokens", "invalid_json", None])
        self.assertEqual([a["stop_reason"] for a in log], ["max_tokens", "end_turn", "end_turn"])

    def test_one_retry_is_enough_to_show_attempts_of_2(self):
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": [reply("x", stop="max_tokens"), reply("fine")]}))
        self.assertEqual(self.pg.meta("dr_aqua")["attempts"], 2)

    def test_an_agent_that_never_needed_a_retry_shows_attempts_of_1(self):
        self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(self.pg.meta("dr_aqua")["attempts"], 1)

    def test_exhausted_retries_are_audited_as_failed_with_the_last_problem(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens")] * 5})
        self.execute(CODE_EDIT, "internal", fake)
        meta = self.pg.meta("cto")
        self.assertEqual((meta["status"], meta["attempts"], meta["error"]), ("failed", 3, "max_tokens"))
        self.assertEqual(len(meta["attempt_log"]), 3)

    def test_the_retry_count_follows_the_plans_max_retries(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens")] * 10})
        self.execute(CODE_EDIT, "internal", fake, max_retries=4)
        self.assertEqual(self.pg.meta("cto")["attempts"], 5)


class ExecutionMetaForRunKindsTests(GovernanceTestCase):
    """executionMeta for a successful, a failed and a partial orchestration (what Mission Control would read back)."""

    def statuses(self):
        return {r["agentId"]: r["executionMeta"]["status"] for r in self.pg.audit_rows}

    def test_a_successful_orchestration(self):
        result, plan, _ = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.statuses(), {"cao": "success", "cmo": "success", "coo": "success", "cto": "success"})
        self.assertEqual({r["executionMeta"]["orchestration_id"] for r in self.pg.audit_rows}, {plan["orchestration_id"]})
        total = round(sum(r["executionMeta"]["cost_usd"] for r in self.pg.audit_rows), 4)
        self.assertEqual(total, result["total_cost_usd"])  # the per-agent rows add up to the orchestration's cost

    def test_a_failed_orchestration(self):
        fake = FakeAnthropic({a: [reply("x", stop="max_tokens")] * 3 for a in ("cao", "cmo", "coo", "cto")})
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.statuses(), {"cao": "failed", "cmo": "failed", "coo": "failed", "cto": "failed"})

    def test_a_partial_orchestration(self):
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens")] * 3})
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.statuses(), {"cao": "success", "cmo": "failed", "coo": "success", "cto": "success"})

    def test_a_partial_orchestration_with_a_blocked_agent(self):
        self.kill("coo")
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens")] * 3})
        result, _, _ = self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.statuses(), {"cao": "success", "cmo": "failed", "coo": "blocked_by_kill_switch", "cto": "success"})

    def test_the_execution_meta_is_valid_json_with_plain_types(self):
        self.execute(CODE_EDIT, "internal", FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]}))
        meta = self.pg.meta("cto")
        self.assertEqual(json.loads(json.dumps(meta)), meta)
        for key in ("input_tokens", "output_tokens", "attempts"):
            self.assertIsInstance(meta[key], int)
        self.assertIsInstance(meta["cost_usd"], float)

    def test_execution_meta_refuses_an_unknown_status_and_clips_long_values(self):
        with self.assertRaises(ValueError):
            audit.execution_meta(orchestration_id="o", status="weird", input_tokens=0, output_tokens=0, cost_usd=0, attempts=0, error=None,
                                 user_tier="free", query_preview="q")
        meta = audit.execution_meta(orchestration_id="o", status="failed", input_tokens=1, output_tokens=2, cost_usd=0.5, attempts=1,
                                    error="e" * 999, user_tier="free", query_preview="p" * 999)
        self.assertEqual((len(meta["error"]), len(meta["query_preview"])), (audit.MAX_ERROR_CHARS, 50))


class AuditIsNonBlockingTests(GovernanceTestCase):
    def test_a_failing_audit_write_does_not_break_the_execution(self):
        self.pg.fail_audit = True
        result, _, orch = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(result["status"], "completed")
        self.assertEqual([a["response"] for a in result["agents"]], ["ok", "ok", "ok", "ok"])  # the answers are all there
        self.assertEqual(result["total_cost_usd"], 0.035)
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.035)
        self.assertEqual(self.pg.audit_rows, [])  # nothing was saved

    def test_the_failure_is_logged_without_leaking_the_error_text(self):
        self.pg.fail_audit = True
        with self.assertLogs("app.governance.audit", level="ERROR") as logs:
            self.execute(FACTUAL, "free", FakeAnthropic())
        text = "\n".join(logs.output)
        self.assertIn("could not record the dr_aqua execution", text)
        self.assertNotIn("hunter2", text)

    def test_an_audit_that_raises_anything_at_all_is_contained_by_the_executor(self):
        with mock.patch.object(lx.audit, "record_execution", mock.AsyncMock(side_effect=RuntimeError("password=hunter2"))), \
             self.assertLogs("app.orchestration.llm_executor", level="ERROR") as logs:
            result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("hunter2", "\n".join(logs.output))
        self.assertIsNone(result["agents"][0]["audit_id"])

    def test_a_building_error_in_the_meta_is_contained_too(self):
        with mock.patch.object(lx.audit, "execution_meta", side_effect=ValueError("bad meta")):
            result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["status"], "completed")

    def test_an_audit_that_hangs_is_cut_off_and_the_execution_carries_on(self):
        async def hang(*args, **kwargs):
            await asyncio.sleep(60)

        with mock.patch.object(lx.audit, "record_execution", hang), mock.patch.object(lx, "AUDIT_TIMEOUT_SECONDS", 0.05):
            result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual((result["status"], result["agents"][0]["audit_id"]), ("completed", None))

    def test_a_failing_audit_does_not_stop_the_other_agents_audits(self):
        calls = []
        real = audit.record_execution

        async def flaky(agent_id, *args, **kwargs):
            calls.append(agent_id)
            if agent_id == "cmo":
                raise RuntimeError("only the cmo audit fails")
            return await real(agent_id, *args, **kwargs)

        with mock.patch.object(lx.audit, "record_execution", flaky):
            self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(sorted(calls), ["cao", "cmo", "coo", "cto"])
        self.assertEqual(sorted(r["agentId"] for r in self.pg.audit_rows), ["cao", "coo", "cto"])

    def test_a_failing_audit_still_runs_the_audit_for_a_blocked_agent_without_error(self):
        self.pg.fail_audit = True
        self.kill("cmo")
        result, _, _ = self.execute(STRATEGIC, "consultation", FakeAnthropic())
        self.assertEqual(result["status"], "partial")

    def test_with_no_database_the_audit_is_skipped_and_the_execution_is_unaffected(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["agents"][0]["audit_id"])

    def test_a_successful_audit_returns_its_id_on_the_agent_entry(self):
        result, _, _ = self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(result["agents"][0]["audit_id"], 1)


class RecordExecutionScoreTests(GovernanceTestCase):
    def test_a_successful_answer_gets_the_usual_surface_score_and_a_failed_one_gets_zero(self):
        good = "Reasoning: x because y. Confidence: 80%. Source: [1]\nRecommendation for human review: approve."
        run(audit.record_execution("cao", "u", "q", good, audit.execution_meta(
            orchestration_id="o", status="success", input_tokens=1, output_tokens=1, cost_usd=0.01, attempts=1, error=None,
            user_tier="free", query_preview="q")))
        run(audit.record_execution("cao", "u", "q", "failed", audit.execution_meta(
            orchestration_id="o", status="failed", input_tokens=1, output_tokens=1, cost_usd=0.01, attempts=1, error="max_tokens",
            user_tier="free", query_preview="q")))
        self.assertGreaterEqual(self.pg.audit_rows[0]["constitutionalScore"], 70)
        self.assertEqual(self.pg.audit_rows[1]["constitutionalScore"], 0)

    def test_record_execution_never_raises_and_returns_none_on_failure(self):
        self.pg.fail_audit = True
        meta = audit.execution_meta(orchestration_id="o", status="success", input_tokens=1, output_tokens=1, cost_usd=0.01, attempts=1,
                                    error=None, user_tier="free", query_preview="q")
        self.assertIsNone(run(audit.record_execution("cao", "u", "q", "r", meta)))

    def test_the_insert_writes_the_execution_meta_column_and_only_that_new_column(self):
        for column in ('"executionMeta"', '"agentId"', '"userId"', '"query"', '"response"', '"constitutionalScore"', '"timestamp"'):
            self.assertIn(column, audit._INSERT_EXECUTION)
        self.assertNotIn("AgentState", audit._INSERT_EXECUTION)  # an execution row never touches the conversation buffer


class MigrationAndSchemaTests(unittest.TestCase):
    MIGRATION = REPO_DIR / "frontend" / "prisma" / "migrations" / "20261202120000_add_execution_meta_and_agent_kill_state" / "migration.sql"
    SCHEMA = REPO_DIR / "frontend" / "prisma" / "schema.prisma"

    def test_the_migration_adds_the_three_nullable_columns(self):
        sql = self.MIGRATION.read_text(encoding="utf-8")
        self.assertIn('ALTER TABLE "AgentAuditLog" ADD COLUMN "executionMeta" JSONB;', sql)
        self.assertIn('ALTER TABLE "AgentState" ADD COLUMN "killedAt" TIMESTAMP(3),', sql)
        self.assertIn('ADD COLUMN "killedBy" TEXT;', sql)
        self.assertNotIn("NOT NULL", sql)  # nullable, so every existing row stays valid

    def test_the_migration_only_adds_things(self):
        from app.agents import plan_checks
        code = plan_checks._SQL_COMMENT.sub("", self.MIGRATION.read_text(encoding="utf-8"))
        self.assertIsNone(plan_checks._FORBIDDEN_SQL.search(code), "the migration must be strictly additive")

    def test_the_migration_sorts_after_the_earlier_donation_migrations(self):
        names = sorted(p.name for p in self.MIGRATION.parent.parent.iterdir() if p.is_dir())
        self.assertLess(names.index("20261202110100_add_token_ledger_and_donation_approval"), names.index(self.MIGRATION.parent.name))

    def test_schema_prisma_matches_the_migration(self):
        schema = self.SCHEMA.read_text(encoding="utf-8")
        for field in ("executionMeta           Json?", "killedAt                 DateTime?", "killedBy                 String?"):
            self.assertIn(field, schema)

    def test_the_sql_the_code_writes_and_reads_uses_the_columns_the_migration_creates(self):
        import inspect
        for column in ("killedAt", "killedBy"):
            self.assertIn(f'"{column}"', inspect.getsource(kill_switch._kill_sync))
            self.assertIn(f'"{column}"', inspect.getsource(kill_switch._killed_sync))
        self.assertIn('"executionMeta"', audit._INSERT_EXECUTION)

    def test_the_kill_check_and_the_audit_are_wired_into_the_executor(self):
        import inspect
        source = inspect.getsource(lx.execute_plan)
        self.assertLess(source.index("_killed_among"), source.index("_run_governed"))  # the check comes before any agent runs
        self.assertIn("audit.record_execution", inspect.getsource(lx._audit))


if __name__ == "__main__":
    unittest.main()
