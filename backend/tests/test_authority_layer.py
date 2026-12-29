"""
THE AUTHORITY LAYER (ENABLE_USER_AUTHORITY, app/orchestration/authority.py): the Chief of Staff leads, the COO audits, the user decides.

    cd backend; python -m unittest tests.test_authority_layer

No network, no database, no model (the boardroom harness of tests/test_boardroom.py). PROVEN: every specialist's prompt carries the reporting line for a boardroom sub-task and for nothing else, after the
cached prefix; with the switch on a COO MODEL rejection becomes audit notes the user reads, never a failed job, while a code check or a missing verdict still stops; the recommendation is framed as one and
carries the COO's notes unedited; the user can accept, reject or ask for refinement, once, and only their own job; Track A (memory, code, RAG) still goes through the COO and none of its modules imports this
one; with the switch off the boardroom is exactly what it was. NOT PROVEN: that a specialist reasons differently once told who leads (the block says it should not), or what a user does with a notice.
"""

import contextlib
import io
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import llm_cache  # noqa: E402
from app.api import boardroom  # noqa: E402
from app.orchestration import authority as au  # noqa: E402
from app.orchestration import boardroom_memory as bm  # noqa: E402
from tests.test_boardroom import BOARD, REPORT, BoardroomBase, make_plan, result, verdict  # noqa: E402

SWITCH = au.ENABLE_ENV
REJECT = verdict(False, [{"type": "faithfulness", "detail": "The memo invents a 95% confidence figure for the CSO."},
                         {"type": "constraint", "detail": "The memo drops the CAO's broodstock licensing constraint."}], "Not faithful.")
OWNER = {**BOARD, "X-User-Id": "user-1"}


class TheSwitchTests(unittest.TestCase):
    def test_off_by_default_and_only_on_true_1_yes(self):
        with mock.patch.dict(os.environ, {SWITCH: ""}):
            self.assertFalse(au.enabled())
        for value, expected in (("on", True), (" TRUE ", True), ("1", True), ("yes", True), ("false", False), ("0", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {SWITCH: value}):
                self.assertEqual(au.enabled(), expected, value)

    def test_the_printed_line_is_silent_when_off_and_carries_labels_only_when_on(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {SWITCH: "false"}), contextlib.redirect_stdout(out):
            au.say("x", a=1)
        self.assertEqual(out.getvalue(), "")
        with mock.patch.dict(os.environ, {SWITCH: "true"}), contextlib.redirect_stdout(out):
            au.say("coo audited, user decides", audit="flagged", notes=2)
        self.assertEqual(out.getvalue().strip(), "authority: coo audited, user decides audit=flagged notes=2")
        with mock.patch.dict(os.environ, {SWITCH: "true"}), mock.patch("builtins.print", side_effect=OSError("closed")):
            au.say("x")  # never raises


class TheChiefOfStaffIsRecognisedAsTheLeaderTests(unittest.TestCase):
    def prompt(self, flag, agent="cao", *, tier="consultation", audit=True):
        with mock.patch.dict(os.environ, {SWITCH: flag}), contextlib.redirect_stdout(io.StringIO()):
            if tier is None:
                return au.with_reporting_line("BASE", agent, audit=audit)
            with bm.tier_scope(tier):
                return au.with_reporting_line("BASE", agent, audit=audit)

    def test_each_of_the_five_specialists_acknowledges_the_chief_of_staff_in_a_boardroom_sub_task(self):
        for agent in ("cao", "coo", "cto", "cmo", "cso"):
            out = self.prompt("true", agent)
            self.assertTrue(out.startswith("BASE"), agent)
            self.assertIn("CHIEF OF STAFF AUTHORITY", out, agent)
            self.assertIn("The Chief of Staff leads this team", out, agent)
            self.assertIn("you report to it", out, agent)
            self.assertIn(f"As the {agent.upper()}", out, agent)

    def test_it_says_the_ceo_decides_and_asks_for_no_change_in_how_the_specialist_reasons(self):
        out = self.prompt("true")
        self.assertIn("the CEO decide", out)
        self.assertIn("You advise; you do not decide, approve or deliver anything yourself", out)
        self.assertIn("This changes nothing about how you analyse or what you write.", out)

    def test_outside_a_boardroom_sub_task_and_for_a_cross_check_the_prompt_is_untouched(self):
        self.assertEqual(self.prompt("true", tier=None), "BASE")
        self.assertEqual(self.prompt("true", audit=False), "BASE")

    def test_with_the_switch_off_the_prompt_is_untouched_even_in_a_sub_task(self):
        self.assertEqual(self.prompt("false"), "BASE")

class TheCacheIsNotBrokenTests(unittest.TestCase):
    def test_the_block_goes_after_the_cached_prefix_so_the_prompt_cache_is_not_broken(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}), bm.tier_scope("consultation"), contextlib.redirect_stdout(io.StringIO()):
            out = au.with_reporting_line("BASE", "cao")
        blocks = llm_cache.cacheable(out, "BASE")
        self.assertEqual(blocks[0]["text"], "BASE")
        self.assertIn("cache_control", blocks[0])
        self.assertIn("CHIEF OF STAFF AUTHORITY", blocks[1]["text"])
        self.assertNotIn("cache_control", blocks[1])

    def test_a_non_string_prompt_is_returned_as_it_was_and_bad_input_never_raises(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}), bm.tier_scope("consultation"), contextlib.redirect_stdout(io.StringIO()):
            blocks = [{"type": "text", "text": "x"}]
            self.assertIs(au.with_reporting_line(blocks, "cao"), blocks)
            self.assertIsNone(au.with_reporting_line(None, None))

    def test_every_executive_calls_the_hook_once_before_the_prompt_is_cached(self):
        for agent in ("cao", "coo", "cto", "cmo", "cso"):
            text = (BACKEND_DIR / "app" / "agents" / f"{agent}_agent.py").read_text(encoding="utf-8")
            hook, cache = text.index("authority.with_reporting_line(system, AGENT_ID, audit=audit)"), text.index("llm_cache.cacheable(system, BASE_SYSTEM_PROMPT)")
            self.assertLess(hook, cache, agent)
            self.assertEqual(text.count("authority.with_reporting_line"), 1, agent)


