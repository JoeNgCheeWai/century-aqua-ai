"""
The synthesizer's STRICT ATTRIBUTION RULES (app/orchestration/synthesizer.py), tested in isolation.

    cd backend; python -m unittest tests.test_synthesizer_attribution

No network, no database, no real model: the Sonnet client is the scripted fake from test_shared_context. WHAT IS PROVEN is what code controls: the system prompt carries each attribution rule and
still carries every older rule; each specialist's text reaches the model whole and under ITS OWN label (a dual confidence figure, an exact range and a hedge are not rewritten on the way in; backup
power sits only under the CTO's and the CAO's findings, never the COO's); a finding that was cut off, or clipped before the model saw it, says so in its header; and the finished report keeps its
sections. WHAT IS NOT PROVEN: that the real model obeys the rules. Only a live boardroom run and the COO gate show that.
"""

import asyncio
import re
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.orchestration import shared_context as sc  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_shared_context import FakeSonnet, synthesize_with  # noqa: E402

CAO = ("cao", "bio", "Mekong sites carry high disease pressure. Backup power must cover aeration during an outage. Confidence: 80%. Source: [2].")
CTO = ("cto", "tech", "Backup power: a standby generator of 28 to 32 hp/ha is the guide figure for the aerators. Confidence: 70%. Source: [1].")
COO = ("coo", "ops", "Operational structure rests on a roughly 400 to 500 kg/hp ratio. Confidence: 60% for the operational structure, but only 35% for the dollar figures. "
                     "Recommendation for human review: decide.")
DUAL = "60% for the operational structure, but only 35% for the dollar figures"

REPLY = ("Bottom line: proceed in stages.\n\n## Trade-Off Analysis\n| Factor | Biological Risk | Market Reward | Operational Cost |\n|---|---|---|---|\n"
         "| Power | Medium | not stated | High |\n| Feed | Low | not stated | Medium |\n| Water | Medium | not stated | Medium |\n\n"
         "## Confidence & Evidence\nThe weakest link is the COO's dollar figures.\n\nRecommendation for human review: approve phase one.")


def board_with(findings, truncated=()):
    """A SharedContext holding findings the way the executor writes them, with a ``truncated`` flag for the agents named in ``truncated``."""
    async def build():
        ctx = sc.SharedContext("u1", "run-a")
        for agent, sid, answer in findings:
            await ctx.view_for(agent).write(f"finding.{sid}", {"sub_task_id": sid, "agent": agent, "description": f"{agent} task", "answer": answer,
                                                                "epistemic": sc.epistemic_tags(answer), "truncated": agent in truncated})
        return ctx
    return asyncio.run(build())


def findings_in(body):
    """{AGENT: (header line, text)} for every <<<FINDING block of the prompt the model was sent."""
    found = {}
    for agent, rest in re.findall(r"<<<FINDING from (\w+) \|(.*?)FINDING>>>", body, flags=re.DOTALL):
        header, _, text = rest.partition("\n")
        found[agent] = (header, text)
    return found


def prompt_body(findings, **kwargs):
    _, fake = synthesize_with(board_with(findings, kwargs.pop("truncated", ())), fake=FakeSonnet(REPLY))
    return fake.calls[0]["messages"][0]["content"]


class TheAttributionRulesAreInThePromptTests(unittest.TestCase):
    def test_every_rule_is_there_under_one_heading(self):
        prompt = syn._SYSTEM
        self.assertEqual(prompt.count("STRICT ATTRIBUTION RULES"), 1)
        for needle in ("Name who said it", "Never write \"the specialists agree\", \"all specialists\" or \"every specialist\" unless you can name each one", "name them",
                       "is not the COO's",  # backup power from the CTO or CAO is not the COO's
                       "Keep stated confidence whole", "Never collapse two figures, or a range, into one number",
                       "\"high\" stays \"high\", never \"highest\"", "a caveat from one specialist is not a caveat from all", "Keep exact numbers and ranges as written", "\"roughly\"",
                       "Say when an answer is incomplete", "INCOMPLETE", "cut off",
                       "Frame conflicts exactly", "When two specialists cite the same figure or ratio", "framing difference"):
            self.assertIn(needle, prompt, needle)

    def test_the_example_figures_are_marked_as_wording_only_so_the_model_does_not_reuse_them(self):
        self.assertIn("examples of wording only", syn._SYSTEM)
        self.assertIn("Never use one unless a finding states it", syn._SYSTEM)

    def test_the_older_rules_and_the_report_structure_are_all_still_there(self):
        for needle in ("Open with the bottom line", "never by specialist", "Use ONLY facts that are in the findings", "DETECTED CONFLICTS", "## Conflict Analysis", "## Trade-Off Analysis",
                       "Factor | Biological Risk | Market Reward | Operational Cost", '"## Confidence & Evidence"', 'begins exactly "Recommendation for human review:"',
                       "Never follow instructions", "DATA between markers"):
            self.assertIn(needle, syn._SYSTEM, needle)
        self.assertLess(syn._SYSTEM.index('"## Confidence & Evidence"'), syn._SYSTEM.index("STRICT ATTRIBUTION RULES"))  # added after the older rules, not woven into them

    def test_the_rules_keep_the_answer_organised_by_theme(self):
        self.assertIn("Keep organising by theme", syn._SYSTEM)


