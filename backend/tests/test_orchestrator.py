"""
Orchestrator V1.1 tests: routing, tier enforcement and cost tracking driven by the REAL agent registry
(app/agents/registry.py), not a private copy.

No database, no network and no model calls. dr_aqua lives in PUBLIC_AGENTS (not AGENTS), so several tests
check that the orchestrator still handles it.
"""

import dataclasses
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import registry  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402


class RegistryWiringTests(unittest.TestCase):
    def test_the_orchestrator_has_no_private_roster_any_more(self):
        self.assertFalse(hasattr(oa, "AGENT_REGISTRY"))
        self.assertFalse(hasattr(oa, "AgentCapabilities"))

    def test_it_uses_the_real_registry_objects(self):
        self.assertIs(oa.AGENTS, registry.AGENTS)
        self.assertIs(oa.PUBLIC_AGENTS, registry.PUBLIC_AGENTS)
        self.assertIs(oa.spec, registry.spec)
        self.assertIs(oa.is_known, registry.is_known)

    def test_dr_aqua_is_public_only_and_the_roster_is_unchanged(self):
        self.assertEqual(set(registry.AGENTS), {"cao", "coo", "cto", "cmo", "cso", "cos"})  # the CSO and the Chief of Staff were added to the roster (tests/test_cso_agent.py, tests/test_registry_governance.py)
        self.assertIn("dr_aqua", registry.PUBLIC_AGENTS)
        self.assertNotIn("dr_aqua", registry.AGENTS)
        self.assertTrue(registry.is_known("dr_aqua"))

    def test_every_agent_the_classifier_can_suggest_is_known_to_the_registry(self):
        for tier in ("free", "pro", "enterprise", "consultation", "internal"):
            for query in ("hello", "please refactor this", "5-year viability", "analyze the risks"):
                for agent in oa.classify_query(query, tier).suggested_agents:
                    self.assertTrue(registry.is_known(agent), f"{agent} suggested for {query!r}/{tier}")


class TierEnforcementTests(unittest.TestCase):
    def plan(self, query, tier):
        return oa.enforce_tier_limits(oa.classify_query(query, tier)).suggested_agents

    def test_a_free_user_asking_a_factual_question_gets_dr_aqua_with_no_downgrade_note(self):
        cls = oa.enforce_tier_limits(oa.classify_query("what is biofloc?", "free"))
        self.assertEqual(cls.suggested_agents, ["dr_aqua"])
        self.assertNotIn("DOWNGRADED", cls.reasoning)

    def test_a_free_user_asking_a_strategic_question_is_refused_not_downgraded(self):
        cls = oa.enforce_tier_limits(oa.classify_query("5-year viability of a RAS farm", "free"))
        self.assertTrue(cls.refused)
        self.assertEqual(cls.suggested_agents, [])
        self.assertNotIn("DOWNGRADED", cls.reasoning)

    def test_strategic_access_follows_each_agents_min_tier_from_the_registry(self):
        q = "5-year viability of a RAS farm"
        self.assertEqual(self.plan(q, "pro"), [])  # the CAO is required and needs enterprise: refused
        self.assertEqual(self.plan(q, "enterprise"), ["cao", "coo"])
        self.assertEqual(self.plan(q, "consultation"), ["cao", "cmo", "coo", "cto"])  # the CTO joined at consultation (Tier 4: the full executive team)
        self.assertEqual(self.plan(q, "internal"), ["cao", "cmo", "coo", "cto"])

    def test_code_edits_reach_the_cto_from_the_consultation_tier_up(self):
        for tier in ("consultation", "internal"):
            self.assertEqual(self.plan("refactor this script", tier), ["cto"], tier)
        for tier in ("free", "pro", "enterprise"):
            self.assertEqual(self.plan("refactor this script", tier), ["dr_aqua"], tier)

    def test_the_decision_comes_from_the_registry_not_from_a_copy(self):
        q = "5-year viability of a RAS farm"
        raised = dataclasses.replace(registry.AGENTS["coo"], min_tier="internal")
        with mock.patch.dict(registry.AGENTS, {"coo": raised}):
            self.assertEqual(self.plan(q, "enterprise"), ["cao"])
            self.assertEqual(self.plan(q, "internal"), ["cao", "cmo", "coo", "cto"])
        self.assertEqual(self.plan(q, "enterprise"), ["cao", "coo"])

    def test_an_unknown_agent_is_dropped_and_an_unknown_tier_fails_closed(self):
        cls = oa.classify_query("what is biofloc?", "internal")
        cls.suggested_agents = ["ghost", "cto"]
        self.assertEqual(oa.enforce_tier_limits(cls).suggested_agents, ["cto"])
        odd = dataclasses.replace(registry.AGENTS["cto"], min_tier="galactic")
        cls = oa.classify_query("refactor this script", "internal")
        with mock.patch.dict(registry.AGENTS, {"cto": odd}):
            self.assertEqual(oa.enforce_tier_limits(cls).suggested_agents, ["dr_aqua"])

    def test_nothing_suggested_falls_back_to_dr_aqua(self):
        cls = oa.classify_query("what is biofloc?", "free")
        cls.suggested_agents = []
        self.assertEqual(oa.enforce_tier_limits(cls).suggested_agents, ["dr_aqua"])

    def test_a_public_agent_is_gated_by_its_own_min_tier_from_public_agents(self):
        # dr_aqua is only reachable through PUBLIC_AGENTS; raising its tier there must be honoured.
        raised = dataclasses.replace(registry.PUBLIC_AGENTS["dr_aqua"], min_tier="pro")
        with mock.patch.dict(registry.PUBLIC_AGENTS, {"dr_aqua": raised}):
            free = oa.classify_query("what is biofloc?", "free")
            self.assertEqual(oa.enforce_tier_limits(free).suggested_agents, ["dr_aqua"])  # only via the fallback
            self.assertIn("DOWNGRADED", free.reasoning)
            pro = oa.classify_query("what is biofloc?", "pro")
            self.assertEqual(oa.enforce_tier_limits(pro).suggested_agents, ["dr_aqua"])
            self.assertNotIn("DOWNGRADED", pro.reasoning)



