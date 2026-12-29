"""
The synthesizer's STRICT ATTRIBUTION RULES (app/orchestration/synthesizer.py), tested in isolation.

    cd backend; python -m unittest tests.test_synthesizer_attribution

No network, no database, no real model: the Sonnet client is the scripted fake from test_shared_context. WHAT IS PROVEN is what code controls: the system prompt carries each attribution rule and
still carries every older rule; each specialist's text reaches the model whole and under ITS OWN label (a dual confidence figure, an exact range and a hedge are not rewritten on the way in; backup
power sits only under the CTO's and the CAO's findings, never the COO's); a finding that was cut off, or clipped before the model saw it, says so in its header; and the finished report keeps its
sections. WHAT IS NOT PROVEN: that the real model obeys the rules. Only a live boardroom run and the COO gate show that.
"""

import asyncio
import contextlib
import io
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.models.conflict import Claim, Conflict, ConflictReport  # noqa: E402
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

    def test_a_finding_clipped_before_the_model_sees_it_is_marked_clipped_with_the_limit_and_never_incomplete(self):
        long_coo = ("coo", "ops", "Operational structure. " + "The ratio is a guide figure. " * 400 + "Confidence: 60%.")
        self.assertGreater(len(long_coo[2]), syn.MAX_FINDING_CHARS)
        found = findings_in(prompt_body([CAO, long_coo]))
        # A clip is the SYNTHESIZER's doing, not the specialist's: it used to read INCOMPLETE, which made the model say "all five findings were cut off" for five complete answers.
        self.assertIn(f"CLIPPED: only the first {syn.MAX_FINDING_CHARS} characters of this finding are shown to you", found["COO"][0])
        self.assertIn("NOT a cut-off by the specialist", found["COO"][0])
        self.assertNotIn("INCOMPLETE", found["COO"][0])
        self.assertNotIn("CLIPPED", found["CAO"][0])
        self.assertNotIn("INCOMPLETE", found["CAO"][0])
        self.assertLessEqual(len(found["COO"][1].strip()), syn.MAX_FINDING_CHARS)  # the clip itself is unchanged

    def test_a_finding_that_is_both_cut_and_clipped_says_both(self):
        long_coo = ("coo", "ops", "x " * 5000)
        header = findings_in(prompt_body([CAO, long_coo], truncated=("coo",)))["COO"][0]
        self.assertIn("INCOMPLETE: the specialist's answer was cut off at its length limit", header)  # the specialist's own cut keeps the tag
        self.assertIn("CLIPPED: only the first", header)  # and the synthesizer's clip is named separately
        self.assertEqual(header.count("INCOMPLETE"), 1)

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


CTO_SILENT = ("cto", "tech", "The standby generator should cover the aerators for the length of an outage. Aeration is the critical load.")  # no confidence, no word about disease or connectivity


class TheAbsoluteProhibitionsAreInThePromptTests(unittest.TestCase):
    def rule(self, number):
        """The text of numbered prohibition ``number`` (from its number to the next one, or to the closing note)."""
        start = syn._SYSTEM.index(f"\n{number}. ")
        found = re.search(rf"\n{number + 1}\. |\nThe percentages and phrases", syn._SYSTEM[start + 1:])
        return syn._SYSTEM[start:start + 1 + found.start()]

    def test_the_block_is_there_once_after_the_attribution_rules_and_before_the_closing_quotes(self):
        prompt = syn._SYSTEM
        self.assertEqual(prompt.count("ABSOLUTE PROHIBITIONS"), 1)
        self.assertLess(prompt.index("STRICT ATTRIBUTION RULES"), prompt.index("ABSOLUTE PROHIBITIONS"))
        self.assertIn("stenographer", prompt)
        self.assertIn("delete the sentence", prompt)
        self.assertIn("they override any wish to make the report read smoothly", prompt)
        for number in (1, 2, 3, 4, 5):
            self.assertEqual(prompt.count(f"\n{number}. "), 1, number)

    def test_rule_1_a_confidence_is_given_only_when_the_finding_states_it_and_otherwise_not_stated_by_agent(self):
        rule = self.rule(1)
        for needle in ("No invented confidence", "Confidence not stated", "Never invent, estimate, round, infer or average", "never turn a word such as \"high\" or \"likely\" into a percentage",
                       "must not appear next to that specialist's name", "no confidence stated"):
            self.assertIn(needle, rule, needle)

    def test_rule_2_every_attribution_needs_a_sentence_and_silence_is_not_a_statement(self):
        rule = self.rule(2)
        for needle in ("specific sentence in that specialist's own finding", "echoed", "Do not group specialists", "each of them explicitly made that exact point", "Silence is not a statement",
                       "\"had no data\"", "the findings do not mention it"):
            self.assertIn(needle, rule, needle)

    def test_rule_3_an_incomplete_finding_is_summarised_only_for_what_is_visible(self):
        rule = self.rule(3)
        for needle in ("INCOMPLETE", "summarised only for what is visibly there", "Do not infer, guess or extrapolate", "do not finish a list or a recommendation that stops", "Say what is not visible"):
            self.assertIn(needle, rule, needle)
    def test_rule_4_conflicts_use_only_what_the_findings_say_without_dropping_the_detected_ones(self):
        rule = self.rule(4)
        for needle in ("Compare only claims that are explicitly present in the findings", "Never create a conflict", "You must still address every entry in DETECTED CONFLICTS",
                       "finding does not contain, say that the finding does not state it", "do not use a number that does not match the source"):
            self.assertIn(needle, rule, needle)

    def test_rule_5_a_table_cell_names_a_specialist_only_when_that_specialists_text_supports_it(self):
        rule = self.rule(5)
        for needle in ("Trade-Off Analysis table", "\"(CAO)\"", "only if that specialist's own text supports", "name no specialist in the cell", "\"not stated\"", "The table's columns and rows are unchanged"):
            self.assertIn(needle, rule, needle)

    def test_the_figures_the_prohibitions_show_are_marked_as_not_to_be_used(self):
        tail = syn._SYSTEM[syn._SYSTEM.index("\nThe percentages and phrases"):]
        self.assertIn("show what NOT to write, or wording only", tail)
        self.assertIn("Never use a figure unless a finding states it", tail)

    def test_the_earlier_rules_the_structure_and_the_trade_off_instruction_are_untouched(self):
        for needle in ("STRICT ATTRIBUTION RULES", "Name who said it", "Keep stated confidence whole", "Do not strengthen a claim", "Say when an answer is incomplete", "Frame conflicts exactly",
                       "examples of wording only", "Open with the bottom line", "never by specialist", '"## Confidence & Evidence"', 'begins exactly "Recommendation for human review:"',
                       "Factor | Biological Risk | Market Reward | Operational Cost", "3 to 5 rows", "A \"## Conflict Analysis\" section listing them is added after your answer"):
            self.assertIn(needle, syn._SYSTEM, needle)
        start = syn._SYSTEM.index("- When the question is a decision")
        rule = syn._SYSTEM[start:syn._SYSTEM.index("\n", start)]
        for part in ('write a section headed exactly "## Trade-Off Analysis"', "BEFORE the confidence section", "ONE markdown table", "3 to 5 rows"):
            self.assertIn(part, rule, part)

    def test_the_prompt_is_still_the_system_prompt_and_nothing_else_about_the_request_changed(self):
        _, fake = synthesize_with(board_with([CAO, CTO_SILENT]), fake=FakeSonnet(REPLY))
        self.assertEqual(fake.calls[0]["system"], syn._SYSTEM)
        self.assertEqual(set(fake.calls[0]) - {"model", "max_tokens", "system", "messages", "thinking"}, set())
        self.assertEqual(fake.calls[0]["max_tokens"], syn.SYNTH_MAX_TOKENS)


class WhatTheModelCanCheckItsStatementsAgainstTests(unittest.TestCase):
    def test_a_finding_with_no_stated_confidence_says_so_in_its_header_and_carries_no_percentage(self):
        found = findings_in(prompt_body([CAO, CTO_SILENT]))
        header, text = found["CTO"]
        self.assertIn("stated confidence: no confidence stated", header)
        self.assertNotRegex(header + text, r"\d\s*%")  # nothing in what the model reads gives the CTO a percentage to copy
        self.assertIn("stated confidence: 80% (High)", found["CAO"][0])

    def test_the_code_written_sections_name_the_agent_with_no_stated_confidence_and_invent_nothing(self):
        result, _ = synthesize_with(board_with([CAO, CTO_SILENT]), fake=FakeSonnet(REPLY))
        self.assertIn("- CTO: stated confidence: no confidence stated", result["text"])
        self.assertIn("No confidence stated by: CTO.", result["text"])
        self.assertEqual({c["agent"]: c["confidence_pct"] for c in result["contributions"]}, {"cao": 80, "cto": None})

    def test_topics_a_specialist_never_mentioned_are_not_in_its_finding_so_nothing_there_supports_a_claim_about_them(self):
        found = findings_in(prompt_body([CAO, CTO_SILENT]))
        self.assertIn("disease", found["CAO"][1])
        cto = (found["CTO"][0] + found["CTO"][1]).lower()
        for topic in ("disease", "connectivity", "vietnam", "crop value"):
            self.assertNotIn(topic, cto, topic)

    def test_an_incomplete_finding_is_marked_in_its_header_where_prohibition_3_tells_the_model_to_look(self):
        header = findings_in(prompt_body([CAO, CTO_SILENT], truncated=("cto",)))["CTO"][0]
        self.assertIn("INCOMPLETE", header)
        self.assertIn("INCOMPLETE", syn._SYSTEM[syn._SYSTEM.index("\n3. "):syn._SYSTEM.index("\n4. ")])

# ================================================================================================ the deterministic checks (code, no model)
LOGGER = "app.orchestration.synthesizer"
NOT_STATED = syn.NOT_STATED_CONFIDENCE
TABLE_HEAD = "## Trade-Off Analysis\n| Factor | Biological Risk | Market Reward | Operational Cost |\n|---|---|---|---|\n"
ROWS_PLAIN = "| Power | Medium | not stated | High |\n| Feed | Low | not stated | Medium |\n| Water | Medium | not stated | Medium |\n"
ROWS_TAGGED = ("| Power | High: disease pressure on Mekong sites (CAO) | not stated | Medium: standby generator for the aerators (CTO) |\n"
               "| Feed | Medium: protects crop value (CTO) | High: price-sensitive demand (CMO) | High (COO) |\n"
               "| Water | Medium (CAO) | not stated | Roughly 400 to 500 kg/hp (COO) |\n")
RAW = {"cao": CAO[2], "cto": CTO_SILENT[2], "coo": COO[2], "cmo": "Vietnam demand for tilapia is price-sensitive."}  # the CAO states 80%, the COO 60% and 35%; the CTO and the CMO state none


def reply_with(rows, conf="The weakest link is the COO's dollar figures."):
    return "Bottom line: proceed in stages.\n\n" + TABLE_HEAD + rows + "\n## Confidence & Evidence\n" + conf + "\n\nRecommendation for human review: approve phase one."


