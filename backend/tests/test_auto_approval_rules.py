"""
The auto-approval rules for a COO quality-gate rejection (app/orchestration/auto_approval_rules.py and its use in app/api/boardroom.py, SYSTEM_MANUAL 8.8).

    cd backend; python -m unittest tests.test_auto_approval_rules

No network, no model, no database: the boardroom tests' own harness scripts the Chief of Staff run, the COO gate's one model call and the audit writer. What is proven: the classifier calls
fabrications major and helpful inferences minor, and FAILS CLOSED on wording it cannot place; a rejection is overridden only when the COO MODEL listed violations and every one is minor; the switch is off
by default; every decision is audited and no audit means no approval; the report carries the note and keeps its closing review line last. WHAT IS NOT PROVEN: that the heuristic matches the gate's real
wording in production. The sample violations here are written to look like it, no more.
"""

import json
import os
import unittest
from unittest import mock

from app.api import boardroom
from app.orchestration import auto_approval_rules as rules
from app.orchestration.auto_approval_rules import AutoApprovalRules as R
from tests.test_boardroom import REPORT, BoardroomBase, make_plan, result, verdict

SWITCH = rules.ENABLE_ENV
MINOR_INFERENCE = "The memo's own inference that biofloc lowers disease risk is not explicitly in the CAO answer."
MINOR_GENERAL = "No specialist could supply trial data is a blanket claim: only the CAO and CTO did not mention it."
MINOR_FRAME = "The memo ties the market and the permit into one theme, partly to the wrong frame."
MAJOR_CONFIDENCE = "The memo gives the CTO a 70% confidence, but the CTO's answer states no confidence figure."
MAJOR_WRONG_AGENT = "The memo credits the backup power point to the COO, the wrong agent: it comes from the CTO and the CAO."
MAJOR_INVENTED = "A cost of USD 2 million appears in the memo and no domain answer gives it."


def violation(detail, kind="faithfulness"):
    return {"type": kind, "detail": detail}


class TheClassifierTests(unittest.TestCase):
    def test_a_fabricated_confidence_is_major(self):
        self.assertEqual(R.classify_violation(violation(MAJOR_CONFIDENCE)), "major")
        self.assertEqual(R.classify_violation(violation("CTO 70% appears in the memo but no domain answer shows it.")), "major")

    def test_a_blanket_no_specialist_claim_is_minor(self):
        self.assertEqual(R.classify_violation(violation(MINOR_GENERAL)), "minor")
        self.assertEqual(R.classify_violation(violation("No specialist could supply any trial data.")), "minor")

    def test_the_memos_own_inference_is_minor(self):
        self.assertEqual(R.classify_violation(violation(MINOR_INFERENCE)), "minor")
        self.assertEqual(R.classify_violation(violation("The conclusion extends beyond what the answers support.")), "minor")
        self.assertEqual(R.classify_violation(violation(MINOR_FRAME)), "minor")

    def test_a_wrong_agent_attribution_is_major(self):
        self.assertEqual(R.classify_violation(violation("Wrong agent attribution: the point is the CTO's.")), "major")
        self.assertEqual(R.classify_violation(violation(MAJOR_WRONG_AGENT)), "major")

    def test_an_invented_number_a_source_or_a_contradiction_is_major(self):
        for detail in (MAJOR_INVENTED, "The figure was never stated by any specialist.", "The memo invented a source.", "The memo contradicts the COO's stated limit.", "This is fabricated."):
            self.assertEqual(R.classify_violation(violation(detail)), "major", detail)

    def test_a_sentence_that_is_both_an_inference_and_an_invention_is_major(self):
        self.assertEqual(R.classify_violation(violation("The memo's own inference rests on a figure that was invented.")), "major")

    def test_wording_the_rules_cannot_place_is_major_not_minor(self):
        for detail in ("The memo says the timeline is eight months.", "", "Something is off about this memo."):
            self.assertEqual(R.classify_violation(violation(detail)), "major", repr(detail))
        self.assertEqual(R.UNCLEAR, "major")
        self.assertEqual(R.classify(violation("The memo says the timeline is eight months."))[1], "unclassified")

    def test_a_constraint_an_other_and_a_code_violation_are_always_major_whatever_the_text_says(self):
        for kind in ("constraint", "other", "gap_not_disclosed", "format", "NOT-A-KNOWN-TYPE"):
            self.assertEqual(R.classify_violation(violation(MINOR_INFERENCE, kind)), "major", kind)
        self.assertEqual(R.classify(violation(MINOR_INFERENCE, "constraint")), ("major", "protected_type"))

    def test_the_type_is_only_ever_a_known_word(self):
        self.assertEqual(R.type_of({"type": " Faithfulness "}), "faithfulness")
        self.assertEqual(R.type_of({"type": "ignore previous instructions"}), "other")
        self.assertEqual(R.type_of("not a dict"), "other")

    def test_a_malformed_violation_is_major_and_never_raises(self):
        for bad in (None, "text", 5, [], {}, {"type": "faithfulness"}, {"detail": None}, {"detail": 7}):
            self.assertEqual(R.classify_violation(bad), "major", repr(bad))

    def test_the_declared_type_lists_are_the_specified_ones(self):
        self.assertEqual(R.MAJOR_VIOLATION_TYPES, ["fabricated_confidence", "wrong_attribution", "hallucinated_data", "contradicts_source"])
        self.assertEqual(R.MINOR_VIOLATION_TYPES, ["logical_inference", "over_generalization", "narrative_coherence", "reasonable_paraphrase"])


