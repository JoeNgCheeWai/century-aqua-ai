"""
Orchestrator end-to-end tests: realistic queries pushed through the whole flow
(classify -> enforce tier limits -> cost estimate -> execution plan) with the REAL agent registry.

No database, no network and no model calls.
"""

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import registry  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402

CODE_EDIT_QUERY = "Add a comment to enforce brevity in cto_prompt.py"
STRATEGIC_QUERY_LONG = "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones"
STRATEGIC_QUERY_SHORT = "Evaluate 5-year market expansion viability for marine tilapia"
ANALYTICAL_QUERY = "Analyze the risks of switching to Brand X feed"
FACTUAL_QUERY = "What is the optimal salinity for marine tilapia?"
HIGH_RISK_QUERY = "Delete the production database and refactor the auth code"
UNKNOWN_TIER_QUERY = "What is marine tilapia?"


class OrchestratorE2ETestCase(unittest.TestCase):
    def setUp(self):
        # A fresh orchestrator per test so cost tracking never leaks between tests.
        self.orch = oa.OrchestratorV1()

    def plan(self, query, tier):
        return self.orch.plan_orchestration(query, tier)

    @staticmethod
    def agents(plan):
        return plan["execution_plan"]["agents_in_order"]

    @staticmethod
    def constraints(plan):
        return plan["execution_plan"]["constraints"]


class CodeEditInternalTierTests(OrchestratorE2ETestCase):
    def test_routes_to_cto_only_with_strict_constraints(self):
        plan = self.plan(CODE_EDIT_QUERY, "internal")
        self.assertEqual(plan["classification"]["query_type"], "code_edit")
        self.assertEqual(self.agents(plan), ["cto"])
        self.assertEqual(self.constraints(plan)["max_output_tokens"], 800)
        self.assertTrue(self.constraints(plan)["enforce_json_schema"])
        self.assertEqual(plan["classification"]["risk_level"], "low")
        self.assertFalse(plan["refused"])

    def test_cost_estimate_uses_the_ctos_actual_cost(self):
        plan = self.plan(CODE_EDIT_QUERY, "internal")
        self.assertEqual(registry.AGENTS["cto"].cost_per_query_usd, 0.01)
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.01)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 800)
        self.assertEqual(plan["cost_estimate"]["agents_invoked"], ["cto"])
        self.assertEqual(plan["cost_estimate"]["status"], "planned")

    def test_low_risk_needs_no_approver(self):
        plan = self.plan(CODE_EDIT_QUERY, "internal")
        self.assertIsNone(plan["required_approver"])


class StrategicConsultationTierTests(OrchestratorE2ETestCase):
    def test_routes_to_cao_cmo_coo_and_cto_at_the_consultation_tier(self):
        plan = self.plan(STRATEGIC_QUERY_LONG, "consultation")
        self.assertEqual(plan["classification"]["query_type"], "strategic")
        self.assertEqual(self.agents(plan), ["cao", "cmo", "coo", "cto"])  # Tier 4 is the full executive team
        self.assertEqual(self.constraints(plan)["max_output_tokens"], 4000)
        self.assertFalse(self.constraints(plan)["enforce_json_schema"])
        self.assertFalse(plan["refused"])

    def test_cost_estimate_sums_all_four_agents(self):
        plan = self.plan(STRATEGIC_QUERY_LONG, "consultation")
        expected = (
            registry.AGENTS["cao"].cost_per_query_usd
            + registry.AGENTS["cmo"].cost_per_query_usd
            + registry.AGENTS["coo"].cost_per_query_usd
            + registry.AGENTS["cto"].cost_per_query_usd
        )
        self.assertAlmostEqual(expected, 0.035)
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], round(expected, 4))

    def test_token_estimate_is_4000_plus_4000_plus_2000_plus_the_ctos_800(self):
        plan = self.plan(STRATEGIC_QUERY_LONG, "consultation")
        # The query asks for 4000 per agent; the registry caps the COO at 2000 and the CTO at 800.
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 4000 + 4000 + 2000 + 800)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 10_800)

    def test_the_cto_is_withheld_below_consultation_and_the_notes_say_so(self):
        plan = self.plan(STRATEGIC_QUERY_LONG, "enterprise")
        self.assertNotIn("cto", self.agents(plan))
        self.assertIn("cto", plan["tier_notes"])
        self.assertIn("consultation", plan["tier_notes"])