def check(text, raw=None):
    """(the corrected text, the correction warnings as written) for one direct call of the check."""
    with mock.patch.object(syn.logger, "warning") as warn:
        out = syn.validate_and_correct_attributions(text, RAW if raw is None else raw)
    return out, [call.args[0] % call.args[1:] for call in warn.call_args_list]


def synthesize_checked(findings, reply, truncated=(), **kwargs):
    """(result, the CORRECTION warnings) of a whole synthesis with the scripted model. Other warnings (a missing thinking setting in this environment) are not ours."""
    with mock.patch.object(syn.logger, "warning") as warn:
        result, fake = synthesize_with(board_with(findings, truncated), fake=FakeSonnet(reply), **kwargs)
    return result, [call.args[0] % call.args[1:] for call in warn.call_args_list if "corrected" in call.args[0]]


class TheConfidenceCheckTests(unittest.TestCase):
    def test_an_invented_percentage_beside_a_specialist_becomes_not_stated_by_agent(self):
        for text in ("CTO 70% sure it works", "CTO (70%) says go", "The CTO: 70%.", "the CTO at 70% confidence", "CTO 70% (High)", "CTO confidence is 70%"):
            out, logs = check(text)
            self.assertIn(NOT_STATED, out, text)
            self.assertNotIn("70%", out, text)
            self.assertEqual(len(logs), 1, text)
            self.assertIn("agent=CTO", logs[0])

    def test_the_common_shapes_read_naturally_after_the_correction(self):
        self.assertEqual(check("CTO (70%) says go")[0], "CTO (" + NOT_STATED + ") says go")
        self.assertEqual(check("The CTO: 70%.")[0], "The CTO: " + NOT_STATED + ".")
        self.assertEqual(check("CAO confidence is 75%")[0], "CAO " + NOT_STATED)
        self.assertEqual(check("CTO 70%\r\nnext")[0], "CTO " + NOT_STATED + "\r\nnext")  # the line break after it is kept

    def test_a_figure_the_specialist_states_is_left_alone_and_silent(self):
        for text in ("CAO confidence is 80%", "COO states 60% for structure and 35% for figures", "the CAO at 80%.", "CAO 80%", "CAO (80%)", "the COO's 35%."):
            out, logs = check(text)
            self.assertEqual((out, logs), (text, []), text)

    def test_rounding_a_range_end_a_percent_word_and_a_fraction_count_as_the_finding_stating_it(self):
        raw = {"cto": "Confidence: 0.7. Survival was 60-65% in trials.", "cmo": "I am 55 percent sure.", "cao": CAO[2]}
        for text in ("CTO 70%.", "CTO 65%.", "CTO 60%.", "CMO 55%.", "CAO 80.2%."):
            self.assertEqual(check(text, raw), (text, []), text)
        for text in ("CTO 62%.", "CAO 81%.", "CMO 56%."):  # between the two ends of a range, or a point off: not stated
            out, logs = check(text, raw)
            self.assertIn(NOT_STATED, out, text)
            self.assertEqual(len(logs), 1, text)

    def test_only_a_figure_beside_the_label_is_a_confidence(self):
        for text in ("COO plans a 30% water exchange", "COO 30% water exchange", "The CTO flagged 3 risks, 70% of cost is feed", "CAO 20% mortality in trials", "Weakest stated link: CAO at 80%."):
            self.assertEqual(check(text), (text, []), text)

    def test_only_the_capital_labels_are_agents(self):
        self.assertEqual(check("the coo 70%."), ("the coo 70%.", []))  # the English word is not the COO

    def test_a_figure_beside_a_specialist_with_no_finding_at_all_goes(self):
        for raw in (RAW, {}):
            out, logs = check("CSO 40%.", raw)
            self.assertEqual((out, len(logs)), ("CSO " + NOT_STATED + ".", 1))

    def test_each_label_in_a_sentence_is_judged_on_its_own_figure(self):
        out, logs = check("the CTO's 70% and the CAO's 80%")
        self.assertEqual(out, "the CTO's " + NOT_STATED + " and the CAO's 80%")
        self.assertEqual(len(logs), 1)

    def test_with_two_labels_before_the_word_confidence_the_figure_belongs_to_the_nearer_one(self):
        backed = {**RAW, "cmo": RAW["cmo"] + " Confidence: 55%."}
        self.assertEqual(check("CAO and CMO confidence 55%", backed), ("CAO and CMO confidence 55%", []))
        out, logs = check("CAO and CMO confidence 55%")  # the CMO states none
        self.assertEqual((out, len(logs)), ("CAO and CMO " + NOT_STATED, 1))

    def test_the_warning_names_the_agent_and_the_figure_and_never_the_surrounding_text(self):
        _, logs = check("The standby plan is solid and the CTO is 70% sure it works")
        self.assertEqual(logs, ["synthesizer: corrected an invented confidence (agent=CTO, figure=70%): the agent's finding does not state it"])


class TheTableCheckTests(unittest.TestCase):
    def test_a_tag_whose_claim_is_not_in_that_specialists_finding_becomes_not_stated(self):
        out, logs = check(TABLE_HEAD + ROWS_TAGGED)
        self.assertIn("protects crop value (Not stated)", out)
        self.assertNotIn("protects crop value (CTO)", out)
        self.assertEqual(len(logs), 1)
        self.assertIn("agent=CTO", logs[0])
        self.assertIn("row=2", logs[0])
        self.assertNotIn("crop value", logs[0])  # the claim itself is never logged

    def test_tags_that_the_finding_supports_are_kept(self):
        out, _ = check(TABLE_HEAD + ROWS_TAGGED)
        for kept in ("disease pressure on Mekong sites (CAO)", "standby generator for the aerators (CTO)", "price-sensitive demand (CMO)", "Roughly 400 to 500 kg/hp (COO)"):
            self.assertIn(kept, out, kept)

    def test_a_cell_with_nothing_to_check_keeps_its_tag(self):
        out, logs = check(TABLE_HEAD + ROWS_TAGGED)
        self.assertIn("| High (COO) |", out)  # only a level beside the tag: no claim to look for
        self.assertIn("| Medium (CAO) |", out)
        self.assertEqual(len(logs), 1)

    def test_a_fair_paraphrase_keeps_its_tag(self):
        row = "| Power | Medium: standby generator cover (CTO) | not stated | High |\n"
        self.assertEqual(check(TABLE_HEAD + row), (TABLE_HEAD + row, []))

    def test_a_group_tag_keeps_only_the_backed_specialists_and_a_wholly_unbacked_one_becomes_not_stated(self):
        out, logs = check(TABLE_HEAD + "| Risk | Disease pressure on Mekong sites (CAO, CTO) | not stated | High |\n")
        self.assertIn("sites (CAO) |", out)
        self.assertEqual(len(logs), 1)
        out, logs = check(TABLE_HEAD + "| Risk | Quarterly dividend policy (CAO, CTO) | not stated | High |\n")
        self.assertIn("policy (Not stated) |", out)
        self.assertEqual(len(logs), 2)

    def test_the_header_the_separator_the_shape_and_everything_outside_the_table_are_untouched(self):
        text = "Intro (CTO) line.\n\n" + TABLE_HEAD + ROWS_TAGGED + "After (CTO) text.\n\n## Confidence & Evidence\nBody (CTO).\n"
        out, _ = check(text)
        self.assertTrue(out.startswith("Intro (CTO) line."))
        self.assertIn(TABLE_HEAD, out)
        for outside in ("After (CTO) text.", "Body (CTO)."):
            self.assertIn(outside, out)
        self.assertEqual(syn.trade_off_table(out), {"present": True, "rows": 3})

    def test_a_text_with_no_table_or_a_table_with_no_tags_comes_back_identical(self):
        for text in ("No table here, but the CTO (CTO) said so.", REPLY, TABLE_HEAD + ROWS_PLAIN):
            self.assertEqual(check(text), (text, []), text)


class TheChecksAreSafeTests(unittest.TestCase):
    def test_anything_that_is_not_text_or_not_a_dict_comes_back_as_it_was(self):
        self.assertIsNone(syn.validate_and_correct_attributions(None, RAW))
        self.assertEqual(syn.validate_and_correct_attributions("", RAW), "")
        self.assertEqual(syn.validate_and_correct_attributions("CTO 70%.", None), "CTO 70%.")
        self.assertEqual(syn.validate_and_correct_attributions("CTO 70%.", ["x"]), "CTO 70%.")
        self.assertEqual(syn.validate_and_correct_attributions(7, RAW), 7)

    def test_a_finding_that_is_not_text_counts_as_stating_nothing(self):
        out, logs = check("CAO 80%.", {"cao": None, "cto": 5})
        self.assertEqual((out, len(logs)), ("CAO " + NOT_STATED + ".", 1))

    def test_a_check_that_breaks_returns_the_models_text_and_logs_the_error_type_only(self):
        with mock.patch.object(syn, "_correct_confidences", side_effect=RuntimeError("SECRET-DETAIL")), self.assertLogs(LOGGER, level="WARNING") as logs:
            out = syn.validate_and_correct_attributions("CTO 70%.", RAW)
        self.assertEqual(out, "CTO 70%.")
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("SECRET-DETAIL", "\n".join(logs.output))

    def test_the_same_text_gives_the_same_answer_every_time_and_a_corrected_text_is_stable(self):
        text = reply_with(ROWS_TAGGED, "The weakest link is the CTO at 70%.")
        first, _ = check(text)
        self.assertEqual(check(text)[0], first)
        self.assertEqual(check(first), (first, []))  # a second pass finds nothing more to correct


