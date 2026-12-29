"""
THE CODE LAW (ENABLE_DETERMINISTIC_SYNTHESIS, app/orchestration/cos_deterministic.py): the model writes the narrative, CODE guarantees the constraints.

    cd backend; python -m unittest tests.test_deterministic_synthesis

No network, no model. PROVEN: a constraint the narrative softened or dropped is appended word for word under the mandatory heading, with its specialist named, before the closing review line; one the narrative
carried (quoted or closely paraphrased, specialist named) is not repeated; running it twice adds nothing; a qualification duty (the CSO's veterinarian and laboratory sentence) is found; a false claim that a
COMPLETE answer was cut off is removed from the narrative and from the Safety Review while a real cut-off is kept; the same path serves the first memo and the retry; flag off, every output is what it was.
NOT PROVEN: that the COO gate then passes the report. The Code Law guarantees the constraints are present, not that the narrative is faithful in every other way.
"""

import asyncio
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import cos_deterministic as cd  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402
from tests.test_shared_context import FakeSonnet  # noqa: E402
from tests.test_synthesizer_attribution import board_with  # noqa: E402

SWITCH = cd.DETERMINISTIC_ENV
VET = "Definitive pathogen identification and any diagnosis need a qualified aquatic veterinarian and an accredited laboratory."
LICENCE = "Stocking cannot start until the broodstock licensing structure is settled with the regulator."
NOTIFY = "Disease notification to the authority is a legal obligation within 24 hours of a confirmed case."
CSO = ("cso", "health", f"Vibrio matters more as salinity rises. {VET} Confidence: 55%.")
CAO = ("cao", "bio", f"{LICENCE} {NOTIFY} The pond is deep. Confidence: 58%.")
CTO = ("cto", "tech", "Sensors need weekly calibration and a standby generator. Confidence: 55%.")
ITEMS = [{"agent": a, "answer": t, "truncated": False} for a, _, t in (CSO, CAO, CTO)]
REVIEW = "Recommendation for human review: decide on phase one."


def report(body):
    return f"Bottom line: proceed in stages.\n\n{body}\n\n## Confidence & Evidence\nMixed.\n\n{REVIEW}"


def law(text, items=ITEMS, flag="true"):
    with mock.patch.dict(os.environ, {SWITCH: flag}), contextlib.redirect_stdout(io.StringIO()):
        return cd.enforce_constraints(text, items)


