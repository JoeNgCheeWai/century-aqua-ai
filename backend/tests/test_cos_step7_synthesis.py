"""
SYNTHESIS AS THE CHIEF OF STAFF'S OWN ACT (step 7 of the flow), ENABLE_COS_EXECUTIVE_SYNTHESIS.

    cd backend; python -m unittest tests.test_cos_step7_synthesis

No network, no database, no real model (the stand-ins of test_chief_of_staff and test_cos_endpoint). PROVEN: under the flag the report is written in the Chief of Staff's own voice (one identity, the faithfulness
rules intact); the Chief of Staff prints the flow as steps 5 to 9 in order, counts and labels only; the SAME flow serves the non-boardroom path (POST /api/cos for an enterprise caller) with the whole answers; the
COO gate still reviews the final report of a boardroom session; the specialists' tone is untouched; a failed synthesis degrades to the labelled join and prints why. With the flag OFF nothing is printed and every
prompt is what it was. NOT PROVEN: that a real model, given the whole answers and the Chief of Staff's voice, writes a more faithful report; only a live run and the gate show that.
"""

import asyncio
import contextlib
import io
import os
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import boardroom  # noqa: E402
from app.governance import db  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import cos_synthesis as cs  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_boardroom import QUESTION, BoardroomBase, make_plan, result  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402
from tests.test_cos_executive_synthesis import LICENSE, NOTIFY, PLAN, SYNTH_REPLY, Specialists, long_answer  # noqa: E402
from tests.test_shared_context import FakeSonnet  # noqa: E402

SWITCH = cs.ENABLE_ENV
FLOW = re.compile(r"^cos flow: step=(\d+) ", re.MULTILINE)


def run_cos(flag="true", tier="consultation", answers=None, synth=None, label="strategic"):
    """orchestrate_request end to end. Returns (plan, the writer fake, everything printed)."""
    agents, writer, out = Specialists(answers), synth or FakeSonnet(reply=SYNTH_REPLY), io.StringIO()
    patches = [mock.patch.dict(os.environ, {SWITCH: flag, "ANTHROPIC_API_KEY": "test-key"}), mock.patch.object(cos, "_client", FakeRouter(label)), mock.patch.object(cos, "_decomposer_client", decomposer(PLAN)),
               mock.patch.object(syn, "_client", writer), mock.patch.object(pe, "_answer_function", agents.answer_for), mock.patch.object(pe, "_killed_agents", agents.kill_state),
               mock.patch.object(db, "is_configured", return_value=False)]
    for patcher in patches:
        patcher.start()
    try:
        with contextlib.redirect_stdout(out):
            plan = cos.orchestrate_request(QUESTION, tier, user_id="alice")
    finally:
        for patcher in reversed(patches):
            patcher.stop()
    return plan, writer, out.getvalue()


class TheChiefOfStaffSpeaksInItsOwnVoiceTests(unittest.TestCase):
    def prompt(self, flag):
        with mock.patch.dict(os.environ, {SWITCH: flag}):
            return syn.system_prompt()

    def test_with_the_flag_on_there_is_one_identity_and_it_is_the_chief_of_staff(self):
        prompt = self.prompt("true")
        self.assertEqual(prompt.count(cs.COS_IDENTITY), 1)
        self.assertEqual(prompt.count("You are the synthesizer"), 0)  # no second, competing "who you are"
        self.assertEqual(prompt.count("You are writing as the CHIEF OF STAFF"), 1)  # the framing names the same role
        self.assertIn("this report is your own", prompt)

    def test_the_role_definition_and_the_five_rules_still_come_first(self):
        prompt = self.prompt("true")
        self.assertTrue(prompt.startswith("ROLE DEFINITION:"))
        for rule in ("R1.", "R2.", "R3.", "R4.", "R5."):
            self.assertLess(prompt.index(rule), prompt.index(cs.COS_IDENTITY), rule)

    def test_the_owning_voice_does_not_loosen_a_single_rule(self):
        for needle in ("FAITHFUL REPORTER", "STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS", "NOVELTY AND FIRST-PRINCIPLES PROTOCOL", "## Trade-Off Analysis",
                       "the CEO decides", "add no link, cause, consensus or recommendation of your own"):
            self.assertIn(needle, self.prompt("true"), needle)

    def test_with_the_flag_off_the_prompt_is_exactly_what_it_was(self):
        prompt = self.prompt("false")
        self.assertEqual(prompt, syn._SYSTEM)
        self.assertIn(cs.OLD_IDENTITY, prompt)
        self.assertNotIn(cs.COS_IDENTITY, prompt)

    def test_the_identity_line_is_really_in_the_synthesizers_text_so_the_swap_can_never_silently_miss(self):
        self.assertEqual(syn._SYSTEM.count(cs.OLD_IDENTITY), 1)

    def test_the_model_is_sent_the_chief_of_staffs_prompt(self):
        _, writer, _ = run_cos("true")
        self.assertIn(cs.COS_IDENTITY, writer.calls[0]["system"])
        _, writer, _ = run_cos("false")
        self.assertEqual(writer.calls[0]["system"], syn._SYSTEM)


