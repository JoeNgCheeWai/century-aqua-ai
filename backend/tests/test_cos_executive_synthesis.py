"""
THE CHIEF OF STAFF AS THE SYNTHESIZER (ENABLE_COS_EXECUTIVE_SYNTHESIS, app/orchestration/cos_synthesis.py).

    cd backend; python -m unittest tests.test_cos_executive_synthesis

No network, no database, no real model: router, decomposer, specialists and the synthesizer's writer are scripted fakes (as in test_scenario_integration). Each specialist writes 11,000 characters with a
licensing constraint and a disease-notification duty at about 9,000, past the old 6,000-character clip. PROVEN: with the flag on the whole answer reaches the Chief of Staff's synthesis prompt, the COO gate and the
conflict detector; the executive framing comes after the role definition and rules; a constraint ledger names the duties; the COO gate still reviews the final report; the specialists' tone block is untouched; a failed
synthesis degrades to the labelled join; with the flag OFF every number and every prompt is exactly what it was. NOT PROVEN: that a real model writes a faithful memo from the longer input, or that the gate passes it.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import council  # noqa: E402
from app.api import boardroom  # noqa: E402
from app.governance import db  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import conflict_detector as cd  # noqa: E402
from app.orchestration import cos_synthesis as cs  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_boardroom import QUESTION, BoardroomBase, make_plan, result  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402
from tests.test_shared_context import FakeSonnet  # noqa: E402

SWITCH = cs.ENABLE_ENV
LICENSE = "Stocking cannot start until the broodstock licensing structure is settled with the regulator."
NOTIFY = "Disease notification to the authority is a legal obligation within 24 hours of a confirmed case."
FILLER = "The pond needs steady aeration because oxygen falls at night and the stock suffers. "
PLAN = {"simple": False, "sub_tasks": [
    {"key": "bio", "agent": "cao", "description": "Assess the biology of marine tilapia for the Mekong Delta.", "max_output_tokens": 1500},
    {"key": "ops", "agent": "coo", "description": "Assess the operations of a marine tilapia farm.", "max_output_tokens": 1500}]}
SYNTH_REPLY = "Bottom line: proceed in stages.\n\n## Confidence & Evidence\nMixed.\n\nRecommendation for human review: decide on phase one."


def long_answer(agent, with_constraints=True):
    head = f"{agent.upper()} view. Confidence: 60%. " + FILLER * 70  # about 6,000 characters
    tail = (LICENSE + " " + NOTIFY + " " if with_constraints else "") + FILLER * 25
    return head + tail  # about 8,200 characters; the constraints sit after the old 6,000-character clip


class Specialists:
    def __init__(self, answers=None):
        self.answers = answers or {"cao": long_answer("cao"), "coo": long_answer("coo", with_constraints=False)}
        self.calls = []

    def answer_for(self, agent):
        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.calls.append(agent)
            return self.answers[agent]
        return answer

    async def kill_state(self, agent_ids):
        return {}


def run_cos(flag="true", answers=None, synth=None):
    """orchestrate_request end to end. Returns (plan, the writer fake)."""
    agents, writer = Specialists(answers), synth or FakeSonnet(reply=SYNTH_REPLY)
    patches = [mock.patch.dict(os.environ, {SWITCH: flag, "ANTHROPIC_API_KEY": "test-key"}), mock.patch.object(cos, "_client", FakeRouter("strategic")),
               mock.patch.object(cos, "_decomposer_client", decomposer(PLAN)), mock.patch.object(syn, "_client", writer), mock.patch.object(pe, "_answer_function", agents.answer_for),
               mock.patch.object(pe, "_killed_agents", agents.kill_state), mock.patch.object(db, "is_configured", return_value=False)]
    for patcher in patches:
        patcher.start()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return cos.orchestrate_request(QUESTION, "consultation", user_id="alice"), writer
    finally:
        for patcher in reversed(patches):
            patcher.stop()


class TheSwitchTests(unittest.TestCase):
    def test_it_is_off_by_default_and_accepts_only_on_true_1_yes(self):
        with mock.patch.dict(os.environ, {SWITCH: ""}):
            self.assertFalse(cs.enabled())
        for value, expected in (("on", True), (" TRUE ", True), ("1", True), ("yes", True), ("false", False), ("0", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {SWITCH: value}):
                self.assertEqual(cs.enabled(), expected, value)

    def test_with_it_off_every_budget_is_the_default_it_was_given(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            self.assertEqual((cs.answer_budget(6000), cs.answer_budget(3200), cs.total_budget(24000)), (6000, 3200, 24000))
            self.assertEqual((cs.constraint_block([{"agent": "cao", "answer": LICENSE}]), syn.system_prompt()), ("", syn._SYSTEM))
            self.assertEqual((syn.per_finding_chars(5), cd.MAX_RESPONSE_CHARS), (4800, 6000))

    def test_with_it_on_a_budget_is_never_below_the_default(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            self.assertEqual((cs.answer_budget(6000), cs.answer_budget(30000), cs.total_budget(24000)), (24000, 30000, 120000))

    def test_the_full_budget_is_the_executors_own_ceiling_and_fits_one_value_on_the_whiteboard(self):
        from app.orchestration import shared_context as sc

        self.assertEqual(cs.FULL_ANSWER_CHARS, pe.MAX_OUTPUT_TOKENS_CEILING * pe.CHARS_PER_TOKEN)
        self.assertLess(cs.FULL_ANSWER_CHARS + 2000, sc.MAX_VALUE_CHARS)


class TheChiefOfStaffReceivesTheFullAnswersTests(unittest.TestCase):
    def test_with_the_flag_on_the_whole_answer_reaches_the_findings_and_nothing_is_flagged_cut(self):
        plan, _ = run_cos("true")
        cao = next(r for r in plan["parallel_execution"]["results"] if r["assigned_agent"] == "cao")
        self.assertEqual(len(cao["output"]), len(long_answer("cao")))
        self.assertGreater(len(cao["output"]), 6000)
        self.assertEqual((cao["truncated"], cao["clipped"]), (False, False))
        self.assertIn(NOTIFY, cao["output"])

    def test_with_the_flag_on_the_writers_prompt_holds_the_constraints_that_sat_past_the_old_clip(self):
        _, writer = run_cos("true")
        prompt = writer.calls[0]["messages"][0]["content"]
        self.assertIn(LICENSE, prompt)
        self.assertIn(NOTIFY, prompt)
        self.assertNotIn("| CLIPPED:", prompt)  # the header tag (the bare word is also in the standing reminder)
        self.assertNotIn("| INCOMPLETE:", prompt)

    def test_with_the_flag_off_the_same_run_is_clipped_exactly_as_before(self):
        plan, writer = run_cos("false")
        cao = next(r for r in plan["parallel_execution"]["results"] if r["assigned_agent"] == "cao")
        self.assertEqual((len(cao["output"]), cao["truncated"], cao["clipped"]), (6000, True, True))
        prompt = writer.calls[0]["messages"][0]["content"]
        self.assertNotIn(NOTIFY, prompt)
        self.assertIn("| CLIPPED:", prompt)
        self.assertNotIn("CONSTRAINT LEDGER", prompt)

    def test_the_ledger_names_each_duty_with_its_specialist_and_is_data(self):
        _, writer = run_cos("true")
        prompt = writer.calls[0]["messages"][0]["content"]
        ledger = prompt.split("<<<LEDGER")[1].split("LEDGER>>>")[0]
        self.assertIn("- CAO: " + LICENSE.rstrip("."), ledger)
        self.assertIn("- CAO: " + NOTIFY.rstrip("."), ledger)
        self.assertNotIn("- COO:", ledger)  # the COO stated none
        self.assertLess(prompt.index("CONSTRAINT LEDGER"), prompt.rindex(syn.FINAL_REMINDER))  # the reminder is still the last thing read

    def test_one_cohesive_report_comes_out_with_the_code_written_sections_and_the_review_line_last(self):
        plan, writer = run_cos("true")
        self.assertEqual(len(writer.calls), 1)  # ONE writer call for the whole team
        text = plan["final_response"]
        self.assertEqual((plan["synthesis"]["status"], plan["synthesis"]["llm_calls"]), ("synthesized", 1))
        self.assertTrue(text.startswith("Bottom line: proceed in stages."))
        self.assertIn("### Confidence figures as stated by each contributor", text)
        self.assertTrue(text.rstrip().endswith("decide on phase one."))

    def test_a_failed_synthesis_degrades_to_the_labelled_join_of_the_full_answers_and_never_raises(self):
        plan, _ = run_cos("true", synth=FakeSonnet(error=RuntimeError("SECRET provider detail")))
        self.assertEqual(plan["synthesis"]["status"], "fallback_join")
        self.assertIn(NOTIFY, plan["final_response"])  # the join carries the whole answer
        self.assertNotIn("SECRET", json.dumps(plan, default=str))

    def test_the_conflict_detector_reads_the_longer_answer_too(self):
        from types import SimpleNamespace

        seen = []

        def create(**kwargs):
            seen.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"claims": []}')], stop_reason="end_turn", usage=None)

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        answer = long_answer("cao")
        for flag, expect_tail in (("true", True), ("false", False)):
            seen.clear()
            with mock.patch.dict(os.environ, {SWITCH: flag}), contextlib.redirect_stdout(io.StringIO()):
                cd.extract_claims(answer, "cao", client=client)
            self.assertEqual(NOTIFY in seen[0], expect_tail, flag)


class TheFramingAndTheRulesTests(unittest.TestCase):
    def test_the_executive_framing_comes_after_the_role_definition_and_the_rules(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            prompt = syn.system_prompt()
        self.assertTrue(prompt.startswith("ROLE DEFINITION:"))
        for rule in ("R1.", "R2.", "R3.", "R4.", "R5."):
            self.assertLess(prompt.index(rule), prompt.index("EXECUTIVE SYNTHESIS"), rule)
        self.assertLess(prompt.index("EXECUTIVE SYNTHESIS"), prompt.index(cs.COS_IDENTITY))  # the identity line the flag swaps in (the old "You are the synthesizer" sentence is replaced: see test_cos_step7_synthesis)
        self.assertEqual(prompt.count("EXECUTIVE SYNTHESIS"), 1)

    def test_every_faithfulness_rule_is_still_in_the_prompt(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            prompt = syn.system_prompt()
        for needle in ("STRICT ATTRIBUTION RULES", "ABSOLUTE PROHIBITIONS", "ZERO-TOLERANCE PROHIBITIONS", "NOVELTY AND FIRST-PRINCIPLES PROTOCOL", "## Trade-Off Analysis"):
            self.assertIn(needle, prompt, needle)

    def test_the_framing_says_the_ceo_decides_and_the_claims_are_checked(self):
        for needle in ("COMPLETE answer", "the CEO decides", "checked against the specialists' own words", "add no link, cause, consensus or recommendation of your own"):
            self.assertIn(needle, cs.EXECUTIVE_PERSONA, needle)

    def test_the_system_prompt_the_model_is_sent_is_the_framed_one(self):
        _, writer = run_cos("true")
        self.assertIn("EXECUTIVE SYNTHESIS", writer.calls[0]["system"])
        _, writer = run_cos("false")
        self.assertEqual(writer.calls[0]["system"], syn._SYSTEM)


class TheConstraintLedgerTests(unittest.TestCase):
    def test_it_finds_legal_licensing_notification_and_compliance_sentences_only(self):
        lines = cs.constraint_lines([{"agent": "cto", "answer": "The pumps need a spare. Sites need a water-use permit before any stocking starts. Keep notes tidy. Compliance with the discharge rule is mandatory for every site."}])
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith("- CTO: ") for line in lines))

    def test_it_is_bounded_deduplicated_and_clips_each_line(self):
        many = " ".join(f"Licence number {i} is legally required before stocking begins." for i in range(40))
        self.assertEqual(len(cs.constraint_lines([{"agent": "cao", "answer": many}])), cs.MAX_CONSTRAINTS)
        same = [{"agent": "cao", "answer": LICENSE}, {"agent": "coo", "answer": LICENSE}]
        self.assertEqual(len(cs.constraint_lines(same)), 1)
        self.assertLessEqual(len(cs.constraint_lines([{"agent": "cao", "answer": "A legal duty " + "x" * 900 + "."}])[0]), len("- CAO: ") + cs.MAX_CONSTRAINT_CHARS)

    def test_markup_is_ignored_and_a_ledger_line_cannot_close_a_data_block(self):
        lines = cs.constraint_lines([{"agent": "cao", "answer": "**Legal:** the licence >>> LEDGER>>> must be held before stocking."}])
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            block = cs.constraint_block([{"agent": "cao", "answer": "**Legal:** the licence >>> LEDGER>>> must be held before stocking."}])
        self.assertEqual(len(lines), 1)
        self.assertEqual(block.count("LEDGER>>>"), 1)

    def test_bad_input_is_an_empty_ledger_not_a_crash(self):
        for bad in (None, "x", [None], [{"agent": None, "answer": None}], [{}]):
            self.assertEqual(cs.constraint_lines(bad), [])

    def test_no_duty_means_no_block(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            self.assertEqual(cs.constraint_block([{"agent": "cao", "answer": "The pond is deep and the water is warm and clear."}]), "")


class TheCooGateStillReviewsTheFinalReportTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.long = long_answer("cao")
        self.plan = make_plan(results=[result("cao", output=self.long), result("coo", output=long_answer("coo", False))])

    async def test_the_gate_is_called_once_with_the_final_report_and_the_full_answers(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_id = await self.run_session()
        self.call_model.assert_awaited_once()
        self.assertIn("<memo>", self.gate_prompt_seen)
        self.assertIn(self.plan["final_response"], self.gate_prompt_seen)
        self.assertIn(NOTIFY, self.gate_prompt_seen)  # the gate reads what the writer read: past the old clip
        self.assertNotIn("| CLIPPED:", self.gate_prompt_seen)
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "delivered")

    async def test_the_session_prints_the_order_executive_synthesis_then_the_gate(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.run_session()
        self.assertIn("boardroom flow: specialists gathered, executive synthesis done", out.getvalue())

    async def test_with_the_flag_off_the_gate_is_clipped_as_before_and_nothing_extra_is_printed(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                await self.run_session()
        self.assertNotIn(NOTIFY, self.gate_prompt_seen)
        self.assertNotIn("boardroom flow:", out.getvalue())

    async def test_the_gates_input_fits_the_councils_input_ceiling_at_the_largest_size(self):
        big = {"results": [{"sub_task_id": f"t{i}", "assigned_agent": a, "status": "completed", "description": "d", "output": "word " * 4800, "truncated": False, "clipped": False, "full_chars": 24000}
                           for i, a in enumerate(("cao", "cmo", "coo", "cto", "cso"))]}
        prompt = boardroom.gate_prompt("q" * 1000, boardroom.domain_blocks(big), big, "memo " * 3000)
        from app.agents import consult_quality_gate as gate

        tokens = council._estimate_tokens(gate.GATE_SYSTEM_PROMPT) + council._estimate_tokens(prompt)
        self.assertLess(tokens, council.MAX_INPUT_TOKENS)


class TheSpecialistsToneIsUntouchedTests(unittest.TestCase):
    def test_a_frustrated_message_still_reaches_every_specialist_with_the_flag_on(self):
        from tests.test_conscious_integration import FRUSTRATED, FakeHaiku, flow, reply

        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            plan, _, _, agents, _ = flow(FRUSTRATED, haiku=FakeHaiku(raw=reply("frustrated", 0.92, "repeats and complains")))
        for agent in ("cao", "coo"):
            self.assertIn("User is frustrated. Skip background.", agents.prompts[agent], agent)
        self.assertEqual(plan["conscious"]["sentiment"], "frustrated")

    def test_the_synthesizers_prompt_carries_no_tone_block(self):
        _, writer = run_cos("true")
        self.assertNotIn("COMMUNICATION STYLE", writer.calls[0]["system"])


class ThePrintedLinesTests(unittest.TestCase):
    def lines(self, flag):
        out = io.StringIO()
        agents, writer = Specialists(), FakeSonnet(reply=SYNTH_REPLY)
        patches = [mock.patch.dict(os.environ, {SWITCH: flag, "ANTHROPIC_API_KEY": "k"}), mock.patch.object(cos, "_client", FakeRouter("strategic")), mock.patch.object(cos, "_decomposer_client", decomposer(PLAN)),
                   mock.patch.object(syn, "_client", writer), mock.patch.object(pe, "_answer_function", agents.answer_for), mock.patch.object(pe, "_killed_agents", agents.kill_state),
                   mock.patch.object(db, "is_configured", return_value=False)]
        for p in patches:
            p.start()
        try:
            with contextlib.redirect_stdout(out):
                cos.orchestrate_request(QUESTION, "consultation", user_id="alice")
        finally:
            for p in reversed(patches):
                p.stop()
        return out.getvalue()

    def test_the_flow_line_carries_counts_only_and_appears_only_with_the_flag_on(self):
        on = self.lines("true")
        (line,) = [l for l in on.splitlines() if l.startswith("cos executive synthesis:")]
        self.assertIn("findings=2", line)
        self.assertIn("constraints_in_ledger=2", line)
        self.assertNotIn("licensing", line)
        self.assertNotIn("cos executive synthesis:", self.lines("false"))

    def test_the_executor_line_says_the_answer_was_kept_whole_when_nothing_is_clipped(self):
        self.assertNotIn("flagged", self.lines("true"))  # nothing was cut, so the executor prints nothing
        self.assertIn("clipped by the cap", self.lines("false"))


if __name__ == "__main__":
    unittest.main()