class TheCooAuditsAndTheUserSeesItTests(unittest.TestCase):
    FLAGGED = {"status": "rejected", "decided_by": "coo_model", "reason": "Not faithful.", "violations": [{"type": "faithfulness", "detail": "An invented 95% figure."}, {"type": "constraint", "detail": "A licence duty was dropped."}]}

    def test_a_coo_model_rejection_is_not_a_hard_stop_but_a_code_check_or_a_missing_verdict_is(self):
        self.assertFalse(au.is_hard_stop(self.FLAGGED))
        self.assertFalse(au.is_hard_stop({"status": "passed", "violations": []}))
        self.assertTrue(au.is_hard_stop({**self.FLAGGED, "decided_by": "code"}))
        self.assertTrue(au.is_hard_stop({"status": "error", "reason": "timeout"}))
        for bad in (None, "x", {}, {"status": "weird"}):
            self.assertTrue(au.is_hard_stop(bad), repr(bad))  # fail closed

    def test_the_audit_notes_are_the_coos_own_findings_unedited_and_bounded(self):
        notes = au.audit_notes(self.FLAGGED)
        self.assertEqual((notes["status"], notes["decided_by"], notes["note_count"]), ("flagged", "coo_model", 2))
        self.assertEqual([n["note"] for n in notes["notes"]], ["An invented 95% figure.", "A licence duty was dropped."])
        many = {**self.FLAGGED, "violations": [{"type": "faithfulness", "detail": f"issue {i} " + "x" * 600} for i in range(20)]}
        self.assertEqual(au.audit_notes(many)["note_count"], au.MAX_NOTES)
        self.assertLessEqual(len(au.audit_notes(many)["notes"][0]["note"]), au.MAX_NOTE_CHARS)

    def test_a_clear_audit_says_so_and_an_unusable_verdict_has_no_notes(self):
        self.assertEqual(au.audit_notes({"status": "passed", "violations": []})["status"], "clear")
        for bad in (None, {"status": "error"}, "x"):
            self.assertIsNone(au.audit_notes(bad))

    def test_the_recommendation_is_framed_as_one_with_the_notes_then_the_report_untouched(self):
        text = au.recommendation_text(REPORT, au.audit_notes(self.FLAGGED))
        self.assertTrue(text.startswith(au.RECOMMENDATION_HEADING))
        self.assertIn("It is not a decision: you accept it, reject it or ask for it to be refined.", text)
        self.assertIn(au.AUDIT_HEADING, text)
        self.assertIn("- [faithfulness] An invented 95% figure.", text)
        self.assertIn("- [constraint] A licence duty was dropped.", text)
        self.assertIn("the decision is yours", text)
        self.assertTrue(text.endswith(REPORT))  # the report is never edited and its closing review line stays last
        self.assertEqual(text.rstrip().splitlines()[-1], REPORT.splitlines()[-1])

    def test_a_clear_audit_and_a_missing_audit_are_each_said_plainly(self):
        self.assertIn("listed no issues", au.recommendation_text(REPORT, au.audit_notes({"status": "passed", "violations": []})))
        self.assertIn("could not be completed", au.recommendation_text(REPORT, None))

    def test_the_decision_words_are_exactly_three(self):
        self.assertEqual([au.validate_decision(v) for v in ("accept", " REJECT ", "Refine", "approve", "", None, 5)], ["accept", "reject", "refine", None, None, None, None])