class TheFlowIsPrintedInOrderTests(unittest.TestCase):
    def steps(self, text):
        return [int(n) for n in FLOW.findall(text)]

    def test_with_the_flag_on_steps_5_6_and_7_are_printed_in_that_order_with_counts_only(self):
        _, _, out = run_cos("true")
        self.assertEqual(self.steps(out), [5, 6, 7])
        five, six, seven = [line for line in out.splitlines() if line.startswith("cos flow:")]
        self.assertIn("query_type=strategic", five)
        self.assertIn("sub_tasks=2", five)
        self.assertIn("will_synthesize=True", five)
        self.assertIn("agents=cao,coo", six)
        self.assertIn("completed=2/2", six)
        self.assertIn("kept_whole=2", six)
        self.assertIn("status=synthesized", seven)
        self.assertIn("next=coo gate, then delivery", seven)
        for line in (five, six, seven):
            self.assertNotIn("licensing", line)
            self.assertNotIn(QUESTION[:20], line)

    def test_with_the_flag_off_not_one_flow_line_is_printed(self):
        _, _, out = run_cos("false")
        self.assertEqual(self.steps(out), [])

    def test_a_single_task_plan_is_planned_but_never_synthesized(self):
        one = {"simple": False, "sub_tasks": PLAN["sub_tasks"][:1]}
        agents, out = Specialists(), io.StringIO()
        with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch.object(cos, "_client", FakeRouter("strategic")), mock.patch.object(cos, "_decomposer_client", decomposer(one)):
            with mock.patch.object(pe, "_answer_function", agents.answer_for), mock.patch.object(pe, "_killed_agents", agents.kill_state), contextlib.redirect_stdout(out):
                cos.orchestrate_request(QUESTION, "consultation", user_id="a")
        self.assertEqual(self.steps(out.getvalue()), [5])

    def test_a_free_tier_query_prints_only_the_plan_line_and_runs_no_specialist(self):
        agents, out = Specialists(), io.StringIO()
        with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch.object(cos, "_client", FakeRouter("factual")), mock.patch.object(pe, "_answer_function", agents.answer_for):
            with contextlib.redirect_stdout(out):
                plan = cos.orchestrate_request("What is biofloc?", "free", user_id="a")
        self.assertEqual((agents.calls, plan["execution_mode"], plan["synthesis"]), ([], "single", None))
        self.assertEqual(self.steps(out.getvalue()), [5])

    def test_a_failed_synthesis_prints_why_and_degrades_to_the_labelled_join(self):
        plan, _, out = run_cos("true", synth=FakeSonnet(error=RuntimeError("SECRET provider detail")))
        self.assertEqual(plan["synthesis"]["status"], "fallback_join")  # the writer\'s own fall-back: the join of the whole answers
        self.assertIn(NOTIFY, plan["final_response"])
        self.assertEqual(self.steps(out), [5, 6, 7])
        self.assertNotIn("SECRET", out)

    def test_a_synthesis_that_raises_is_none_and_prints_step_7_failed_and_the_run_survives(self):
        async def boom(*args, **kwargs):
            raise ValueError("SECRET")

        out = io.StringIO()
        with mock.patch.dict(os.environ, {SWITCH: "true"}), contextlib.redirect_stdout(out):
            got = asyncio.run(cos._synthesize_as_chief_of_staff.__wrapped__(None, "q", "u", {"results": []}, None, None)) if hasattr(cos._synthesize_as_chief_of_staff, "__wrapped__") else None
        if got is None:
            with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch.object(cos, "synthesize", boom), contextlib.redirect_stdout(out):
                got = asyncio.run(cos._synthesize_as_chief_of_staff(None, "q", "u", {"results": []}, None, None))
        self.assertIsNone(got)
        self.assertIn("step=7 synthesis failed error=ValueError fallback=labelled join", out.getvalue())
        self.assertNotIn("SECRET", out.getvalue())

    def test_flow_line_never_raises_and_is_silent_when_off(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}), contextlib.redirect_stdout(io.StringIO()) as out:
            cs.flow_line(7, "x", a=1)
        self.assertEqual(out.getvalue(), "")
        with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch("builtins.print", side_effect=OSError("closed")):
            cs.flow_line(7, "x", a=1)


