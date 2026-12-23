"""
The memory controller judges the END USER's subscription tier (app/memory/controller.py: user_tier_level, _tier_ok, decide_read, decide_write, set_user_tier).

    cd backend; python -m unittest tests.test_memory_user_tier

Before this change the tier gate compared the AGENT's own registry min_tier with what a kind of memory needs, so it could never block a real executive (every executive
needs pro or more to be reached at all). Now:
  * a call that carries a user tier is judged on THAT tier: a free user gets no episodic memory even from an enterprise agent;
  * a call that carries NONE (the CTO and CMO endpoints pass one only for the internal tier; cross-checks pass none) falls back to the agent's min_tier, as before;
  * a tier that was given but is not recognised is 'free': it fails closed and unlocks nothing.

Groups: (1) the pure rank and read-gate functions, (2) the write gate, (3) the tool path and the learning-loop read in shadow vs enforce, (4) that each agent really
hands its tier to the controller, (5) that the tier set for one request cannot leak into the next.

What these tests cannot show: how many REAL requests carry a tier, or that a deployed endpoint passes the tier its caller claims.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import exec_tools, registry  # noqa: E402
from app.governance import db, strategy_store  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_memory_controller import GOOD, ModesBase, run, set_mode  # noqa: E402

QUESTION = "ammonia is rising in the nursery tanks"


# ================================================================================================ 1. PURE
class UserTierLevelTests(unittest.TestCase):
    def test_no_tier_given_is_none_so_the_caller_falls_back_to_the_agent(self):
        for value in (None, "", "   ", "\t"):
            self.assertIsNone(ctl.user_tier_level(value), repr(value))

    def test_a_known_tier_is_its_rank_whatever_the_case_or_spaces(self):
        self.assertEqual([ctl.user_tier_level(t) for t in ("free", "pro", "enterprise", "consultation", "internal")], [0, 1, 2, 3, 4])
        self.assertEqual((ctl.user_tier_level(" Enterprise "), ctl.user_tier_level("PRO")), (2, 1))

    def test_a_tier_that_was_given_but_is_not_known_is_free_never_a_fallback(self):
        for value in ("platinum", "pro+", "enterprise;", 7, 2.5, ["pro"], {"tier": "pro"}, True):
            self.assertEqual(ctl.user_tier_level(value), 0, repr(value))

    def test_the_ranks_are_the_ladder_the_policy_table_uses(self):
        for name, rank in ctl.TIER_LEVELS.items():
            self.assertEqual(ctl.user_tier_level(name), rank, name)


class ReadGateUserTierTests(unittest.TestCase):
    def test_with_no_tier_every_executive_clears_episodic_exactly_as_before(self):
        for role in registry.AGENTS:
            self.assertEqual(ctl.decide_read(role, QUESTION).action, "allow", role)
            self.assertEqual(ctl.decide_read(role, QUESTION, user_tier=None).action, "allow", role)
            self.assertEqual(ctl.decide_read(role, QUESTION, user_tier="").action, "allow", role)

    def test_a_free_user_is_blocked_even_from_an_enterprise_agent(self):
        self.assertEqual(registry.spec("cao").min_tier, "enterprise")  # the old check would have allowed this
        decision = ctl.decide_read("cao", QUESTION, user_tier="free")
        self.assertEqual((decision.action, decision.reasons), ("block", ["tier"]))

    def test_pro_and_above_clear_episodic_memory(self):
        for tier in ("pro", "enterprise", "consultation", "internal"):
            self.assertEqual(ctl.decide_read("cao", QUESTION, user_tier=tier).action, "allow", tier)

    def test_an_unrecognised_tier_fails_closed(self):
        for tier in ("platinum", 7, ["pro"]):
            self.assertEqual(ctl.decide_read("cao", QUESTION, user_tier=tier).reasons, ["tier"], repr(tier))

    def test_the_users_tier_is_compared_with_the_kind_of_memory_not_the_agents(self):
        # The COO is a pro agent, so with no tier it cannot read predictive memory (enterprise). An enterprise USER can; a pro USER cannot.
        self.assertEqual(ctl.decide_read("coo", QUESTION, "predictive").reasons, ["tier"])
        self.assertEqual(ctl.decide_read("coo", QUESTION, "predictive", user_tier="enterprise").action, "allow")
        self.assertEqual(ctl.decide_read("coo", QUESTION, "predictive", user_tier="pro").reasons, ["tier"])

    def test_an_unknown_agent_is_still_blocked_whatever_the_users_tier(self):
        for tier in (None, "internal", "enterprise"):
            self.assertEqual(ctl.decide_read("intern", QUESTION, user_tier=tier).reasons, ["tier"], tier)

    def test_the_relevance_check_still_runs_after_the_tier_passes(self):
        self.assertEqual(ctl.decide_read("cao", "hi", user_tier="enterprise").reasons, ["no_query_words"])

    def test_the_tier_is_keyword_only_so_an_old_positional_call_is_unchanged(self):
        self.assertEqual(ctl.decide_read("cao", QUESTION, "episodic").action, "allow")
        with self.assertRaises(TypeError):
            ctl.decide_read("cao", QUESTION, "episodic", "free")


# ================================================================================================ 2. THE WRITE GATE
class WriteGateUserTierTests(unittest.TestCase):
    def gate(self, role="CAO", **kw):
        with mock.patch.object(db, "is_configured", return_value=False):
            return run(ctl.decide_write(role, GOOD["title"], GOOD["insight"], GOOD["context"], **kw))

    def test_with_no_tier_a_good_lesson_is_accepted_as_before(self):
        self.assertEqual(self.gate().action, "accept")

    def test_a_free_user_cannot_write_even_through_an_enterprise_agent(self):
        decision = self.gate(user_tier="free")
        self.assertEqual((decision.action, decision.reasons, decision.salience), ("reject", ["tier"], None))

    def test_a_pro_or_higher_user_can_write(self):
        for tier in ("pro", "enterprise", "consultation", "internal"):
            self.assertEqual(self.gate(user_tier=tier, user_id="user_1").action, "accept", tier)  # B-054: on a per-user tier a write needs a user (see test_memory_user_isolation)

    def test_an_unrecognised_tier_cannot_write(self):
        self.assertEqual(self.gate(user_tier="platinum").reasons, ["tier"])

    def test_the_ceo_is_a_person_and_is_never_held_by_a_subscription_tier(self):
        self.assertEqual(self.gate("CEO", user_tier="free").action, "accept")

    def test_an_unknown_role_is_still_rejected_first(self):
        self.assertEqual(self.gate("INTERN", user_tier="enterprise").reasons, ["unknown_role"])


# ================================================================================================ 3. THROUGH THE TOOL PATH AND THE LEARNING-LOOP READ
class ToolPathUserTierTests(ModesBase):
    """memory_tools.handle is stubbed by ModesBase (self.tool); only the controller's decision is under test."""

    @staticmethod
    def outcome_for(tier):
        return exec_tools.ExecOutcome("cao", user_tier=tier, user_id="u1")

    def save_as(self, tier, role="cao"):
        return run(ctl.handle(role, "save_memory", dict(GOOD), self.outcome_for(tier)))

    def search_as(self, tier, role="cao"):
        return run(ctl.handle(role, "search_memory", {"query": QUESTION}, self.outcome_for(tier)))

    def test_enforce_refuses_a_free_users_search_and_never_calls_the_tool(self):
        with set_mode("enforce"):
            text, ok, target, rows = self.search_as("free")
        self.assertEqual((ok, target, rows), (False, "memory:search", None))
        self.assertIn("tier", text)
        self.tool.assert_not_awaited()
        self.assertEqual((self.entries[0]["reasons"], self.entries[0]["blocked"]), (["tier"], True))

    def test_enforce_refuses_a_free_users_save_and_never_calls_the_tool(self):
        with set_mode("enforce"):
            text, ok, target, _ = self.save_as("free")
        self.assertEqual((ok, target), (False, "memory:save"))
        self.assertTrue(text.startswith("Memory not saved"))
        self.tool.assert_not_awaited()

    def test_enforce_serves_an_enterprise_user_normally(self):
        with set_mode("enforce"):
            self.assertTrue(self.search_as("enterprise")[1])
            self.assertTrue(self.save_as("enterprise")[1])
        self.assertEqual(self.tool.await_count, 2)
        self.assertFalse(any(e["blocked"] for e in self.entries))

    def test_shadow_only_logs_that_a_free_user_would_have_been_blocked(self):
        with set_mode("shadow"):
            result = self.search_as("free")
        self.assertTrue(result[1])
        self.tool.assert_awaited_once()
        self.assertEqual((self.entries[0]["would_block"], self.entries[0]["blocked"], self.entries[0]["reasons"]), (True, False, ["tier"]))

    def test_an_outcome_with_no_tier_behaves_exactly_as_before_in_enforce(self):
        with set_mode("enforce"):
            self.assertTrue(self.search_as(None)[1])
            self.assertTrue(run(ctl.handle("cao", "save_memory", dict(GOOD), SimpleNamespace(memory_saves=0, memory_searches=0)))[1])
        self.assertFalse(any(e["blocked"] for e in self.entries))

    def test_off_mode_ignores_the_tier(self):
        with set_mode("off"):
            self.assertTrue(self.search_as("free")[1])
        self.assertEqual(self.entries, [])

    def test_the_tier_is_never_taken_from_the_tool_arguments(self):
        with set_mode("enforce"):
            result = run(ctl.handle("cao", "search_memory", {"query": QUESTION, "user_tier": "enterprise"}, self.outcome_for("free")))
        self.assertFalse(result[1])
        self.tool.assert_not_awaited()

    def test_the_decision_log_never_holds_the_text(self):
        with set_mode("enforce"):
            self.save_as("free")
        blob = repr(self.entries)
        for text in (GOOD["title"], GOOD["insight"], GOOD["context"]):
            self.assertNotIn(text, blob)