class TheChecksAreWiredIntoTheSynthesisTests(unittest.TestCase):
    def test_an_invented_cto_percentage_in_the_models_text_never_reaches_the_report(self):
        result, logs = synthesize_checked([CAO, CTO_SILENT], reply_with(ROWS_PLAIN, "The weakest link is the CTO at 70%."))
        self.assertEqual(result["status"], "synthesized")
        self.assertIn("CTO " + NOT_STATED, result["text"])
        self.assertNotIn("70%", result["text"])
        self.assertEqual(len(logs), 1)
        self.assertIn("agent=CTO", logs[0])
        self.assertIn("- CAO: stated confidence: 80% (High)", result["text"])  # code's own figures are as they were
        self.assertIn("- CTO: stated confidence: no confidence stated", result["text"])

    def test_a_hallucinated_cto_table_tag_becomes_not_stated_in_the_report(self):
        result, logs = synthesize_checked([CAO, CTO_SILENT, COO], reply_with(ROWS_TAGGED.replace("price-sensitive demand (CMO)", "not stated")))  # the COO is on the board, so its tag is backed
        self.assertIn("protects crop value (Not stated)", result["text"])
        self.assertIn("standby generator for the aerators (CTO)", result["text"])
        self.assertEqual(result["trade_off"], {"present": True, "rows": 3})
        self.assertEqual(len(logs), 1)

    def test_valid_attributions_come_through_exactly_as_the_model_wrote_them_and_with_no_correction_logged(self):
        rows = "| Power | High: disease pressure on Mekong sites (CAO) | not stated | Medium: standby generator for the aerators (CTO) |\n| Feed | Low | not stated | Medium |\n"
        reply = reply_with(rows, "The CAO states 80%. The CTO gave no confidence.")
        result, logs = synthesize_checked([CAO, CTO_SILENT], reply)
        items, gaps = syn.contributions(asyncio.run(board_with([CAO, CTO_SILENT]).get_all_findings()))
        self.assertEqual(result["text"], syn.assemble(reply, items, gaps))
        self.assertEqual(logs, [])

    def test_the_check_runs_before_code_writes_its_own_sections_so_the_code_written_conflict_section_is_not_touched(self):
        report = ConflictReport(conflicts=[Conflict(Claim("cao", "fact", "A.", 0.9, "x"), Claim("cto", "fact", "B.", 0.7, "y"), "direct_contradiction", "high", "They differ.")],
                                summary="s", has_conflicts=True)
        result, logs = synthesize_checked([CAO, CTO_SILENT], reply_with(ROWS_PLAIN), conflict_report=report)
        # The section shows what each SPECIALIST stated (the CAO's own 80%; the CTO stated none), never the detector's 0.9 and 0.7. Code wrote these figures AFTER the check, and the check did not touch them.
        self.assertIn("CAO (fact, stated confidence 80%): A.", result["text"])
        self.assertIn("CTO (fact, stated confidence: Not stated): B.", result["text"])
        self.assertNotIn("90%", result["text"])
        self.assertNotIn("70%", result["text"])
        self.assertEqual(logs, [])

    def test_the_check_reads_the_whole_finding_not_the_clipped_copy_the_model_was_shown(self):
        long_cao = ("cao", "bio", "Site notes. " * 600 + "Confidence: 80%.")  # the figure sits past the 6000-character clip
        self.assertNotIn("80%", findings_in(prompt_body([long_cao, CTO_SILENT]))["CAO"][1])
        result, logs = synthesize_checked([long_cao, CTO_SILENT], reply_with(ROWS_PLAIN, "The CAO states 80%."))
        self.assertIn("The CAO states 80%.", result["text"])
        self.assertEqual(logs, [])

    def test_an_agent_with_two_findings_may_be_credited_with_either_of_their_figures(self):
        two = [("cao", "a", "Water quality. Confidence: 80%."), ("cao", "b", "Disease risk. Confidence: 55%.")]
        result, logs = synthesize_checked(two, reply_with(ROWS_PLAIN, "The CAO is at 55%."))
        self.assertIn("The CAO is at 55%.", result["text"])
        self.assertEqual(logs, [])

    def test_the_specialists_own_words_in_the_labelled_join_fallback_are_never_edited(self):
        said = ("cao", "bio", "Our view. CTO 70%. Confidence: 80%.")  # the CAO wrote this about the CTO; it is the CAO's text, not the model's
        with mock.patch.object(syn.logger, "warning"):
            result, _ = synthesize_with(board_with([said, CTO_SILENT]), fake=FakeSonnet(error=TimeoutError("slow")))
        self.assertEqual(result["status"], "fallback_join")
        self.assertIn("Our view. CTO 70%. Confidence: 80%.", result["text"])

    def test_the_prompt_rules_are_still_the_first_line_of_defence(self):
        for needle in ("STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "Confidence not stated", "Table attribution"):
            self.assertIn(needle, syn._SYSTEM, needle)

    def test_the_check_adds_no_model_call_and_changes_no_field_of_the_request(self):
        _, fake = synthesize_with(board_with([CAO, CTO_SILENT]), fake=FakeSonnet(reply_with(ROWS_PLAIN, "The CTO at 70%.")))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["system"], syn._SYSTEM)
        self.assertEqual(set(fake.calls[0]) - {"model", "max_tokens", "system", "messages", "thinking"}, set())

# ================================================================================================ round 3: the confidence block, false negatives, and per-agent table tags
from app.orchestration import shared_context as shared  # noqa: E402

CAO_RUN = ("cao", "bio", "Recommendation for CEO review: confidence is below 60% on the Vietnam-specific numbers, so please decide.\n\nBottom line. Overall confidence is about 65% that the concept is viable "
                         "and about 45% on the production numbers. Source: [1].")
CTO_SRAC = ("cto", "tech", "Use the SRAC biofloc publication: standby power covers the aerators. Confidence: 65%.")
CMO_MKT = ("cmo", "mkt", "Vietnam demand for tilapia is price-sensitive. Confidence: 55%. Source: [3].")
COO_OPS = ("coo", "ops", "Premium export price is the main upside. Cold-chain cost is high. Confidence: 60%.")
RAW3 = {"cto": CTO_SRAC[2], "cao": "Disease pressure is high on Mekong sites. Source: general knowledge.", "cmo": CMO_MKT[2], "coo": COO_OPS[2]}
HEAD3 = "## Trade-Off Analysis\n| Factor | Biological Risk | Market Reward | Operational Cost |\n|---|---|---|---|\n"


class TheConfidenceTheBlockStatesIsTheAnswersOwnTests(unittest.TestCase):
    """The run showed the code-written block giving the CAO 60% while its answer, and the memo, said 65%: the shared reader took the first "confidence ... NN%" it met, which was a THRESHOLD."""

    def test_a_threshold_is_not_a_stated_figure(self):
        self.assertEqual(shared.stated_confidence(CAO_RUN[2]), 65)
        for text in ("My confidence is below 60% here.", "Confidence stays under 70%.", "Confidence of at least 80% is needed.", "Confidence is above 50%.", "Our confidence is on the 60% line."):
            self.assertIsNone(shared.stated_confidence(text), text)

    def test_the_overall_figure_wins_and_otherwise_the_first_figure_stands_as_before(self):
        self.assertEqual(shared.stated_confidence("Confidence: 60% for the operational structure, but only 35% for the dollar figures."), 60)  # the headline, as before
        self.assertEqual(shared.stated_confidence("Confidence: 58%. Overall confidence is 45%."), 45)
        self.assertEqual(shared.stated_confidence("Overall confidence is about 45%, which is below the 60% line."), 45)
        self.assertEqual(shared.stated_confidence("I am 70% confident in this."), 70)
        self.assertEqual(shared.stated_confidence("Analysis [1]. Confidence: 62%. Recommendation for human review: x."), 62)
        for bad in (None, 7, "", [], {}, "Confidence: 140%."):
            self.assertIsNone(shared.stated_confidence(bad), repr(bad))

    def test_the_epistemic_tags_use_it_so_the_header_the_block_and_the_contributions_all_say_65(self):
        self.assertEqual(shared.epistemic_tags(CAO_RUN[2])["confidence_pct"], 65)
        found = findings_in(prompt_body([CAO_RUN, CTO_SRAC]))
        self.assertIn("stated confidence: 65% (Medium)", found["CAO"][0])
        result, _ = synthesize_with(board_with([CAO_RUN, CTO_SRAC]), fake=FakeSonnet(REPLY))
        self.assertIn("- CAO: stated confidence: 65% (Medium)", result["text"])
        self.assertEqual({c["agent"]: c["confidence_pct"] for c in result["contributions"]}, {"cao": 65, "cto": 65})

    def test_the_weakest_link_line_is_worked_out_from_the_figures_the_block_shows(self):
        result, _ = synthesize_with(board_with([CAO_RUN, CMO_MKT]), fake=FakeSonnet(REPLY))
        self.assertIn("Weakest stated link: CMO at 55%.", result["text"])  # not CAO at 60%, which was a threshold

    def test_the_block_does_not_contradict_the_models_text_when_the_model_reads_the_same_figure(self):
        reply = "Bottom line: go.\n\n## Confidence & Evidence\nThe CAO states 65% overall.\n\nRecommendation for human review: decide."
        result, logs = synthesize_checked([CAO_RUN, CTO_SRAC], reply)
        self.assertIn("The CAO states 65% overall.", result["text"])
        self.assertIn("- CAO: stated confidence: 65% (Medium)", result["text"])
        self.assertEqual(logs, [])

    def test_the_figures_the_finding_states_still_back_a_matching_figure_in_the_models_text(self):
        out, logs = check("The CAO is 45% sure of the production numbers.", {"cao": CAO_RUN[2]})
        self.assertEqual((out, logs), ("The CAO is 45% sure of the production numbers.", []))  # 45% is in the finding, so it is not invented

    def test_the_constitutional_score_reader_is_left_as_it_was(self):
        from app.governance.scoring import extract_confidence

        self.assertEqual(extract_confidence("Analysis. Confidence: 62%."), 62)  # the score's own reader, used by score_response, is unchanged


class TheSourceReaderTests(unittest.TestCase):
    def test_a_marker_a_named_publication_a_link_and_an_author_year_are_sources(self):
        for text in ("Per the trial [1].", "Per memory [M2].", "The SRAC biofloc publication gives 15 kg per cubic metre.", "Growth is 6 months (Boyd 2017).", "See https://example.org/study.",
                     "Smith et al. found it.", "Sources: the FAO yearbook"):
            self.assertTrue(shared.cites_sources(text), text)

    def test_general_knowledge_a_retrieved_footer_a_role_label_and_a_date_are_not(self):
        for text in ("This is general knowledge.", "Tilapia like warm water.", "Source: general knowledge.", "Plan it with the CTO (CTO 2026).", "Due in the quarter (March 2027).", "",
                     "Tilapia like warm water.\n\n---\nKnowledge base documents retrieved for this answer:\n- The SRAC biofloc publication (public literature, p. 1)"):
            self.assertFalse(shared.cites_sources(text), text)
        self.assertFalse(shared.cites_sources(None))

    def test_a_named_publication_is_recorded_as_evidence_so_the_header_does_not_say_no_sources_cited(self):
        tags = shared.epistemic_tags(CTO_SRAC[2])
        self.assertEqual(tags["evidence"], ["named publications or links"])
        self.assertIn("evidence: named publications or links", findings_in(prompt_body([CTO_SRAC, CAO]))["CTO"][0])
        self.assertEqual(shared.epistemic_tags("Per the trial [1]. general knowledge.")["evidence"], ["knowledge-base documents ([n])", "general knowledge"])  # as before


