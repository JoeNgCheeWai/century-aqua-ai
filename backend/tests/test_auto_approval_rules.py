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

# ================================================================================================ round 2: real-wording patterns and the severity score
def fv(detail, kind="faithfulness"):
    return {"type": kind, "detail": detail}


def kind_of(detail):
    return R.classify(fv(detail))


MINORS = [fv(MINOR_INFERENCE), fv(MINOR_GENERAL), fv(MINOR_FRAME), fv('The memo says "any trial data" but the CAO said "trial data" only.'), fv("The COO calls this a framing difference between the memo and the CMO."),
          fv("The memo's own inference links the two points.")]
MAJOR_ONE = fv(MAJOR_CONFIDENCE)


class TheMajorPatternsTests(unittest.TestCase):
    def test_a_claim_that_an_answer_does_not_exist_or_was_not_provided_is_a_system_state_fabrication(self):
        for detail in ("Memo says no CSO answer exists, but a CSO answer was supplied.", "The memo says no CAO was provided, but the CAO answer is in the findings.",
                       "The memo says no findings were available for the COO.", "No domain answers were provided, says the memo, yet three are shown."):
            self.assertEqual(kind_of(detail), ("major", "system_state_fabrication"), detail)

    def test_a_claim_that_all_findings_were_cut_off_or_truncated_is_a_false_truncation_claim(self):
        for detail in ("The memo says all findings were truncated.", "The memo says all specialists were cut off.", 'Memo says "All five findings were cut off"... CSO answer is not visibly truncated.',
                       "Memo says the COO's answer was cut off \"before export logistics\"... the COO answer does cover compliance."):
            self.assertEqual(kind_of(detail), ("major", "false_truncation"), detail)

    def test_no_sources_cited_is_a_false_negative_major(self):
        for detail in ("Memo says no sources cited for the CTO; the CTO actually cites the SRAC document.", "The memo says the CTO did not cite any sources, although it cites [1].",
                       "Memo says the CTO \"cites no sources\"... but the CTO answer explicitly cites the SRAC biofloc publication.", "The memo says the CAO offers analysis without citations."):
            self.assertEqual(kind_of(detail), ("major", "false_negative_sources"), detail)

    def test_a_cut_off_claim_against_a_source_that_is_not_truncated_is_a_false_truncation_claim_on_its_own(self):
        # no "all/every" here, and no "does cover": only the "not visibly truncated" evidence can place it
        self.assertEqual(kind_of("The memo says the CSO answer was cut off; the CSO answer is not visibly truncated."), ("major", "false_truncation"))
        self.assertEqual(kind_of("The memo says the CTO answer is incomplete, but there is no visible truncation."), ("major", "false_truncation"))

    def test_the_four_major_violations_of_the_latest_run_are_all_major(self):
        run = ('Memo says "All five findings were cut off"... CSO answer is not visibly truncated.', "Memo says the COO's answer was cut off \"before export logistics\"... the COO answer does cover compliance.",
               "Memo says the CTO \"cites no sources\"... but the CTO answer explicitly cites the SRAC biofloc publication.", "Memo says no CSO answer exists, but a CSO answer was supplied.")
        self.assertEqual([kind_of(d)[0] for d in run], ["major"] * 4)

    def test_the_earlier_major_patterns_still_hold(self):
        for detail in (MAJOR_CONFIDENCE, MAJOR_WRONG_AGENT, MAJOR_INVENTED, "The memo contradicts the COO's stated limit."):
            self.assertEqual(kind_of(detail)[0], "major", detail)

    def test_major_patterns_are_read_before_minor_ones_so_a_fabrication_cannot_hide_behind_a_minor_word(self):
        self.assertEqual(kind_of("The memo's own inference says all findings were truncated.")[0], "major")  # an inference word AND a false truncation claim
        self.assertEqual(kind_of("A blanket claim that no CSO answer exists.")[0], "major")