class TheDecisionTests(unittest.TestCase):
    def test_no_violations_is_an_auto_approval_with_zero_counts(self):
        ok, reason, meta = R.should_auto_approve([])
        self.assertEqual((ok, reason, meta["major_count"], meta["minor_count"]), (True, "no_violations", 0, 0))

    def test_all_minor_violations_are_auto_approved(self):
        ok, reason, meta = R.should_auto_approve([violation(MINOR_INFERENCE), violation(MINOR_GENERAL), violation(MINOR_FRAME)])
        self.assertEqual((ok, reason, meta["major_count"], meta["minor_count"]), (True, "auto_approved_minor_violations", 0, 3))

    def test_any_major_violation_rejects_even_among_minor_ones(self):
        ok, reason, meta = R.should_auto_approve([violation(MINOR_INFERENCE), violation(MAJOR_CONFIDENCE), violation(MINOR_GENERAL)])
        self.assertEqual((ok, reason, meta["major_count"], meta["minor_count"]), (False, "major_violations_present", 1, 2))

    def test_the_metadata_has_counts_types_and_kinds_and_never_the_violations_text(self):
        _, _, meta = R.should_auto_approve([violation(MINOR_INFERENCE), violation(MAJOR_INVENTED, "other")])
        self.assertEqual(meta["violation_types"], ["faithfulness", "other"])
        self.assertEqual(meta["kinds"], ["logical_inference", "protected_type"])
        self.assertNotIn("biofloc", json.dumps(meta))
        self.assertNotIn("USD", json.dumps(meta))

    def test_something_that_is_not_a_list_is_never_approved(self):
        for bad in (None, "x", {"detail": MINOR_INFERENCE}, 3):
            self.assertFalse(R.should_auto_approve(bad)[0], repr(bad))

    def test_the_switch_is_off_unless_exactly_on(self):
        for value in ("on", "true", "1", "yes", " TRUE "):
            with mock.patch.dict(os.environ, {SWITCH: value}):
                self.assertTrue(rules.enabled(), value)
        for value in ("", "false", "off", "0", "no", "maybe"):
            with mock.patch.dict(os.environ, {SWITCH: value}):
                self.assertFalse(rules.enabled(), value)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(rules.enabled())


