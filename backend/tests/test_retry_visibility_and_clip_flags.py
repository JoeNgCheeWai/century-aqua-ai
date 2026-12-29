"""
Why the retry did not run (job cdb5c361), and the executor's clip told apart from a specialist's cut-off.

    cd backend; python -m unittest tests.test_retry_visibility_and_clip_flags

No network, no database, no real model. PROVEN: a rejection that is not retried prints WHY (a fixed label); the time rule no longer skips the usual case (a first verdict after about 90 s); a started retry is bounded by
what is left of the session; a finished answer the executor's cap cut is CLIPPED, never INCOMPLETE, in the header, the gate's header and the evidence section; a specialist's own cut-off is still INCOMPLETE.
NOT PROVEN: that the real writer then stops summing up confidence, or that the real gate passes.
"""

import asyncio
import contextlib
import io
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import boardroom  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import shared_context as sc  # noqa: E402
from app.orchestration import synthesizer as syn  # noqa: E402
from tests.test_boardroom import BoardroomBase, make_plan, reply, verdict  # noqa: E402
from tests.test_parallel_executor import Harness, task  # noqa: E402
from tests.test_shared_context import FakeSonnet, synthesize_with  # noqa: E402
from tests.test_synthesizer_attribution import CAO, COO, REPLY, board_with, findings_in  # noqa: E402
from tests.test_synthesis_retry import FIRST, SECOND, VIOLATION  # noqa: E402

SWITCH = syn.RETRY_ENV
REJECTED = {"status": "rejected", "decided_by": "coo_model", "violations": [VIOLATION]}


def flat(**kwargs):
    return {**REJECTED, **kwargs}