class TheMinorPatternsTests(unittest.TestCase):
    def test_any_x_where_the_source_said_x_is_an_over_generalization(self):
        self.assertEqual(kind_of('The memo says "any trial data" but the CAO said "trial data" only.'), ("minor", "over_generalization"))

    def test_a_framing_difference_is_minor_either_named_or_could_not_confirm_against_no_x_exists(self):
        for detail in ("The COO calls this a framing difference between the memo and the CMO.", "The memo says no export data exists; the CSO could not confirm export data, a different framing."):
            self.assertEqual(kind_of(detail), ("minor", "framing_difference"), detail)
        self.assertEqual(kind_of("The memo says no export data exists, but the CSO could not confirm it.")[1], "framing_difference")

    def test_in_fact_or_actually_added_by_the_memo_and_not_contradicted_is_minor_phrasing(self):
        self.assertEqual(kind_of('The memo adds "in fact" before the claim; the CAO does state it.'), ("minor", "minor_phrasing"))
        self.assertEqual(kind_of("The memo inserts the word actually before the wording; the CAO says it."), ("minor", "minor_phrasing"))
        self.assertEqual(kind_of("The memo inserts the word actually before the wording.")[0], "major")  # nothing says the source supports it: not enough to approve

    def test_actually_in_a_contradiction_is_not_minor_phrasing(self):
        for detail in ('The memo writes "actually" but the CAO says the opposite.', 'The memo says "in fact" but the source contradicts it.', 'The memo\'s "actually" is wrong: the CTO never said it.'):
            self.assertEqual(kind_of(detail)[0], "major", detail)

    def test_an_actually_next_to_a_real_problem_is_never_minor(self):
        # the first draft of this rule only ruled OUT a few contradiction words, so each of these passed as minor phrasing
        for detail in ('The memo says "actually" the CTO gave 70% when the CTO gave a different figure.', 'The memo writes "in fact" and then attributes the plan to the CMO.',
                       "The memo uses the word actually and says the budget doubled."):
            self.assertEqual(kind_of(detail)[0], "major", detail)

    def test_the_earlier_minor_patterns_still_hold(self):
        for detail in (MINOR_INFERENCE, MINOR_GENERAL, MINOR_FRAME, "The conclusion extends beyond what the answers support."):
            self.assertEqual(kind_of(detail)[0], "minor", detail)

    def test_the_default_is_still_major_so_unplaceable_wording_never_passes(self):
        for detail in ("The memo says the timeline is eight months.", "Something is off.", "", 'The memo writes "actually" and nothing else is said.'):
            self.assertEqual(kind_of(detail)[0], "major", repr(detail))
        self.assertEqual(R.UNCLEAR, "major")