class TheFalseNegativeCheckTests(unittest.TestCase):
    def test_cites_no_sources_is_corrected_when_the_finding_cites_one(self):
        for text, want in (("The CTO cites no sources.", "The CTO cites sources."), ("The CTO cited no sources, so treat it as general knowledge.", "The CTO cited sources, so treat it as general knowledge."),
                           ("The CTO did not cite any sources.", "The CTO cited sources."), ("The CTO gave no source at all.", "The CTO gave a source."),
                           ("The CTO offers analysis without citations.", "The CTO offers analysis with citations.")):
            out, logs = check(text, RAW3)
            self.assertEqual(out, want, text)
            self.assertEqual(logs, ["synthesizer: corrected a false negative claim (agent=CTO, claim=no sources): the agent's finding contradicts it"], text)

    def test_the_correction_is_true_to_the_finding_it_names_the_srac_publication_the_cto_did_cite(self):
        self.assertIn("SRAC biofloc publication", RAW3["cto"])
        self.assertTrue(shared.cites_sources(RAW3["cto"]))
        self.assertEqual(check("Memo: the CTO cites no sources.", RAW3)[0], "Memo: the CTO cites sources.")

    def test_a_true_negative_is_left_alone_and_silent(self):
        for text in ("The CAO cites no sources.", "The CSO cites no sources.", "The CAO states no confidence."):  # the CAO's only source is general knowledge; the CSO has no finding
            self.assertEqual(check(text, RAW3), (text, []), text)
        self.assertEqual(check("The CMO states no confidence.", {**RAW3, "cmo": "Demand is price-sensitive. Source: [3]."}), ("The CMO states no confidence.", []))

    def test_a_qualified_or_grouped_negative_is_not_judged(self):
        # "no sources FOR the Vietnam figures" is narrower than a finding can contradict; a group claim is not about one specialist. Both stay exactly as the model wrote them.
        for text in ("The CTO cites no sources for the Vietnam figures.", "The CTO cites no sources on Vietnam.", "The CTO cites no sources beyond the SRAC document.", "The CTO cites no sources for this.",
                     "The CTO states no confidence figure for the Vietnam numbers.", "The CMO and CTO cite no sources.", "The CTO, CMO cite no sources."):
            self.assertEqual(check(text, RAW3), (text, []), text)

    def test_states_no_confidence_is_corrected_to_the_figure_the_finding_states(self):
        for text, want in (("The CTO states no confidence.", "The CTO states a confidence of 65%."), ("The CTO did not state a confidence figure.", "The CTO stated a confidence figure of 65%."),
                           ("No confidence figure was given by the CTO.", "Confidence figure of 65% was given by the CTO.")):
            out, logs = check(text, RAW3)
            self.assertEqual(out, want, text)
            self.assertEqual(logs, ["synthesizer: corrected a false negative claim (agent=CTO, claim=no confidence): the agent's finding contradicts it"], text)

    def test_the_figure_it_writes_is_the_shared_readers_figure_not_a_threshold(self):
        out, _ = check("The CAO states no confidence.", {"cao": CAO_RUN[2]})
        self.assertEqual(out, "The CAO states a confidence of 65%.")

    def test_did_not_mention_is_corrected_only_when_one_sentence_of_the_finding_holds_the_whole_topic(self):
        out, logs = check("The CTO did not mention standby power.", RAW3)
        self.assertEqual((out, len(logs)), ("The CTO mentioned standby power.", 1))
        self.assertIn("claim=no mention", logs[0])
        self.assertEqual(check("The CTO makes no mention of aeration.", RAW3)[0], "The CTO mentions aeration.")
        for text in ("The CTO did not mention disease.", "The CTO did not mention standby generators and disease."):  # absent, or only half of it there
            self.assertEqual(check(text, RAW3), (text, []), text)
        self.assertEqual(check("The CAO did not mention disease.", RAW3)[0], "The CAO mentioned disease.")

    def test_an_agent_with_no_finding_cannot_be_contradicted(self):
        self.assertEqual(check("The CSO cites no sources and states no confidence.", RAW3), ("The CSO cites no sources and states no confidence.", []))

    def test_the_warning_never_carries_the_models_words(self):
        _, logs = check("The CTO did not mention standby power, a secret plan.", RAW3)
        for line in logs:
            self.assertNotIn("standby", line)
            self.assertNotIn("secret", line)

    def test_a_corrected_text_is_stable_and_the_wired_report_carries_the_correction(self):
        text = "The CTO cites no sources and the CAO is 45% sure."
        first, _ = check(text, {**RAW3, "cao": CAO_RUN[2]})
        self.assertEqual(check(first, {**RAW3, "cao": CAO_RUN[2]}), (first, []))
        reply = reply_with(ROWS_PLAIN, "The CTO cites no sources.")
        result, logs = synthesize_checked([CAO, CTO_SRAC], reply)
        self.assertIn("The CTO cites sources.", result["text"])
        self.assertNotIn("The CTO cites no sources.", result["text"])
        self.assertEqual(len(logs), 1)
        self.assertIn("- CTO: stated confidence: 65% (Medium); evidence: named publications or links", result["text"])

    def test_the_checks_run_the_false_negative_first_so_a_figure_it_writes_is_itself_checked(self):
        # the finding states 65%; the rewrite writes 65%, which the confidence check then finds backed: no second correction
        result, logs = synthesize_checked([CAO, CTO_SRAC], reply_with(ROWS_PLAIN, "The CTO states no confidence."))
        self.assertIn("The CTO states a confidence of 65%.", result["text"])
        self.assertEqual(len(logs), 1)


class TheEachAgentInATagIsJudgedAloneTests(unittest.TestCase):
    CELL = "| Price | not stated | {} | High |\n"

    def row(self, claim_and_tags):
        return check(HEAD3 + self.CELL.format(claim_and_tags), RAW3)

    def test_a_group_tag_drops_the_agent_whose_finding_does_not_back_the_claim_and_keeps_the_one_that_does(self):
        out, logs = self.row("Cold-chain export price (COO, CMO)")  # the COO's text says cold-chain cost and export price; the CMO's only shares the word price
        self.assertIn("Cold-chain export price (COO) |", out)
        self.assertEqual(len(logs), 1)
        self.assertIn("agent=CMO", logs[0])
        self.assertNotIn("agent=COO", logs[0])

    def test_one_shared_word_is_not_support_for_a_longer_claim(self):
        out, logs = self.row("Coastal price shock (CMO)")  # the CMO's finding shares only the word price with this three-word claim
        self.assertEqual((out.count("(Not stated)"), len(logs)), (1, 1))
        out, logs = self.row("Premium export margin (CMO)")  # none of these words is in the CMO's finding
        self.assertEqual((out.count("(Not stated)"), len(logs)), (1, 1))

    def test_a_group_tag_both_back_is_untouched_and_one_neither_backs_becomes_not_stated(self):
        both = {**RAW3, "cmo": RAW3["cmo"] + " Premium export price is the upside."}  # now the CMO's finding says it too
        cell = HEAD3 + self.CELL.format("Premium export price upside (COO, CMO)")
        self.assertEqual(check(cell, both), (cell, []))
        out, logs = self.row("Quarterly dividend policy (COO, CMO)")
        self.assertIn("policy (Not stated) |", out)
        self.assertEqual(len(logs), 2)

    def test_every_separator_a_model_uses_is_split_and_each_agent_is_still_judged_alone(self):
        for joined in ("(COO, CMO)", "(COO; CMO)", "(COO + CMO)", "(COO & CMO)", "(COO/CMO)", "(COO and CMO)"):
            out, logs = self.row("Cold-chain export margin " + joined)
            self.assertIn("margin (COO) |", out, joined)
            self.assertEqual(len(logs), 1, joined)
            self.assertIn("agent=CMO", logs[0], joined)

    def test_adjacent_tags_share_the_one_claim_and_each_is_judged_alone(self):
        out, logs = self.row("Cold-chain export margin (COO) (CMO)")
        self.assertIn("margin (COO) (Not stated) |", out)
        self.assertEqual(len(logs), 1)

    def test_a_claim_of_one_distinctive_word_needs_only_that_word_and_a_levels_only_cell_is_left_alone(self):
        out, logs = self.row("Premium (COO, CMO)")  # one word: the COO's finding has it, the CMO's does not
        self.assertIn("Premium (COO) |", out)
        self.assertEqual(len(logs), 1)
        self.assertIn("agent=CMO", logs[0])
        out, logs = self.row("High (COO, CMO)")
        self.assertEqual((out, logs), (HEAD3 + self.CELL.format("High (COO, CMO)"), []))  # only a level beside the tag: nothing to check

    def test_the_prose_around_the_table_and_the_table_shape_are_untouched(self):
        text = "Prose: the COO and CMO (COO, CMO) agree.\n\n" + HEAD3 + self.CELL.format("Cold-chain export margin (COO, CMO)") + "\n## Confidence & Evidence\nBody (COO, CMO).\n"
        out, _ = check(text, RAW3)
        self.assertTrue(out.startswith("Prose: the COO and CMO (COO, CMO) agree."))
        self.assertIn("Body (COO, CMO).", out)
        self.assertEqual(syn.trade_off_table(out), {"present": True, "rows": 1})

    def test_the_wired_report_carries_the_split_tags(self):
        rows = "| Price | not stated | Cold-chain export margin (COO, CMO) | High |\n| Feed | Low | not stated | Medium |\n| Water | Medium | not stated | Medium |\n"
        result, logs = synthesize_checked([COO_OPS, CMO_MKT], reply_with(rows))
        self.assertIn("margin (COO) |", result["text"])
        self.assertEqual(len(logs), 1)


# ================================================================================================ round 5: the six zero-tolerance prohibitions (Z1 to Z6)
CAO_GEO = ("cao", "bio", "Geosmin and MIB are a risk in biofloc ponds. Confidence: 70%.")
CMO_RANK = ("cmo", "mkt", "Markets in order: Japan, Korea, Singapore. Treat these as a ranking. A price premium is possible for clean-tasting fish. Confidence: 55%.")
CSO_FULL = ("cso", "sci", "Strain notes are complete here. Confidence: 60%.")
COO_EXPORT = ("coo", "ops", "Export compliance is covered: the plant needs a food-safety licence. Cold-chain cost is high. Confidence: 45%.")
CTO_62 = ("cto", "tech", "Use the SRAC biofloc publication. Confidence: 62%.")


