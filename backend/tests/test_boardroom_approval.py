"""
The tier-based approval model of the boardroom (SYSTEM_MANUAL 5.8, since 1.22).

THE FOUNDER'S DIRECTIVE: a commercial subscriber is their own CEO. So a CONSULTATION caller's report is delivered the moment the COO quality gate passes, with no step of OURS in between; only an INTERNAL
caller's report (Century Aqua AI's own use) is still held for our CEO. The COO gate, the audit trail and the cost check are the same for both. These tests run the REAL boardroom routes and the real session;
only the Chief of Staff run, the COO gate's model call and the audit writer are scripted (see test_boardroom.BoardroomBase). No network, no model, no database.
"""

import datetime
import json
import os
import unittest
from unittest import mock

from app.api import boardroom, founder_console
from tests.test_boardroom import BOARD, QUESTION, REAL_ORCHESTRATE, REPORT, BoardroomBase, make_plan, result, verdict


class ConsultationBypassesTheCeoTests(BoardroomBase):
    async def test_a_consultation_report_is_delivered_as_soon_as_the_coo_gate_passes(self):
        job_id = await self.run_session(tier="consultation")
        job = boardroom.boardroom_jobs[job_id]
        self.assertEqual((job.status, job.final_report, job.tier), ("delivered", REPORT, "consultation"))
        self.assertEqual(job.gate["status"], "passed")  # it WAS gated: delivered only because the gate passed
        self.assertEqual((job.approved_by, job.approved_at), (None, None))  # nobody of ours approved it

    async def test_the_subscriber_reads_the_report_with_no_waiting_note_and_no_ceo_step(self):
        job_id = await self.run_session(tier="consultation")
        body = (await self.status(job_id)).json()
        self.assertEqual((body["status"], body["final_report"]), ("delivered", REPORT))
        self.assertNotIn("note", body)  # no "awaiting CEO review"
        self.assertNotIn("draft_report", body)
        self.assertNotIn("gate", body)  # the gate's verdict stays ours: a subscriber sees the report

    async def test_the_approve_route_has_nothing_to_release_for_a_delivered_job(self):
        job_id = await self.run_session(tier="consultation")
        response = await self.approve(job_id)
        self.assertEqual(response.status_code, 409)  # the job is delivered, not pending_approval
        self.assertIn("delivered", response.json()["detail"])
        self.assertIsNone(boardroom.boardroom_jobs[job_id].approved_by)
        self.assertEqual([a[0] for a in self.audits if a[0] == "boardroom_approval"], [])

    async def test_a_tier_padded_or_in_capitals_is_still_a_consultation_caller(self):
        for tier in ("Consultation", " CONSULTATION "):
            job_id = await self.run_session(tier=tier)
            self.assertEqual((boardroom.boardroom_jobs[job_id].status, boardroom.boardroom_jobs[job_id].tier), ("delivered", "consultation"), tier)

    async def test_a_report_that_fails_the_coo_gate_is_never_delivered_to_a_subscriber(self):
        self.gate_text = verdict(False, [{"type": "faithfulness", "detail": "an invented figure"}], "Not faithful.")
        job_id = await self.run_session(tier="consultation")
        job = boardroom.boardroom_jobs[job_id]
        self.assertEqual((job.status, job.final_report), ("failed", None))
        body = (await self.status(job_id)).json()
        self.assertEqual((body["status"], body["final_report"]), ("failed", None))
        self.assertNotIn(REPORT, json.dumps(body))
        self.assertEqual([a[0] for a in self.audits], ["boardroom_session"])  # a failure writes the session row and NO delivery row

    async def test_the_handoff_from_api_cos_is_a_subscriber_and_is_delivered_too(self):
        job = await boardroom.launch_session(QUESTION, "user-1")
        await self.settle()
        self.assertEqual((job.tier, job.status, job.final_report), ("consultation", "delivered", REPORT))

    async def test_a_delivered_job_is_not_on_the_ceos_pending_list_and_an_internal_one_is(self):
        delivered = await self.run_session(tier="consultation")
        held = await self.run_session(tier="internal", user="user-2")
        pending = [job.job_id for job in boardroom.boardroom_jobs.values() if job.status == boardroom.PENDING_APPROVAL]
        self.assertEqual(pending, [held])
        counts = founder_console.boardroom_counts(datetime.datetime.now(datetime.timezone.utc))
        self.assertEqual((counts["pending_approval"], counts["approved_today"]), (1, 0))  # a delivered report is nobody's approval to count
        self.assertEqual(boardroom.boardroom_jobs[delivered].status, "delivered")