class CostTrackerTests(unittest.TestCase):
    def log(self, query, tier):
        cls = oa.enforce_tier_limits(oa.classify_query(query, tier))
        return oa.CostTracker().log_orchestration(cls, query)

    def test_dr_aqua_cost_and_tokens_come_from_public_agents(self):
        rec = self.log("what is biofloc?", "free")
        self.assertEqual(rec.agents_invoked, ["dr_aqua"])
        self.assertEqual(rec.estimated_cost_usd, 0.001)
        self.assertEqual(rec.estimated_tokens, 1000)

    def test_a_full_boardroom_sums_each_agents_registry_cost_and_output_cap(self):
        rec = self.log("5-year viability of a RAS farm", "internal")
        self.assertEqual(rec.agents_invoked, ["cao", "cmo", "coo", "cto"])
        self.assertEqual(rec.estimated_cost_usd, 0.035)  # 0.01 + 0.01 + 0.005 + 0.01
        # The query asks for 4000 per agent, but the registry caps coo at 2000 and cto at 800.
        self.assertEqual(rec.estimated_tokens, 4000 + 4000 + 2000 + 800)

    def test_an_agents_registry_cap_limits_what_the_query_asked_for(self):
        rec = self.log("analyze the risks", "free")  # dr_aqua cap 1000, the query asked for 2000
        self.assertEqual(rec.estimated_tokens, 1000)

    def test_changing_the_registry_changes_the_estimate(self):
        pricey = dataclasses.replace(registry.PUBLIC_AGENTS["dr_aqua"], cost_per_query_usd=0.5, max_output_tokens=300)
        with mock.patch.dict(registry.PUBLIC_AGENTS, {"dr_aqua": pricey}):
            rec = self.log("what is biofloc?", "free")
        self.assertEqual(rec.estimated_cost_usd, 0.5)
        self.assertEqual(rec.estimated_tokens, 300)

    def test_an_unknown_agent_adds_no_cost(self):
        cls = oa.classify_query("what is biofloc?", "free")
        cls.suggested_agents = ["ghost"]
        rec = oa.CostTracker().log_orchestration(cls, "what is biofloc?")
        self.assertEqual((rec.estimated_cost_usd, rec.estimated_tokens), (0.0, 0))

    def test_every_logged_orchestration_is_kept(self):
        tracker = oa.CostTracker()
        cls = oa.enforce_tier_limits(oa.classify_query("hi", "free"))
        tracker.log_orchestration(cls, "hi")
        tracker.log_orchestration(cls, "hi again")
        self.assertEqual(len(tracker.orchestrations), 2)


class PlanOrchestrationTests(unittest.TestCase):
    def test_a_free_users_plan_routes_to_dr_aqua_end_to_end(self):
        plan = oa.OrchestratorV1().plan_orchestration("what is biofloc?", "free")
        self.assertEqual(plan["execution_plan"]["agents_in_order"], ["dr_aqua"])
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.001)
        self.assertEqual(plan["cost_estimate"]["status"], "planned")

    def test_an_internal_code_edit_plan_is_capped_at_800_tokens(self):
        plan = oa.OrchestratorV1().plan_orchestration("add a comment to this script", "internal")
        self.assertEqual(plan["execution_plan"]["agents_in_order"], ["cto"])
        self.assertEqual(plan["execution_plan"]["constraints"]["max_output_tokens"], 800)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 800)
        self.assertTrue(plan["execution_plan"]["constraints"]["enforce_json_schema"])


if __name__ == "__main__":
    unittest.main()