class TheZeroTolerancePromptTests(unittest.TestCase):
    def zone(self, number):
        """The text of zero-tolerance rule Z<number> (up to the next one, or to the end of the prompt)."""
        start = syn._SYSTEM.index(f"\nZ{number}. ")
        found = re.search(rf"\nZ{number + 1}\. ", syn._SYSTEM[start + 1:])
        return syn._SYSTEM[start:start + 1 + found.start()] if found else syn._SYSTEM[start:]

    def test_z1_truncation_is_claimed_only_for_a_finding_whose_header_carries_the_incomplete_tag(self):
        prompt = syn._SYSTEM
        self.assertEqual(prompt.count("ZERO-TOLERANCE PROHIBITIONS"), 1)  # the earlier blocks keep their own names and numbers: this one is Z1 to Z6, after them
        self.assertLess(prompt.index("ABSOLUTE PROHIBITIONS"), prompt.index("ZERO-TOLERANCE PROHIBITIONS"))
        for number in range(1, 7):
            self.assertEqual(prompt.count(f"\nZ{number}. "), 1, number)
        for needle in ("No false truncation claims", "ONLY when that finding's own header carries the tag INCOMPLETE", "do not mention truncation", "never write that all the findings were cut off"):
            self.assertIn(needle, self.zone(1), needle)
        found = findings_in(prompt_body([CAO_GEO, CSO_FULL, COO_EXPORT], truncated=("coo",)))
        self.assertIn("INCOMPLETE", found["COO"][0])
        for whole in ("CAO", "CSO"):  # nothing in a whole finding's header lets the model call it cut off
            self.assertNotIn("INCOMPLETE", found[whole][0], whole)

    def test_z2_no_recommendation_or_framing_is_given_to_a_specialist_who_did_not_use_it(self):
        for needle in ("No invented recommendations or framing", "unless that specialist's finding uses that concept", "the memo's own framing", "lighter start", "partner processor", "leave it out"):
            self.assertIn(needle, self.zone(2), needle)
        coo = findings_in(prompt_body([COO_EXPORT, CTO_62]))["COO"]
        for invented in ("partner processor", "lighter start", "recommend"):
            self.assertNotIn(invented, (coo[0] + coo[1]).lower(), invented)  # nothing in the COO's finding the model could honestly hand to it

    def test_z3_two_ideas_no_single_finding_links_stay_unlinked(self):
        for needle in ("No unsupported inferences or links", "do not link them", "never credit the link to that specialist", "two separate facts, not a contradiction"):
            self.assertIn(needle, self.zone(3), needle)
        found = findings_in(prompt_body([CAO_GEO, CMO_RANK]))
        self.assertIn("Geosmin", found["CAO"][1])
        self.assertIn("premium", found["CMO"][1])
        for agent, (_, text) in found.items():
            self.assertFalse("geosmin" in text.lower() and "premium" in text.lower(), agent)  # the two ideas sit in two findings, so the model has no link to quote


    def test_z4_a_topic_that_is_in_the_finding_is_never_reported_as_missing_from_it(self):
        for needle in ("No false negative claims", "present in its finding", "look for the topic in that finding", "AND the topic is not visible"):
            self.assertIn(needle, self.zone(4), needle)
        self.assertIn("Export compliance is covered", findings_in(prompt_body([COO_EXPORT, CTO_62]))["COO"][1])
        reply = reply_with(ROWS_PLAIN, "The COO did not mention export compliance.")  # the false negative the model wrote in the last run
        result, logs = synthesize_checked([COO_EXPORT, CTO_62], reply)
        self.assertIn("The COO mentioned export compliance.", result["text"])
        self.assertNotIn("did not mention export compliance", result["text"])
        self.assertEqual(len(logs), 1)

    def test_z5_confidence_figures_are_only_the_ones_the_findings_state(self):
        for needle in ("Exact confidence numbers only", "Never round, average, combine, split or restate one", "45% and 62% are not", "do not restate or recompute them"):
            self.assertIn(needle, self.zone(5), needle)
        result, logs = synthesize_checked([COO_EXPORT, CTO_62], reply_with(ROWS_PLAIN, "COO 50% and CTO 50%."))  # 45% and 62% rewritten as "50% each"
        self.assertIn("COO " + NOT_STATED + " and CTO " + NOT_STATED + ".", result["text"])
        self.assertNotIn("50%", result["text"])
        self.assertEqual(len(logs), 2)
        self.assertIn("- COO: stated confidence: 45% (Low)", result["text"])  # the code-written block keeps each specialist's own figure
        self.assertIn("- CTO: stated confidence: 62% (Medium)", result["text"])

    def test_z6_what_a_finding_says_explicitly_is_never_contradicted(self):
        for needle in ("No direct contradictions of a source", "never write the opposite", "do not call it \"unranked\"", "quote it or leave the point out"):
            self.assertIn(needle, self.zone(6), needle)
        found = findings_in(prompt_body([CMO_RANK, COO_EXPORT]))
        self.assertIn("Treat these as a ranking.", found["CMO"][1])  # the explicit statement reaches the model whole, so it can quote it
        self.assertNotIn("unranked", found["CMO"][1].lower())
        for later in ("ABSOLUTE PROHIBITIONS", "STRICT ATTRIBUTION RULES", "Open with the bottom line", '"## Confidence & Evidence"'):
            self.assertIn(later, syn._SYSTEM, later)  # the earlier rules and the report structure are untouched


# ================================================================================================ round 6: two code-side gaps (the Conflict Analysis figure, the self-reported cut-off)
CUT_NOTICE = "[Response reached the length limit. Ask me to continue for the remainder.]"
COO_45 = ("coo", "ops", "Export compliance is covered. Cold-chain cost is high. Confidence: 45%.")
CTO_62 = ("cto", "tech", "Use the SRAC biofloc publication. Confidence: 62%.")
CSO_CUT = ("cso", "sci", "Strain notes so far: salinity tolerance is wide.\n\n" + CUT_NOTICE + "\n\nRecommendation for human review: decide.")


def conflict_between(a, b, score_a=0.5, score_b=0.5):
    """A ConflictReport whose two claims carry the DETECTOR's scores (0.5 means hedged). The specialists' own findings state something else."""
    return ConflictReport(conflicts=[Conflict(Claim(a, "fact", "A.", score_a, "x"), Claim(b, "fact", "B.", score_b, "y"), "direct_contradiction", "high", "They differ.")],
                          summary="s", has_conflicts=True)


class TheConflictAnalysisShowsWhatTheSpecialistsStatedTests(unittest.TestCase):
    def section(self, findings, report):
        result, _ = synthesize_with(board_with(findings), fake=FakeSonnet(REPLY), conflict_report=report)
        return result["text"].split("## Conflict Analysis")[1].split("\n\n## ")[0]

    def test_each_side_shows_the_figure_its_specialist_stated_not_the_detectors_half(self):
        section = self.section([COO_45, CTO_62], conflict_between("coo", "cto"))
        self.assertIn("COO (fact, stated confidence 45%): A.", section)
        self.assertIn("CTO (fact, stated confidence 62%): B.", section)
        self.assertNotIn("50%", section)  # the run printed "50% each" beside specialists who said 45% and 62%

    def test_a_specialist_who_stated_none_is_not_stated_never_a_number(self):
        section = self.section([COO_45, CTO_SILENT], conflict_between("coo", "cto", 0.5, 0.9))
        self.assertIn("CTO (fact, stated confidence: Not stated): B.", section)
        self.assertNotIn("90%", section)
        self.assertNotIn("50%", section)

    def test_the_detectors_score_is_never_what_is_shown_whatever_it_is(self):
        for score in (0.0, 0.05, 0.5, 0.99, 1.0):
            section = self.section([COO_45, CTO_62], conflict_between("coo", "cto", score, score))
            self.assertIn("stated confidence 45%", section, score)
            self.assertIn("stated confidence 62%", section, score)
            self.assertNotIn(f"{round(score * 100)}%", section.replace("45%", "").replace("62%", ""), score)

    def test_the_figure_is_the_same_one_the_confidence_block_and_the_models_header_use(self):
        result, _ = synthesize_with(board_with([CAO_RUN, CTO_62]), fake=FakeSonnet(REPLY), conflict_report=conflict_between("cao", "cto"))
        self.assertIn("CAO (fact, stated confidence 65%): A.", result["text"])  # not the 60% threshold, not the detector's 50%
        self.assertIn("- CAO: stated confidence: 65% (Medium)", result["text"])

    def test_an_agent_with_two_findings_shows_both_of_its_figures(self):
        two = [("coo", "a", "Water quality. Confidence: 40%."), ("coo", "b", "Disease risk. Confidence: 70%."), CTO_62]
        section = self.section(two, conflict_between("coo", "cto"))
        self.assertIn("COO (fact, stated confidence 40% or 70% (in separate answers)): A.", section)

    def test_the_labelled_join_fallback_gets_the_same_honest_figures(self):
        with mock.patch.object(syn.logger, "warning"):
            result, _ = synthesize_with(board_with([COO_45, CTO_SILENT]), fake=FakeSonnet(error=TimeoutError("slow")), conflict_report=conflict_between("coo", "cto"))
        self.assertEqual(result["status"], "fallback_join")
        self.assertIn("COO (fact, stated confidence 45%): A.", result["text"])
        self.assertIn("CTO (fact, stated confidence: Not stated): B.", result["text"])

    def test_with_no_findings_given_no_confidence_is_shown_at_all(self):
        section = syn.conflict_section(conflict_between("coo", "cto"))
        self.assertIn("COO (fact): A.", section)
        self.assertNotIn("confidence", section.split("Why they clash")[0].replace("**HIGH**", ""))

    def test_nothing_else_in_the_section_changed(self):
        section = self.section([COO_45, CTO_62], conflict_between("coo", "cto"))
        for fragment in ("**HIGH**", "direct contradiction between COO and CTO", "Why they clash: They differ.", "does not judge which side is right"):
            self.assertIn(fragment, section, fragment)

class ASelfReportedCutOffIsTaggedIncompleteTests(unittest.TestCase):
    def header(self, findings, agent, truncated=()):
        return findings_in(prompt_body(findings, truncated=truncated))[agent.upper()][0]

    def test_an_answer_that_reports_it_reached_the_length_limit_is_tagged_incomplete_with_the_executors_flag_off(self):
        header = self.header([COO_45, CSO_CUT], "cso")  # board_with sets truncated False for it: only the notice in its own text says it was cut
        self.assertIn("INCOMPLETE: the specialist's answer was cut off at its length limit", header)
        self.assertNotIn("INCOMPLETE", self.header([COO_45, CSO_CUT], "coo"))  # and its neighbour, whole, is not

    def test_the_tag_is_what_the_zero_tolerance_rule_z1_tells_the_model_to_look_for(self):
        self.assertIn("INCOMPLETE", self.header([COO_45, CSO_CUT], "cso"))
        self.assertIn("ONLY when that finding's own header carries the tag INCOMPLETE", syn._SYSTEM)

    def test_the_notice_is_read_whatever_its_case_wording_or_place(self):
        for notice in ("[Response reached the length limit. Ask me to continue.]", "[response REACHED THE LENGTH LIMIT]", "[ Response reached the length limit. Ask me to continue for the remainder. ]"):
            self.assertTrue(syn.reports_its_own_cut(f"Body.\n\n{notice}\n\nRecommendation for human review: x."), notice)

    def test_ordinary_words_about_power_cuts_cold_chains_and_data_are_not_a_cut_off(self):
        # The brief's phrase list ("cut off", "truncated", "incomplete", "length limit", "reached the maximum") fires on all of these: tagging them would make us the source of a false truncation claim.
        for honest in ("Backup power must cover aeration if mains power is cut off during an outage.", "A truncated cold chain (no reefer on the last leg) raises spoilage.",
                       "The trial data is incomplete for Vietnamese sites.", "Stocking density has a length limit of 30 cm per fish.", "The pond reached the maximum permitted biomass in year three.",
                       "Salinity swings can cut off feeding in juveniles.", "The standard says responses over the limit are rejected."):
            self.assertFalse(syn.reports_its_own_cut(honest), honest)
            both = [COO_45, ("cso", "sci", honest + " Confidence: 60%.")]
            self.assertNotIn("INCOMPLETE", self.header(both, "cso"), honest)

    def test_anything_that_is_not_text_is_not_a_cut_off(self):
        for bad in (None, 7, [], {}, ""):
            self.assertFalse(syn.reports_its_own_cut(bad), repr(bad))

    def test_the_executors_own_flag_still_works_and_the_two_signals_say_it_once(self):
        header = self.header([COO_45, CSO_CUT], "cso", truncated=("cso",))
        self.assertEqual(header.count("INCOMPLETE: the specialist's answer was cut off at its length limit"), 1)
        self.assertIn("INCOMPLETE", self.header([COO_45, CTO_62], "coo", truncated=("coo",)))

    def test_the_evidence_section_and_the_contributions_say_the_same_thing(self):
        result, _ = synthesize_with(board_with([COO_45, CSO_CUT]), fake=FakeSonnet(REPLY))
        self.assertIn("- CSO: stated confidence: no confidence stated; evidence: no sources cited (answer was cut at its length limit)", result["text"])
        self.assertEqual({c["agent"]: c["truncated"] for c in result["contributions"]}, {"coo": False, "cso": True})

    def test_the_answer_text_itself_is_not_edited_and_still_reaches_the_model_whole(self):
        text = findings_in(prompt_body([COO_45, CSO_CUT]))["CSO"][1]
        self.assertIn(CUT_NOTICE, text)
        self.assertIn("Strain notes so far", text)

    def test_a_clean_run_has_the_headers_it_always_had(self):
        found = findings_in(prompt_body([COO_45, CTO_62]))
        for agent, (header, _) in found.items():
            self.assertNotIn("INCOMPLETE", header, agent)