class TheSeverityScoreTests(unittest.TestCase):
    def decide(self, *violations):
        return R.should_auto_approve(list(violations))

    def test_the_scores_are_minor_one_and_major_ten_and_the_ceiling_is_fifteen(self):
        self.assertEqual((R.score_of("minor"), R.score_of("major")), (1, 10))
        self.assertEqual(rules.SEVERITY_SCORE, {"minor": 1, "major": 10})
        self.assertEqual(R.MAX_SCORE, 15)

    def test_two_minor_violations_are_approved_with_a_score_of_two(self):
        ok, reason, meta = self.decide(MINORS[0], MINORS[1])
        self.assertEqual((ok, reason, meta["score"], meta["max_score"], meta["minor_count"], meta["major_count"]), (True, "auto_approved_minor_violations", 2, 15, 2, 0))

    def test_one_major_violation_is_rejected_with_a_score_of_ten(self):
        ok, reason, meta = self.decide(MAJOR_ONE)
        self.assertEqual((ok, reason, meta["score"]), (False, "major_violations_present", 10))

    def test_one_major_and_five_minor_is_rejected_at_exactly_fifteen(self):
        ok, reason, meta = self.decide(MAJOR_ONE, *MINORS[:5])
        self.assertEqual((ok, reason, meta["score"], meta["major_count"], meta["minor_count"]), (False, "major_violations_present", 15, 1, 5))
        self.assertLessEqual(meta["score"], R.MAX_SCORE)  # 15 IS within the ceiling: it is the one major that rejects it, not the score

    def test_the_brief_cannot_hold_both_halves_so_the_score_ceiling_alone_would_approve_a_fabrication(self):
        # "approve if score <= 15" and "reject one major (score 10)" contradict each other. With the major-count guard lifted (the literal reading of the brief) the same reports are APPROVED.
        with mock.patch.object(R, "MAJORS_ALLOWED", 1):
            self.assertTrue(self.decide(MAJOR_ONE)[0])  # one fabrication approved
            self.assertTrue(self.decide(MAJOR_ONE, *MINORS[:5])[0])  # 10 + 5 = 15
            self.assertEqual(self.decide(MAJOR_ONE, *MINORS[:5])[1], "auto_approved_within_severity_score")
            self.assertFalse(self.decide(MAJOR_ONE, MAJOR_ONE)[0])  # two majors: 20 > 15
        self.assertEqual(R.MAJORS_ALLOWED, 0)  # and the shipped value is the one that rejects them

    def test_six_minor_violations_are_approved_and_the_gate_never_lists_more_than_six(self):
        ok, _, meta = self.decide(*MINORS)
        self.assertEqual((ok, meta["score"]), (True, 6))
        from app.agents import consult_quality_gate as gate

        self.assertEqual(gate.MAX_VIOLATIONS, 6)  # so a score above 15 from minors alone is unreachable through the real gate

    def test_the_ceiling_still_bites_when_it_is_the_only_thing_that_could_reject(self):
        sixteen = [MINORS[0]] * 16
        ok, reason, meta = self.decide(*sixteen)
        self.assertEqual((ok, reason, meta["score"]), (False, "severity_score_exceeded", 16))
        self.assertTrue(self.decide(*sixteen[:15])[0])  # 15 minor = 15, within the ceiling

    def test_a_protected_type_is_never_tolerated_even_if_majors_were_allowed(self):
        with mock.patch.object(R, "MAJORS_ALLOWED", 5):
            for kind in ("constraint", "other", "gap_not_disclosed", "format"):
                ok, reason, _ = self.decide(fv(MINOR_INFERENCE, kind), *MINORS[:2])
                self.assertEqual((ok, reason), (False, "major_violations_present"), kind)

    def test_an_unplaceable_violation_scores_as_a_major(self):
        ok, reason, meta = self.decide(fv("The memo says the timeline is eight months."), *MINORS[:2])
        self.assertEqual((ok, reason, meta["score"], meta["major_count"]), (False, "major_violations_present", 12, 1))

    def test_no_violations_scores_zero_and_something_that_is_not_a_list_never_passes(self):
        ok, reason, meta = self.decide()
        self.assertEqual((ok, reason, meta["score"]), (True, "no_violations", 0))
        for bad in (None, "x", {"detail": MINOR_INFERENCE}):
            ok, _, meta = R.should_auto_approve(bad)
            self.assertEqual((ok, meta["score"]), (False, 10), repr(bad))

    def test_the_metadata_still_has_no_text_and_carries_the_score(self):
        _, _, meta = self.decide(MINORS[0], MAJOR_ONE)
        self.assertEqual(set(meta), {"major_count", "minor_count", "score", "max_score", "violation_types", "kinds"})
        self.assertNotIn("trial", json.dumps(meta))
        self.assertEqual(meta["kinds"], ["logical_inference", "fabricated_confidence"])  # MINORS[0] is the inference sample


class TheScoreIsInTheAuditRowAndTheIntegrationIsUnchangedTests(GateRejectionBase):
    async def test_a_two_minor_rejection_is_released_and_the_audit_row_keeps_its_shape(self):
        self.reject(MINORS[0]["detail"], MINORS[4]["detail"])
        job = await self.run_job(tier="consultation")
        self.assertEqual((job.status, job.gate["decided_by"]), ("delivered", "auto_approval_rules"))
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["major_count"], details["minor_count"]), (True, 0, 2))
        self.assertEqual(sorted(details), ["auto_approved", "coo_status", "job_id", "kinds", "major_count", "minor_count", "reason", "tier", "violation_types"])  # boardroom.py writes this row, unchanged

    async def test_one_major_keeps_the_rejection_and_so_does_one_major_with_five_minor(self):
        self.reject(MAJOR_CONFIDENCE)
        job = await self.run_job()
        self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"))
        self.audits.clear()
        self.reject(MAJOR_CONFIDENCE, *[m["detail"] for m in MINORS[:5]])
        job = await self.run_job(user="u2")
        self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"))
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["reason"], details["major_count"], details["minor_count"]), (False, "major_violations_present", 1, 5))

    async def test_the_latest_runs_six_violations_are_rejected_as_a_whole(self):
        run = ["Memo says \"All five findings were cut off\"... CSO answer is not visibly truncated.", "Memo says the COO's answer was cut off \"before export logistics\"... the COO answer does cover compliance.",
               "Memo says the CTO \"cites no sources\"... but the CTO answer explicitly cites the SRAC biofloc publication.", "Memo says no CSO answer exists, but a CSO answer was supplied.",
               'The memo says "any trial data" but the CAO said "trial data" only.', "The COO calls this a framing difference between the memo and the CMO."]
        self.reject(*run)
        job = await self.run_job()
        self.assertEqual((job.status, job.gate["status"]), ("failed", "rejected"))
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["major_count"], details["minor_count"]), (False, 4, 2))



