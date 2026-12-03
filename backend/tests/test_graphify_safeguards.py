"""
Graphify egress safeguard tests: validate_graphify_command() and its use by the orchestrator.

No database, no network, and Graphify is never run. os.environ is isolated per test so the developer's real
GRAPHIFY_BACKEND can neither break nor satisfy a test.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance.graphify_safeguards import validate_graphify_command  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402


class EnvIsolatedTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [k for k in os.environ if k.upper() == "GRAPHIFY_BACKEND"]:
            del os.environ[key]


class ValidateGraphifyCommandTests(EnvIsolatedTestCase):
    def test_a_command_with_code_only_is_allowed_unchanged(self):
        result = validate_graphify_command("graphify update . --code-only")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "graphify update . --code-only")
        self.assertNotIn("added automatically", result["reason"])

    def test_a_command_without_code_only_gets_it_added_and_is_allowed(self):
        result = validate_graphify_command("graphify update .")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "graphify update . --code-only")
        self.assertIn("--code-only", result["reason"])
        self.assertIn("added automatically", result["reason"])

    def test_the_result_has_exactly_the_three_documented_keys(self):
        for command in ("graphify .", "ls", "GRAPHIFY_BACKEND=anthropic graphify ."):
            self.assertEqual(set(validate_graphify_command(command)), {"allowed", "reason", "sanitized_command"})

    def test_backend_anthropic_inline_is_blocked(self):
        result = validate_graphify_command("GRAPHIFY_BACKEND=anthropic graphify update . --code-only")
        self.assertFalse(result["allowed"])
        self.assertIn("anthropic", result["reason"])
        self.assertEqual(result["sanitized_command"], "")

    def test_backend_anthropic_in_the_environment_is_blocked(self):
        os.environ["GRAPHIFY_BACKEND"] = "anthropic"
        result = validate_graphify_command("graphify update . --code-only")
        self.assertFalse(result["allowed"])
        self.assertIn("environment", result["reason"])
        self.assertEqual(result["sanitized_command"], "")

    def test_backend_none_inline_is_allowed(self):
        result = validate_graphify_command("GRAPHIFY_BACKEND=none graphify update .")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "GRAPHIFY_BACKEND=none graphify update . --code-only")
        self.assertIn("GRAPHIFY_BACKEND=none", result["reason"])

    def test_backend_none_in_the_environment_is_allowed(self):
        os.environ["GRAPHIFY_BACKEND"] = "none"
        result = validate_graphify_command("graphify update . --code-only")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "graphify update . --code-only")

    def test_a_non_graphify_command_is_allowed_untouched(self):
        for command in ("git status", "python -m unittest", ""):
            result = validate_graphify_command(command)
            self.assertTrue(result["allowed"])
            self.assertEqual(result["sanitized_command"], command)

    def test_a_non_graphify_command_ignores_a_bad_environment(self):
        os.environ["GRAPHIFY_BACKEND"] = "anthropic"
        result = validate_graphify_command("git status")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "git status")


class FailClosedAndEdgeCaseTests(EnvIsolatedTestCase):
    def test_graphify_is_detected_case_insensitively(self):
        result = validate_graphify_command("GraphIfy update .")
        self.assertTrue(result["allowed"])
        self.assertTrue(result["sanitized_command"].endswith("--code-only"))

    def test_any_backend_other_than_none_is_blocked(self):
        for value in ("openai", "gemini", "NONE", "None", "", "none2", "anthropic,none"):
            with self.subTest(value=value):
                self.assertFalse(validate_graphify_command(f"GRAPHIFY_BACKEND={value} graphify .")["allowed"])
                with mock.patch.dict(os.environ, {"GRAPHIFY_BACKEND": value}):
                    self.assertFalse(validate_graphify_command("graphify . --code-only")["allowed"])

    def test_quoted_and_powershell_assignments_are_seen(self):
        for command in (
            'GRAPHIFY_BACKEND="anthropic" graphify .',
            "$env:GRAPHIFY_BACKEND = 'anthropic'; graphify .",
            "set GRAPHIFY_BACKEND=anthropic && graphify .",
            "graphify . --code-only; export GRAPHIFY_BACKEND=openai",
        ):
            with self.subTest(command=command):
                self.assertFalse(validate_graphify_command(command)["allowed"])

    def test_the_environment_variable_name_is_matched_case_insensitively(self):
        os.environ["graphify_backend"] = "anthropic"  # Windows treats names case-insensitively
        self.assertFalse(validate_graphify_command("graphify . --code-only")["allowed"])

    def test_every_graphify_in_a_chained_command_gets_code_only(self):
        result = validate_graphify_command("graphify update . && graphify query 'x' --code-only; graphify path a b")
        self.assertEqual(
            result["sanitized_command"],
            "graphify update . --code-only && graphify query 'x' --code-only; graphify path a b --code-only",
        )

    def test_code_only_on_another_command_does_not_cover_graphify(self):
        result = validate_graphify_command("other-tool --code-only && graphify update .")
        self.assertEqual(result["sanitized_command"], "other-tool --code-only && graphify update . --code-only")

    def test_a_lookalike_flag_does_not_count_as_code_only(self):
        result = validate_graphify_command("graphify update . --code-only-not")
        self.assertEqual(result["sanitized_command"], "graphify update . --code-only-not --code-only")

    def test_pipes_and_redirections_keep_their_structure(self):
        result = validate_graphify_command("graphify update . 2>&1 | tee out.txt")
        self.assertEqual(result["sanitized_command"], "graphify update . 2>&1 --code-only | tee out.txt")

    def test_the_graphify_out_directory_alone_is_not_an_invocation(self):
        result = validate_graphify_command("Get-ChildItem graphify-out")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["sanitized_command"], "Get-ChildItem graphify-out")

    def test_a_non_string_command_is_blocked(self):
        for bad in (None, 5, ["graphify"]):
            result = validate_graphify_command(bad)
            self.assertFalse(result["allowed"])
            self.assertEqual(result["sanitized_command"], "")

    def test_an_explicit_env_argument_is_used_instead_of_os_environ(self):
        os.environ["GRAPHIFY_BACKEND"] = "anthropic"
        self.assertTrue(validate_graphify_command("graphify .", env={"GRAPHIFY_BACKEND": "none"})["allowed"])
        self.assertFalse(validate_graphify_command("graphify .", env={"GRAPHIFY_BACKEND": "openai"})["allowed"])


class OrchestratorGraphifyIntegrationTests(EnvIsolatedTestCase):
    QUERY = "Add a comment to the graph builder script"

    def setUp(self):
        super().setUp()
        self.orch = oa.OrchestratorV1()

    def test_a_code_edit_with_a_violating_graphify_command_is_blocked(self):
        plan = self.orch.plan_orchestration(
            self.QUERY, "internal", graphify_command="GRAPHIFY_BACKEND=anthropic graphify update ."
        )
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(plan["reason"], "Graphify egress violation")
        self.assertFalse(plan["graphify"]["allowed"])
        self.assertEqual(plan["execution_plan"]["agents_in_order"], [])
        self.assertEqual(plan["cost_estimate"]["status"], "blocked")
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.0)

    def test_a_blocked_environment_blocks_the_plan(self):
        os.environ["GRAPHIFY_BACKEND"] = "openai"
        plan = self.orch.plan_orchestration(self.QUERY, "internal", graphify_command="graphify update .")
        self.assertEqual((plan["status"], plan["reason"]), ("blocked", "Graphify egress violation"))

    def test_a_safe_graphify_command_is_planned_with_the_sanitized_command(self):
        plan = self.orch.plan_orchestration(self.QUERY, "internal", graphify_command="graphify update .")
        self.assertEqual(plan["status"], "planned")
        self.assertIsNone(plan["reason"])
        self.assertTrue(plan["graphify"]["allowed"])
        self.assertEqual(plan["graphify"]["sanitized_command"], "graphify update . --code-only")
        self.assertEqual(plan["execution_plan"]["agents_in_order"], ["cto"])

    def test_a_graphify_query_without_a_command_is_checked_as_text_and_never_gets_a_command(self):
        plan = self.orch.plan_orchestration(
            "Add a comment: run graphify with GRAPHIFY_BACKEND=anthropic", "internal"
        )
        self.assertEqual(plan["status"], "blocked")
        plan = self.orch.plan_orchestration("Add a comment about graphify in the script", "internal")
        self.assertEqual(plan["status"], "planned")
        self.assertIsNone(plan["graphify"]["sanitized_command"])

    def test_plans_that_do_not_involve_graphify_are_untouched(self):
        plan = self.orch.plan_orchestration("Add a comment to cto_prompt.py", "internal")
        self.assertEqual(plan["status"], "planned")
        self.assertIsNone(plan["graphify"])
        self.assertIsNone(plan["reason"])
        os.environ["GRAPHIFY_BACKEND"] = "openai"  # irrelevant when nothing runs Graphify
        plan = self.orch.plan_orchestration("Add a comment to cto_prompt.py", "internal")
        self.assertEqual(plan["status"], "planned")

    def test_only_code_edit_actions_are_checked(self):
        plan = self.orch.plan_orchestration(
            "What is the optimal salinity for marine tilapia?", "free",
            graphify_command="GRAPHIFY_BACKEND=anthropic graphify update .",
        )
        self.assertEqual(plan["status"], "planned")
        self.assertIsNone(plan["graphify"])

    def test_a_refused_plan_keeps_its_refused_status(self):
        plan = self.orch.plan_orchestration("Evaluate 5-year market expansion viability", "free")
        self.assertEqual(plan["status"], "refused")

    def test_blocked_plans_add_nothing_to_total_spend(self):
        self.orch.plan_orchestration(self.QUERY, "internal", graphify_command="graphify update .")
        spend = self.orch.cost_tracker.get_total_spend()
        self.orch.plan_orchestration(
            self.QUERY, "internal", graphify_command="GRAPHIFY_BACKEND=anthropic graphify ."
        )
        self.assertEqual(self.orch.cost_tracker.get_total_spend(), spend)
        self.assertEqual(len(self.orch.cost_tracker.orchestrations), 2)


if __name__ == "__main__":
    unittest.main()