class LearningLoopReadUserTierTests(ModesBase):
    def setUp(self):
        super().setUp()
        self.loop = mock.AsyncMock(return_value=("system + block", 2))
        patcher = mock.patch.object(strategy_store, "with_memory", self.loop)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def read_as(tier, role="cao"):
        async def go():  # one task, like one request: the tier is set inside it and is gone when it ends
            if tier is not None:
                ctl.set_user_tier(tier)
            return await ctl.with_memory("system", role, QUESTION)

        return asyncio.run(go())

    def test_enforce_skips_the_learning_loop_for_a_free_user(self):
        with set_mode("enforce"):
            self.assertEqual(self.read_as("free"), ("system", 0))
        self.loop.assert_not_awaited()
        self.assertEqual((self.entries[0]["reasons"], self.entries[0]["blocked"]), (["tier"], True))

    def test_enforce_serves_a_pro_user(self):
        with set_mode("enforce"):
            self.assertEqual(self.read_as("pro"), ("system + block", 2))
        self.loop.assert_awaited_once()

    def test_enforce_with_no_tier_set_is_the_agents_own_min_tier_as_before(self):
        with set_mode("enforce"):
            self.assertEqual(self.read_as(None), ("system + block", 2))

    def test_shadow_serves_a_free_user_and_logs_the_would_block(self):
        with set_mode("shadow"):
            self.assertEqual(self.read_as("free"), ("system + block", 2))
        self.assertEqual((self.entries[0]["would_block"], self.entries[0]["blocked"]), (True, False))


