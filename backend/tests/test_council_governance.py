"""
Council governance (Step 3): a tier gate and a FRESH kill-switch read before EVERY stage, the audit row, and the memory boundary.

The model is the scripted FakeModel from test_council_protocol. The kill state is the REAL llm_executor.killed_among (the same fail-closed function the
executor uses) with only the database read underneath it (kill_switch.killed_agents) replaced, so these tests prove the gate and its failure rules. They
cannot prove the SQL runs on Postgres (test_llm_executor_governance covers that read). No network, no model, no database.
"""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import council, registry  # noqa: E402
from app.agents import council_governance as gov  # noqa: E402
from app.governance import kill_switch  # noqa: E402
from app.orchestration import llm_executor as executor  # noqa: E402
from tests.test_council_protocol import ALL, FakeModel, QUERY, moderation  # noqa: E402

STAGES = ["initial_positions", "cross_response", "moderation", "synthesis", "red_team"]


def killed(*agents):
    return {a: {"killed_at": "2026-12-03T00:00:00", "killed_by": "ceo"} for a in agents}


class Switch:
    """A scripted kill state: read number n (1-based) returns script[n-1], and the last entry repeats. Records every read."""

    def __init__(self, *script):
        self.script, self.reads = list(script), []

    async def __call__(self, agent_ids):
        self.reads.append(list(agent_ids))
        state = self.script[min(len(self.reads), len(self.script)) - 1]
        if isinstance(state, BaseException):
            raise state
        return {a: v for a, v in state.items() if a in agent_ids}


class GovernedBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.recorded = mock.AsyncMock(return_value=True)
        patcher = mock.patch.object(gov, "record_session", self.recorded)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def session(self, switch, agents=ALL, tier=None, model=None):
        model = model or FakeModel()
        with mock.patch.object(kill_switch, "killed_agents", switch), mock.patch.object(council, "_client", model):
            result = await council.run_council_session(QUERY, agents, tier=tier)
        return result, model


class KillSwitchIsReadBeforeEveryStageTests(GovernedBase):
    async def test_a_plain_session_reads_it_once_per_stage_and_behaves_as_before(self):
        switch = Switch({})
        result, model = await self.session(switch)
        self.assertEqual(result["status"], "RESOLVED", result["escalation_reason"])
        self.assertEqual([g["stage"] for g in result["stage_gates"]], STAGES)
        self.assertEqual(len(switch.reads), len(STAGES))  # a fresh read for each, never one copy kept from the start
        self.assertEqual((result["tier"], result["governance_gaps"]), ("internal", []))
        self.assertEqual(result["participating_agents"], ALL)

    async def test_an_agent_switched_off_after_round_one_is_not_asked_again_and_the_gap_says_why(self):
        result, model = await self.session(Switch({}, killed("cmo")))
        self.assertEqual(result["status"], "RESOLVED", result["escalation_reason"])
        cross = [c["agent"] for c in model.calls if c["kind"] == "cross"]
        self.assertEqual(sorted(cross), ["cao", "coo", "cto"])  # the CMO did not answer
        self.assertIn({"agent_id": "cmo", "stage": "cross_response", "reason": "blocked_by_kill_switch"}, result["governance_gaps"])
        self.assertTrue([t for t in result["turns"] if t["agent_id"] == "cmo" and t["round"] == 1])  # its round-1 output is kept

    async def test_a_chair_switched_off_before_moderation_stops_the_session_and_no_moderation_call_is_made(self):
        result, model = await self.session(Switch({}, {}, killed("coo")))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("the chair (COO) may not act in moderation", result["escalation_reason"])
        self.assertNotIn("moderation", model.kinds())
        self.assertNotIn("synthesis", model.kinds())

    async def test_a_synthesizer_switched_off_before_synthesis_means_no_synthesis_call(self):
        result, model = await self.session(Switch({}, {}, {}, killed("cao")))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("the synthesizer (CAO) may not act in synthesis", result["escalation_reason"])
        self.assertNotIn("synthesis", model.kinds())
        self.assertIsNone(result["options"])

    async def test_a_chair_switched_off_before_the_red_team_means_no_unreviewed_result(self):
        result, model = await self.session(Switch({}, {}, {}, {}, killed("coo")))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("may not act in red_team", result["escalation_reason"])
        self.assertIsNone(result["options"])  # the red team is mandatory: no red team, no options

    async def test_an_agent_asked_to_revise_that_is_switched_off_is_not_asked(self):
        mod = moderation(conflicts=[{"topic": "timing", "agents": ["cmo", "cto"], "positions": "now vs later", "resolved": False}],
                         revise=[{"agent_id": "cmo", "question": "Can you stage it?"}])
        result, model = await self.session(Switch({}, {}, {}, killed("cmo")), model=FakeModel(mod=mod))
        self.assertNotIn("revision", model.kinds())
        self.assertIn({"agent_id": "cmo", "stage": "revisions", "reason": "blocked_by_kill_switch"}, result["governance_gaps"])

    async def test_an_unreadable_kill_state_blocks_everyone_and_no_model_is_called(self):
        result, model = await self.session(Switch(RuntimeError("connection reset")))
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(model.calls, [])
        self.assertEqual({g["reason"] for g in result["governance_gaps"]}, {"kill_switch_unreadable"})

    async def test_a_kill_state_that_never_answers_is_treated_as_on(self):
        async def hang(agent_ids):
            await asyncio.sleep(5)

        with mock.patch.object(executor, "KILL_SWITCH_TIMEOUT_SECONDS", 0.05):
            result, model = await self.session(hang)
        self.assertEqual((result["status"], model.calls), ("FAILED", []))

    def test_it_is_the_executors_own_function_not_a_copy(self):
        self.assertIs(executor.killed_among, executor._killed_among)
        source = (BACKEND_DIR / "app" / "agents" / "council_governance.py").read_text(encoding="utf-8")
        self.assertIn("executor.killed_among", source)
        self.assertNotIn("killed_agents", source)