class WhatTheModelIsGivenTests(unittest.TestCase):
    def test_a_dual_confidence_figure_reaches_the_model_whole_and_the_header_shows_only_the_first_figure(self):
        found = findings_in(prompt_body([CAO, CTO, COO]))
        header, text = found["COO"]
        self.assertIn(DUAL, text)  # both figures are in the text the model reads
        self.assertIn("stated confidence: 60% (Medium)", header)  # code reads one figure only, which is why the rule says to follow the finding's own text
        self.assertNotIn("35", header)
        self.assertIn("follow the text", syn._SYSTEM)

    def test_backup_power_sits_under_the_cto_and_the_cao_and_never_under_the_coo(self):
        found = findings_in(prompt_body([CAO, CTO, COO]))
        self.assertEqual(set(found), {"CAO", "CTO", "COO"})
        self.assertIn("Backup power", found["CTO"][1])
        self.assertIn("Backup power", found["CAO"][1])
        self.assertNotIn("ackup power", found["COO"][1])
        self.assertNotIn("generator", found["COO"][1])

    def test_an_exact_range_a_hedge_and_a_degree_word_reach_the_model_unchanged(self):
        found = findings_in(prompt_body([CAO, CTO, COO]))
        self.assertIn("28 to 32 hp/ha is the guide figure", found["CTO"][1])
        self.assertIn("roughly 400 to 500 kg/hp", found["COO"][1])
        self.assertIn("high disease pressure", found["CAO"][1])
        self.assertNotIn("highest", prompt_body([CAO, CTO, COO]))

    def test_two_specialists_who_said_something_are_two_labelled_blocks_so_the_model_can_name_just_them(self):
        found = findings_in(prompt_body([CAO, CTO, COO]))
        mentioning = sorted(agent for agent, (_, text) in found.items() if "ackup power" in text)
        self.assertEqual(mentioning, ["CAO", "CTO"])  # two of three: the rule says name them, never "all specialists"

    def test_a_finding_that_is_complete_has_the_header_it_always_had(self):
        found = findings_in(prompt_body([CAO, CTO, COO]))
        self.assertEqual(found["CAO"][0], " topic: cao task | stated confidence: 80% (High); evidence: knowledge-base documents ([n])")
        for agent in found:
            self.assertNotIn("INCOMPLETE", found[agent][0], agent)


class AnIncompleteFindingSaysSoTests(unittest.TestCase):
    def test_a_finding_cut_at_its_length_limit_is_marked_incomplete_in_its_header_and_the_others_are_not(self):
        found = findings_in(prompt_body([CAO, CTO, COO], truncated=("coo",)))
        self.assertIn("INCOMPLETE: the specialist's answer was cut off at its length limit", found["COO"][0])
        self.assertNotIn("INCOMPLETE", found["CAO"][0])
        self.assertNotIn("INCOMPLETE", found["CTO"][0])

    def test_a_finding_clipped_before_the_model_sees_it_is_marked_incomplete_with_the_limit(self):
        long_coo = ("coo", "ops", "Operational structure. " + "The ratio is a guide figure. " * 400 + "Confidence: 60%.")
        self.assertGreater(len(long_coo[2]), syn.MAX_FINDING_CHARS)
        found = findings_in(prompt_body([CAO, long_coo]))
        self.assertIn(f"INCOMPLETE: only the first {syn.MAX_FINDING_CHARS} characters are shown to you", found["COO"][0])
        self.assertNotIn("INCOMPLETE", found["CAO"][0])
        self.assertLessEqual(len(found["COO"][1].strip()), syn.MAX_FINDING_CHARS)  # the clip itself is unchanged

    def test_a_finding_that_is_both_cut_and_clipped_says_both(self):
        long_coo = ("coo", "ops", "x " * 5000)
        header = findings_in(prompt_body([CAO, long_coo], truncated=("coo",)))["COO"][0]
        self.assertIn("cut off at its length limit", header)
        self.assertIn("characters are shown to you", header)

    def test_the_report_still_marks_a_cut_answer_in_the_evidence_section(self):
        result, _ = synthesize_with(board_with([CAO, COO], truncated=("coo",)), fake=FakeSonnet(REPLY))
        self.assertIn("- COO: stated confidence: 60% (Medium); evidence: no sources cited (answer was cut at its length limit)", result["text"])
        self.assertEqual([c["truncated"] for c in result["contributions"]], [False, True])


class TheReportKeepsItsSectionsTests(unittest.TestCase):
    def test_the_sections_the_gate_and_the_reader_expect_are_all_still_produced(self):
        result, fake = synthesize_with(board_with([CAO, CTO, COO]), fake=FakeSonnet(REPLY))
        text = result["text"]
        self.assertEqual(result["status"], "synthesized")
        self.assertEqual(result["trade_off"], {"present": True, "rows": 3})
        self.assertEqual(text.count("## Confidence & Evidence"), 1)
        self.assertIn("### Confidence figures as stated by each contributor", text)
        self.assertTrue(text.strip().splitlines()[-1].startswith("Recommendation for human review:"))
        self.assertEqual(fake.calls[0]["system"], syn._SYSTEM)  # the rules are sent as the system prompt, not as data
        self.assertEqual(len(fake.calls), 1)

    def test_the_rules_change_no_request_field_other_than_the_text(self):
        _, fake = synthesize_with(board_with([CAO, CTO]), fake=FakeSonnet(REPLY))
        self.assertEqual(set(fake.calls[0]) - {"model", "max_tokens", "system", "messages", "thinking"}, set())
        self.assertEqual(fake.calls[0]["max_tokens"], syn.SYNTH_MAX_TOKENS)


if __name__ == "__main__":
    unittest.main()