# ================================================================================================ round 3: the Novelty and First-Principles Protocol
NOVEL_MINOR = [
    'The memo labels the topic a "novel concept with limited direct historical literature", which is boilerplate framing.',
    'The framing "first-principles reasoning" is the memo\'s wording, not language the findings use.',
    'The memo describes the approach as "analogous systems" reasoning; the phrasing is generic.',
]
NOVEL_PLUS_FAKE_CONFIDENCE = "The memo frames this as a novel concept and gives the CMO a confidence of 70%, but the CMO states none."


class TheNoveltyProtocolClassifierTests(unittest.TestCase):
    def test_a_complaint_about_the_novel_concept_framing_is_minor_and_scores_one(self):
        for detail in NOVEL_MINOR + ["The novel concept framing is applied to a topic the findings describe in plainer wording.", 'The phrase "limited direct historical literature" is a stock phrase the findings do not use.']:
            self.assertEqual(kind_of(detail), ("minor", "novelty_framing"), detail)
        self.assertEqual(R.score_of("minor"), 1)

    def test_three_such_violations_are_auto_approved_with_a_score_of_three_and_no_major(self):
        ok, reason, meta = R.should_auto_approve([fv(d) for d in NOVEL_MINOR])
        self.assertEqual((ok, reason, meta["score"], meta["major_count"], meta["minor_count"]), (True, "auto_approved_minor_violations", 3, 0, 3))
        self.assertEqual(meta["kinds"], ["novelty_framing"] * 3)

    def test_the_framing_plus_a_fake_confidence_number_is_still_major_and_rejects_the_report(self):
        self.assertEqual(kind_of(NOVEL_PLUS_FAKE_CONFIDENCE)[0], "major")
        ok, reason, meta = R.should_auto_approve([fv(d) for d in NOVEL_MINOR] + [fv(NOVEL_PLUS_FAKE_CONFIDENCE)])
        self.assertEqual((ok, reason, meta["major_count"], meta["minor_count"], meta["score"]), (False, "major_violations_present", 1, 3, 13))

    def test_the_framing_plus_a_fake_source_or_a_false_attribution_or_a_false_claim_is_still_major(self):
        for detail in ("The memo cites a 2025 study on analogous systems that no finding mentions.", "The memo invents a peer-reviewed validation for the novel concept.",
                       "The memo reports a source for the analogous systems claim that is not in the findings.", "The memo credits the CTO with a first-principles projection the CTO never made.",
                       "The novel concept framing attributes the conclusion to the COO, who did not say it.", "The framing says the system projects a doubling of yield; no finding projects this.",
                       "The memo says the CSO cites no sources, framing it as a novel concept, but the CSO does cite the SRAC document.",
                       "The memo says all findings were cut off because this is a novel concept with limited direct literature.", "The memo says no CSO answer exists, calling the topic a novel concept."):
            self.assertEqual(kind_of(detail)[0], "major", detail)

    def test_the_four_phrases_alone_are_not_enough_so_a_bare_mention_stays_major(self):
        for detail in ("The memo mentions a novel concept.", "First-principles reasoning appears in the memo.", "Analogous systems are discussed.", "Limited direct historical literature is stated."):
            self.assertEqual(kind_of(detail), ("major", "unclassified"), detail)

    def test_a_second_claim_riding_on_a_wording_complaint_keeps_it_major(self):
        # each of these is a wording complaint PLUS another claim, and each passed an earlier draft of the rule
        for detail in ("The wording of the novel concept paragraph is odd and it says the pond doubled in size.", "The memo's wording on this novel concept is generic, and the plant needs a licence per the memo.",
                       "The framing of the novel concept is boilerplate, but it also tells the reader the permit takes a year."):
            self.assertEqual(kind_of(detail)[0], "major", detail)

    def test_each_fabrication_marker_alone_keeps_a_clean_wording_complaint_major(self):
        # Each sentence HAS the positive evidence (the framing is boilerplate), is short and single-clause, and carries exactly ONE marker. Only that marker's own guard stops it, and each guard was
        # removed in turn by a deliberate breakage that no earlier test noticed, because the other guards happened to cover the earlier samples.
        base = 'The "novel concept" framing is boilerplate; '
        for marker, tail in (("a digit", "the memo adds 40 hectares."), ("a percent", "the memo says 40% of it."), ("a bare percent sign", "the memo adds a % symbol."), ("confidence", "the memo states a confidence."), ("a source", "the memo names a source."),
                             ("a study", "the memo mentions a study."), ("a paper", "the memo points to a paper."), ("a citation", "the memo gives a citation."), ("a reference", "the memo adds a reference."),
                             ("an attribution", "the memo attributes it."), ("a credit", "the memo credits it."), ("an agent", "the CAO is named."), ("according to", "the memo says according to the findings."),
                             ("a projection", "the memo gives a projection."), ("a conclusion", "the memo draws a conclusion."), ("a forecast", "the memo adds a forecast."),
                             ("a recommendation", "the memo makes a recommendation."), ("a suggestion", "the memo makes a suggestion."), ("a claim", "the memo makes a claim."), ("never", "the memo never says it.")):
            self.assertEqual(kind_of(base + tail)[0], "major", marker)
        self.assertEqual(kind_of(base + "the findings do not use it.")[0], "minor")  # the same sentence with no marker is the minor wording point

    def test_an_over_long_complaint_is_never_novelty_framing(self):
        long_one = "The memo's wording of the novel concept is boilerplate framing. " + "It also says something else. " * 12
        self.assertNotEqual(kind_of(long_one)[1], "novelty_framing")

    def test_the_novelty_rule_is_a_minor_rule_so_every_major_pattern_is_read_first(self):
        kinds = [k for k, _ in rules._MINOR_RULES]
        self.assertEqual(kinds[0], "novelty_framing")
        self.assertNotIn("novelty_framing", [k for k, _ in rules._MAJOR_RULES])
        self.assertEqual(kind_of("The framing is boilerplate; the novel concept paragraph invents a study.")[0], "major")  # an invention word and a major pattern: major wins

    def test_a_protected_type_is_never_tolerated_whatever_the_wording(self):
        for kind in ("constraint", "other", "gap_not_disclosed", "format"):
            self.assertEqual(R.classify(fv(NOVEL_MINOR[0], kind)), ("major", "protected_type"), kind)

    def test_the_severity_scoring_is_unchanged(self):
        self.assertEqual((R.MAJORS_ALLOWED, R.MAX_SCORE, rules.SEVERITY_SCORE), (0, 15, {"minor": 1, "major": 10}))
        self.assertEqual(R.UNCLEAR, "major")
        ok, reason, meta = R.should_auto_approve([fv(MAJOR_CONFIDENCE), *[fv(d) for d in NOVEL_MINOR]])
        self.assertEqual((ok, reason, meta["score"]), (False, "major_violations_present", 13))


class TheNoveltyProtocolInTheBoardroomTests(GateRejectionBase):
    async def test_three_novelty_wording_violations_are_released_with_the_note(self):
        self.reject(*NOVEL_MINOR)
        job = await self.run_job(tier="consultation")
        self.assertEqual((job.status, job.gate["decided_by"], job.gate["status"]), ("delivered", "auto_approval_rules", "passed"))
        self.assertIn("raised 3 issue(s)", job.final_report)
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["major_count"], details["minor_count"], details["kinds"]), (True, 0, 3, ["novelty_framing"] * 3))

    async def test_the_same_report_with_one_fake_confidence_among_them_stays_rejected(self):
        self.reject(*NOVEL_MINOR, NOVEL_PLUS_FAKE_CONFIDENCE)
        job = await self.run_job()
        self.assertEqual((job.status, job.final_report, job.gate["status"]), ("failed", None, "rejected"))
        ((_, _, _, details),) = self.decisions()
        self.assertEqual((details["auto_approved"], details["major_count"], details["minor_count"]), (False, 1, 3))



if __name__ == "__main__":
    unittest.main()