# ================================================================================================ round 7: the Novelty and First-Principles Protocol (prompt block)
class TheNoveltyProtocolPromptTests(unittest.TestCase):
    def block(self):
        start = syn._SYSTEM.index("NOVELTY AND FIRST-PRINCIPLES PROTOCOL")
        return syn._SYSTEM[start:]

    def test_the_block_is_there_once_and_comes_right_after_the_zero_tolerance_block(self):
        prompt = syn._SYSTEM
        self.assertEqual(prompt.count("NOVELTY AND FIRST-PRINCIPLES PROTOCOL"), 1)
        self.assertLess(prompt.index("ZERO-TOLERANCE PROHIBITIONS"), prompt.index("NOVELTY AND FIRST-PRINCIPLES PROTOCOL"))
        self.assertLess(prompt.index("\nZ6. "), prompt.index("NOVELTY AND FIRST-PRINCIPLES PROTOCOL"))
        self.assertTrue(syn._SYSTEM.rstrip().endswith(self.block().rstrip()))  # the last thing in the prompt: nothing was inserted between the blocks it follows

    def test_the_block_gives_the_framing_and_names_the_topics_it_is_for(self):
        block = self.block()
        for needle in ("novel concept", "limited direct documented literature", "first principles", "analogous systems", "Direct validation is not documented in the findings", "frontier science"):
            self.assertIn(needle, block, needle)

    def test_the_block_is_not_a_way_round_any_earlier_rule(self):
        block = self.block()
        for needle in ("not a way round any rule above", "Z1 to Z6 and every ABSOLUTE PROHIBITION still apply", "never invent a source", "unless its header carries the tag INCOMPLETE",
                       "never write that a specialist cited no sources if its finding names or cites any", "The wording does not make a claim acceptable"):
            self.assertIn(needle, block, needle)

    def test_the_projection_and_the_analogy_must_come_from_the_findings_never_from_the_model(self):
        block = self.block()
        for needle in ("filling every part from the findings and from nothing else", "that specialist's own projection", "do not supply a projection of your own and do not credit one to anyone",
                       "the findings give no basis for the point"):
            self.assertIn(needle, block, needle)
        self.assertNotIn("the system projects [", block)  # the brief's own slot lets the model project: that would break Z2, Z3 and "use ONLY facts in the findings"

    def test_the_block_never_tells_the_model_the_gate_or_the_rules_will_accept_it(self):
        block = self.block().lower()
        for forbidden in ("coo gate and auto-approval", "will accept", "are instructed to accept", "valid, faithful synthesis", "accepted by the gate"):
            self.assertNotIn(forbidden, block, forbidden)  # it is not true (the gate prompt is unchanged), and it would invite using the framing as a pass

    def test_a_confidence_beside_the_framing_is_still_only_the_findings_own(self):
        self.assertIn('is still only the one the finding states, or "Not stated"', self.block())
        result, logs = synthesize_checked([COO_45, CTO_62], reply_with(ROWS_PLAIN, "The findings treat this as a novel concept. The CTO is 80% sure of the projection."))
        self.assertIn("CTO " + NOT_STATED, result["text"])  # the deterministic check does not exempt the framing
        self.assertNotIn("80%", result["text"])
        self.assertEqual(len(logs), 1)

    def test_every_earlier_rule_and_the_report_structure_are_untouched(self):
        for needle in ("STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS", "\nZ1. ", "\nZ6. ", "Open with the bottom line", '"## Confidence & Evidence"',
                       'begins exactly "Recommendation for human review:"', "Factor | Biological Risk | Market Reward | Operational Cost", "If you are not sure what a finding says, quote it or leave the point out."):
            self.assertIn(needle, syn._SYSTEM, needle)

    def test_the_request_is_unchanged_apart_from_the_prompt_text(self):
        _, fake = synthesize_with(board_with([COO_45, CTO_62]), fake=FakeSonnet(REPLY))
        self.assertEqual(fake.calls[0]["system"], syn._SYSTEM)
        self.assertEqual(set(fake.calls[0]) - {"model", "max_tokens", "system", "messages", "thinking"}, set())
        self.assertEqual(fake.calls[0]["max_tokens"], syn.SYNTH_MAX_TOKENS)





# ================================================================================================ round 8 (phase 1): the wording of a corrected confidence, and more ways to say "no sources"
class TheCorrectedConfidenceReadsNaturallyTests(unittest.TestCase):
    RAW = {"cto": "Use the SRAC publication. Confidence: 62%.", "coo": "Cold chain cost is high. Confidence: 45%.", "cmo": "Demand is price-sensitive. Confidence: 55%.", "cao": "Disease pressure is high. Confidence: 80%."}

    def test_the_replacement_is_lower_case_short_and_has_no_by_agent(self):
        self.assertEqual(syn.NOT_STATED_CONFIDENCE, "confidence not stated")
        self.assertNotIn("by agent", syn.NOT_STATED_CONFIDENCE)
        self.assertTrue(syn.NOT_STATED_CONFIDENCE.islower())
        self.assertNotIn(":", syn.NOT_STATED_CONFIDENCE)  # a label with a colon is what read badly inside a sentence

    def test_the_run_sentence_keeps_its_brackets_and_reads_as_prose(self):
        out, logs = check("COO, CMO and CTO each state low-to-medium confidence (50%, 45% and 55%).", self.RAW)
        self.assertEqual(out, "COO, CMO and CTO each state low-to-medium confidence (confidence not stated, 45% and 55%).")
        self.assertEqual(out.count("("), out.count(")"))  # the first draft dropped the open bracket's partner and left a lone ")"
        self.assertEqual(len(logs), 1)

    def test_every_common_shape_still_gets_the_new_text(self):
        for text, want in (("the CTO (70%) says go", "the CTO (confidence not stated) says go"), ("The CTO: 70%.", "The CTO: confidence not stated."), ("CTO 70% sure it works", "CTO confidence not stated it works"),
                           ("CAO confidence is 75%", "CAO confidence not stated"), ("CAO confidence (75%)", "CAO confidence not stated"), ("the CTO at 70% confidence", "the CTO confidence not stated")):
            self.assertEqual(check(text, self.RAW)[0], want, text)

    def test_a_figure_the_specialist_stated_is_left_alone(self):
        for text in ("The CAO is 80% sure.", "CAO confidence is 80%", "COO, CMO and CTO state (45%, 55% and 62%)."):
            self.assertEqual(check(text, self.RAW), (text, []), text)

    def test_the_old_label_no_longer_appears_anywhere_in_a_report(self):
        result, logs = synthesize_checked([CAO, CTO_SILENT], reply_with(ROWS_PLAIN, "The CTO is 70% sure and the CAO confidence is 75%."))
        self.assertIn("confidence not stated", result["text"])
        self.assertNotIn("Not stated by agent", result["text"])
        self.assertEqual(len(logs), 2)
        self.assertTrue(all("invented confidence" in line for line in logs))  # the audit warning is unchanged


class TheSourceReaderKnowsMoreKindsOfCitationTests(unittest.TestCase):
    def test_a_journal_a_surname_and_year_a_doi_a_url_and_a_file_name_are_each_a_source(self):
        for text in ("Growth data from Aquaculture Asia Pacific, Nov-Dec issue.", "Marine tilapia reach harvest in 6 months (Aquaculture Asia Pacific, Nov-Dec 2024).",
                     "Boyd 2020 gives 6 months.", "Boyd (2020) gives 6 months.", "See Boyd, 2020 for the limit.", "Per Smith and Jones 2019, survival was 80%.", "Smith et al reported survival.",
                     "Smith et al. 2021 reported survival.", "See doi:10.1016/j.aquaculture.2020.735111.", "DOI 10.1016/j.aquaculture.2020.735111 is the reference.", "See https://example.org/study.",
                     "Per Biofloc.pdf, survival is 80%.", "The Responsible Seafood Advocate review puts it at 40 percent."):
            self.assertTrue(shared.cites_sources(text), text)

    def test_a_bare_year_a_place_with_a_year_a_month_a_label_or_a_future_year_is_not(self):
        for text in ("Demand will rise by 2030.", "The Singapore 2024 trials ran six months.", "Permits are due in March 2027.", "Revenue in Q3 2025 was flat.", "Revenue 2025 was flat.",
                     "Demand 2030 is the target.", "The CTO 2026 plan covers power.", "Vietnam 2024 prices fell.", "Boyd 2099 will say so.", "Phase 2 2025 starts in May.", "Source: general knowledge."):
            self.assertFalse(shared.cites_sources(text), text)

    def test_the_retrieved_documents_footer_is_still_not_a_citation(self):
        text = "Tilapia like warm water.\n\n---\nKnowledge base documents retrieved for this answer:\n- Aquaculture Asia Pacific Nov-Dec 2024.pdf (public literature, p. 1)\n- Boyd 2020.pdf"
        self.assertFalse(shared.cites_sources(text))

    def test_a_named_publication_is_still_recorded_as_evidence(self):
        self.assertEqual(shared.epistemic_tags("Growth data from Aquaculture Asia Pacific.")["evidence"], ["named publications or links"])


