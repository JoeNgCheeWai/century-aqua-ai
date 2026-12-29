"""
SYNTHESIS AS THE CHIEF OF STAFF'S NATIVE COGNITIVE ACT (ENABLE_COS_NATIVE_SYNTHESIS, chief_of_staff._native_synthesis).

    cd backend; python -m unittest tests.test_cos_native_synthesis

No network, no database, no real model (the stand-ins of test_cos_executive_synthesis). PROVEN: with the flag on the Chief of Staff drives the synthesis steps itself (gather, write, enforce the Code Law,
finish) and does NOT call ``synthesizer.synthesize``; the Code Law (constraints appended word for word, false cut-off claims removed) runs under its authority and is printed as its own act, in order, counts
and labels only; the memo is BYTE-IDENTICAL to the one the handoff makes (the flag moves control, not text); the writer is called once; every failure path ends as before (labelled join, or the quiet None); a
context that is not the user's is refused. With the flag off nothing is printed and the old call is the one made. NOT PROVEN: that a real model's memo passes the COO gate; only a live run shows that.
The governance (COO audits, the user decides) is untouched by this change and is pinned by test_authority_layer and test_decision_contract, which are also run with this flag on.
"""

import asyncio
import contextlib
import io
import os
import re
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
from tests.test_boardroom import QUESTION  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402
from tests.test_cos_executive_synthesis import LICENSE, NOTIFY, PLAN, SYNTH_REPLY, Specialists  # noqa: E402
from tests.test_shared_context import FakeSonnet, board  # noqa: E402

NATIVE = cos.NATIVE_ENV
LAW = cd.DETERMINISTIC_ENV
EXECUTIVE = "ENABLE_COS_EXECUTIVE_SYNTHESIS"
LINE = re.compile(r"^authority: cos cognitive synthesis (.*)$", re.MULTILINE)
CUT_OFF = "The CAO's answer was cut off mid-sentence, so treat it with care."
REPLY_WITH_FALSE_CUT_OFF = "Bottom line: proceed in stages. " + CUT_OFF + "\n\n## Confidence & Evidence\nMixed.\n\nRecommendation for human review: decide on phase one."


def run_cos(native="true", law="true", synth=None, tier="consultation", plan=PLAN, answers=None, executive="true"):
    """orchestrate_request end to end. Returns (plan, the writer fake, everything printed). The executive flag is ON by default: the specialists' whole answers must reach the findings, or the old clip can cut
    a constraint away BEFORE the Code Law (which enforces only what the findings hold) can see it."""
    agents, writer, out = Specialists(answers), synth or FakeSonnet(reply=SYNTH_REPLY), io.StringIO()
    patches = [mock.patch.dict(os.environ, {NATIVE: native, LAW: law, EXECUTIVE: executive, "ANTHROPIC_API_KEY": "test-key"}), mock.patch.object(cos, "_client", FakeRouter("strategic")),
               mock.patch.object(cos, "_decomposer_client", decomposer(plan)), mock.patch.object(syn, "_client", writer), mock.patch.object(pe, "_answer_function", agents.answer_for),
               mock.patch.object(pe, "_killed_agents", agents.kill_state), mock.patch.object(db, "is_configured", return_value=False)]
    for patcher in patches:
        patcher.start()
    try:
        with contextlib.redirect_stdout(out):
            result = cos.orchestrate_request(QUESTION, tier, user_id="alice")
    finally:
        for patcher in reversed(patches):
            patcher.stop()
    return result, writer, out.getvalue()


def lines(text):
    return LINE.findall(text)