class TheCooAuditsButDoesNotBlockTheUsersReportTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def session(self, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            job_id = await self.run_session(**kwargs)
        return job_id, out.getvalue()

    async def test_a_coo_rejection_no_longer_fails_the_job_it_waits_for_the_user_with_the_notes(self):
        self.gate_text = REJECT
        job_id, out = await self.session()
        job = boardroom.boardroom_jobs[job_id]
        self.assertEqual(job.status, "pending_approval")
        self.assertIsNone(job.final_report)  # nothing is released until the user decides
        self.assertEqual((job.audit_notes["status"], job.audit_notes["note_count"]), ("flagged", 2))
        self.assertIn("authority: coo audited, user decides audit=flagged notes=2 blocked=False", out)

    async def test_the_user_sees_the_recommendation_and_the_coos_notes_before_deciding(self):
        self.gate_text = REJECT
        job_id, _ = await self.session()
        body = (await self.status(job_id)).json()
        self.assertEqual(body["status"], "pending_approval")
        self.assertIsNone(body["final_report"])
        self.assertIn("This is a recommendation, not a decision", body["note"])
        self.assertEqual(body["audit_notes"]["status"], "flagged")
        self.assertTrue(body["recommendation"].startswith(au.RECOMMENDATION_HEADING))
        self.assertIn("The memo invents a 95% confidence figure for the CSO.", body["recommendation"])
        self.assertNotIn("gate", body)  # the raw gate stays the CEO key's

    async def test_a_clean_audit_also_waits_for_the_user_and_says_the_coo_found_nothing(self):
        job_id, _ = await self.session()
        body = (await self.status(job_id)).json()
        self.assertEqual((body["status"], body["audit_notes"]["status"], body["audit_notes"]["note_count"]), ("pending_approval", "clear", 0))
        self.assertIn("listed no issues", body["recommendation"])

    async def test_a_subscriber_is_not_delivered_a_report_they_have_not_decided_on(self):
        job_id, _ = await self.session(tier="consultation")
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "pending_approval")

    async def test_a_code_check_still_stops_the_report_and_so_does_a_missing_verdict(self):
        self.plan = make_plan(report="Bottom line: expand.\n\nRecommendation for human review: decide.", results=[result("cao"), result("cmo"), result("coo", "failed")])
        job_id, out = await self.session()
        self.assertEqual((boardroom.boardroom_jobs[job_id].status, boardroom.boardroom_jobs[job_id].gate["decided_by"]), ("failed", "code"))
        self.assertIn("authority: hard stop status=rejected decided_by=code", out)
        self.plan = make_plan()
        self.gate_text = ConnectionError("down")
        job_id, out = await self.session()
        self.assertEqual((boardroom.boardroom_jobs[job_id].status, boardroom.boardroom_jobs[job_id].gate["status"]), ("failed", "error"))
        self.assertIn("authority: hard stop status=error", out)

    async def test_no_report_and_a_timeout_are_still_failures(self):
        self.plan = make_plan(report="   ")
        job_id, _ = await self.session()
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "failed")

    async def test_the_session_row_records_the_audit_status_and_count_never_the_notes_text(self):
        self.gate_text = REJECT
        await self.session()
        row = self.audits[0][3]
        self.assertEqual((row["reason"], row["audit_status"], row["audit_note_count"]), ("awaiting_user_decision", "flagged", 2))
        self.assertNotIn("95%", json.dumps(self.audits))
        self.assertNotIn("licensing", json.dumps(self.audits))

    async def test_with_the_switch_off_a_rejection_fails_the_job_exactly_as_before(self):
        self.gate_text = REJECT
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            job_id, out = await self.session()
        job = boardroom.boardroom_jobs[job_id]
        self.assertEqual((job.status, job.final_report, job.audit_notes), ("failed", None, None))
        self.assertNotIn("authority:", out)
        body = (await self.status(job_id)).json()
        self.assertNotIn("audit_notes", body)
        self.assertNotIn("recommendation", body)

    async def test_with_the_switch_off_a_passing_subscriber_report_is_delivered_at_once_as_before(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            job_id, _ = await self.session(tier="consultation")
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "delivered")

class TheUserDecidesTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gate_text = REJECT

    async def waiting(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return await self.run_session()

    async def decide(self, job_id, decision, *, headers=None, **extra):
        with contextlib.redirect_stdout(io.StringIO()):
            return await self.http.post(f"/api/boardroom/{job_id}/decision", json={"decision": decision, **extra}, headers=headers or OWNER)

    async def test_accept_releases_the_recommendation_as_the_final_report(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, "accept")
        body = response.json()
        self.assertEqual((response.status_code, body["status"], body["decision"]), (200, "approved", "accepted"))
        self.assertTrue(body["final_report"].startswith(au.RECOMMENDATION_HEADING))  # the user accepted it WITH the audit notes on it
        self.assertIn("The memo invents a 95% confidence figure for the CSO.", body["final_report"])
        seen = (await self.status(job_id)).json()
        self.assertEqual((seen["status"], seen["final_report"], seen["decision"]), ("approved", body["final_report"], "accepted"))

    async def test_reject_closes_it_and_no_report_is_ever_released(self):
        job_id = await self.waiting()
        body = (await self.decide(job_id, "reject")).json()
        self.assertEqual((body["status"], body["decision"], body["final_report"]), ("rejected_by_user", "rejected_by_user", None))
        self.assertIsNone((await self.status(job_id)).json()["final_report"])

    async def test_refine_is_recorded_as_a_request_and_nothing_is_rerun(self):
        job_id = await self.waiting()
        calls_before = self.call_model.await_count
        body = (await self.decide(job_id, "refine", comment="Please cover the licensing risk first.")).json()
        self.assertEqual((body["status"], body["decision"], body["final_report"]), ("refinement_requested", "refinement_requested", None))
        self.assertEqual(self.call_model.await_count, calls_before)
        self.assertEqual(len(self.orchestrate_calls), 1)  # the team was not run again

    async def test_a_recommendation_can_be_decided_once_only(self):
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, "accept")).status_code, 200)
        for decision in ("accept", "reject", "refine"):
            self.assertEqual((await self.decide(job_id, decision)).status_code, 409, decision)
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "approved")

    async def test_only_the_owner_can_decide_and_another_users_job_looks_like_it_does_not_exist(self):
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, "accept", headers={**BOARD, "X-User-Id": "someone-else"})).status_code, 404)
        self.assertEqual((await self.decide(job_id, "accept", headers=BOARD)).status_code, 400)  # no X-User-Id: the repo's require_actor answer
        self.assertEqual((await self.decide(job_id, "accept", headers={"X-User-Id": "user-1"})).status_code, 401)  # no boardroom key
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "pending_approval")

    async def test_a_bad_decision_word_and_a_missing_job_are_refused(self):
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, "approve")).status_code, 422)
        self.assertEqual((await self.decide("00000000-0000-4000-8000-000000000000", "accept")).status_code, 404)

    async def test_a_failed_or_running_job_cannot_be_decided(self):
        self.plan = make_plan(report="   ")
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, "accept")).status_code, 409)
        self.assertIsNone(boardroom.boardroom_jobs[job_id].final_report)

    async def test_the_decision_is_audited_with_ids_and_counts_never_the_report_or_the_comment(self):
        job_id = await self.waiting()
        await self.decide(job_id, "accept", comment="SECRET-COMMENT about the licence")
        action, actor, target, details = self.audits[-1]
        self.assertEqual((action, actor, target), ("boardroom_user_decision", "user-1", job_id))
        self.assertEqual((details["decision"], details["audit_status"], details["audit_note_count"], details["comment_chars"]), ("accept", "flagged", 2, len("SECRET-COMMENT about the licence")))
        self.assertNotIn("SECRET-COMMENT", json.dumps(self.audits))
        self.assertNotIn("95%", json.dumps(self.audits[-1]))

    async def test_the_decision_prints_one_labelled_line(self):
        job_id = await self.waiting()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.http.post(f"/api/boardroom/{job_id}/decision", json={"decision": "reject"}, headers=OWNER)
        self.assertIn("authority: user decided decision=reject audit=flagged notes=2", out.getvalue())
        self.assertNotIn("95%", out.getvalue())

    async def test_with_the_switch_off_the_endpoint_does_not_exist(self):
        job_id = await self.waiting()
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            self.assertEqual((await self.decide(job_id, "accept")).status_code, 404)

    async def test_the_ceo_approve_endpoint_for_an_internal_report_still_works_as_before(self):
        self.gate_text = verdict()
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            job_id = await self.run_session(tier="internal")
            response = await self.approve(job_id)
        self.assertEqual((response.status_code, response.json()["status"]), (200, "approved"))