class TheNonBoardroomPathGetsTheWholeAnswersTests(unittest.TestCase):
    """POST /api/cos for an ENTERPRISE caller runs the same orchestrate_request inline and answers with the synthesis: the flag must reach it too."""

    def test_an_enterprise_orchestration_synthesizes_from_the_whole_answers(self):
        plan, writer, out = run_cos("true", tier="enterprise")
        prompt = writer.calls[0]["messages"][0]["content"]
        self.assertEqual((plan["execution_mode"], plan["synthesis"]["status"]), ("parallel", "synthesized"))
        self.assertIn(NOTIFY, prompt)
        self.assertIn(LICENSE, prompt)
        self.assertEqual([int(n) for n in FLOW.findall(out)], [5, 6, 7])
        self.assertIn(cs.COS_IDENTITY, writer.calls[0]["system"])

    def test_the_same_enterprise_run_with_the_flag_off_is_clipped_exactly_as_before(self):
        plan, writer, out = run_cos("false", tier="enterprise")
        self.assertNotIn(NOTIFY, writer.calls[0]["messages"][0]["content"])
        self.assertIn("| CLIPPED:", writer.calls[0]["messages"][0]["content"])
        self.assertEqual(FLOW.findall(out), [])

    def test_the_cos_endpoint_answers_with_the_cohesive_report_and_its_standard_shape(self):
        from tests import test_cos_endpoint as ce

        class Case(ce.OrchestrationCase):
            def runTest(self):
                pass

        case = Case()
        case.setUp()
        long = {"cao": long_answer("cao"), "coo": long_answer("coo", with_constraints=False)}

        class Long(ce.FakeAgents):
            def answer_for(self, agent):
                async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
                    self.calls.append({"agent": agent, "prompt": prompt, "history": history, "audit": audit, "user_id": user_id})
                    return long[agent]
                return answer

        out = case.ask(tier="enterprise", flags={**ce.SWITCHES_ON, SWITCH: "true"}, agents=Long())
        body = out.response.json()
        self.assertEqual(out.response.status_code, 200, out.response.text)
        self.assertEqual(set(body), ce.STANDARD_KEYS)
        self.assertTrue(body["reply"].startswith("Bottom line: scripted synthesis"))
        self.assertIn(NOTIFY, out.synth.calls[0]["messages"][0]["content"])  # the endpoint\'s own run read the whole answer
        self.assertEqual(case.solo.await_count, 0)


class TheCooGateStillReviewsTheFinalReportTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plan = make_plan(results=[result("cao", output=long_answer("cao")), result("coo", output=long_answer("coo", False))])

    async def run_printed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_id = await self.run_session()
        return job_id, out.getvalue()

    async def test_the_gate_reviews_the_report_once_and_steps_8_and_9_are_printed(self):
        job_id, out = await self.run_printed()
        self.call_model.assert_awaited_once()
        self.assertIn(self.plan["final_response"], self.gate_prompt_seen)
        self.assertIn(NOTIFY, self.gate_prompt_seen)
        steps = [int(n) for n in FLOW.findall(out)]
        self.assertEqual(steps, [8, 9])
        self.assertIn("step=8 coo gate status=passed decided_by=coo_model violations=0 retried=False", out)
        self.assertIn("step=9 delivered tier=consultation", out)
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "delivered")

    async def test_a_rejected_report_is_never_delivered_and_step_9_is_not_printed(self):
        from tests.test_boardroom import verdict

        self.gate_text = verdict(False, [{"type": "faithfulness", "detail": "an invented figure"}], "Not faithful.")
        job_id, out = await self.run_printed()
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "failed")
        self.assertIn("step=8 coo gate status=rejected", out)
        self.assertNotIn("step=9", out)

    async def test_an_internal_report_is_held_for_the_ceo_and_step_9_says_so(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.run_session(tier="internal")
        self.assertIn("step=9 held for the CEO tier=internal", out.getvalue())

    async def test_with_the_flag_off_the_session_prints_no_flow_line(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            _, out = await self.run_printed()
        self.assertEqual(FLOW.findall(out), [])


class TheSpecialistsAreStillTheOnlyOnesWhoseToneIsAdaptedTests(unittest.TestCase):
    def test_the_synthesizers_prompt_carries_no_tone_block_and_the_specialists_still_do(self):
        from tests.test_conscious_integration import FRUSTRATED, FakeHaiku, flow, reply

        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            plan, _, _, agents, _ = flow(FRUSTRATED, haiku=FakeHaiku(raw=reply("frustrated", 0.92, "repeats and complains")))
        for agent in ("cao", "coo"):
            self.assertIn("User is frustrated. Skip background.", agents.prompts[agent], agent)
        _, writer, _ = run_cos("true")
        self.assertNotIn("COMMUNICATION STYLE", writer.calls[0]["system"])


if __name__ == "__main__":
    unittest.main()