class TheSkipReasonTests(unittest.TestCase):
    def reason(self, gate, elapsed=0.0, flag="true"):
        with mock.patch.dict(os.environ, {SWITCH: flag}):
            return boardroom._retry_skip_reason(gate, time.monotonic() - elapsed)

    def test_a_rejection_by_the_model_with_time_left_is_retried(self):
        self.assertIsNone(self.reason(REJECTED))

    def test_each_blocker_has_its_own_fixed_label(self):
        self.assertEqual(self.reason(REJECTED, flag="false"), "flag_off")
        self.assertEqual(self.reason(REJECTED, flag=""), "flag_off")
        self.assertEqual(self.reason(flat(decided_by="code")), "decided_by_code")
        self.assertEqual(self.reason(flat(violations=[])), "no_violations")
        self.assertEqual(self.reason({"status": "passed"}), "gate_not_rejected")
        self.assertEqual(self.reason({"status": "error"}), "gate_not_rejected")
        self.assertTrue(self.reason(REJECTED, elapsed=boardroom.SESSION_TIMEOUT_SECONDS - 10).startswith("time_left_"))

    def test_a_first_verdict_after_ninety_seconds_is_retried(self):
        # the old 150 s rule skipped exactly this case: decompose, five specialists, conflicts, synthesis and the gate take about 90 s
        for elapsed in (60.0, 90.0, 120.0, 170.0):
            self.assertIsNone(self.reason(REJECTED, elapsed=elapsed), elapsed)

    def test_the_time_rule_has_a_boundary(self):
        edge = boardroom.SESSION_TIMEOUT_SECONDS - boardroom.RETRY_MIN_REMAINING_SECONDS
        self.assertIsNone(self.reason(REJECTED, elapsed=edge - 2))
        self.assertIsNotNone(self.reason(REJECTED, elapsed=edge + 2))

    def test_garbage_is_a_reason_not_a_crash(self):
        self.assertEqual(self.reason(None), "check_failed")
        self.assertEqual(self.reason("x"), "check_failed")

    def test_should_retry_agrees_with_the_reason(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            self.assertTrue(boardroom._should_retry(REJECTED, time.monotonic()))
            self.assertFalse(boardroom._should_retry(flat(decided_by="code"), time.monotonic()))


class ASkippedRetryIsPrintedTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plan = make_plan(report=FIRST)
        self.plan["synthesis"]["orchestration_run_id"] = "run-1"
        self.gate_text = verdict(False, [VIOLATION], "Not faithful.")

    async def lines(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.run_session()
        return [line for line in out.getvalue().splitlines() if line.startswith("boardroom retry:")]

    async def test_a_flag_that_is_off_says_so(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            (line,) = await self.lines()
        self.assertIn("skipped (flag_off)", line)
        self.assertIn("violations=1", line)

    async def test_a_code_rejection_says_so(self):
        self.plan = make_plan(report="Bottom line: x.\n\nRecommendation for human review: y.", results=[{"sub_task_id": "t", "assigned_agent": "cao", "status": "completed", "description": "d", "output": "a"}, {"sub_task_id": "u", "assigned_agent": "coo", "status": "failed", "description": "d", "output": None}])
        (line,) = await self.lines()
        self.assertIn("skipped (decided_by_code)", line)

    async def test_too_little_time_says_so(self):
        with mock.patch.object(boardroom, "RETRY_MIN_REMAINING_SECONDS", boardroom.SESSION_TIMEOUT_SECONDS + 1):
            (line,) = await self.lines()
        self.assertIn("skipped (time_left_", line)

    async def test_a_pass_prints_nothing_about_a_retry(self):
        self.gate_text = verdict()
        self.assertEqual(await self.lines(), [])

    async def test_the_line_never_carries_the_violations_text_or_the_question(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            (line,) = await self.lines()
        self.assertNotIn(VIOLATION["detail"], line)
        self.assertNotIn("tilapia", line.lower())


class AStartedRetryIsBoundedByTheTimeLeftTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plan = make_plan(report=FIRST)
        self.plan["synthesis"]["orchestration_run_id"] = "run-1"
        self.gate_text = verdict(False, [VIOLATION], "Not faithful.")

    async def test_a_retry_that_hangs_gives_up_when_the_time_is_out_and_the_first_rejection_stands(self):
        async def hang(run_id, violations):
            await asyncio.sleep(30)

        with mock.patch.object(syn, "resynthesize", hang), mock.patch.object(boardroom, "RETRY_SAFETY_SECONDS", boardroom.SESSION_TIMEOUT_SECONDS - 0.3):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                began = time.monotonic()
                job_id = await self.run_session()
        job = boardroom.boardroom_jobs[job_id]
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((job.status, job.gate["status"], job.gate["retry"]["regenerated"]), ("failed", "rejected", False))
        self.assertIn("out of time", out.getvalue())

    async def test_a_retry_that_finishes_in_time_is_unchanged(self):
        async def fine(run_id, violations):
            return {"text": SECOND, "llm_calls": 1}

        self.gate_text = verdict(False, [VIOLATION], "x")
        replies = [verdict(False, [VIOLATION], "x"), verdict()]

        async def scripted(system, user, **kwargs):
            return reply(replies.pop(0))

        self.call_model.side_effect = scripted
        with mock.patch.object(syn, "resynthesize", fine):
            job_id = await self.run_session()
        self.assertEqual((boardroom.boardroom_jobs[job_id].status, boardroom.boardroom_jobs[job_id].final_report), ("delivered", SECOND))


class TheExecutorSaysWhoseLimitCutTheAnswerTests(unittest.TestCase):
    def one(self, text, tokens=300):
        return Harness(behaviour={"cao": text}).run([task("a", "cao", max_output_tokens=tokens)])["results"][0]

    def test_a_finished_answer_the_cap_cut_is_clipped_and_keeps_its_full_length(self):
        record = self.one("The pond needs aeration. " * 400)
        self.assertEqual((record["truncated"], record["clipped"], record["full_chars"], len(record["output"])), (True, True, 10000, 1200))

    def test_an_answer_under_the_cap_is_neither(self):
        record = self.one("A short, complete answer.")
        self.assertEqual((record["truncated"], record["clipped"], record["full_chars"]), (False, False, 25))

    def test_a_near_cap_answer_that_stops_mid_sentence_is_a_cut_off_not_a_clip(self):
        text = ("the pond needs aeration because oxygen falls at night and the stock suffers " * 40)[:1150]
        record = self.one(text)
        self.assertEqual((record["truncated"], record["clipped"]), (True, False))

    def test_the_printed_line_blames_the_cap_not_the_specialist(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.one("SECRET-ANSWER " * 600)
        (line,) = [l for l in out.getvalue().splitlines() if l.startswith("parallel_executor: sub-task a")]
        self.assertIn("clipped by the cap (the specialist finished its answer; this is not its cut-off)", line)
        self.assertNotIn("SECRET", line)

    def test_the_finding_on_the_whiteboard_carries_the_clip_flag(self):
        record = self.one("The pond needs aeration. " * 400)
        ctx = sc.SharedContext("u1", "run-c")
        self.assertIsNone(asyncio.run(pe._write_finding(ctx, task("a", "cao"), record)))
        items, _ = syn.contributions(asyncio.run(ctx.get_all_findings()))
        self.assertEqual((items[0]["truncated"], items[0]["executor_clipped"], items[0]["full_chars"]), (False, True, 10000))


class AClippedFindingIsNotIncompleteTests(unittest.TestCase):
    def item(self, **kwargs):
        base = {"agent": "cao", "sub_task_id": "t", "description": "biology", "answer": "x" * 500, "epistemic": sc.epistemic_tags("x"), "truncated": False, "executor_clipped": False, "full_chars": 500}
        return {**base, **kwargs}

    def test_an_executor_clip_is_clipped_and_says_how_long_the_specialist_wrote(self):
        header = syn.finding_header(self.item(executor_clipped=True, full_chars=11832), 6000)
        self.assertIn("CLIPPED: the specialist finished its answer (11832 characters); the pipeline kept only the first 500 characters", header)
        self.assertIn("NOT a cut-off by the specialist", header)
        self.assertNotIn("INCOMPLETE", header)

    def test_a_specialists_own_cut_off_is_incomplete_and_not_clipped(self):
        header = syn.finding_header(self.item(truncated=True), 6000)
        self.assertIn("INCOMPLETE", header)
        self.assertNotIn("CLIPPED", header)

    def test_a_finding_written_before_the_clip_flag_reads_as_it_always_did(self):
        facts = syn._cut_facts(True, None, None, "some text")
        self.assertEqual((facts["truncated"], facts["executor_clipped"]), (True, False))

    def test_the_specialists_own_length_notice_is_incomplete_even_when_the_executor_clipped(self):
        facts = syn._cut_facts(True, True, 9000, "Biology.\n\n[Response reached the length limit. Ask me to continue for the remainder.]")
        self.assertEqual((facts["truncated"], facts["executor_clipped"]), (True, True))

    def test_the_gate_is_shown_the_same_clipped_header(self):
        parallel = {"results": [{"sub_task_id": "t", "assigned_agent": "cao", "status": "completed", "description": "d", "output": "x" * 600, "truncated": True, "clipped": True, "full_chars": 11832},
                                {"sub_task_id": "u", "assigned_agent": "coo", "status": "completed", "description": "d", "output": "y", "truncated": False}]}
        cao, coo = boardroom.domain_blocks(parallel)
        self.assertIn("CLIPPED: the specialist finished its answer (11832 characters)", cao)
        self.assertNotIn("INCOMPLETE", cao)
        self.assertNotIn("CLIPPED", coo)

    def test_the_finding_log_line_separates_the_two_and_shows_the_full_length(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            syn._log_findings([self.item(executor_clipped=True, full_chars=11832, answer="x" * 6000), self.item(agent="coo", truncated=True)])
        cao, coo = out.getvalue().strip().splitlines()
        self.assertIn("agent=cao chars=6000 shown=6000 incomplete=False clipped=True executor_clipped=True full_chars=11832", cao)
        self.assertIn("agent=coo chars=500 shown=500 incomplete=True clipped=False executor_clipped=False full_chars=500", coo)

    def test_the_evidence_section_says_what_the_pipeline_did_not_blame_the_specialist(self):
        text = syn.evidence_section([self.item(executor_clipped=True, full_chars=11832, answer="x" * 6000)], [])
        self.assertIn("(the pipeline kept only the first 6000 of 11832 characters)", text)
        self.assertNotIn("cut at its length limit", text)

    def test_the_contributions_keys_are_unchanged_by_the_clip_flag(self):
        result, _ = synthesize_with(board_with([CAO, COO]), fake=FakeSonnet(REPLY))
        for c in result["contributions"]:
            self.assertEqual(set(c), {"agent", "sub_task_id", "confidence_pct", "confidence_band", "evidence", "truncated"})


class TheReminderStopsSummingUpConfidenceTests(unittest.TestCase):
    def test_the_last_text_the_model_reads_names_both_new_rules(self):
        _, fake = synthesize_with(board_with([CAO, COO]), fake=FakeSonnet(REPLY))
        prompt = fake.calls[0]["messages"][0]["content"]
        self.assertTrue(prompt.rstrip().endswith(syn.FINAL_REMINDER))
        self.assertIn("Never sum up confidence for several specialists in one sentence", syn.FINAL_REMINDER)
        self.assertIn("evidence tags show what the text cites, not what a figure rests on", syn.FINAL_REMINDER)

    def test_the_reminder_still_forbids_the_internal_labels(self):
        self.assertIn("Never write the labels INCOMPLETE or CLIPPED", syn.FINAL_REMINDER)


if __name__ == "__main__":
    unittest.main()