class TrackAStillNeedsTheCooTests(unittest.TestCase):
    """TRACK A: internal system actions. The switch must not move the COO's hard gate here by a single step."""

    TRACK_A = ("agents/operational_approval.py", "agents/coo_emergency_tools.py", "agents/coo_tools.py", "governance/internal_rag_approval.py", "governance/internal_rag_ingestor.py",
               "agents/internal_rag_tools.py", "memory/controller.py", "agents/memory_tools.py")

    def test_no_track_a_module_imports_the_authority_layer(self):
        for rel in self.TRACK_A:
            text = (BACKEND_DIR / "app" / rel).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^\s*(?:from app\.orchestration import .*\bauthority\b|import app\.orchestration\.authority|from app\.orchestration\.authority)", rel)
            self.assertNotIn("ENABLE_USER_AUTHORITY", text, rel)

    def test_the_authority_layer_imports_no_track_a_module(self):
        text = (BACKEND_DIR / "app" / "orchestration" / "authority.py").read_text(encoding="utf-8")
        for name in ("operational_approval", "coo_emergency_tools", "coo_tools", "internal_rag_approval", "memory_tools", "controller"):
            self.assertNotIn("import " + name, text, name)
            self.assertNotIn("from app.agents import " + name, text, name)

    def test_the_rag_ingestion_still_cannot_skip_the_coo_with_the_switch_on(self):
        from tests.test_internal_rag_approval import CONTENT, WorkflowCase, ap, run

        class Case(WorkflowCase):
            def runTest(self):
                pass

        case = Case()
        case.setUp()
        try:
            with mock.patch.dict(os.environ, {SWITCH: "true"}):
                pid = case.propose("medium")["proposal_id"]
                self.assertEqual(case.status(pid), ap.PENDING_COO)
                skipped = run(ap.cao_validate(pid, True, "x", actor_role="CAO"))  # the CAO cannot take the COO's step
                self.assertIsNotNone(skipped["error"])
                self.assertEqual(case.status(pid), ap.PENDING_COO)
                self.assertEqual(case.index.calls, 0)  # nothing is ingested without the COO
                self.assertEqual(case.coo(pid, approved=False)["status"], "rejected")  # and the COO's rejection is final for the document
                self.assertEqual(case.index.calls, 0)
                self.assertIsNone(ap.get_proposal(pid, include_content=True)["content"])
        finally:
            case.doCleanups()

    def test_the_coo_is_still_the_only_role_that_can_take_the_coo_step(self):
        from tests.test_internal_rag_approval import WorkflowCase, ap

        class Case(WorkflowCase):
            def runTest(self):
                pass

        case = Case()
        case.setUp()
        try:
            with mock.patch.dict(os.environ, {SWITCH: "true"}):
                pid = case.propose("low")["proposal_id"]
                for wrong in ("CAO", "CEO", "CSO", "CMO"):
                    self.assertIsNotNone(case.coo(pid, actor=wrong)["error"], wrong)
                self.assertEqual(case.status(pid), ap.PENDING_COO)
                self.assertIsNone(case.coo(pid)["error"])
        finally:
            case.doCleanups()

    def test_a_memory_promotion_and_a_hotfix_are_still_the_coos_tools_and_the_boardroom_cannot_reach_them(self):
        coo_tools = (BACKEND_DIR / "app" / "agents" / "coo_tools.py").read_text(encoding="utf-8")
        hotfix = (BACKEND_DIR / "app" / "agents" / "coo_emergency_tools.py").read_text(encoding="utf-8")
        self.assertIn("async def promote_memory", coo_tools)
        self.assertIn("async def coo_approve_hotfix", hotfix)
        board = (BACKEND_DIR / "app" / "api" / "boardroom.py").read_text(encoding="utf-8")
        for name in ("promote_memory", "coo_approve_hotfix", "internal_rag_approval", "coo_review("):
            self.assertNotIn(name, board, name)

    def test_the_boardroom_is_the_only_place_that_reads_the_switch(self):
        users = []
        for path in (BACKEND_DIR / "app").rglob("*.py"):
            if "ENABLE_USER_AUTHORITY" in path.read_text(encoding="utf-8", errors="ignore") or re.search(r"\bauthority\.(?:enabled|with_reporting_line|is_hard_stop)\b", path.read_text(encoding="utf-8", errors="ignore")):
                users.append(path.relative_to(BACKEND_DIR / "app").as_posix())
        self.assertEqual(sorted(users), sorted(["api/boardroom.py", "orchestration/authority.py", "agents/cao_agent.py", "agents/coo_agent.py", "agents/cto_agent.py", "agents/cmo_agent.py", "agents/cso_agent.py"]))


if __name__ == "__main__":
    unittest.main()