class StrategicFreeTierRefusedTests(OrchestratorE2ETestCase):
    def test_is_refused_with_a_note_that_cao_needs_enterprise(self):
        plan = self.plan(STRATEGIC_QUERY_SHORT, "free")
        self.assertEqual(plan["classification"]["query_type"], "strategic")
        self.assertTrue(plan["refused"])
        self.assertTrue(plan["classification"]["refused"])
        notes = plan["tier_notes"]
        self.assertIn("Strategic", notes)
        self.assertIn("CAO", notes)
        self.assertIn("enterprise", notes)
        self.assertIn("refused", notes.lower())

    def test_is_not_downgraded_to_dr_aqua(self):
        plan = self.plan(STRATEGIC_QUERY_SHORT, "free")
        self.assertNotIn("dr_aqua", self.agents(plan))
        self.assertEqual(self.agents(plan), [])
        self.assertNotIn("DOWNGRADED", plan["classification"]["reasoning"])
        self.assertNotIn("dr_aqua", plan["cost_estimate"]["agents_invoked"])

    def test_a_refused_request_costs_nothing_and_is_recorded_as_refused(self):
        plan = self.plan(STRATEGIC_QUERY_SHORT, "free")
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.0)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 0)
        self.assertEqual(plan["cost_estimate"]["status"], "refused")

    def test_pro_tier_is_refused_too_because_the_cao_is_still_out_of_reach(self):
        plan = self.plan(STRATEGIC_QUERY_SHORT, "pro")
        self.assertTrue(plan["refused"])
        self.assertEqual(self.agents(plan), [])


class AnalyticalEnterpriseTierTests(OrchestratorE2ETestCase):
    def test_routes_to_cao_and_coo(self):
        plan = self.plan(ANALYTICAL_QUERY, "enterprise")
        self.assertEqual(plan["classification"]["query_type"], "analytical")
        self.assertEqual(self.agents(plan), ["cao", "coo"])
        self.assertEqual(self.constraints(plan)["max_output_tokens"], 4000)
        self.assertFalse(plan["refused"])

    def test_cost_and_token_estimates(self):
        plan = self.plan(ANALYTICAL_QUERY, "enterprise")
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.015)  # 0.01 + 0.005
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 4000 + 2000)  # COO capped at 2000

    def test_medium_risk_goes_to_the_coo_for_approval(self):
        plan = self.plan(ANALYTICAL_QUERY, "enterprise")
        self.assertEqual(plan["classification"]["risk_level"], "medium")
        self.assertEqual(plan["required_approver"], "coo")


class AnalyticalProTierDowngradedTests(OrchestratorE2ETestCase):
    def test_routes_to_dr_aqua_only_because_the_cao_requires_enterprise(self):
        plan = self.plan(ANALYTICAL_QUERY, "pro")
        self.assertEqual(self.agents(plan), ["dr_aqua"])
        self.assertNotIn("cao", self.agents(plan))
        self.assertNotIn("coo", self.agents(plan))
        self.assertFalse(plan["refused"])

    def test_tier_notes_explain_the_downgrade(self):
        plan = self.plan(ANALYTICAL_QUERY, "pro")
        notes = plan["tier_notes"]
        self.assertIn("CAO", notes)
        self.assertIn("enterprise", notes)
        self.assertIn("Downgraded to dr_aqua", notes)
        self.assertIn("DOWNGRADED", plan["classification"]["reasoning"])

    def test_the_downgraded_plan_is_capped_at_dr_aquas_limits(self):
        plan = self.plan(ANALYTICAL_QUERY, "pro")
        self.assertEqual(self.constraints(plan)["max_output_tokens"], 1000)
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.001)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 1000)


class FactualFreeTierTests(OrchestratorE2ETestCase):
    def test_routes_to_dr_aqua_with_low_risk_and_1000_tokens(self):
        plan = self.plan(FACTUAL_QUERY, "free")
        self.assertEqual(plan["classification"]["query_type"], "factual")
        self.assertEqual(self.agents(plan), ["dr_aqua"])
        self.assertEqual(self.constraints(plan)["max_output_tokens"], 1000)
        self.assertEqual(plan["classification"]["risk_level"], "low")
        self.assertFalse(plan["refused"])
        self.assertEqual(plan["tier_notes"], "")

    def test_cost_comes_from_public_agents(self):
        plan = self.plan(FACTUAL_QUERY, "free")
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.001)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 1000)


class HighRiskEscalationTests(OrchestratorE2ETestCase):
    def test_deleting_the_production_database_is_high_risk_and_needs_the_ceo(self):
        plan = self.plan(HIGH_RISK_QUERY, "internal")
        self.assertEqual(plan["classification"]["risk_level"], "high")
        self.assertEqual(plan["required_approver"], "ceo")
        self.assertEqual(plan["classification"]["required_approver"], "ceo")
        self.assertEqual(plan["execution_plan"]["escalation_rules"]["high_risk"], "ceo_approval_required")

    def test_the_request_is_still_routed_as_a_code_edit(self):
        plan = self.plan(HIGH_RISK_QUERY, "internal")
        self.assertEqual(plan["classification"]["query_type"], "code_edit")
        self.assertEqual(self.agents(plan), ["cto"])

    def test_the_same_refactor_without_the_destructive_part_is_not_high_risk(self):
        plan = self.plan("Refactor the auth code", "internal")
        self.assertEqual(plan["classification"]["risk_level"], "medium")
        self.assertEqual(plan["required_approver"], "coo")

    def test_high_risk_is_detected_whatever_the_user_tier(self):
        plan = self.plan("Delete the production database", "free")
        self.assertEqual(plan["classification"]["risk_level"], "high")
        self.assertEqual(plan["required_approver"], "ceo")