class TierGateTests(GovernedBase):
    async def test_the_caps_are_unchanged(self):
        self.assertEqual({a: registry.spec(a).min_tier for a in ALL}, {"cao": "enterprise", "coo": "pro", "cto": "consultation", "cmo": "consultation"})  # the CTO is consultation (it was internal): Tier 4 is the full executive team

    async def test_a_consultation_session_seats_the_cto_with_no_gap(self):
        result, model = await self.session(Switch({}), tier="consultation")
        self.assertEqual(result["status"], "RESOLVED", result["escalation_reason"])
        self.assertEqual(sorted(result["participating_agents"]), sorted(ALL))  # all four seats, the CTO included
        self.assertEqual(result["requested_agents"], ALL)
        self.assertEqual(model.kinds()[:4], ["turn"] * 4)
        self.assertIn("cto", {c["agent"] for c in model.calls})
        self.assertEqual(result["governance_gaps"], [])

    async def test_an_enterprise_session_still_keeps_the_cto_out_and_says_so(self):
        result, model = await self.session(Switch({}), tier="enterprise")
        self.assertNotIn("cto", {c["agent"] for c in model.calls})
        self.assertIn({"agent_id": "cto", "stage": "initial_positions", "reason": "tier"}, result["governance_gaps"])

    async def test_an_enterprise_session_keeps_the_cmo_and_cto_out(self):
        result, _ = await self.session(Switch({}), tier="enterprise")
        self.assertEqual(result["participating_agents"], ["cao", "coo"])

    async def test_a_tier_that_reaches_fewer_than_two_seats_fails_without_a_model_call(self):
        for tier in ("free", "pro", "not-a-tier"):  # pro reaches only the COO; an unknown tier is 'free'
            with self.subTest(tier=tier):
                result, model = await self.session(Switch({}), tier=tier)
                self.assertEqual((result["status"], model.calls), ("FAILED", []))
                self.assertIn("seat(s) may act", result["escalation_reason"])

    async def test_a_session_left_with_one_seat_by_the_tier_fails(self):
        result, model = await self.session(Switch({}), agents=["cao", "cto"], tier="enterprise")  # the CTO is out: one seat left
        self.assertEqual((result["status"], model.calls), ("FAILED", []))

    async def test_when_the_coo_is_kept_out_the_chair_and_synthesizer_are_chosen_again_from_who_is_left(self):
        s = council.Session("x", QUERY, ["cao", "coo", "cmo"], "r", tier="consultation")
        self.assertEqual((s.chair, s.synthesizer), ("coo", "cao"))
        result, model = await self.session(Switch({}), agents=["cao", "cmo"], tier="consultation")  # no COO seated: the CMO chairs
        self.assertEqual(result["status"], "RESOLVED", result["escalation_reason"])
        self.assertEqual({c["agent"] for c in model.calls if c["kind"] in ("moderation", "red_team")}, {"cmo"})

    async def test_no_kill_read_is_made_for_agents_the_tier_already_refused(self):
        switch = Switch({})
        with mock.patch.object(kill_switch, "killed_agents", switch):
            decision = await gov.gate_stage("x", ["cto"], tier="enterprise", log=[])
        self.assertEqual((decision.allowed, decision.blocked, switch.reads), ([], {"cto": "tier"}, []))

    def test_unknown_agents_and_unknown_tiers_fail_closed(self):
        self.assertFalse(gov.tier_allows("internal", "ghost"))
        self.assertTrue(gov.tier_allows("internal", "cto"))
        self.assertFalse(gov.tier_allows("galactic", "cao"))  # an unknown tier is free
        self.assertEqual(gov.resolve_tier(None), "internal")
        self.assertEqual(gov.resolve_tier(" Consultation "), "consultation")



class AuditRowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.written = []
        for patcher in (mock.patch.object(gov.db, "is_configured", return_value=True),
                        mock.patch.object(gov, "_log_sync", lambda sid, details: self.written.append((sid, details)))):
            patcher.start()
            self.addCleanup(patcher.stop)
        gov.reset_log_breaker()
        self.addCleanup(gov.reset_log_breaker)

    async def test_one_row_per_session_with_ids_statuses_and_numbers_and_never_text(self):
        secret = "SECRET-QUESTION-TEXT-12345"
        with mock.patch.object(kill_switch, "killed_agents", Switch({})), mock.patch.object(council, "_client", FakeModel()):
            result = await council.run_council_session(f"{secret} {QUERY}", ALL, tier="consultation")
        self.assertTrue(result["governance_audited"])
        ((session_id, details),) = self.written
        self.assertEqual(session_id, result["session_id"])
        self.assertEqual((details["status"], details["tier"], details["seated_agents"]), ("RESOLVED", "consultation", ["cao", "coo", "cto", "cmo"]))  # all four seats: the CTO is reachable at consultation
        self.assertEqual(details["gaps"], [])
        self.assertEqual([g["stage"] for g in details["stages_gated"]], STAGES)
        self.assertEqual(details["model_calls"], result["model_calls"])
        self.assertGreater(details["flat_cost_usd"], 0)
        blob = json.dumps(details)
        for text in (secret, "Proceed with care", "Do thing A", "Chair notes"):  # the question, a position, an option, the chair's notes
            self.assertNotIn(text, blob)

    async def test_a_failed_write_is_reported_never_raised_and_opens_a_breaker(self):
        def boom(sid, details):
            raise RuntimeError("db down")

        with mock.patch.object(gov, "_log_sync", boom):
            with self.assertLogs("app.agents.council_governance", level="ERROR"):
                first = await gov.record_session("s1", {"status": "RESOLVED"})
            second = await gov.record_session("s2", {"status": "RESOLVED"})
        self.assertEqual((first, second), (False, False))
        self.assertGreater(gov._log_skip_until, 0.0)

    async def test_with_no_database_nothing_is_written_and_it_says_so(self):
        with mock.patch.object(gov.db, "is_configured", return_value=False):
            self.assertFalse(await gov.record_session("s", {"status": "RESOLVED"}))
        self.assertEqual(self.written, [])

    async def test_the_agent_row_has_the_executor_shape_plus_stage_and_domain_and_keeps_the_closed_status_set(self):
        saved = {}

        async def fake_record(agent_id, user_id, query, response, meta):
            saved.update(agent_id=agent_id, meta=meta)
            return 42

        with mock.patch.object(gov.audit, "record_execution", fake_record):
            audit_id = await gov.record_agent_run("cmo", session_id="sess", stage="subtask", domain="market demand", status="success", query="q",
                                                  response="r", input_tokens=10, output_tokens=5, thinking_tokens=0, tier="consultation", model="m")
        self.assertEqual(audit_id, 42)
        meta = saved["meta"]
        self.assertEqual((meta["orchestration_id"], meta["status"], meta["stage"], meta["domain"], meta["cost_usd"]),
                         ("sess", "success", "subtask", "market demand", 0.01))
        with self.assertLogs("app.agents.council_governance", level="ERROR"):  # a status outside the closed set is refused, and never raises
            self.assertIsNone(await gov.record_agent_run("cmo", session_id="s", stage="x", domain=None, status="made-up", query="q", response="r",
                                                         input_tokens=0, output_tokens=0, thinking_tokens=0, tier="t", model="m"))


class MemoryBoundaryTests(unittest.TestCase):
    def test_no_council_module_touches_executive_memory(self):
        banned = ("memory_tools", "strategy_store", "vector_db", "app.memory", "controller")
        paths = sorted((BACKEND_DIR / "app" / "agents").glob("council*.py")) + sorted((BACKEND_DIR / "app" / "agents").glob("consult*.py"))
        self.assertGreaterEqual(len(paths), 2)
        for path in paths:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(("import ", "from ")):
                    for word in banned:
                        self.assertNotIn(word, line, f"{path.name} imports {word}")


if __name__ == "__main__":
    unittest.main()