class TheNoSourcesCheckCatchesMoreWaysOfSayingItTests(unittest.TestCase):
    CITES = {"cao": "Growth data from Aquaculture Asia Pacific, Nov-Dec issue. Boyd 2020 gives 6 months. Smith et al reported survival."}
    NOTHING = {"cao": "Disease pressure is high. Source: general knowledge. Demand will rise by 2030. The Singapore 2024 trials ran six months."}

    def test_the_three_cases_from_the_brief(self):
        self.assertEqual(check("CAO cites no sources", {"cao": "Growth data from Aquaculture Asia Pacific, Nov-Dec issue."})[0], "CAO cites sources")
        self.assertEqual(check("CAO provides no citations", {"cao": "Boyd 2020 gives 6 months."})[0], "CAO provides citations")
        self.assertEqual(check("CAO lacks citations", {"cao": "Smith et al reported survival."})[0], "CAO has citations")

    def test_each_phrasing_is_corrected_to_the_true_positive_and_logged_once(self):
        for text, want in (("The CAO cited no sources.", "The CAO cited sources."), ("The CAO did not cite any sources.", "The CAO cited sources."), ("The CAO answered without citations.", "The CAO answered with citations."),
                           ("No sources cited for the CAO.", "Sources cited for the CAO."), ("No sources were cited by the CAO.", "Sources were cited by the CAO."), ("The CAO has no sources.", "The CAO has sources."),
                           ("The CAO lacks any references.", "The CAO has references."), ("The CAO does not have sources.", "The CAO has sources."), ("The CAO offers no references at all.", "The CAO offers references.")):
            out, logs = check(text, self.CITES)
            self.assertEqual(out, want, text)
            self.assertEqual(logs, ["synthesizer: corrected a false negative claim (agent=CAO, claim=no sources): the agent's finding contradicts it"], text)

    def test_the_same_phrasings_are_left_alone_when_the_finding_really_cites_nothing(self):
        for text in ("CAO cites no sources", "The CAO lacks citations.", "No sources cited for the CAO.", "The CAO provides no citations.", "The CAO has no sources.", "The CAO did not cite any sources."):
            self.assertEqual(check(text, self.NOTHING), (text, []), text)

    def test_a_qualified_or_grouped_claim_is_still_not_judged(self):
        for text in ("The CAO cites no sources for the Vietnam figures.", "The CMO and CAO cite no sources.", "The CAO lacks citations on disease."):
            self.assertEqual(check(text, self.CITES), (text, []), text)

    def test_a_bare_year_in_the_finding_does_not_make_a_true_negative_false(self):
        self.assertEqual(check("The CAO cites no sources.", {"cao": "Demand will rise by 2030. The Singapore 2024 trials ran six months. Permits are due in March 2027."}), ("The CAO cites no sources.", []))

    def test_the_corrected_text_reaches_the_report(self):
        result, logs = synthesize_checked([("cao", "bio", "Growth data from Aquaculture Asia Pacific, Nov-Dec issue. Confidence: 80%."), CTO_SILENT], reply_with(ROWS_PLAIN, "The CAO cites no sources."))
        self.assertIn("The CAO cites sources.", result["text"])
        self.assertEqual(len(logs), 1)


class TheAbruptEndingReaderTests(unittest.TestCase):
    def test_prose_that_stops_mid_sentence_is_abrupt(self):
        for text in ("The plan should cover aeration if the mains power is cut off during an outage and the generator fails to", "Salinity swings stress the stock, so we recommend a staged rollout beginning with",
                     "Demand is rising in Japan, Korea and...", "Costs are driven by feed, power,", "Water quality notes continue below \u2013"):
            self.assertTrue(shared.ends_abruptly(text), text)

    def test_proper_endings_lists_tables_and_the_specialists_own_appended_lines_are_not(self):
        for text in ("Demand is rising in Japan and Korea.", "Is demand rising in Japan?", "The cost is 45%", "The pond holds 30 tonnes (see [1])", "The cost is **high**", "Key figures:\n- Feed cost\n- Power cost",
                     "Steps:\n1. Build the pond\n2. Stock the fish", "| Factor | Cost |\n|---|---|\n| Power | High |", "", None, 7,
                     "Biology notes done.\n\n[Response reached the length limit. Ask me to continue for the remainder.]\n\nRecommendation for human review: decide.",
                     "All good.\n\nRecommendation for human review: decide.\n\n---\nKnowledge base documents retrieved for this answer:\n- Biofloc.pdf (trial_data, p. 10)"):
            self.assertFalse(shared.ends_abruptly(text), repr(text))

    def test_the_appended_lines_are_ignored_when_judging_the_prose_before_them(self):
        cut = "Salinity swings stress the stock, so we recommend a staged rollout beginning with\n\n[Response reached the length limit. Ask me to continue.]\n\nRecommendation for human review: decide."
        self.assertTrue(shared.ends_abruptly(cut))
        self.assertEqual(shared.prose_body(cut), "Salinity swings stress the stock, so we recommend a staged rollout beginning with")

    def test_a_short_last_line_is_never_called_abrupt_a_known_limit(self):
        self.assertFalse(shared.ends_abruptly("Depth 1.5 m"))  # under 25 characters on the last line: too little to say it stopped mid-sentence


# ----------------------------------------------------------------------------------------------------------- THE ROLE DEFINITION (a faithful reporter, not an analyst)
class TheRoleDefinitionIsTheFirstThingTheModelReadsTests(unittest.TestCase):
    def test_the_prompt_opens_with_the_role_definition_before_every_other_rule(self):
        prompt = syn._SYSTEM
        self.assertTrue(prompt.startswith("ROLE DEFINITION:\n"), prompt[:60])
        self.assertEqual(prompt.count("ROLE DEFINITION:"), 1)
        for later in ("You are the synthesizer for an aquaculture company", "Rules:\n", "STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS", "NOVELTY AND FIRST-PRINCIPLES PROTOCOL"):
            self.assertLess(prompt.index("ROLE DEFINITION:"), prompt.index(later), later)

    def test_it_carries_the_briefed_role_sentences_word_for_word(self):
        head = syn._SYSTEM[: syn._SYSTEM.index("You are the synthesizer for an aquaculture company")]
        for needle in ("You are a FAITHFUL REPORTER, not an analyst, decision-maker, or editor.", "Your sole job is to accurately synthesize the findings provided by the specialists.", "STRICT RULES:",
                       "When in doubt, quote the agent's exact framing or state clearly what is missing from the provided findings."):
            self.assertIn(needle, head, needle)

    def test_it_carries_all_five_rules_as_briefed(self):
        head = syn._SYSTEM[: syn._SYSTEM.index("You are the synthesizer for an aquaculture company")]
        for needle in ('R1. NEVER invent confidence figures. If a specialist did not state a confidence percentage, you must write "Confidence not stated".',
                       'R2. NEVER claim a finding was "cut off" or "truncated" unless',
                       "INCOMPLETE tag.",
                       'R3. NEVER create false consensus. Do not say "Agent A and Agent B agree" unless both explicitly state the exact same point.',
                       "R4. NEVER drop critical constraints. If an agent mentions a legal, licensing, or disease-notification constraint, it MUST be included in the synthesis.",
                       'R5. NEVER use first-person opinions (e.g., "I lean toward...", "The stronger evidence is...").'):
            self.assertIn(needle, head, needle)

    def test_the_one_label_for_a_missing_confidence_is_the_same_in_the_role_the_prohibition_and_the_code(self):
        self.assertEqual(syn.NOT_STATED_CONFIDENCE, "confidence not stated")
        self.assertIn("Confidence not stated", syn._SYSTEM[: syn._SYSTEM.index("You are the synthesizer")])
        self.assertNotIn("Not stated by agent", syn._SYSTEM)  # the old label contradicted R1: the model was told two different phrases

    def test_no_rule_still_invites_the_model_to_pick_a_side_or_offer_an_opinion(self):
        # R5 quotes the two example opinions it forbids, so those quotations are removed before looking for an INVITATION to give one.
        text = syn._SYSTEM.replace('"I lean toward..."', "").replace('"The stronger evidence is..."', "")
        for phrase in ("which view you lean", "lean to ", "I lean", "the stronger evidence"):
            self.assertNotIn(phrase, text, phrase)
        self.assertIn("never offer a view of your own", syn._SYSTEM)
        self.assertIn("do not pick a winner unless the findings themselves settle it", syn._SYSTEM)  # the older rule that FORBIDS picking a side stays

    def test_the_prompt_the_model_is_really_sent_starts_with_the_role_definition(self):
        _, fake = synthesize_with(board_with([CAO, CTO]), fake=FakeSonnet(REPLY))
        system = fake.calls[0]["system"]
        self.assertTrue((system if isinstance(system, str) else system[0]["text"]).startswith("ROLE DEFINITION:"))

    def test_every_older_rule_is_still_there_nothing_was_dropped_to_make_room(self):
        for needle in ("STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS", "Z1. No false truncation claims", "Z6.", "NOVELTY AND FIRST-PRINCIPLES PROTOCOL",
                       "Use ONLY facts that are in the findings", "## Trade-Off Analysis", "## Confidence & Evidence", "Recommendation for human review:"):
            self.assertIn(needle, syn._SYSTEM, needle)


class AClippedFindingIsNeverCalledCutOffTests(unittest.TestCase):
    """The live run's header said INCOMPLETE on all five findings because each was longer than the synthesizer's own 4,800-character budget: the model then wrote that all five were cut off."""

    FIVE = [(agent, f"t-{agent}", ("Finding text about the topic. " * 240) + "Confidence: 55%.") for agent in ("cao", "coo", "cmo", "cto", "cso")]  # 7,200+ chars each, none cut off by its specialist

    def test_five_complete_but_long_findings_carry_no_incomplete_tag_only_clipped(self):
        found = findings_in(prompt_body(self.FIVE))
        self.assertEqual(len(found), 5)
        for agent, (header, _) in found.items():
            self.assertNotIn("INCOMPLETE", header, agent)
            self.assertIn("CLIPPED: only the first 4800 characters of this finding are shown to you", header, agent)

    def test_a_finding_the_specialist_really_cut_off_keeps_the_incomplete_tag(self):
        found = findings_in(prompt_body([CAO, CTO, COO], truncated=("coo",)))
        self.assertIn("INCOMPLETE: the specialist's answer was cut off at its length limit", found["COO"][0])
        self.assertNotIn("INCOMPLETE", found["CAO"][0])

    def test_the_prompt_tells_the_model_what_clipped_means_and_that_it_is_not_a_cut_off(self):
        self.assertIn("A header that says CLIPPED is different", syn._SYSTEM)
        self.assertIn("Never say the specialist's answer was cut off because of it", syn._SYSTEM)

    def test_the_evidence_section_does_not_call_a_clipped_answer_cut_either(self):
        result, _ = synthesize_with(board_with(self.FIVE), fake=FakeSonnet(REPLY))
        self.assertNotIn("answer was cut at its length limit", result["text"])
        self.assertNotIn("INCOMPLETE", result["text"])