class InternalStillNeedsTheCeoTests(BoardroomBase):
    async def test_an_internal_report_is_held_for_the_ceo_and_the_caller_sees_no_report(self):
        job_id = await self.run_session(tier="internal")
        job = boardroom.boardroom_jobs[job_id]
        self.assertEqual((job.status, job.final_report, job.draft_report, job.tier), ("pending_approval", None, REPORT, "internal"))
        body = (await self.status(job_id)).json()
        self.assertEqual((body["status"], body["final_report"], body["note"]), ("pending_approval", None, "Report is awaiting CEO review."))
        self.assertNotIn(REPORT, json.dumps(body))

    async def test_the_ceo_releases_an_internal_report_and_only_then_does_the_caller_read_it(self):
        job_id = await self.run_session(tier="internal")
        response = await self.approve(job_id)
        self.assertEqual((response.status_code, response.json()["status"], response.json()["approved_by"]), (200, "approved", "ceo-joe"))
        after = (await self.status(job_id)).json()
        self.assertEqual((after["status"], after["final_report"]), ("approved", REPORT))
        self.assertEqual(boardroom.boardroom_jobs[job_id].approved_by, "ceo-joe")

    async def test_the_ceo_key_still_cannot_be_skipped_for_an_internal_job(self):
        job_id = await self.run_session(tier="internal")
        for headers in ({}, {"X-Admin-Id": "ceo-joe"}, {**BOARD, "X-Admin-Id": "ceo-joe"}, {"X-Internal-CEO-Key": "wrong", "X-Admin-Id": "ceo-joe"}):
            self.assertEqual((await self.approve(job_id, headers)).status_code, 401, headers)
        with mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": ""}):
            self.assertEqual((await self.approve(job_id)).status_code, 503)
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "pending_approval")

    async def test_an_internal_session_still_runs_the_pipeline_at_the_consultation_tier(self):
        with mock.patch.object(boardroom, "_orchestrate", REAL_ORCHESTRATE), mock.patch("app.orchestration.chief_of_staff.orchestrate_request", return_value=make_plan()) as cos:
            await self.run_session(tier="internal")
        self.assertEqual(cos.call_args.args[1], "consultation")  # the decomposition and the CTO exist only there: the caller's tier changes the approval, not the team

    async def test_the_boardroom_accepts_internal_and_consultation_and_nothing_else(self):
        for tier in ("free", "pro", "enterprise", "admin", "unknown", "internal-plus", "ceo"):
            self.assertEqual((await self.start(tier=tier)).status_code, 403, tier)
        self.assertEqual(boardroom.boardroom_jobs, {})
        for tier in ("consultation", "internal", " Internal "):
            self.assertEqual((await self.start(tier=tier)).status_code, 202, tier)
        await self.settle()


class TheCooGateIsTheSameForEveryTierTests(BoardroomBase):
    async def test_the_coo_gate_runs_once_for_a_consultation_session_and_once_for_an_internal_one(self):
        for tier in ("consultation", "internal"):
            self.call_model.reset_mock()
            await self.run_session(tier=tier)
            self.assertEqual(self.call_model.await_count, 1, tier)
            self.assertIn(REPORT, self.gate_prompt_seen, tier)

    async def test_a_failed_gate_ends_both_tiers_the_same_way_with_no_report(self):
        for tier in ("consultation", "internal"):
            self.gate_text = verdict(False, [{"type": "faithfulness", "detail": "x"}], "Not faithful.")
            job = boardroom.boardroom_jobs[await self.run_session(tier=tier, user=f"u-{tier}")]
            self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"), tier)

    async def test_the_code_check_of_the_gaps_applies_to_a_subscriber_too(self):
        self.plan = make_plan(report="Bottom line: expand.\n\nRecommendation for human review: decide.", results=[result("cao"), result("cmo"), result("coo", "failed")])
        job = boardroom.boardroom_jobs[await self.run_session(tier="consultation")]
        self.assertEqual((job.status, job.gate["decided_by"], job.final_report), ("failed", "code", None))
        self.call_model.assert_not_called()