# ================================================================================================ 4. THE AGENTS HAND THEIR TIER OVER
class AgentWiringTests(unittest.TestCase):
    def read(self, name):
        return (BACKEND_DIR / "app" / "agents" / f"{name}.py").read_text(encoding="utf-8")

    def test_each_agent_sets_the_users_tier_before_its_learning_loop_read(self):
        for name in ("cao_agent", "coo_agent", "cmo_agent", "cto_agent"):
            src = self.read(name)
            self.assertIn("memory_controller.set_user_tier(user_tier)", src, name)
            self.assertLess(src.index("memory_controller.set_user_tier(user_tier)"), src.index("memory_controller.with_memory(system, AGENT_ID, query)"), name)

    def test_the_cso_sets_it_and_its_direct_read_gate_uses_it(self):
        src = self.read("cso_agent")
        self.assertIn("memory_controller.set_user_tier(user_tier)", src)
        self.assertIn("decide_read(AGENT_ID, query, user_tier=memory_controller._tier_of(outcome))", src)

    def test_with_memory_and_handle_keep_the_signatures_of_what_they_stand_in_front_of(self):
        import inspect

        from app.agents import memory_tools

        self.assertEqual(str(inspect.signature(ctl.with_memory)), str(inspect.signature(strategy_store.with_memory)))
        self.assertEqual(str(inspect.signature(ctl.handle)), str(inspect.signature(memory_tools.handle)))

    def test_the_tool_loops_outcome_object_carries_the_tier_the_gate_reads(self):
        self.assertEqual(exec_tools.ExecOutcome("cao", user_tier="pro").user_tier, "pro")
        self.assertIsNone(exec_tools.ExecOutcome("cao").user_tier)


# ================================================================================================ 5. NO LEAK BETWEEN REQUESTS
class NoLeakTests(unittest.TestCase):
    def test_a_tier_set_inside_one_request_is_gone_in_the_next(self):
        async def first():
            ctl.set_user_tier("free")
            return ctl._tier_of()

        async def second():
            return ctl._tier_of()

        self.assertEqual(asyncio.run(first()), "free")
        self.assertIsNone(asyncio.run(second()))

    def test_two_concurrent_requests_each_keep_their_own_tier(self):
        async def request(tier, seen):
            ctl.set_user_tier(tier)
            await asyncio.sleep(0.01)  # the other request runs its set_user_tier in between
            seen[tier] = ctl._tier_of()

        async def both():
            seen = {}
            await asyncio.gather(request("free", seen), request("enterprise", seen))
            return seen

        self.assertEqual(asyncio.run(both()), {"free": "free", "enterprise": "enterprise"})

    def test_reset_restores_the_previous_value(self):
        token = ctl.set_user_tier("pro")
        self.assertEqual(ctl._tier_of(), "pro")
        ctl.reset_user_tier(token)
        self.assertIsNone(ctl._tier_of())

    def test_the_outcomes_tier_wins_over_the_one_set_for_the_request(self):
        token = ctl.set_user_tier("enterprise")
        try:
            self.assertEqual(ctl._tier_of(SimpleNamespace(user_tier="free")), "free")
            self.assertEqual(ctl._tier_of(SimpleNamespace(user_tier=None)), "enterprise")
            self.assertEqual(ctl._tier_of(SimpleNamespace()), "enterprise")
        finally:
            ctl.reset_user_tier(token)


if __name__ == "__main__":
    unittest.main()