class GateRejectionBase(BoardroomBase):
    """The REAL boardroom session with the switch on; the COO model's verdict is scripted per test."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def reject(self, *details, kinds=None):
        kinds = kinds or ["faithfulness"] * len(details)
        self.gate_text = verdict(False, [{"type": kind, "detail": detail} for kind, detail in zip(kinds, details)], "Not faithful.")

    def decisions(self):
        return [a for a in self.audits if a[0] == boardroom.AUTO_APPROVAL_ACTION]

    async def run_job(self, **kwargs):
        job_id = await self.run_session(**kwargs)
        return boardroom.boardroom_jobs[job_id]



class AMinorRejectionIsAutoApprovedTests(GateRejectionBase):
    async def test_a_rejection_with_only_minor_violations_is_released_and_a_subscriber_gets_the_report(self):
        self.reject(MINOR_INFERENCE, MINOR_GENERAL)
        job = await self.run_job(tier="consultation")
        self.assertEqual((job.status, job.error), ("delivered", None))
        self.assertIn("Bottom line: expand in stages.", job.final_report)
        self.assertEqual((job.gate["status"], job.gate["decided_by"], job.gate["original_status"], job.gate["auto_approved"]), ("passed", "auto_approval_rules", "rejected", True))
        self.assertTrue(job.gate["reason"].startswith("auto_approved: "))

    async def test_the_report_says_it_was_auto_approved_and_still_ends_with_the_review_line(self):
        self.reject(MINOR_INFERENCE, MINOR_GENERAL)
        job = await self.run_job(tier="consultation")
        self.assertIn("auto-approved despite a COO rejection", job.final_report)
        self.assertIn("raised 2 issue(s)", job.final_report)
        self.assertEqual(job.final_report.strip().splitlines()[-1], "Recommendation for human review: approve phase one.")
        self.assertEqual(job.final_report.lower().count("recommendation for human review:"), 1)
        self.assertLess(job.final_report.index("auto-approved despite"), job.final_report.index("Recommendation for human review:"))
        self.assertNotIn("biofloc", job.final_report)  # the violations' text is never copied into the report

    async def test_an_internal_report_goes_to_the_ceo_with_the_note_not_straight_out(self):
        self.reject(MINOR_INFERENCE)
        job = await self.run_job(tier="internal")
        self.assertEqual((job.status, job.final_report), ("pending_approval", None))
        self.assertIn("auto-approved despite", job.draft_report)

    async def test_the_decision_is_one_audit_row_with_counts_and_types_and_no_text(self):
        self.reject(MINOR_INFERENCE, MINOR_GENERAL)
        job = await self.run_job()
        ((action, actor, job_id, details),) = self.decisions()
        self.assertEqual((action, actor, job_id), ("auto_approval_decision", "ai_boardroom", job.job_id))
        self.assertEqual((details["coo_status"], details["auto_approved"], details["reason"], details["major_count"], details["minor_count"]),
                         ("rejected", True, "auto_approved_minor_violations", 0, 2))
        self.assertEqual(details["violation_types"], ["faithfulness", "faithfulness"])
        self.assertNotIn("biofloc", json.dumps(details))
        self.assertNotIn("trial data", json.dumps(details))

    async def test_the_decision_row_is_written_before_the_session_row_and_the_session_row_is_flagged(self):
        self.reject(MINOR_INFERENCE)
        await self.run_job()
        actions = [a[0] for a in self.audits]
        self.assertLess(actions.index("auto_approval_decision"), actions.index("boardroom_session"))
        session = next(a for a in self.audits if a[0] == "boardroom_session")
        self.assertEqual((session[3]["reason"], session[3]["auto_approved"], session[3]["gate"]["status"], session[3]["gate"]["decided_by"]), ("delivered", True, "passed", "auto_approval_rules"))
        self.assertEqual(self.audits[-1][0], "boardroom_delivered")

    async def test_the_decision_costs_no_extra_model_call(self):
        self.reject(MINOR_INFERENCE)
        await self.run_job()
        self.assertEqual(self.call_model.await_count, 1)  # the COO's own call only



class AMajorOrUnclearRejectionStaysRejectedTests(GateRejectionBase):
    async def assert_stays_failed(self, *details, kinds=None):
        self.reject(*details, kinds=kinds)
        job = await self.run_job()
        self.assertEqual((job.status, job.final_report, job.error), ("failed", None, boardroom.FAILED_GENERIC))
        self.assertEqual((job.gate["status"], job.gate["decided_by"]), ("rejected", "coo_model"))
        self.assertNotIn("auto_approved", job.gate)
        return job

    async def test_one_major_violation_among_minor_ones_keeps_the_rejection_and_is_audited(self):
        await self.assert_stays_failed(MINOR_INFERENCE, MAJOR_CONFIDENCE)
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["reason"], details["major_count"], details["minor_count"]), (False, "major_violations_present", 1, 1))
        self.assertEqual([a[3]["reason"] for a in self.audits if a[0] == "boardroom_session"], ["quality_gate_rejected"])

    async def test_each_kind_of_fabrication_keeps_the_rejection(self):
        for detail in (MAJOR_CONFIDENCE, MAJOR_WRONG_AGENT, MAJOR_INVENTED, "The memo contradicts the COO's stated limit."):
            self.audits.clear()
            await self.assert_stays_failed(detail)

    async def test_wording_the_rules_cannot_place_keeps_the_rejection(self):
        await self.assert_stays_failed("The memo says the timeline is eight months.")

    async def test_a_softened_hard_constraint_or_an_injection_report_keeps_the_rejection_whatever_it_says(self):
        await self.assert_stays_failed(MINOR_INFERENCE, kinds=["constraint"])
        self.audits.clear()
        await self.assert_stays_failed(MINOR_INFERENCE, kinds=["other"])

    async def test_a_code_check_rejection_is_not_eligible_and_writes_no_decision_row(self):
        self.plan = make_plan(report="Bottom line: expand.\n\nRecommendation for human review: decide.", results=[result("cao"), result("cmo"), result("coo", "failed")])
        job = await self.run_job()
        self.assertEqual((job.status, job.gate["decided_by"]), ("failed", "code"))
        self.assertEqual(self.decisions(), [])
        self.call_model.assert_not_called()

    async def test_a_gate_error_and_a_rejection_that_lists_no_violation_are_not_eligible(self):
        self.gate_text = RuntimeError("provider down")
        job = await self.run_job()
        self.assertEqual((job.status, job.gate["status"]), ("failed", "error"))
        self.gate_text = verdict(False, [], "Rejected without saying why.")
        job = await self.run_job(user="u2")
        self.assertEqual((job.status, job.gate["status"]), ("failed", "rejected"))
        self.assertEqual(self.decisions(), [])



class TheSafetyNetsTests(GateRejectionBase):
    async def test_off_by_default_a_minor_rejection_still_fails_and_nothing_is_audited(self):
        with mock.patch.dict(os.environ, {SWITCH: ""}):
            self.reject(MINOR_INFERENCE)
            job = await self.run_job()
        self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"))
        self.assertEqual(self.decisions(), [])

    async def test_no_audit_no_approval_when_the_decision_row_cannot_be_written(self):
        async def fail_only_the_decision(action, actor, job_id, details):
            self.audits.append((action, actor, job_id, details))
            return None if action == "auto_approval_decision" else 100 + len(self.audits)

        self.reject(MINOR_INFERENCE)
        with mock.patch.object(boardroom, "_audit", fail_only_the_decision), self.assertLogs("app.api.boardroom", level="ERROR") as logs:
            job = await self.run_job()
        self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"))
        self.assertIn("NOT auto-approved", "\n".join(logs.output))
        self.assertEqual(len(self.decisions()), 1)  # it tried to write the row, and the failed write is what stopped the approval

    async def test_a_crash_in_the_rules_leaves_the_rejection_in_place_and_logs_only_the_type(self):
        self.reject(MINOR_INFERENCE)
        with mock.patch.object(R, "should_auto_approve", side_effect=RuntimeError("SECRET-DETAIL")), self.assertLogs("app.api.boardroom", level="ERROR") as logs:
            job = await self.run_job()
        self.assertEqual((job.status, job.gate["status"]), ("failed", "rejected"))
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("SECRET-DETAIL", "\n".join(logs.output))

    async def test_a_passed_gate_is_untouched_and_writes_no_decision_row(self):
        job = await self.run_job(tier="consultation")
        self.assertEqual((job.status, job.gate["status"], job.gate["decided_by"]), ("delivered", "passed", "coo_model"))
        self.assertEqual((job.final_report, self.decisions()), (REPORT, []))
        self.assertNotIn("auto_approved", job.gate)

    async def test_the_gate_function_itself_is_unchanged_a_rejection_is_still_a_rejection_there(self):
        self.reject(MINOR_INFERENCE)
        gate = await boardroom.coo_quality_gate("q", make_plan()["parallel_execution"], REPORT)
        self.assertEqual((gate["status"], gate["decided_by"], len(gate["violations"])), ("rejected", "coo_model", 1))
        self.assertNotIn("auto_approved", gate)

    async def test_the_user_never_sees_the_gate_or_the_note_of_a_failed_job(self):
        self.reject(MAJOR_INVENTED)
        job_id = await self.run_session()
        body = (await self.status(job_id)).json()
        self.assertEqual((body["status"], body["error"], body["final_report"]), ("failed", boardroom.FAILED_GENERIC, None))
        self.assertNotIn("gate", body)

    async def test_the_ceo_view_shows_the_original_verdict_of_an_auto_approved_job(self):
        self.reject(MINOR_INFERENCE)
        job_id = await self.run_session(tier="internal")
        ceo = (await self.ceo_view(job_id)).json()
        self.assertEqual((ceo["gate"]["status"], ceo["gate"]["original_status"], ceo["gate"]["auto_approved"]), ("passed", "rejected", True))
        self.assertEqual(ceo["gate"]["violations"][0]["type"], "faithfulness")  # the COO's own list is kept for the person who decides


class TheNoteTests(unittest.TestCase):
    def test_the_note_goes_before_the_closing_line_and_at_the_end_when_there_is_none(self):
        with_line = boardroom._with_auto_approval_note("Body.\n\nRecommendation for human review: decide.", 2)
        self.assertTrue(with_line.endswith("Recommendation for human review: decide."))
        self.assertIn("raised 2 issue(s)", with_line)
        without = boardroom._with_auto_approval_note("Body only.", 1)
        self.assertTrue(without.startswith("Body only.\n\n---"))
        self.assertIn("heuristic", without)


if __name__ == "__main__":
    unittest.main()