class TheSwitchTests(unittest.TestCase):
    def test_off_by_default_and_only_on_true_1_yes(self):
        with mock.patch.dict(os.environ, {SWITCH: ""}):
            self.assertFalse(cd.enabled())
        for value, expected in (("on", True), (" TRUE ", True), ("1", True), ("yes", True), ("false", False), ("0", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {SWITCH: value}):
                self.assertEqual(cd.enabled(), expected, value)

    def test_with_it_off_the_report_comes_back_untouched_and_no_facts(self):
        text = report("The CSO says testing panels are set by a veterinarian.")
        self.assertEqual(law(text, flag="false"), (text, None))

    def test_bad_input_never_raises(self):
        for bad in (None, "", "   ", 7):
            self.assertEqual(law(bad)[1], None)
        self.assertEqual(law(report("x"), items=None)[1]["appended"], 0)
        self.assertEqual(law(report("x"), items=[None, "s", {}])[1]["appended"], 0)

class AMissingConstraintIsAppendedVerbatimTests(unittest.TestCase):
    SOFT = report("The CSO says testing panels are set by a veterinarian. The CAO notes a licence is involved.")

    def test_the_softened_cso_duty_comes_back_in_the_cso_exact_words(self):
        out, facts = law(self.SOFT)
        self.assertIn(cd.CONSTRAINT_HEADING, out)
        self.assertIn("- CSO: " + VET, out)  # the very sentence the gate wanted, unaltered
        self.assertIn("need a qualified aquatic veterinarian and an accredited laboratory", out)
        self.assertEqual(facts["appended"], 3)
        self.assertEqual(facts["agents"], ["CAO", "CSO"])

    def test_each_appended_line_names_its_specialist_and_is_a_whole_original_sentence(self):
        out, _ = law(self.SOFT)
        section = out.split(cd.CONSTRAINT_HEADING)[1]
        for agent, sentence in (("CSO", VET), ("CAO", LICENCE), ("CAO", NOTIFY)):
            self.assertIn(f"- {agent}: {sentence}", section)

    def test_the_section_sits_before_the_closing_review_line_which_stays_last(self):
        out, _ = law(self.SOFT)
        self.assertLess(out.index(cd.CONSTRAINT_HEADING), out.index(REVIEW))
        self.assertEqual(out.rstrip().splitlines()[-1], REVIEW)
        self.assertEqual(out.count(REVIEW), 1)

    def test_nothing_the_model_wrote_is_edited_or_removed(self):
        out, _ = law(self.SOFT)
        for kept in ("Bottom line: proceed in stages.", "The CSO says testing panels are set by a veterinarian.", "## Confidence & Evidence"):
            self.assertIn(kept, out)

    def test_a_report_with_no_review_line_gets_the_section_at_the_end(self):
        out, _ = law("Bottom line: go.\n\nThe CAO notes nothing.")
        self.assertTrue(out.rstrip().endswith(NOTIFY))

    def test_running_it_twice_appends_nothing_the_second_time(self):
        once, first = law(self.SOFT)
        twice, second = law(once)
        self.assertEqual((second["appended"], twice), (0, once))
        self.assertGreater(first["appended"], 0)

    def test_a_runaway_sentence_is_cut_at_a_word_and_marked(self):
        long = "The regulator requires a licence " + "and further documents " * 120 + "before any stocking."
        out, facts = law(report("nothing"), items=[{"agent": "cao", "answer": long, "truncated": False}])
        line = next(l for l in out.splitlines() if l.startswith("- CAO:"))
        self.assertTrue(line.endswith("[...]"))
        self.assertLessEqual(len(line), len("- CAO: ") + cd.MAX_ENFORCED_SENTENCE_CHARS + 6)
        self.assertEqual(facts["appended"], 1)

    def test_it_enforces_at_most_the_cap_and_serves_every_specialist_in_turns(self):
        many = " ".join(f"Licence number {i} is legally required before stocking begins." for i in range(60))
        items = [{"agent": "cao", "answer": many, "truncated": False}, {"agent": "cso", "answer": VET, "truncated": False}]
        out, facts = law(report("x"), items=items)
        self.assertEqual(facts["appended"], cd.MAX_ENFORCED)
        self.assertIn("- CSO: " + VET, out)  # the CAO's 60 sentences cannot crowd the CSO out

class ACarriedConstraintIsNotRepeatedTests(unittest.TestCase):
    def test_a_verbatim_sentence_with_the_specialist_named_is_carried(self):
        out, facts = law(report(f"The CSO states: {VET} The CAO states: {LICENCE} {NOTIFY}"))
        self.assertEqual((facts["appended"], facts["present"]), (0, 3))
        self.assertNotIn(cd.CONSTRAINT_HEADING, out)

    def test_case_punctuation_and_markdown_do_not_matter(self):
        text = report("**CSO**: DEFINITIVE pathogen identification, and any diagnosis, need a *qualified* aquatic veterinarian and an accredited laboratory!  CAO - " + LICENCE + " CAO: " + NOTIFY)
        self.assertEqual(law(text)[1]["appended"], 0)

    def test_a_constraint_with_nobody_named_beside_it_counts_as_missing(self):
        text = "Overview.\n\n" + VET + " " + LICENCE + " " + NOTIFY + "\n\n" + REVIEW
        _, facts = law(text, items=ITEMS[:2])
        self.assertEqual(facts["appended"], 3)  # no CSO or CAO label within the window: the gate wants the domain named

    def test_a_close_paraphrase_keeping_every_legal_word_is_carried_but_a_softened_one_is_not(self):
        close = report("The CSO notes that definitive pathogen identification and any diagnosis need a qualified aquatic veterinarian and an accredited laboratory.")
        self.assertEqual(law(close, items=[ITEMS[0]])[1]["appended"], 0)
        soft = report("The CSO notes that testing panels are set by a veterinarian.")
        self.assertEqual(law(soft, items=[ITEMS[0]])[1]["appended"], 1)

    def test_the_wrong_specialist_named_does_not_carry_the_constraint(self):
        text = report(f"The CTO states: {VET}")
        self.assertEqual(law(text, items=[ITEMS[0]])[1]["appended"], 1)


class TheLedgerFindsQualificationDutiesTests(unittest.TestCase):
    def test_the_vet_and_lab_sentence_is_found_though_it_has_no_legal_word(self):
        self.assertEqual(cd.candidates([ITEMS[0]]), [("CSO", VET)])
        self.assertFalse(cd._LEGAL.search(VET))

    def test_a_sentence_that_merely_mentions_a_vet_is_not_a_constraint(self):
        self.assertEqual(cd.candidates([{"agent": "cso", "answer": "The veterinarian visits the farm every week and keeps notes."}]), [])

    def test_the_prompts_ledger_and_the_enforcement_list_the_same_sentences(self):
        from app.orchestration import cos_synthesis as cs

        wanted = [f"{e['agent']}: {e['sentence']}" for e in cd.constraint_sentences(ITEMS)]
        with mock.patch.dict(os.environ, {cs.ENABLE_ENV: "true"}):
            ledger = cs.constraint_lines(ITEMS)
        self.assertEqual([line[2:] for line in ledger], wanted)
        self.assertEqual(len(ledger), 3)

class AFalseCutOffClaimIsRemovedTests(unittest.TestCase):
    def remove(self, text, items=ITEMS, flag="true"):
        with mock.patch.dict(os.environ, {SWITCH: flag}):
            return cd.remove_false_cut_off_claims(text, items, syn._drop_sentences)

    def test_the_gates_example_is_removed_for_a_complete_cto_answer(self):
        text = "The CTO answer is truncated mid-sentence. Sensors need weekly calibration."
        self.assertEqual(self.remove(text), ("Sensors need weekly calibration.", 1))

    def test_the_text_as_shown_stops_during_form_is_removed_too(self):
        self.assertEqual(self.remove("The CTO's text as shown stops during the sensors discussion.")[1], 1)

    def test_a_real_cut_off_is_kept(self):
        items = [{"agent": "cao", "answer": "x", "truncated": True}, {"agent": "cto", "answer": "y", "truncated": False}]
        self.assertEqual(self.remove("The CAO answer is truncated.", items), ("The CAO answer is truncated.", 0))
        self.assertEqual(self.remove("The CTO answer is truncated.", items)[1], 1)

    def test_everyday_words_about_the_farm_are_not_touched(self):
        for honest in ("A truncated cold chain raises spoilage.", "The trial data is incomplete for Vietnamese sites.", "Mains power may be cut off during an outage.", "The incomplete biosecurity plan is a risk."):
            self.assertEqual(self.remove(honest), (honest, 0), honest)

    def test_a_table_row_and_a_heading_are_never_touched(self):
        text = "| Factor | Note |\n|---|---|\n| Power | the CTO answer is truncated |\n## The CTO answer is truncated"
        self.assertEqual(self.remove(text), (text, 0))

    def test_with_the_switch_off_nothing_is_removed(self):
        self.assertEqual(self.remove("The CTO answer is truncated mid-sentence.", flag="false"), ("The CTO answer is truncated mid-sentence.", 0))

    def test_the_claim_matcher_needs_the_answer_to_be_the_subject(self):
        self.assertTrue(cd.claims_cut_off("The CTO answer is truncated mid-sentence."))
        self.assertTrue(cd.claims_cut_off("The finding ends abruptly during the discussion."))
        self.assertFalse(cd.claims_cut_off("A truncated cold chain raises spoilage."))
        self.assertFalse(cd.claims_cut_off(None))


class TheSafetyReviewIsHeldToTheSameRuleTests(unittest.TestCase):
    PARALLEL = {"results": [{"assigned_agent": "cto", "status": "completed", "output": "complete answer.", "truncated": False, "clipped": False},
                            {"assigned_agent": "cao", "status": "completed", "output": "x", "truncated": True, "clipped": False},
                            {"assigned_agent": "coo", "status": "completed", "output": "y", "truncated": True, "clipped": True}]}

    def immune(self, *flags):
        return {"flags": [{"agent": a, "sub_task_id": "t", "reason": r, "checked_by": "model", "audit_id": 1} for a, r in flags], "cost": None, "tripped": False}

    def drop(self, immune, flag="true"):
        with mock.patch.dict(os.environ, {SWITCH: flag}), contextlib.redirect_stdout(io.StringIO()):
            return cos._drop_false_cut_off_flags(immune, self.PARALLEL)

    def test_a_cut_off_flag_for_a_complete_answer_is_dropped(self):
        self.assertEqual(self.drop(self.immune(("cto", "answer is truncated mid-sentence")))["flags"], [])

    def test_a_cut_off_flag_for_a_really_cut_answer_is_kept(self):
        self.assertEqual(len(self.drop(self.immune(("cao", "answer is truncated mid-sentence")))["flags"]), 1)

    def test_a_flag_for_an_executor_clipped_answer_is_dropped_because_the_specialist_finished(self):
        self.assertEqual(self.drop(self.immune(("coo", "output looks incomplete")))["flags"], [])

    def test_an_unrelated_flag_is_never_dropped(self):
        self.assertEqual(len(self.drop(self.immune(("cto", "off-topic for the role: it discusses marketing")))["flags"]), 1)

    def test_with_the_switch_off_every_flag_stays(self):
        immune = self.immune(("cto", "answer is truncated mid-sentence"))
        self.assertIs(self.drop(immune, flag="false"), immune)

    def test_the_other_immune_facts_are_unchanged_and_bad_input_never_raises(self):
        immune = self.immune(("cto", "answer is truncated mid-sentence"))
        immune["tripped"] = True
        self.assertTrue(self.drop(immune)["tripped"])
        self.assertIsNone(self.drop(None))

class TheSynthesizerRunsTheLawOnBothPathsTests(unittest.TestCase):
    SOFT = "Bottom line: go.\n\nThe CSO says testing panels are set by a veterinarian. The CTO answer is truncated mid-sentence.\n\n## Confidence & Evidence\nFine.\n\n" + REVIEW

    def run_synth(self, flag, reply=None):
        ctx = board_with([CSO, CAO, CTO])
        fake = FakeSonnet(reply=reply or self.SOFT)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {SWITCH: flag, syn.RETRY_ENV: "true"}), mock.patch.object(syn, "_client", fake), contextlib.redirect_stdout(out):
            result = asyncio.run(syn.synthesize(ctx, "Should we expand?"))
        return result, fake, out.getvalue(), ctx.orchestration_run_id

    def test_the_first_memo_carries_every_constraint_and_no_false_cut_off(self):
        result, _, out, _ = self.run_synth("true")
        text = result["text"]
        self.assertIn("- CSO: " + VET, text)
        self.assertNotIn("truncated mid-sentence", text)
        self.assertEqual(text.rstrip().splitlines()[-1], REVIEW)
        self.assertIn("cos cognitive synthesis: narrative generated, applying deterministic constraint enforcement...", out)
        self.assertIn("appended_verbatim=3", out)
        self.assertIn("false_cut_off_sentences_removed=1", out)

    def test_the_log_lines_carry_counts_and_labels_only(self):
        _, _, out, _ = self.run_synth("true")
        for line in (l for l in out.splitlines() if l.startswith("cos cognitive synthesis:")):
            self.assertNotIn("veterinarian", line)
            self.assertNotIn("licensing", line)

    def test_the_retry_gets_the_same_guarantees(self):
        _, _, _, run_id = self.run_synth("true")
        again = FakeSonnet(reply=self.SOFT)
        with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch.object(syn, "_client", again), contextlib.redirect_stdout(io.StringIO()):
            retried = asyncio.run(syn.resynthesize(run_id, [{"type": "constraint", "detail": "the CSO duty was softened"}]))
        self.assertIn("- CSO: " + VET, retried["text"])
        self.assertNotIn("truncated mid-sentence", retried["text"])

    def test_with_the_switch_off_the_memo_is_exactly_what_it_was(self):
        result, _, out, _ = self.run_synth("false")
        self.assertNotIn(cd.CONSTRAINT_HEADING, result["text"])
        self.assertEqual([l for l in out.splitlines() if l.startswith("cos cognitive")], [])

    def test_a_narrative_that_already_carries_everything_comes_back_unchanged(self):
        good = "Bottom line: go.\n\nThe CSO states: " + VET + " The CAO states: " + LICENCE + " " + NOTIFY + "\n\n## Confidence & Evidence\nFine.\n\n" + REVIEW
        result, _, out, _ = self.run_synth("true", reply=good)
        self.assertNotIn(cd.CONSTRAINT_HEADING, result["text"])
        self.assertIn("appended_verbatim=0", out)

    def test_the_cut_off_status_line_names_who_may_be_called_cut_off(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            line = syn.cut_off_rule([{"agent": "cto", "truncated": False}, {"agent": "cao", "truncated": True}])
        self.assertIn("answers cut off: CAO", line)
        self.assertIn("Complete answers: CTO", line)
        self.assertIn("NEVER write truncated, cut off, incomplete", line)
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            self.assertEqual(syn.cut_off_rule([{"agent": "cto", "truncated": False}]), "")

    def test_the_status_line_reaches_the_models_prompt_only_with_the_switch_on(self):
        for flag, expected in (("true", True), ("false", False)):
            _, fake, _, _ = self.run_synth(flag)
            self.assertEqual("CUT-OFF STATUS (set by code)" in fake.calls[0]["messages"][0]["content"], expected, flag)

class TheChiefOfStaffRunsItEndToEndTests(unittest.TestCase):
    PLAN = {"simple": False, "sub_tasks": [{"key": "bio", "agent": "cao", "description": "Assess the biology.", "max_output_tokens": 1500},
                                          {"key": "hea", "agent": "cso", "description": "Assess the fish health.", "max_output_tokens": 1500}]}
    SOFT = "Bottom line: go.\n\nThe CSO says testing panels are set by a veterinarian.\n\n## Confidence & Evidence\nFine.\n\n" + REVIEW

    def run_cos(self, flag):
        answers = {"cao": CAO[2], "cso": CSO[2]}

        class Agents:
            def answer_for(self, agent):
                async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
                    return answers[agent]
                return answer

            async def kill_state(self, ids):
                return {}

        agents, out = Agents(), io.StringIO()
        patches = [mock.patch.dict(os.environ, {SWITCH: flag, "ANTHROPIC_API_KEY": "k"}), mock.patch.object(cos, "_client", FakeRouter("strategic")), mock.patch.object(cos, "_decomposer_client", decomposer(self.PLAN)),
                   mock.patch.object(syn, "_client", FakeSonnet(reply=self.SOFT)), mock.patch.object(pe, "_answer_function", agents.answer_for), mock.patch.object(pe, "_killed_agents", agents.kill_state),
                   mock.patch.object(db, "is_configured", return_value=False)]
        for p in patches:
            p.start()
        try:
            with contextlib.redirect_stdout(out):
                plan = cos.orchestrate_request("Should we expand into marine tilapia farming in the Mekong Delta over the next five years?", "consultation", user_id="alice")
        finally:
            for p in reversed(patches):
                p.stop()
        return plan, out.getvalue()

    def test_the_plans_final_response_carries_the_cso_duty_verbatim(self):
        plan, out = self.run_cos("true")
        self.assertIn("- CSO: " + VET, plan["final_response"])
        self.assertIn("cos cognitive synthesis: constraints enforced", out)

    def test_flag_off_the_same_run_is_what_it_was(self):
        plan, out = self.run_cos("false")
        self.assertNotIn(cd.CONSTRAINT_HEADING, plan["final_response"])
        self.assertNotIn("cos cognitive synthesis", out)


if __name__ == "__main__":
    unittest.main()