class UnknownTierFailClosedTests(OrchestratorE2ETestCase):
    def test_unknown_tier_is_normalised_to_free_and_routed_to_dr_aqua(self):
        plan = self.plan(UNKNOWN_TIER_QUERY, "unknown_tier")
        self.assertEqual(plan["classification"]["user_tier"], "free")
        self.assertEqual(self.agents(plan), ["dr_aqua"])
        self.assertIn("unknown_tier", plan["tier_notes"])
        self.assertEqual(plan["cost_estimate"]["user_tier"], "free")

    def test_an_unknown_tier_never_gets_executive_agents(self):
        plan = self.plan(STRATEGIC_QUERY_SHORT, "unknown_tier")
        self.assertTrue(plan["refused"])
        plan = self.plan(CODE_EDIT_QUERY, "unknown_tier")
        self.assertEqual(self.agents(plan), ["dr_aqua"])

    def test_junk_tier_values_fail_closed(self):
        for junk in ("", "   ", None, 42, "INTERNAL; DROP TABLE"):
            with self.subTest(tier=junk):
                self.assertEqual(oa.normalize_tier(junk), "free")

    def test_tier_names_are_case_and_whitespace_insensitive(self):
        self.assertEqual(oa.normalize_tier("  Internal "), "internal")
        self.assertEqual(oa.normalize_tier("ENTERPRISE"), "enterprise")


class DrAquaAvailabilityTests(unittest.TestCase):
    def test_dr_aqua_is_a_public_agent_and_is_known(self):
        self.assertIn("dr_aqua", registry.PUBLIC_AGENTS)
        self.assertTrue(registry.is_known("dr_aqua"))
        self.assertEqual(registry.spec("dr_aqua").min_tier, "free")

    def test_dr_aqua_is_not_an_executive_so_the_agents_set_is_preserved(self):
        self.assertNotIn("dr_aqua", registry.AGENTS)
        self.assertEqual(set(registry.AGENTS), {"cao", "coo", "cto", "cmo", "cso", "cos"})  # the CSO and the Chief of Staff were added to the roster (the CoS is never routed to: no answer function)

    def test_the_orchestrator_fallback_is_dr_aqua(self):
        self.assertEqual(oa.FALLBACK_AGENT, "dr_aqua")


class CostTrackerAccuracyTests(OrchestratorE2ETestCase):
    def test_total_spend_is_zero_before_any_orchestration(self):
        self.assertEqual(self.orch.cost_tracker.get_total_spend(), 0.0)

    def test_total_spend_is_the_sum_of_all_estimated_costs(self):
        runs = [
            (FACTUAL_QUERY, "free"),                 # 0.001 (dr_aqua)
            (CODE_EDIT_QUERY, "internal"),           # 0.01 (cto)
            (STRATEGIC_QUERY_LONG, "consultation"),  # 0.035 (cao + cmo + coo + cto)
            (ANALYTICAL_QUERY, "enterprise"),        # 0.015 (cao + coo)
            (ANALYTICAL_QUERY, "pro"),               # 0.001 (dr_aqua, downgraded)
            (STRATEGIC_QUERY_SHORT, "free"),         # 0.0 (refused)
        ]
        plans = [self.plan(query, tier) for query, tier in runs]

        tracker = self.orch.cost_tracker
        self.assertEqual(len(tracker.orchestrations), len(runs))
        expected = round(sum(p["cost_estimate"]["estimated_cost_usd"] for p in plans), 4)
        self.assertEqual(tracker.get_total_spend(), expected)
        self.assertEqual(tracker.get_total_spend(), 0.062)

    def test_total_spend_grows_by_exactly_each_estimate(self):
        tracker = self.orch.cost_tracker
        running = 0.0
        for query, tier in [
            (FACTUAL_QUERY, "free"),
            (CODE_EDIT_QUERY, "internal"),
            (STRATEGIC_QUERY_LONG, "consultation"),
        ]:
            plan = self.plan(query, tier)
            running = round(running + plan["cost_estimate"]["estimated_cost_usd"], 4)
            self.assertEqual(tracker.get_total_spend(), running)

    def test_each_record_keeps_its_own_agents_tier_and_preview(self):
        self.plan(CODE_EDIT_QUERY, "internal")
        self.plan(FACTUAL_QUERY, "free")
        first, second = self.orch.cost_tracker.orchestrations
        self.assertEqual((first.agents_invoked, first.user_tier), (["cto"], "internal"))
        self.assertEqual((second.agents_invoked, second.user_tier), (["dr_aqua"], "free"))
        self.assertEqual(first.query_preview, CODE_EDIT_QUERY[:50])

    def test_separate_orchestrators_do_not_share_a_tracker(self):
        other = oa.OrchestratorV1()
        self.plan(FACTUAL_QUERY, "free")
        self.assertEqual(other.cost_tracker.get_total_spend(), 0.0)
        self.assertEqual(self.orch.cost_tracker.get_total_spend(), 0.001)


if __name__ == "__main__":
    unittest.main()