class TheLooserConfidenceShapesAreCheckedTests(unittest.TestCase):
    """The live memo gave the CSO a "95%" the CSO never stated. Probing the old check showed these shapes slipped past it: the figure glued to the word confidence, and a level word then the figure in brackets."""

    def test_an_invented_figure_in_a_shape_the_first_check_missed_becomes_not_stated(self):
        for text, want in (("CSO, with 95% confidence, says go.", "CSO, with confidence not stated, says go."),
                           ("The CSO stated a 95% confidence level.", "The CSO stated a confidence not stated."),
                           ("We take a 95% confidence from the CSO.", "We take a confidence not stated from the CSO."),
                           ("CSO high (95%) on screening.", "CSO high (confidence not stated) on screening.")):
            out, logs = check(text)  # RAW has no CSO finding at all: it states nothing
            self.assertEqual(out, want, text)
            self.assertNotIn("95", out)
            self.assertEqual(len(logs), 1, text)
            self.assertIn("agent=CSO", logs[0])
            self.assertIn("figure=95%", logs[0])

    def test_a_figure_the_specialist_really_stated_is_left_alone_and_silent(self):
        raw = {**RAW, "cso": "Screening is feasible. Confidence: 60%."}
        for text in ("CSO, with 60% confidence, says go.", "The CSO stated a 60% confidence level.", "CSO moderate (60%) on screening."):
            self.assertEqual(check(text, raw), (text, []), text)

    def test_with_two_specialists_in_the_sentence_it_does_not_guess_whose_figure_it_is(self):
        for text in ("CAO and CSO, with 95% confidence, agree.", "CAO says 80% but CSO high (95%)."):
            self.assertEqual(check(text), (text, []), text)

    def test_a_sentence_with_no_specialist_in_it_is_left_alone(self):
        for text in ("The model reaches 95% confidence on the held-out set.", "Survival is high (95%) in tanks."):
            self.assertEqual(check(text), (text, []), text)

    def test_a_label_in_the_next_sentence_is_not_this_sentences_label(self):
        text = "Survival is high (95%) in tanks. The CSO disagrees."
        self.assertEqual(check(text), (text, []))

    def test_it_runs_inside_the_whole_check_and_a_report_carries_the_corrected_text(self):
        result, logs = synthesize_checked([CAO, CTO_SILENT], reply_with(ROWS_PLAIN, "The CSO, with 95% confidence, backs the plan."))
        self.assertIn("confidence not stated", result["text"])
        self.assertNotIn("95%", result["text"])
        self.assertEqual(len(logs), 1)


class ThePromptNoLongerAsksForLinksOfItsOwnTests(unittest.TestCase):
    """Live run 3369ddd4: the memo invented a consensus ("CAO, CMO and COO each point to ...") and a confidence split ("more confident on structure than on figures"). Two lines of the prompt asked for both."""

    def test_the_weave_and_name_the_connections_instruction_is_gone_and_links_need_a_finding(self):
        self.assertNotIn("Weave the findings together", syn._SYSTEM)
        self.assertNotIn("show how a biological fact changes a market or cost conclusion", syn._SYSTEM)
        self.assertIn("ONLY where a finding itself states one", syn._SYSTEM)
        self.assertIn("a link you work out yourself is an invention", syn._SYSTEM)
        self.assertIn("never by specialist", syn._SYSTEM)  # the layout rule itself is unchanged

    def test_the_structure_versus_dollar_amounts_example_is_gone_and_a_split_needs_the_findings_words(self):
        self.assertNotIn("the structure of a plan and another for its dollar amounts", syn._SYSTEM)
        self.assertIn("more or less confident about one part than another unless its finding says so", syn._SYSTEM)
        self.assertIn("Keep stated confidence whole", syn._SYSTEM)


class TheFinalReminderSitsAfterTheDataTests(unittest.TestCase):
    def test_the_last_thing_the_model_reads_is_the_reminder_after_every_finding_and_the_gap_list(self):
        body = prompt_body([CAO, CTO, COO])
        self.assertTrue(body.endswith(syn.FINAL_REMINDER))
        self.assertGreater(body.index(syn.FINAL_REMINDER), body.rindex("FINDING>>>"))
        self.assertGreater(body.index(syn.FINAL_REMINDER), body.index("Specialists that did not contribute"))

    def test_the_reminder_covers_consensus_quotation_silence_labels_and_links(self):
        for needle in ("faithful reporter", "only if each one states that same point", "quotation marks", "not stated in the findings", "INCOMPLETE or CLIPPED", "Do not add a link"):
            self.assertIn(needle, syn.FINAL_REMINDER, needle)

    def test_a_conflict_block_comes_before_the_reminder_not_after_it(self):
        _, fake = synthesize_with(board_with([CAO, COO]), fake=FakeSonnet(REPLY), conflict_report=conflict_between("cao", "coo"))
        body = fake.calls[0]["messages"][0]["content"]
        self.assertTrue(body.endswith(syn.FINAL_REMINDER))
        self.assertLess(body.index("DETECTED CONFLICTS"), body.index(syn.FINAL_REMINDER))


class AnInternalLabelNeverReachesTheMemoTests(unittest.TestCase):
    """The COO gate never sees the FINDING headers, so "all five findings are marked INCOMPLETE" read to it as an invention."""

    def test_a_sentence_that_names_the_label_is_removed_and_its_neighbours_stay(self):
        out, logs = check("The CAO proposes a staged entry. All five findings are marked INCOMPLETE. The CTO adds a standby generator.")
        self.assertEqual(out, "The CAO proposes a staged entry. The CTO adds a standby generator.")
        self.assertEqual(logs, ["synthesizer: removed 1 sentence(s) that cite an internal finding label (INCOMPLETE or CLIPPED)"])  # check() collects EVERY warning: the removal logs one, a count and no text

    def test_clipped_goes_too_and_a_line_with_nothing_left_goes_with_it(self):
        out, _ = check("Bottom line: stage it.\n\nThe CAO finding is CLIPPED.\n\nNext step: decide.")
        self.assertNotIn("CLIPPED", out)
        self.assertIn("Bottom line: stage it.", out)
        self.assertIn("Next step: decide.", out)
        self.assertNotIn("The CAO finding", out)

    def test_ordinary_lower_case_words_a_table_row_and_a_heading_are_not_touched(self):
        for text in ("The COO notes incomplete data on the cold chain.", "| Power | INCOMPLETE | not stated | High |", "## Why INCOMPLETE matters"):
            self.assertEqual(check(text)[0], text, text)

    def test_the_removal_is_a_warning_with_a_count_and_never_the_text(self):
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            syn.validate_and_correct_attributions("All five findings are marked INCOMPLETE. Go.", RAW)
        self.assertEqual(logs.output[0].split(":", 2)[2].strip(), "synthesizer: removed 1 sentence(s) that cite an internal finding label (INCOMPLETE or CLIPPED)")
class AQuotationNoFindingContainsIsRemovedTests(unittest.TestCase):
    """Marks round words claim they are the specialist's own. A quotation that is in no finding is an invention, and the gate reads it as one."""

    FINDINGS = {"cao": "Mekong sites carry high disease pressure. A staged, gated entry is the safer route for the Delta.", "cto": "Backup power: a standby generator is the guide figure."}

    def run_check(self, text, sources=()):
        with mock.patch.object(syn.logger, "warning") as warn:
            out = syn.validate_and_correct_attributions(text, self.FINDINGS, sources=list(sources))
        return out, [call.args[0] % call.args[1:] for call in warn.call_args_list]

    def test_words_in_a_finding_pass_whatever_the_case_punctuation_or_markdown(self):
        for text in ('The CAO calls it "a staged, gated entry is the safer route".', 'The CAO says "A STAGED GATED ENTRY" is safer.', 'The CAO says "**staged, gated entry** is the safer route".'):
            self.assertEqual(self.run_check(text), (text, []), text)

    def test_words_in_no_finding_remove_that_sentence_only(self):
        out, logs = self.run_check('The CAO notes high disease pressure. The CTO says "a partner processor would cut the cost in half". The CTO also names a standby generator.')
        self.assertEqual(out, "The CAO notes high disease pressure. The CTO also names a standby generator.")
        self.assertEqual(logs, ["synthesizer: removed 1 sentence(s) that quote wording no finding contains"])

    def test_an_ellipsis_or_a_bracketed_edit_splits_a_quotation_and_each_part_is_judged(self):
        ok = 'The CAO says "staged, gated entry ... the safer route for the Delta".'
        self.assertEqual(self.run_check(ok), (ok, []))
        bad = 'The CAO says "staged, gated entry ... and a lighter start with a partner processor".'
        self.assertEqual(self.run_check(bad)[0], "")

    def test_short_quotations_and_scare_quotes_are_not_judged(self):
        for text in ('The CAO uses the term "gated entry" here.', 'The word "novel" is the CAO\'s.', 'It is a "lighter start".'):
            self.assertEqual(self.run_check(text), (text, []), text)

    def test_the_question_a_header_or_the_conflict_list_the_model_was_shown_count_as_a_source(self):
        text = 'The question asks to "assess the five year outlook for marine tilapia in Vietnam".'
        self.assertEqual(self.run_check(text, sources=["Assess the five-year outlook for marine tilapia in Vietnam"])[0], text)
        self.assertEqual(self.run_check(text)[0], "")

    def test_a_table_row_a_heading_and_a_line_with_an_odd_number_of_marks_are_left_alone(self):
        for text in ('| Power | "a partner processor would cut cost in half" | x | y |', '## The "partner processor would cut cost in half" question', 'He said "a partner processor would cut cost in half" and a 5" pipe'):
            self.assertEqual(self.run_check(text), (text, []), text)

    def test_a_full_stop_inside_a_quotation_does_not_split_the_sentence(self):
        out, _ = self.run_check('The CAO says "safer route. Entry should be staged and gated in the Delta" so wait. The CTO names a generator.')
        self.assertEqual(out, "The CTO names a generator.")

    def test_it_runs_inside_a_whole_synthesis(self):
        reply = REPLY.replace("Bottom line: proceed in stages.", 'Bottom line: proceed in stages. The CTO says "a partner processor halves the cost of the cold chain". All findings are marked INCOMPLETE.')
        result, _ = synthesize_with(board_with([CAO, CTO, COO]), fake=FakeSonnet(reply))
        self.assertIn("Bottom line: proceed in stages.", result["text"])
        self.assertNotIn("partner processor", result["text"])
        self.assertNotIn("INCOMPLETE", result["text"])
        self.assertIn("## Confidence & Evidence", result["text"])  # the report keeps its sections


class TheSynthesizerPrintsWhatItWasHandedTests(unittest.TestCase):
    def lines_for(self, findings, truncated=()):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            synthesize_with(board_with(findings, truncated), fake=FakeSonnet(REPLY))
        return [line for line in out.getvalue().splitlines() if line.startswith("synthesizer finding:")]

    def test_one_line_per_finding_with_sizes_and_flags_and_never_text(self):
        long_coo = ("coo", "ops", "Operational structure. " + "The ratio is a guide figure. " * 400)
        lines = self.lines_for([CAO, long_coo], truncated=("cao",))
        self.assertEqual(len(lines), 2)
        cao = next(line for line in lines if "agent=cao" in line)
        coo = next(line for line in lines if "agent=coo" in line)
        self.assertIn("incomplete=True clipped=False", cao)
        self.assertIn("shown=%d" % syn.MAX_FINDING_CHARS, coo)
        self.assertIn("incomplete=False clipped=True", coo)
        for line in lines:
            self.assertNotIn("Mekong", line)
            self.assertNotIn("ratio", line)

    def test_nothing_is_printed_when_there_is_nothing_to_synthesize(self):
        self.assertEqual(self.lines_for([]), [])


if __name__ == "__main__":
    unittest.main()