class AuditTrailTests(BoardroomBase):
    async def test_a_consultation_session_writes_the_session_row_then_boardroom_delivered(self):
        job_id = await self.run_session(tier="consultation")
        self.assertEqual([a[0] for a in self.audits], ["boardroom_session", "boardroom_delivered"])
        action, actor, target, details = self.audits[1]
        self.assertEqual((action, actor, target), ("boardroom_delivered", "ai_boardroom", job_id))
        self.assertEqual((details["tier"], details["status"], details["requires_ceo_approval"], details["gate_status"], details["gate_decided_by"]), ("consultation", "delivered", False, "passed", "coo_model"))
        self.assertEqual(details["session_audit_id"], 101)  # tied to the session row
        self.assertNotIn(REPORT, json.dumps(details))

    async def test_an_internal_session_writes_the_session_row_then_awaiting_ceo_approval(self):
        job_id = await self.run_session(tier="internal")
        self.assertEqual([a[0] for a in self.audits], ["boardroom_session", "boardroom_awaiting_ceo_approval"])
        action, actor, target, details = self.audits[1]
        self.assertEqual((action, target, details["tier"], details["status"], details["requires_ceo_approval"]), ("boardroom_awaiting_ceo_approval", job_id, "internal", "pending_approval", True))

    async def test_the_session_row_names_the_callers_tier_not_always_consultation(self):
        await self.run_session(tier="internal")
        self.assertEqual((self.audits[0][3]["tier"], self.audits[0][3]["status"]), ("internal", "pending_approval"))

    async def test_the_ceos_release_of_an_internal_job_is_still_its_own_row(self):
        job_id = await self.run_session(tier="internal")
        await self.approve(job_id)
        self.assertEqual([a[0] for a in self.audits], ["boardroom_session", "boardroom_awaiting_ceo_approval", "boardroom_approval"])
        self.assertEqual(self.audits[-1][1], "ceo-joe")

    async def test_a_failed_decision_audit_never_blocks_the_delivery(self):
        async def only_the_session_row(action, actor, job_id, details):
            return 101 if action == "boardroom_session" else None

        with mock.patch.object(boardroom, "_audit", only_the_session_row):
            job = boardroom.boardroom_jobs[await self.run_session(tier="consultation")]
        self.assertEqual((job.status, job.final_report), ("delivered", REPORT))


class CostGovernanceStillAppliesTests(BoardroomBase):
    async def test_the_pre_launch_budget_check_refuses_both_callers_alike(self):
        for tier in ("consultation", "internal"):
            with mock.patch.dict(os.environ, {"ENABLE_ORCHESTRATION_COST_TRACKING": "true", "BOARDROOM_MAX_COST": "0.01"}):
                self.assertEqual((await self.start(tier=tier)).status_code, 402, tier)
        self.assertEqual((boardroom.boardroom_jobs, self.orchestrate_calls), ({}, []))  # nothing queued, no model call
        self.assertEqual([a[0] for a in self.audits], ["boardroom_cost_estimate"] * 2)

    async def test_within_budget_both_are_let_through_and_each_attempt_is_audited(self):
        with mock.patch.dict(os.environ, {"ENABLE_ORCHESTRATION_COST_TRACKING": "true", "BOARDROOM_MAX_COST": ""}):
            for tier in ("consultation", "internal"):
                self.assertEqual((await self.start(tier=tier, user=f"u-{tier}")).status_code, 202, tier)
            await self.settle()
        self.assertEqual([a[0] for a in self.audits].count("boardroom_cost_estimate"), 2)


class TheDecisionIsOneFunctionAndItFailsClosedTests(unittest.TestCase):
    def test_only_a_named_commercial_tier_skips_the_ceo(self):
        for tier in ("consultation", "Consultation", " pro ", "ENTERPRISE"):
            self.assertFalse(boardroom.needs_ceo_approval(tier), tier)

    def test_internal_unknown_blank_and_non_text_tiers_are_all_held(self):
        for tier in ("internal", " Internal ", "free", "platinum", "", "   ", None, 5, [], {"tier": "consultation"}):
            self.assertTrue(boardroom.needs_ceo_approval(tier), repr(tier))

    def test_a_job_made_without_a_tier_defaults_to_the_held_one(self):
        job = boardroom.Job(job_id="x", user_id="u", query="q")
        self.assertEqual(job.tier, "internal")
        self.assertTrue(boardroom.needs_ceo_approval(job.tier))

    def test_the_commercial_tiers_are_exactly_the_three_the_founder_named(self):
        self.assertEqual(boardroom.COMMERCIAL_TIERS, frozenset({"pro", "enterprise", "consultation"}))
        self.assertNotIn("internal", boardroom.COMMERCIAL_TIERS)

    def test_a_released_report_is_exactly_delivered_or_approved(self):
        self.assertEqual(boardroom.RELEASED, ("approved", "delivered"))
        self.assertNotIn(boardroom.PENDING_APPROVAL, boardroom.RELEASED)


if __name__ == "__main__":
    unittest.main()
