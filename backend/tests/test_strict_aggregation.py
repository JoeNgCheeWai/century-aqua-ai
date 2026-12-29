"""
STRICT AGGREGATION: the four ABSOLUTE SYNTHESIS RULES (S1 to S4) in the synthesizer's prompt.

    cd backend; python -m unittest tests.test_strict_aggregation

No network, no model. PROVEN: the four rules are in the prompt, word for word what the owner asked for in substance; they sit right after the role definition AND are the very last text of the user message;
they are the same text in both places; no older line of the prompt tells the model the opposite; the always-on prompt does not mention a flag-only feature; the rules reach the retry's prompt too; and the code checks,
the headers and every earlier rule are still there. NOT PROVEN, and not provable here: that a real model obeys them. Only a live boardroom run and the COO gate show that.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.orchestration import cos_synthesis as cs  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_shared_context import FakeSonnet, synthesize_with  # noqa: E402
from tests.test_synthesizer_attribution import CAO, COO, CTO, REPLY, board_with  # noqa: E402

HEADING = "ABSOLUTE SYNTHESIS RULES (VIOLATION = REJECTION):"
RULE_PHRASES = {
    "S1": ("NO INVENTED CONSENSUS OR GENERALIZATION", "all specialists agree", "each of the five states", "the team recommends", "The CAO states X. The CTO states Y. The CSO states Z."),
    "S2": ("VERBATIM CONSTRAINTS", "EXACT words or as a direct quotation", "qualified aquatic veterinarian and an accredited laboratory", "Never generalise or soften it"),
    "S3": ("NO BLENDED RECOMMENDATIONS", "Never merge recommendations from different specialists", "joint", "The CAO recommends A. The CMO recommends B."),
    "S4": ("NO DRAMATIZED CONFLICT", "Do not overstate a difference", "The CAO focuses on X, while the CTO focuses on Y.", "unless a specialist used that word"),
}


def user_prompt(flag="false", findings=(CAO, CTO, COO)):
    with mock.patch.dict(os.environ, {cs.ENABLE_ENV: flag}):
        _, fake = synthesize_with(board_with(list(findings)), fake=FakeSonnet(REPLY))
    return fake.calls[0]["messages"][0]["content"], fake.calls[0]["system"]


class TheFourRulesAreInThePromptTests(unittest.TestCase):
    def test_each_rule_has_its_label_and_its_key_wording_in_the_rules_block(self):
        self.assertIn(HEADING, syn.SYNTHESIS_RULES)
        for label, phrases in RULE_PHRASES.items():
            self.assertIn(label + ". ", syn.SYNTHESIS_RULES, label)
            for phrase in phrases:
                self.assertIn(phrase, syn.SYNTHESIS_RULES, (label, phrase))

    def test_the_rules_are_in_this_order_s1_then_s2_then_s3_then_s4(self):
        at = [syn.SYNTHESIS_RULES.index(f"S{n}. ") for n in (1, 2, 3, 4)]
        self.assertEqual(at, sorted(at))

    def test_the_block_is_the_system_prompt_once_right_after_the_role_definition(self):
        system = syn._SYSTEM
        self.assertEqual(system.count(HEADING), 1)
        self.assertTrue(system.startswith("ROLE DEFINITION:"))
        self.assertLess(system.index("R5."), system.index(HEADING))
        self.assertLess(system.index(HEADING), system.index("You are the synthesizer"))  # before the long rules, not buried after them
        self.assertLess(system.index(HEADING), system.index("STRICT ATTRIBUTION RULES"))

    def test_the_block_is_the_very_last_text_the_model_reads(self):
        self.assertTrue(syn.FINAL_REMINDER.rstrip().endswith(syn.SYNTHESIS_RULES.rstrip()))
        body, _ = user_prompt()
        self.assertTrue(body.rstrip().endswith(syn.SYNTHESIS_RULES.rstrip()))
        self.assertGreater(body.rindex(HEADING), body.rindex("FINDING>>>"))

    def test_it_is_one_text_in_both_places_so_the_two_can_never_drift(self):
        self.assertIn(syn.SYNTHESIS_RULES, syn._SYSTEM)
        self.assertIn(syn.SYNTHESIS_RULES, syn.FINAL_REMINDER)

    def test_the_rules_reach_the_model_in_the_system_prompt_and_in_the_user_message(self):
        body, system = user_prompt()
        self.assertEqual((system.count(HEADING), body.count(HEADING)), (1, 1))

    def test_the_retry_prompt_still_ends_with_the_rules(self):
        items = syn.items_from_parallel({"results": [{"sub_task_id": "t", "assigned_agent": "cao", "status": "completed", "description": "d", "output": "The CAO says x."},
                                                     {"sub_task_id": "u", "assigned_agent": "coo", "status": "completed", "description": "d", "output": "The COO says y."}]})
        prompt = syn._build_prompt("q", items, [], None, [{"type": "faithfulness", "detail": "an invented consensus"}])
        self.assertTrue(prompt.rstrip().endswith(syn.SYNTHESIS_RULES.rstrip()))
        self.assertLess(prompt.index("<<<REVIEW"), prompt.rindex(HEADING))

    def test_the_rules_bind_with_the_executive_framing_on_too(self):
        body, system = user_prompt("true")
        self.assertEqual((system.count(HEADING), body.count(HEADING)), (1, 1))
        self.assertLess(system.index(HEADING), system.index("EXECUTIVE SYNTHESIS"))  # the rules come BEFORE the Chief of Staff framing, so the framing cannot loosen them
        self.assertTrue(body.rstrip().endswith(syn.SYNTHESIS_RULES.rstrip()))


class NoOlderLineTellsTheModelTheOppositeTests(unittest.TestCase):
    def test_the_conflict_line_no_longer_says_to_treat_each_as_a_real_disagreement(self):
        self.assertNotIn("treat each as a real disagreement", syn._SYSTEM)
        self.assertIn("do not call it a clash or a disagreement yourself", syn._SYSTEM)

    def test_the_theme_line_says_the_four_rules_win_over_smooth_writing(self):
        self.assertIn("S1 to S4 above win over any wish to write smoothly", syn._SYSTEM)

    def test_the_old_consensus_wording_is_not_blessed_anywhere_in_the_prompt(self):
        lowered = syn._SYSTEM.lower()
        self.assertNotIn("join the findings into a joint", lowered)
        self.assertNotIn("combined recommendation of the team", lowered)

    def test_the_always_on_prompt_does_not_name_the_flag_only_ledger(self):
        # the constraint ledger exists only with ENABLE_COS_EXECUTIVE_SYNTHESIS on; the always-on text must not point at something that is not there
        self.assertNotIn("CONSTRAINT LEDGER", syn._SYSTEM)
        self.assertNotIn("CONSTRAINT LEDGER", syn.FINAL_REMINDER)
        self.assertIn("every line of a ledger of constraints if one is given", syn.SYNTHESIS_RULES)


class EverythingEarlierIsStillThereTests(unittest.TestCase):
    def test_every_earlier_block_of_the_system_prompt_is_unchanged_in_kind(self):
        for needle in ("FAITHFUL REPORTER", "STRICT RULES:", "R1.", "R2.", "R3.", "R4.", "R5.", "STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS",
                       "NOVELTY AND FIRST-PRINCIPLES PROTOCOL", "## Trade-Off Analysis", "Z1.", "Z6."):
            self.assertIn(needle, syn._SYSTEM, needle)

    def test_every_earlier_sentence_of_the_reminder_is_unchanged(self):
        for needle in ("REMINDER BEFORE YOU WRITE", "faithful reporter, not an analyst", "Never sum up confidence for several specialists in one sentence",
                       "evidence tags show what the text cites, not what a figure rests on", "Never write the labels INCOMPLETE or CLIPPED", "Do not add a link, a cause or a conclusion that no finding states."):
            self.assertIn(needle, syn.FINAL_REMINDER, needle)

    def test_the_system_prompt_is_the_same_with_the_flag_off_and_carries_the_rules(self):
        with mock.patch.dict(os.environ, {cs.ENABLE_ENV: "false"}):
            self.assertEqual(syn.system_prompt(), syn._SYSTEM)
            self.assertIn(HEADING, syn.system_prompt())

    def test_the_prompt_stays_a_sane_size(self):
        self.assertLess(len(syn._SYSTEM), 17000)  # about 15,000 characters now; a runaway prompt is a regression of its own
        self.assertLess(len(syn.FINAL_REMINDER), 3200)

    def test_the_code_checks_still_run_on_the_models_text(self):
        bad = "Bottom line: go. The CTO is 90% confident. All five findings are marked INCOMPLETE.\n\n## Confidence & Evidence\nFine.\n\nRecommendation for human review: decide."
        result, _ = synthesize_with(board_with([CAO, COO]), fake=FakeSonnet(reply=bad))
        self.assertNotIn("INCOMPLETE", result["text"].split("### Confidence figures")[0])
        self.assertNotIn("CTO is 90%", result["text"])


if __name__ == "__main__":
    unittest.main()