class TheSwitchTests(unittest.TestCase):
    def test_off_by_default_and_only_on_true_1_yes(self):
        with mock.patch.dict(os.environ, {NATIVE: ""}):
            self.assertFalse(cos.native_synthesis_enabled())
        for value, expected in (("on", True), (" TRUE ", True), ("1", True), ("yes", True), ("false", False), ("0", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {NATIVE: value}):
                self.assertEqual(cos.native_synthesis_enabled(), expected, value)

    def test_it_is_read_on_every_call(self):
        with mock.patch.dict(os.environ, {NATIVE: "true"}):
            self.assertTrue(cos.native_synthesis_enabled())
        with mock.patch.dict(os.environ, {NATIVE: "false"}):
            self.assertFalse(cos.native_synthesis_enabled())


class TheChiefOfStaffDrivesTheStepsItselfTests(unittest.TestCase):
    def test_with_the_flag_on_the_synthesizers_one_call_entry_point_is_never_used(self):
        boom = mock.Mock(side_effect=AssertionError("the handoff was used"))
        with mock.patch.object(cos, "synthesize", boom):
            result, writer, _ = run_cos("true")
        boom.assert_not_called()
        self.assertEqual(result["synthesis"]["status"], "synthesized")
        self.assertEqual(len(writer.calls), 1)  # ONE model call, as before

    def test_with_the_flag_off_the_handoff_is_what_runs(self):
        real = cos.synthesize
        spy = mock.AsyncMock(side_effect=real)
        with mock.patch.object(cos, "synthesize", spy):
            result, writer, out = run_cos("false")
        spy.assert_awaited_once()
        self.assertEqual(lines(out), [])  # not one native line
        self.assertEqual(result["synthesis"]["status"], "synthesized")
        self.assertEqual(len(writer.calls), 1)

    def test_the_cognitive_act_is_printed_in_order_as_the_chief_of_staffs_own(self):
        _, _, out = run_cos("true")
        said = lines(out)
        order = ["initiated", "writing the narrative", "narrative written, enforcing the code law", "code law applied", "done"]
        positions = [next(i for i, line in enumerate(said) if line.startswith(step)) for step in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("initiated findings=2", said[0])
        self.assertIn("status=synthesized", said[-1])
        self.assertIn("next=coo audits, the user decides", said[-1])

    def test_the_log_lines_carry_counts_and_labels_never_report_or_answer_text(self):
        _, _, out = run_cos("true")
        for line in lines(out):
            for secret in ("licensing", "regulator", "veterinarian", QUESTION[:20], "Bottom line"):
                self.assertNotIn(secret, line)

    def test_with_the_flag_off_nothing_native_is_printed(self):
        _, _, out = run_cos("false")
        self.assertNotIn("cos cognitive synthesis initiated", out)
        self.assertEqual(lines(out), [])

    def test_the_step_7_flow_line_is_still_printed_when_the_executive_flag_is_on(self):
        _, _, out = run_cos("true")
        self.assertIn("cos flow: step=7", out)
        self.assertIn("status=synthesized", out)


class TheMemoIsTheSameEitherWayTests(unittest.TestCase):
    """The flag moves control, not text: same findings, same model reply, same report, byte for byte."""

    def test_the_synthesis_text_is_identical_with_the_code_law_on(self):
        native, _, _ = run_cos("true", law="true")
        handoff, _, _ = run_cos("false", law="true")
        self.assertEqual(native["synthesis"]["text"], handoff["synthesis"]["text"])
        self.assertEqual(native["final_response"], handoff["final_response"])

    def test_the_synthesis_text_is_identical_with_the_code_law_off(self):
        native, _, _ = run_cos("true", law="false")
        handoff, _, _ = run_cos("false", law="false")
        self.assertEqual(native["synthesis"]["text"], handoff["synthesis"]["text"])

    def test_the_facts_about_the_synthesis_are_identical(self):
        native, _, _ = run_cos("true")
        handoff, _, _ = run_cos("false")
        for key in ("status", "llm_calls", "model", "contributing_agents", "contributions", "gaps", "conflicts", "scenarios", "trade_off"):
            self.assertEqual(native["synthesis"][key], handoff["synthesis"][key], key)

    def test_the_model_is_sent_the_same_prompt(self):
        _, native_writer, _ = run_cos("true")
        _, handoff_writer, _ = run_cos("false")
        self.assertEqual(native_writer.calls[0]["system"], handoff_writer.calls[0]["system"])
        self.assertEqual(native_writer.calls[0]["messages"], handoff_writer.calls[0]["messages"])

    def test_check_narrative_then_apply_code_law_is_exactly_finalize(self):
        ctx = board(findings=[("cao", "t1", LICENSE + " Confidence: 60%."), ("coo", "t2", "Run a pilot. Confidence: 70%.")])
        items, gaps = syn.contributions(asyncio.run(ctx.get_all_findings()))
        with mock.patch.dict(os.environ, {LAW: "true"}), contextlib.redirect_stdout(io.StringIO()):
            one = syn.finalize(SYNTH_REPLY, items, gaps, None, None, query="q")
            two = syn.apply_code_law(syn.check_narrative(SYNTH_REPLY, items, None, query="q"), items, gaps, None, None)
        self.assertEqual(one, two)


class TheCodeLawRunsUnderTheChiefOfStaffsAuthorityTests(unittest.TestCase):
    def test_a_constraint_the_narrative_dropped_is_appended_word_for_word(self):
        result, _, _ = run_cos("true", law="true")
        text = result["synthesis"]["text"]
        self.assertIn(cd.CONSTRAINT_HEADING, text)
        self.assertIn(LICENSE, text)
        self.assertIn(NOTIFY, text)
        self.assertEqual(result["final_response"], text)  # what the COO gate reads is the enforced report

    def test_the_constraints_sit_before_the_closing_review_line(self):
        text = run_cos("true", law="true")[0]["synthesis"]["text"]
        self.assertLess(text.index(cd.CONSTRAINT_HEADING), text.index("Recommendation for human review"))

    def test_the_code_law_is_printed_as_the_chief_of_staffs_act_and_the_law_itself_still_reports(self):
        _, _, out = run_cos("true", law="true")
        self.assertIn("deterministic=True", out)
        self.assertIn("cos cognitive synthesis: constraints enforced", out)  # cos_deterministic's own line, unchanged
        self.assertRegex(out, r"authority: cos cognitive synthesis code law applied report_chars=\d+ constraints_ledgered=[1-9]")

    def test_with_the_code_law_off_nothing_is_appended_and_the_act_says_so(self):
        result, _, out = run_cos("true", law="false")
        self.assertNotIn(cd.CONSTRAINT_HEADING, result["synthesis"]["text"])
        self.assertIn("deterministic=False", out)
        self.assertIn("constraints_ledgered=0", out)

    def test_a_false_cut_off_claim_is_removed_when_the_answers_were_complete(self):
        native, _, _ = run_cos("true", law="true", synth=FakeSonnet(reply=REPLY_WITH_FALSE_CUT_OFF))
        self.assertNotIn("cut off", native["synthesis"]["text"])
        handoff, _, _ = run_cos("false", law="true", synth=FakeSonnet(reply=REPLY_WITH_FALSE_CUT_OFF))
        self.assertEqual(native["synthesis"]["text"], handoff["synthesis"]["text"])

    def test_the_attribution_checks_still_run_on_the_narrative_before_the_code_adds_its_sections(self):
        seen = []
        real = syn.check_narrative

        def spy(raw, *args, **kwargs):
            seen.append(raw)
            return real(raw, *args, **kwargs)
        with mock.patch.object(syn, "check_narrative", spy):
            run_cos("true")
        self.assertEqual(seen, [SYNTH_REPLY])  # the model's own text, before any code-written section


class EveryFailurePathEndsAsItAlwaysDidTests(unittest.TestCase):
    def test_a_writer_that_fails_gives_the_labelled_join_not_a_crash(self):
        native, _, out = run_cos("true", synth=FakeSonnet(error=RuntimeError("SECRET boom")))
        handoff, _, _ = run_cos("false", synth=FakeSonnet(error=RuntimeError("SECRET boom")))
        self.assertEqual(native["synthesis"]["status"], "fallback_join")
        self.assertEqual(native["synthesis"]["text"], handoff["synthesis"]["text"])
        self.assertIn("the narrative failed", out)
        self.assertNotIn("SECRET", out)

    def test_a_writer_that_returns_nothing_gives_the_labelled_join(self):
        native, _, _ = run_cos("true", synth=FakeSonnet(reply="   "))
        self.assertEqual(native["synthesis"]["status"], "fallback_join")

    def test_a_single_task_plan_is_never_synthesized_and_never_calls_the_model(self):
        one = {"simple": False, "sub_tasks": PLAN["sub_tasks"][:1]}
        _, writer, out = run_cos("true", plan=one)
        self.assertEqual(writer.calls, [])
        self.assertEqual(lines(out), [])

    def test_an_error_inside_the_native_steps_is_the_same_quiet_none(self):
        with mock.patch.object(syn, "write_narrative", side_effect=RuntimeError("SECRET boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR") as logs:
            result, _, out = run_cos("true")
        self.assertIsNone(result["synthesis"])
        self.assertEqual(result["parallel_execution"]["status"], "completed")
        self.assertEqual(result["final_response"], result["parallel_execution"]["synthesis_payload"]["combined_text"])
        self.assertNotIn("SECRET", "\n".join(logs.output))
        self.assertNotIn("SECRET", out)


class TheContextIsTheUsersOwnTests(unittest.TestCase):
    def run_native(self, ctx, user):
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(cos._native_synthesis(ctx, QUESTION, user, None, None))

    def test_a_context_that_is_not_this_users_is_refused_before_anything_is_read(self):
        ctx = board(user="u1", findings=[("cao", "t1", "A. Confidence: 60%."), ("coo", "t2", "B. Confidence: 70%.")])
        with mock.patch.object(syn, "write_narrative", side_effect=AssertionError("the model was reached")):
            with self.assertRaises(syn.ScopeError):
                self.run_native(ctx, "someone-else")

    def test_a_non_context_is_a_programming_error(self):
        with self.assertRaises(TypeError):
            self.run_native(object(), "u1")

    def test_no_findings_is_the_same_empty_result_with_no_model_call(self):
        ctx = board(user="u1", findings=[])
        with mock.patch.object(syn, "write_narrative", side_effect=AssertionError("the model was reached")):
            result = self.run_native(ctx, "u1")
        self.assertEqual(result["status"], "no_findings")
        self.assertEqual(result["llm_calls"], 0)


class TheRetryStillWorksOnANativeMemoTests(unittest.TestCase):
    def test_a_native_memo_is_remembered_for_the_one_regeneration_when_the_retry_is_on(self):
        syn._remembered.clear()
        with mock.patch.dict(os.environ, {syn.RETRY_ENV: "true"}):
            result, _, _ = run_cos("true")
        run_id = result["synthesis"]["orchestration_run_id"]
        self.assertIn(run_id, syn._remembered)
        syn.forget(run_id)

    def test_nothing_is_remembered_when_the_retry_is_off(self):
        syn._remembered.clear()
        with mock.patch.dict(os.environ, {syn.RETRY_ENV: "false"}):
            result, _, _ = run_cos("true")
        self.assertNotIn(result["synthesis"]["orchestration_run_id"], syn._remembered)


if __name__ == "__main__":
    unittest.main()

