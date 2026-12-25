"""
The orchestrator's query classifier matches WHOLE WORDS, not substrings.

Before this, `any(word in query_lower ...)` classified "Write a description of the 5-year strategic market plan" as a code edit
("descri-ption" contains "script"), "barcode traceability" as a code edit ("bar-code") and "decode the market" as a code edit. Code edits
are checked first and go to the CTO only, so a real strategic question never reached the boardroom.

No database, no network and no model calls.
"""

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.orchestration import orchestrator_agent as oa  # noqa: E402


def kind(query, tier="consultation"):
    return oa.classify_query(query, tier).query_type


class SubstringMisroutesAreFixedTests(unittest.TestCase):
    def test_the_three_questions_found_by_running_the_planner_are_strategic(self):
        for query in (
            "Write a description of the 5-year strategic market plan",  # descri-ption contains "script"
            "What is the market viability of our barcode traceability product?",  # bar-code
            "Assess the viability of expanding to Vietnam; decode the market first",  # de-code
        ):
            with self.subTest(query=query):
                self.assertEqual(kind(query), "strategic")

    def test_words_that_merely_contain_a_code_keyword_are_not_code_edits(self):
        for query in (
            "Please describe the product",
            "Write a prescription-feed schedule for the tanks",
            "Send me the transcript of the call",  # tran-script
            "Add a postscript to the letter",  # post-script
            "Is the subscription plan worth it?",
            "How does the decoder work?",
            "Which unicode characters are allowed?",
            "Is it promptly delivered?",  # prompt-ly
        ):
            with self.subTest(query=query):
                self.assertEqual(kind(query), "factual")

    def test_a_commentary_is_not_a_comment(self):
        self.assertEqual(kind("Read the commentary on tilapia"), "factual")

    def test_strategic_and_analytical_keywords_are_whole_words_too(self):
        self.assertEqual(kind("What does a supermarket sell?"), "factual")  # super-market
        self.assertEqual(kind("Is a marketplace listing free?"), "factual")  # market-place
        self.assertEqual(kind("How do I use the comparator tool?"), "factual")  # compar-ator, not "compare"
        self.assertEqual(kind("What are asterisks for?"), "factual")  # aste-risks


class RealCodeEditsStillRouteToTheCtoTests(unittest.TestCase):
    def test_the_original_keywords_and_debug_still_match(self):
        for query in (
            "Add a comment to cto_prompt.py",
            "refactor this script",
            "Fix the bug in the login code",
            "Update the CTO prompt",
            "debug the upload",
        ):
            with self.subTest(query=query):
                self.assertEqual(kind(query, "internal"), "code_edit")
                self.assertEqual(oa.classify_query(query, "internal").suggested_agents, ["cto"])

    def test_an_underscore_is_a_separator_so_file_names_still_match(self):
        self.assertEqual(kind("Rewrite cto_prompt.py", "internal"), "code_edit")
        self.assertEqual(kind("Open the run_script helper", "internal"), "code_edit")

    def test_plurals_and_inflections_still_match(self):
        for query in ("Fix these bugs", "Refactor the scripts", "Tidy the prompts", "Refactoring the auth code", "I commented the code"):
            with self.subTest(query=query):
                self.assertEqual(kind(query, "internal"), "code_edit")

    def test_compound_and_derived_forms_the_substring_test_used_to_catch_still_match(self):
        for query in ("Ship the bugfix", "This is buggy", "Open the debugger", "Review the codebase", "Run the code-review script"):
            with self.subTest(query=query):
                self.assertEqual(kind(query, "internal"), "code_edit")

    def test_strategic_and_analytical_inflections_still_match(self):
        self.assertEqual(kind("Evaluate the expanded market"), "strategic")
        self.assertEqual(kind("Is expanding worth it?"), "strategic")
        self.assertEqual(kind("Marketing viability"), "strategic")
        self.assertEqual(kind("An assessment of feed options"), "analytical")
        self.assertEqual(kind("Compared with last year, how did we do?"), "analytical")

    def test_the_order_is_unchanged_a_real_code_word_still_wins_over_strategic(self):
        self.assertEqual(kind("Refactor the market viability code", "internal"), "code_edit")


class RiskLevelUsesTheSameMatcherTests(unittest.TestCase):
    """'comment' sets the risk level to LOW, and low risk needs no approver, so it must be a real comment and not 'commentary'."""

    def test_a_real_comment_is_low_risk_with_no_approver(self):
        cls = oa.classify_query("Add a comment to cto_prompt.py", "internal")
        self.assertEqual((cls.risk_level, cls.required_approver), ("low", None))

    def test_commentary_in_auth_code_is_medium_risk_and_needs_the_coo(self):
        cls = oa.classify_query("Review the commentary in the auth code", "internal")
        self.assertEqual(cls.query_type, "code_edit")
        self.assertEqual((cls.risk_level, cls.required_approver), ("medium", "coo"))

    def test_refactoring_code_stays_medium(self):
        cls = oa.classify_query("Refactor the auth code", "internal")
        self.assertEqual((cls.risk_level, cls.required_approver), ("medium", "coo"))


class ThePlannerFollowsTheClassifierTests(unittest.TestCase):
    def test_the_doc_example_reaches_the_full_boardroom_at_consultation_the_cto_included(self):
        plan = oa.orchestrator.plan_orchestration("Write a description of the 5-year strategic market plan", "consultation")
        self.assertEqual(plan["classification"]["query_type"], "strategic")
        self.assertEqual(plan["execution_plan"]["agents_in_order"], ["cao", "cmo", "coo", "cto"])  # the CTO joined at consultation (Tier 4: the full executive team)

    def test_tier_caps_are_untouched(self):
        self.assertEqual(oa.TIER_HIERARCHY, {"free": 0, "pro": 1, "enterprise": 2, "consultation": 3, "internal": 4})
        self.assertEqual(oa.spec("cto").min_tier, "consultation")  # was "internal"
        self.assertEqual(oa.spec("cmo").min_tier, "consultation")


if __name__ == "__main__":
    unittest.main()

