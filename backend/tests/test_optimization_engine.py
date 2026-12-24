"""
THE OPTIMIZATION ENGINE (Phase 4: app/orchestration/optimization_engine.py) and its use by the Chief of Staff.

No database, no network and no model. History is SYNTHETIC audit rows in the exact shape the CTO pilot writes (AgentAuditLog.executionMeta with the chief_of_staff record), handed to the
engine through its ``history`` hook; the learned-parameters file is a temp file; the audit trail is a list.

Proven: analyze_efficiency (averages, rounds, cap hits, success and rejection rates, only from labelled rows); recommend_constraints (routine_code that always finishes in 1 round gets
3 -> 2, and NOTHING is recommended when the sample is small, a run hit the cap, success is low or reviewers reject); an optimization can only TIGHTEN; learning is persisted, expires,
and is REVERTED when quality drops; shadow and off apply nothing; every decision reaches the audit trail; epistemic weights move slowly and only down; the Chief of Staff gates by tier
and records a confidence_score; the 24-hour job runs, survives a failing cycle and is off unless switched on.

    python -m unittest tests.test_optimization_engine   (from backend/)
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402

NOW = datetime(2026, 12, 8, 12, 0, 0)


def row(qt="routine_code", rounds=1, cap=3, hit=False, duration=4.0, action="Pending", agent="cto", when=None, stop="end_turn", model="claude-sonnet-5-5", status=None,
        in_tokens=None, out_tokens=None, labelled=True):
    """One AgentAuditLog row the way the CTO pilot writes it (executionMeta with tool rounds, cap, duration and the Chief of Staff record)."""
    meta = {"tool_rounds": rounds, "max_tool_rounds": cap, "hit_round_cap": hit, "duration_seconds": duration, "stop_reason": stop, "format_findings": [], "is_routine_task": qt == "routine_code"}
    if labelled:
        meta["chief_of_staff"] = {"enforced": True, "plan": {"status": "ready", "query_type": qt}, "applied": {"max_tool_rounds": cap, "model": model, "model_switched": False}}
    if status:
        meta["status"] = status
    if in_tokens is not None:
        meta["input_tokens"], meta["output_tokens"] = in_tokens, out_tokens
    return {"agentId": agent, "humanAction": action, "timestamp": when or NOW - timedelta(days=1), "executionMeta": meta}


def runs(n, **kwargs):
    return [row(**kwargs) for _ in range(n)]


class Harness:
    """An engine over synthetic history, a temp params file and an audit list."""

    def __init__(self, history=None, claims=None):
        self._folder = tempfile.TemporaryDirectory()
        self.store = oe.ParamStore(Path(self._folder.name) / "params.json")
        self.audit, self.history, self.claims = [], history or [], claims or {}
        self.engine = oe.OptimizationEngine(store=self.store, history=lambda: self.history, audit=self.audit.append, claims=lambda: self.claims)

    def decisions(self):
        return [e["decision"] for e in self.audit]

    def close(self):
        self._folder.cleanup()


class AnalyzeEfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_averages_distribution_and_rates_for_one_query_type(self):
        history = runs(6, rounds=1, duration=2.0, action="Approved") + runs(2, rounds=2, duration=6.0, action="Rejected") + runs(2, rounds=0, duration=1.0, action="Pending")
        s = self.h.engine.analyze_efficiency("routine_code", rows=history)
        self.assertEqual(s["samples"], 10)
        self.assertEqual((s["tool_rounds"]["mean"], s["tool_rounds"]["max"], s["tool_rounds"]["distribution"]), (1.0, 2, {"0": 2, "1": 6, "2": 2}))
        self.assertEqual(s["duration_seconds"]["mean"], 2.6)  # (6 x 2 + 2 x 6 + 2 x 1) / 10
        self.assertEqual((s["reviewed"], s["rejected"], s["rejection_rate"]), (8, 2, 0.25))  # Pending is not a verdict
        self.assertEqual((s["success_rate"], s["cap"]["current"], s["cap"]["hit"]), (1.0, 3, 0))

    def test_only_rows_the_chief_of_staff_labelled_count_and_other_types_are_not_mixed_in(self):
        history = runs(5, qt="routine_code") + runs(7, qt="analytical", cap=6) + runs(4, labelled=False)
        self.assertEqual(self.h.engine.analyze_efficiency("routine_code", rows=history)["samples"], 5)
        self.assertEqual(self.h.engine.analyze_efficiency("analytical", rows=history)["samples"], 7)
        self.assertEqual(self.h.engine.analyze_efficiency("strategic", rows=history)["samples"], 0)

    def test_an_agent_filter_narrows_the_rows(self):
        history = runs(4, agent="cto") + runs(3, agent="cao")
        self.assertEqual(self.h.engine.analyze_efficiency("routine_code", "cao", rows=history)["samples"], 3)

    def test_no_history_gives_none_not_made_up_zeros(self):
        s = self.h.engine.analyze_efficiency("routine_code", rows=[])
        self.assertEqual((s["samples"], s["success_rate"], s["rejection_rate"], s["tool_rounds"]["mean"], s["duration_seconds"]["mean"], s["tokens"]["mean"]), (0, None, None, None, None, None))

    def test_cap_hits_and_truncated_answers_are_failures(self):
        history = runs(8) + [row(rounds=3, hit=True)] + [row(stop="max_tokens")]
        s = self.h.engine.analyze_efficiency("routine_code", rows=history)
        self.assertEqual((s["cap"]["hit"], s["success_rate"]), (1, 0.8))
        self.assertEqual(self.h.engine.analyze_efficiency("routine_code", rows=[row(status="failed")])["success_rate"], 0.0)

    def test_tokens_are_reported_only_where_the_telemetry_has_them(self):
        s = self.h.engine.analyze_efficiency("routine_code", rows=[row(in_tokens=1000, out_tokens=200), row(in_tokens=3000, out_tokens=400), row()])
        self.assertEqual((s["tokens"]["samples"], s["tokens"]["mean"]), (2, 2300.0))

    def test_junk_rows_never_raise(self):
        junk = [None, 7, "x", {}, {"executionMeta": "not json"}, {"executionMeta": '{"tool_rounds": "many"}'}, {"executionMeta": {"chief_of_staff": "no"}}, row(rounds=True)]
        s = self.h.engine.analyze_efficiency("routine_code", rows=junk)
        self.assertEqual(s["samples"], 1)  # only the last row is a labelled run (and a bool is not a round count)
        self.assertIsNone(s["tool_rounds"]["max"])

    def test_json_text_metadata_from_the_driver_is_read(self):
        text_row = {**row(rounds=2), "executionMeta": json.dumps(row(rounds=2)["executionMeta"])}
        self.assertEqual(self.h.engine.analyze_efficiency("routine_code", rows=[text_row])["tool_rounds"]["max"], 2)

    def test_the_engines_query_types_are_the_chief_of_staffs(self):
        self.assertEqual(oe.QUERY_TYPES, cos.QUERY_TYPES)


class RecommendConstraintsTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def recommend(self, history, current=None, qt="routine_code"):
        return self.h.engine.recommend_constraints(qt, current if current is not None else {"max_tool_rounds": 3}, rows=history)

    def test_a_routine_task_that_always_finishes_in_one_round_gets_its_cap_lowered_from_3_to_2(self):
        r = self.recommend(runs(100, rounds=1, action="Approved"))
        self.assertEqual(r["max_tool_rounds"], 2)
        self.assertNotIn("model_override", r)
        self.assertIn("1", r["reasons"][0])
        self.assertEqual((r["evidence"]["samples"], r["evidence"]["tool_rounds_max"], r["evidence"]["cap_hits"]), (100, 1, 0))
        self.assertGreater(r["confidence_score"], 0.5)

    def test_the_cap_is_never_lowered_below_the_most_rounds_ever_used_plus_one(self):
        history = runs(60, rounds=1) + runs(5, rounds=2)  # a few runs genuinely used 2 rounds
        self.assertIsNone(self.recommend(history))  # 2 + 1 = 3: the cap is already as tight as the evidence allows
        self.assertEqual(self.recommend(history, {"max_tool_rounds": 5})["max_tool_rounds"], 4)  # and one step per cycle, not a jump to 3

    def test_one_step_per_cycle_even_when_the_data_would_allow_a_bigger_drop(self):
        self.assertEqual(self.recommend(runs(100, rounds=0), {"max_tool_rounds": 6})["max_tool_rounds"], 5)

    def test_it_never_goes_below_the_minimum_cap(self):
        self.assertIsNone(self.recommend(runs(100, rounds=0, cap=1), {"max_tool_rounds": 1}))

    def test_too_few_runs_give_no_recommendation(self):
        self.assertIsNone(self.recommend(runs(oe.MIN_SAMPLES - 1, rounds=1)))
        self.assertIsNotNone(self.recommend(runs(oe.MIN_SAMPLES, rounds=1)))

    def test_a_run_that_hit_the_cap_means_the_limit_is_not_slack(self):
        self.assertIsNone(self.recommend(runs(60, rounds=1) + [row(rounds=3, hit=True)]))

    def test_a_low_success_rate_blocks_it(self):
        self.assertIsNone(self.recommend(runs(50, rounds=1) + runs(5, rounds=1, status="failed")))  # 50/55 = 91% < 95%
        self.assertIsNone(self.recommend(runs(50, rounds=1) + runs(5, rounds=1, stop="max_tokens")))

    def test_reviewers_rejecting_the_answers_blocks_it(self):
        self.assertIsNone(self.recommend(runs(60, rounds=1, action="Approved") + runs(15, rounds=1, action="Rejected")))  # 20% > 15%
        self.assertIsNotNone(self.recommend(runs(60, rounds=1, action="Approved") + runs(2, rounds=1, action="Rejected")))
        self.assertIsNotNone(self.recommend(runs(60, rounds=1) + runs(3, rounds=1, action="Rejected")))  # 3 judged answers are too few to count as evidence

    def test_it_reads_the_cap_the_runs_were_made_under_when_none_is_given(self):
        r = self.h.engine.recommend_constraints("routine_code", rows=runs(40, rounds=1, cap=4))
        self.assertEqual(r["max_tool_rounds"], 3)

    def test_other_query_types_and_empty_history_give_nothing(self):
        self.assertIsNone(self.recommend(runs(100, rounds=1, qt="analytical", cap=6)))
        self.assertIsNone(self.recommend([]))

    def test_a_recommendation_can_never_raise_a_cap(self):
        for history in (runs(100, rounds=1), runs(100, rounds=0, cap=6), runs(40, rounds=2, cap=5)):
            for cap in (1, 2, 3, 4, 6):
                r = self.recommend(history, {"max_tool_rounds": cap})
                if r and "max_tool_rounds" in r:
                    self.assertLess(r["max_tool_rounds"], cap)

    def test_the_confidence_rises_with_the_evidence(self):
        small = self.recommend(runs(35, rounds=1, action="Approved"))["confidence_score"]
        large = self.recommend(runs(300, rounds=1, action="Approved"))["confidence_score"]
        self.assertLess(small, large)
        self.assertTrue(0 < small < large <= 1)

    def test_the_tail_risk_bound_is_the_rule_of_three(self):
        self.assertAlmostEqual(oe.tail_risk_upper_bound(30), 1 - 0.05 ** (1 / 30), places=4)
        self.assertLessEqual(oe.tail_risk_upper_bound(oe.MIN_SAMPLES), oe.MAX_TAIL_RISK)
        self.assertIsNone(oe.tail_risk_upper_bound(0))


class AnOptimizationCanOnlyTightenTests(unittest.TestCase):
    def test_tighten_lowers_a_cap_and_cheapens_a_model(self):
        out, changes = oe.tighten({"max_tool_rounds": 3, "model_override": "sonnet", "max_output_tokens": 800}, {"max_tool_rounds": 2, "model_override": "haiku"})
        self.assertEqual((out["max_tool_rounds"], out["model_override"], out["max_output_tokens"]), (2, "haiku", 800))
        self.assertEqual(changes, ["max_tool_rounds 3 -> 2", "model_override sonnet -> haiku"])

    def test_it_never_raises_a_cap_or_buys_a_dearer_model(self):
        for learned in ({"max_tool_rounds": 4}, {"max_tool_rounds": 3}, {"max_tool_rounds": 99}, {"model_override": "opus"}, {"model_override": "sonnet"}):
            out, changes = oe.tighten({"max_tool_rounds": 3, "model_override": "sonnet"}, learned)
            self.assertEqual((out, changes), ({"max_tool_rounds": 3, "model_override": "sonnet"}, []), learned)

    def test_a_hostile_or_corrupt_params_entry_changes_nothing(self):
        base = {"max_tool_rounds": 3, "model_override": "haiku"}
        for learned in (None, "x", 5, [], {"max_tool_rounds": 0}, {"max_tool_rounds": -1}, {"max_tool_rounds": "1"}, {"max_tool_rounds": True}, {"max_tool_rounds": 1.5},
                        {"model_override": "gpt-9"}, {"model_override": None}):
            self.assertEqual(oe.tighten(base, learned), (base, []), learned)

    def test_the_input_is_not_modified_and_a_plan_without_the_fields_is_left_alone(self):
        base = {"max_tool_rounds": 3}
        oe.tighten(base, {"max_tool_rounds": 1})
        self.assertEqual(base, {"max_tool_rounds": 3})
        self.assertEqual(oe.tighten({"max_output_tokens": 800}, {"max_tool_rounds": 1, "model_override": "haiku"}), ({"max_output_tokens": 800}, []))
        self.assertEqual(oe.tighten({"max_tool_rounds": 0, "model_override": None}, {"max_tool_rounds": 1}), ({"max_tool_rounds": 0, "model_override": None}, []))  # no tools: nothing to loop on

    def test_a_stored_entry_must_re_pass_the_evidence_bar_at_the_moment_of_use(self):
        good = {"max_tool_rounds": 2, "evidence": {"samples": 100, "success_rate": 1.0, "cap_hits": 0, "tail_risk": 0.03}}
        self.assertEqual(oe.is_significant(good), (True, "significant"))
        for change in ({"samples": 5}, {"success_rate": 0.9}, {"cap_hits": 1}, {"cap_hits": None}, {"tail_risk": 0.5}, {"tail_risk": None}):
            bad = {**good, "evidence": {**good["evidence"], **change}}
            self.assertFalse(oe.is_significant(bad)[0], change)
        self.assertFalse(oe.is_significant({"max_tool_rounds": 2})[0])
        self.assertFalse(oe.is_significant(None)[0])


class ACheaperModelNeedsMeasuredEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def history(self, haiku_rejected=1, sonnet_rejected=1, n=40):
        def block(model, rejected):
            return runs(n - rejected - 5, model=model, action="Approved", rounds=1) + runs(rejected, model=model, action="Rejected", rounds=1) + runs(5, model=model, rounds=1)
        return block("claude-haiku-5-5", haiku_rejected) + block("claude-sonnet-5-5", sonnet_rejected)

    def recommend(self, history, qt="routine_code", current=None):
        return self.h.engine.recommend_constraints(qt, current or {"max_tool_rounds": 1, "model_override": "sonnet"}, rows=history)

    def test_a_cheaper_model_that_measured_just_as_well_is_recommended(self):
        r = self.recommend(self.history())
        self.assertEqual(r["model_override"], "haiku")
        self.assertIn("at least as good", r["reasons"][-1])

    def test_a_cheaper_model_that_was_rejected_more_is_not(self):
        self.assertNotIn("model_override", self.recommend(self.history(haiku_rejected=6, sonnet_rejected=1)) or {})

    def test_no_measured_runs_on_the_cheaper_model_means_no_switch(self):
        self.assertIsNone(self.recommend(runs(60, model="claude-sonnet-5-5", action="Approved", rounds=1)))

    def test_too_little_human_review_blocks_a_model_switch(self):
        history = runs(40, model="claude-haiku-5-5", rounds=1) + runs(40, model="claude-sonnet-5-5", rounds=1)  # nobody reviewed anything
        self.assertIsNone(self.recommend(history))

    def test_a_strategic_request_is_never_downgraded_whatever_the_numbers(self):
        history = [{**r, "executionMeta": {**r["executionMeta"], "chief_of_staff": {**r["executionMeta"]["chief_of_staff"], "plan": {"query_type": "strategic"}}}} for r in self.history()]
        self.assertIsNone(self.recommend(history, qt="strategic"))

    def test_the_learning_cycle_itself_can_adopt_a_measured_cheaper_model(self):
        sonnet_mostly = (runs(50, qt="analytical", cap=4, rounds=1, model="claude-sonnet-5-5", action="Approved")
                         + runs(35, qt="analytical", cap=4, rounds=1, model="claude-haiku-5-5", action="Approved"))
        h = Harness(history=sonnet_mostly)
        self.addCleanup(h.close)
        with on():
            summary = h.engine.learn(now=NOW)
        self.assertEqual(summary["adopted"], ["analytical"])
        learned = h.engine.learned_for("analytical", now=NOW)
        self.assertEqual(learned["model_override"], "haiku")
        self.assertEqual(oe.tighten({"max_tool_rounds": 4, "model_override": "sonnet"}, learned)[0]["model_override"], "haiku")
        self.assertEqual(learned["max_tool_rounds"], 3)  # the same cycle also lowered the cap 4 -> 3
        self.assertEqual(oe.tighten({"max_tool_rounds": 4, "model_override": "haiku"}, learned)[1], ["max_tool_rounds 4 -> 3"])  # a plan already on haiku only gets the cap

    def test_only_a_cheaper_tier_is_ever_proposed_and_haiku_cannot_go_lower(self):
        self.assertIsNone(self.recommend(self.history(), current={"max_tool_rounds": 1, "model_override": "haiku"}))
        self.assertIsNone(self.recommend(self.history(), current={"max_tool_rounds": 1, "model_override": None}))


def on(mode="on"):
    return mock.patch.dict(os.environ, {oe.MODE_ENV: mode})


class TheLearningCycleTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(history=runs(100, rounds=1, action="Approved"))
        self.addCleanup(self.h.close)

    def test_a_cycle_adopts_a_lower_cap_persists_it_and_logs_why(self):
        with on():
            summary = self.h.engine.learn(now=NOW)
        self.assertEqual((summary["adopted"], summary["saved"], summary["mode"]), (["routine_code"], True, "on"))
        saved = json.loads(self.h.store.path.read_text(encoding="utf-8"))["constraints"]["routine_code"]
        self.assertEqual((saved["status"], saved["max_tool_rounds"], saved["from"]["max_tool_rounds"]), ("active", 2, 3))
        self.assertEqual(saved["evidence"]["samples"], 100)
        adopted = next(e for e in self.h.audit if e["decision"] == "adopted")
        self.assertEqual((adopted["query_type"], adopted["set"], adopted["previous"]["max_tool_rounds"]), ("routine_code", {"max_tool_rounds": 2}, 3))
        self.assertTrue(adopted["reasons"] and adopted["evidence"]["samples"] == 100)  # WHY, with the numbers
        self.assertIn("learning_cycle", self.h.decisions())

    def test_other_query_types_with_no_history_are_withheld_with_a_reason_not_adopted(self):
        with on():
            self.h.engine.learn(now=NOW)
        withheld = {e["query_type"]: e for e in self.h.audit if e["decision"] == "withheld"}
        self.assertEqual(set(withheld), {"factual", "analytical", "strategic", "chitchat", "scientific"})
        self.assertIn("only 0 runs", withheld["analytical"]["reasons"][0])

    def test_the_learned_value_is_read_back_for_the_live_path(self):
        with on():
            self.h.engine.learn(now=NOW)
            learned = self.h.engine.learned_for("routine_code", now=NOW)
        self.assertEqual((learned["max_tool_rounds"], learned["status"]), (2, "active"))
        self.assertGreater(learned["confidence_score"], 0.5)
        self.assertIsNone(self.h.engine.learned_for("analytical", now=NOW))

    def test_the_next_cycle_renews_a_safe_value_and_does_not_tighten_past_the_evidence(self):
        with on():
            self.h.engine.learn(now=NOW)
            self.h.history = runs(100, rounds=1, cap=2, action="Approved", when=NOW + timedelta(days=1))  # the runs made under the new cap of 2
            second = self.h.engine.learn(now=NOW + timedelta(days=2))
        self.assertEqual(second["adopted"], [])  # 1 round used + 1 headroom = 2: already as tight as the evidence allows
        self.assertEqual(second["renewed"], ["routine_code"])
        self.assertEqual(self.h.engine.learned_for("routine_code", now=NOW + timedelta(days=2))["max_tool_rounds"], 2)

    def test_a_learned_value_expires_when_the_job_stops_renewing_it(self):
        with on():
            self.h.engine.learn(now=NOW)
            self.assertIsNotNone(self.h.engine.learned_for("routine_code", now=NOW + timedelta(days=oe.PARAMS_MAX_AGE_DAYS - 1)))
            self.assertIsNone(self.h.engine.learned_for("routine_code", now=NOW + timedelta(days=oe.PARAMS_MAX_AGE_DAYS + 1)))

    def test_nothing_is_adopted_from_too_little_or_unsafe_history(self):
        for history in (runs(10, rounds=1), runs(80, rounds=1) + [row(rounds=3, hit=True)], runs(80, rounds=1, status="failed")):
            h = Harness(history=history)
            self.addCleanup(h.close)
            with on():
                self.assertEqual(h.engine.learn(now=NOW)["adopted"], [])


class ABadLearnedValueIsRevertedAndTheModesAreRespectedTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(history=runs(100, rounds=1, action="Approved"))
        self.addCleanup(self.h.close)
        with on():
            self.h.engine.learn(now=NOW)  # adopts routine_code: 3 -> 2
        self.later = NOW + timedelta(days=1)

    def cycle(self, extra):
        self.h.history = extra + self.h.history
        with on():
            return self.h.engine.learn(now=NOW + timedelta(days=2))

    def test_hitting_the_new_cap_after_adoption_reverts_it_and_says_why(self):
        summary = self.cycle(runs(15, rounds=2, cap=2, hit=True, when=self.later) + runs(10, rounds=1, cap=2, when=self.later))
        self.assertEqual(summary["reverted"], ["routine_code"])
        with on():
            self.assertIsNone(self.h.engine.learned_for("routine_code", now=NOW + timedelta(days=2)))  # no longer in force
        reverted = next(e for e in self.h.audit if e["decision"] == "reverted")
        self.assertIn("hit the new round cap", reverted["reason"])
        self.assertEqual(reverted["undone"]["max_tool_rounds"], 2)
        self.assertEqual(json.loads(self.h.store.path.read_text(encoding="utf-8"))["constraints"]["routine_code"]["status"], "reverted")

    def test_rejections_rising_after_adoption_also_revert(self):
        summary = self.cycle(runs(15, rounds=1, cap=2, action="Rejected", when=self.later) + runs(10, rounds=1, cap=2, action="Approved", when=self.later))
        self.assertEqual(summary["reverted"], ["routine_code"])
        self.assertIn("rejections rose", next(e for e in self.h.audit if e["decision"] == "reverted")["reason"])

    def test_falling_success_after_adoption_reverts(self):
        self.assertEqual(self.cycle(runs(20, rounds=1, cap=2, status="failed", when=self.later))["reverted"], ["routine_code"])

    def test_too_few_new_runs_neither_confirm_nor_refute(self):
        self.assertEqual(self.cycle(runs(5, rounds=2, cap=2, hit=True, when=self.later))["reverted"], [])

    def test_a_reverted_value_is_not_re_adopted_blindly_it_must_earn_it_again_from_the_current_history(self):
        self.cycle(runs(15, rounds=2, cap=2, hit=True, when=self.later) + runs(10, rounds=1, cap=2, when=self.later))
        again = self.h.engine.learn(now=NOW + timedelta(days=3))  # the cap hits are now in the history, so the evidence bar is not met
        self.assertEqual(again["adopted"], [])

    def test_shadow_mode_computes_and_logs_but_saves_no_limit(self):
        h = Harness(history=runs(100, rounds=1, action="Approved"))
        self.addCleanup(h.close)
        with on("shadow"):
            summary = h.engine.learn(now=NOW)
            self.assertEqual(summary["adopted"], [])
            self.assertIsNone(h.engine.learned_for("routine_code", now=NOW))
        shadow = next(e for e in h.audit if e["decision"] == "shadow_recommendation")
        self.assertEqual(shadow["would_set"], {"max_tool_rounds": 2})

    def test_off_and_unrecognised_modes_do_nothing_but_say_so(self):
        for value in ("off", "garbage", "0", "enabled"):
            h = Harness(history=runs(100, rounds=1))
            self.addCleanup(h.close)
            with on(value):
                summary = h.engine.learn(now=NOW)
            self.assertEqual((summary["adopted"], summary["saved"], h.decisions()), ([], False, ["learning_skipped"]), value)
            self.assertFalse(h.store.path.exists())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(oe.MODE_ENV, None)
            self.assertEqual(oe.mode(), "on")  # unset means the default

    def test_a_broken_history_or_audit_sink_never_raises_out_of_a_cycle(self):
        def boom():
            raise RuntimeError("db down")
        engine = oe.OptimizationEngine(store=self.h.store, history=boom, audit=lambda e: 1 / 0)
        with on(), self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            summary = engine.learn(now=NOW)
        self.assertEqual(summary["adopted"], [])


class EpistemicWeightsTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def calibrate(self, outcomes, source="Trial report (2025)"):
        with on():
            return self.h.engine.calibrate_epistemic_weights(source, outcomes=outcomes)

    def test_a_source_whose_answers_are_often_rejected_is_discounted_slowly(self):
        r = self.calibrate(["Approved"] * 5 + ["Rejected"] * 15)
        self.assertEqual((r["old_factor"], r["new_factor"], r["changed"]), (1.0, 0.95, True))  # the target is 0.7 (floor) but one step is 0.05
        self.assertEqual((r["claims"], r["confirmed"], r["rejected"]), (20, 5, 15))
        again = self.calibrate(["Approved"] * 5 + ["Rejected"] * 15)
        self.assertEqual((again["old_factor"], again["new_factor"]), (0.95, 0.9))  # the stored factor is the next start

    def test_the_factor_is_never_above_one_and_never_below_the_floor(self):
        self.assertEqual(self.calibrate(["Approved"] * 30)["new_factor"], 1.0)  # a source is never trusted MORE than its curated base
        for _ in range(20):
            r = self.calibrate(["Rejected"] * 30)
        self.assertEqual(r["new_factor"], oe.SOURCE_FACTOR_MIN)
        self.assertEqual(self.h.engine.source_factor("Trial report (2025)"), oe.SOURCE_FACTOR_MIN)

    def test_too_few_judged_answers_change_nothing(self):
        r = self.calibrate(["Rejected"] * (oe.MIN_CLAIMS_FOR_SOURCE - 1))
        self.assertEqual((r["changed"], r["new_factor"]), (False, 1.0))
        self.assertIn("judged answers", r["reason"])

    def test_modified_counts_as_confirmed_and_pending_is_not_a_verdict(self):
        r = self.calibrate(["Modified"] * 6 + ["Approved"] * 4 + ["Pending"] * 50)
        self.assertEqual((r["claims"], r["confirmed"], r["rejected"], r["changed"]), (10, 10, 0, False))

    def test_a_recovering_source_is_restored_step_by_step(self):
        for _ in range(3):
            self.calibrate(["Rejected"] * 30)
        self.assertEqual(self.h.engine.source_factor("Trial report (2025)"), 0.85)
        self.assertEqual(self.calibrate(["Approved"] * 30)["new_factor"], 0.9)

    def test_the_decision_is_logged_with_the_evidence(self):
        self.calibrate(["Approved"] * 5 + ["Rejected"] * 15)
        entry = next(e for e in self.h.audit if e["decision"] == "source_calibrated")
        self.assertEqual((entry["source"], entry["old_factor"], entry["new_factor"], entry["claims"], entry["rejected"]), ("Trial report (2025)", 1.0, 0.95, 20, 15))

    def test_the_learning_cycle_calibrates_sources_from_the_database_hook(self):
        self.h.claims = {"Blog X": ["Rejected"] * 12 + ["Approved"] * 3, "Trial Y": ["Approved"] * 14, "Rare Z": ["Rejected"] * 2}
        with on():
            summary = self.h.engine.learn(now=NOW)
        self.assertEqual(summary["sources"], 1)
        self.assertEqual((self.h.engine.source_factor("Blog X"), self.h.engine.source_factor("Trial Y"), self.h.engine.source_factor("Rare Z")), (0.95, 1.0, 1.0))

    def test_shadow_mode_calibrates_nothing_and_bad_input_never_raises(self):
        with on("shadow"):
            self.h.engine.calibrate_epistemic_weights("Blog X", outcomes=["Rejected"] * 30)
        self.assertEqual(self.h.engine.source_factor("Blog X"), 1.0)
        for bad in (None, "", "   ", 7):
            self.assertFalse(self.h.engine.calibrate_epistemic_weights(bad, outcomes=["Rejected"] * 30)["changed"])


class TheParametersFileIsSafeTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_a_missing_or_corrupt_file_reads_as_nothing_learned(self):
        self.assertEqual(self.h.store.load()["constraints"], {})
        self.h.store.path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("app.orchestration.optimization_engine", level="WARNING"):
            self.assertEqual(self.h.store.load()["constraints"], {})
        for text in ('[1, 2]', '{"version": 99}', '{"version": 1, "constraints": "x"}'):
            self.h.store.path.write_text(text, encoding="utf-8")
            self.assertEqual(self.h.store.load()["constraints"], {}, text)
        self.assertIsNone(self.h.engine.learned_for("routine_code"))

    def test_a_save_is_atomic_and_round_trips(self):
        data = oe._empty_params()
        data["constraints"]["routine_code"] = {"status": "active", "max_tool_rounds": 2}
        self.assertTrue(self.h.store.save(data))
        self.assertEqual(self.h.store.load()["constraints"]["routine_code"]["max_tool_rounds"], 2)
        self.assertEqual([p.name for p in self.h.store.path.parent.iterdir()], ["params.json"])  # no temp file left behind

    def test_an_unwritable_location_returns_false_instead_of_raising(self):
        self.h.store.save(oe._empty_params())
        blocked = oe.ParamStore(self.h.store.path / "nested" / "x.json")  # a FILE where a folder is needed
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            self.assertFalse(blocked.save(oe._empty_params()))

    def test_the_default_path_is_under_backend_var_and_the_env_can_move_it(self):
        with mock.patch.dict(os.environ, {oe.PARAMS_PATH_ENV: ""}):
            self.assertTrue(str(oe.ParamStore().path).replace("\\", "/").endswith("backend/var/orchestration_params.json"))
        with mock.patch.dict(os.environ, {oe.PARAMS_PATH_ENV: "/tmp/elsewhere.json"}):
            self.assertEqual(oe.ParamStore().path, Path("/tmp/elsewhere.json"))

    def test_what_was_learned_survives_a_restart(self):
        with on():
            oe.OptimizationEngine(store=self.h.store, history=lambda: runs(100, rounds=1), audit=lambda e: None, claims=lambda: {}).learn(now=NOW)
            restarted = oe.OptimizationEngine(store=oe.ParamStore(self.h.store.path), history=lambda: [], audit=lambda e: None, claims=lambda: {})  # a new process, same file
            self.assertEqual(restarted.learned_for("routine_code", now=NOW)["max_tool_rounds"], 2)

    def test_the_state_folder_is_ignored_by_git_and_the_env_example_documents_the_switches(self):
        repo = BACKEND_DIR.parent
        self.assertIn("backend/var/", (repo / ".gitignore").read_text(encoding="utf-8"))
        example = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for name in (oe.MODE_ENV, oe.SCHEDULE_ENV):
            self.assertIn(name, example)


class FakeRouter:
    """The Haiku routing client (the same shape as in test_chief_of_staff): answers a scripted label. The optimizer itself makes NO model call."""

    def __init__(self, reply):
        self.calls, self.reply = [], reply
        self.messages = mock.Mock(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return mock.Mock(content=[mock.Mock(type="text", text=self.reply)])


class TheChiefOfStaffUsesWhatWasLearnedTests(unittest.TestCase):
    """orchestrate_request end to end, with a REAL engine over a temp file that has learned from 100 synthetic runs."""

    def setUp(self):
        self.h = Harness(history=runs(100, rounds=1, action="Approved"))
        self.addCleanup(self.h.close)
        with on():
            self.h.engine.learn(now=datetime.utcnow())  # learns routine_code: 3 -> 2, stamped now so it is fresh
        patcher = mock.patch.object(oe, "get_engine", lambda: self.h.engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, tier="enterprise", label="routine_code", query="Fix the typo in the README heading", mode="on"):
        with on(mode), mock.patch.object(cos, "_client", FakeRouter(label)), mock.patch.object(cos, "_decomposer_client", FakeRouter('{"simple": true}')):
            return cos.orchestrate_request(query, tier)

    def test_an_enterprise_routine_code_plan_gets_the_learned_cap_with_a_confidence_score(self):
        p = self.plan()
        self.assertEqual((p["status"], p["query_type"], p["selected_agents"]), ("ready", "routine_code", ["cto"]))
        self.assertEqual(p["constraints"]["max_tool_rounds"], 2)  # the baseline is 3
        self.assertEqual(p["optimization"]["decision"], "applied")
        self.assertEqual(p["optimization"]["changes"], ["max_tool_rounds 3 -> 2"])
        self.assertTrue(0.5 < p["confidence_score"] < 1.0)
        self.assertEqual(p["confidence_score"], self.h.engine.learned_for("routine_code")["confidence_score"])
        self.assertTrue(any("Self-optimization tightened the limits: max_tool_rounds 3 -> 2" in n for n in p["notes"]), p["notes"])
        self.assertEqual(p["constraints"]["max_output_tokens"], 800)  # everything the optimizer did not touch is exactly as before
        json.dumps(p)

    def test_the_decision_is_in_the_audit_trail_with_its_evidence(self):
        before = len(self.h.audit)
        self.plan()
        entry = next(e for e in self.h.audit[before:] if e["decision"] == "plan_applied")
        self.assertEqual((entry["query_type"], entry["tier"], entry["changes"]), ("routine_code", "enterprise", ["max_tool_rounds 3 -> 2"]))
        self.assertEqual(entry["evidence"]["samples"], 100)

    def test_consultation_is_optimized_too(self):
        self.assertEqual(self.plan(tier="consultation")["optimization"]["decision"], "applied")

    def test_pro_free_and_internal_are_never_optimized(self):
        for tier in ("pro", "free", "internal"):
            p = self.plan(tier=tier)
            self.assertEqual(p["optimization"]["decision"], "skipped", tier)
            self.assertIn("not available on the", p["optimization"]["reason"])
            self.assertEqual(p["confidence_score"], cos.BASELINE_CONFIDENCE, tier)
            self.assertNotEqual(p["constraints"]["max_tool_rounds"], 2, tier)

    def test_a_plan_with_nothing_learned_is_exactly_the_baseline_with_full_confidence(self):
        p = self.plan(label="analytical", query="Compare biofloc and RAS for tilapia")
        self.assertEqual(p["optimization"]["decision"], "withheld")
        self.assertEqual((p["constraints"], p["confidence_score"]), (cos.generate_execution_constraints("analytical", p["selected_agents"]), cos.BASELINE_CONFIDENCE))

    def test_shadow_mode_reports_what_it_would_do_and_applies_nothing(self):
        p = self.plan(mode="shadow")
        self.assertEqual((p["optimization"]["decision"], p["optimization"]["changes"]), ("shadow", ["max_tool_rounds 3 -> 2"]))
        self.assertEqual((p["constraints"]["max_tool_rounds"], p["confidence_score"]), (3, cos.BASELINE_CONFIDENCE))

    def test_off_applies_nothing(self):
        p = self.plan(mode="off")
        self.assertEqual((p["optimization"]["decision"], p["constraints"]["max_tool_rounds"]), ("skipped", 3))

    def test_a_destructive_request_keeps_the_full_budget(self):
        p = self.plan(query="Add a comment, then delete the production database tables")
        self.assertEqual(p["optimization"]["decision"], "skipped")
        self.assertNotEqual(p["constraints"]["max_tool_rounds"], 2)

    def test_an_entry_that_no_longer_meets_the_evidence_bar_is_not_applied(self):
        data = self.h.store.load()
        data["constraints"]["routine_code"]["evidence"]["samples"] = 3  # tampered, or written under looser thresholds
        self.h.store.save(data)
        p = self.plan()
        self.assertEqual((p["optimization"]["decision"], p["constraints"]["max_tool_rounds"]), ("withheld", 3))
        self.assertIn("runs", p["optimization"]["reason"])

    def test_a_tampered_file_cannot_raise_a_limit_or_buy_a_dearer_model(self):
        data = self.h.store.load()
        data["constraints"]["routine_code"].update(max_tool_rounds=50, model_override="opus")
        self.h.store.save(data)
        p = self.plan()
        self.assertEqual(p["constraints"]["max_tool_rounds"], 3)
        self.assertEqual(p["constraints"]["model_override"], "haiku")  # routine_code runs on haiku; "opus" is dearer, so it is ignored

    def test_a_broken_engine_never_breaks_a_plan(self):
        with mock.patch.object(oe, "get_engine", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            p = self.plan()
        self.assertEqual((p["status"], p["optimization"]["decision"], p["constraints"]["max_tool_rounds"], p["confidence_score"]), ("ready", "skipped", 3, cos.BASELINE_CONFIDENCE))

    def test_the_live_path_reads_no_database_and_makes_no_model_call(self):
        with mock.patch.object(oe.db, "transaction", side_effect=AssertionError("the live path must not touch the database")), mock.patch.object(oe, "fetch_history", side_effect=AssertionError):
            p = self.plan()
        self.assertEqual(p["optimization"]["decision"], "applied")

    def test_a_refused_plan_is_not_optimized(self):
        p = self.plan(tier="pro", label="strategic", query="5-year viability of a RAS farm")
        self.assertEqual((p["status"], p["optimization"]["decision"]), ("refused", "skipped"))

    def test_every_earlier_phase_key_is_still_there(self):
        p = self.plan()
        for key in ("status", "query_type", "classification_source", "user_tier", "selected_agents", "constraints", "estimated_cost_weight", "high_risk", "router", "notes",
                    "execution_mode", "decomposition", "parallel_execution", "synthesis", "final_response", "confidence_score", "optimization"):
            self.assertIn(key, p)


class TheTwentyFourHourJobTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(history=runs(100, rounds=1, action="Approved"))
        self.addCleanup(self.h.close)

    def test_the_job_runs_a_cycle_then_waits_the_interval_and_runs_again(self):
        calls = []
        real = self.h.engine.learn
        self.h.engine.learn = lambda *a, **k: calls.append(1) or real(*a, **k)
        with on():
            cycles = asyncio.run(oe.run_learning_job(self.h.engine, interval_seconds=0.01, first_delay_seconds=0, max_cycles=3))
        self.assertEqual((cycles, len(calls)), (3, 3))
        self.assertEqual(self.h.engine.learned_for("routine_code")["max_tool_rounds"], 2)

    def test_the_default_interval_is_24_hours(self):
        self.assertEqual(oe.LEARN_INTERVAL_SECONDS, 24 * 3600)

    def test_a_failing_cycle_is_logged_and_the_loop_carries_on(self):
        attempts = []

        def flaky(*a, **k):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("first cycle fails")
            return {}
        self.h.engine.learn = flaky
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            cycles = asyncio.run(oe.run_learning_job(self.h.engine, interval_seconds=0.01, first_delay_seconds=0, max_cycles=2))
        self.assertEqual((cycles, len(attempts)), (2, 2))

    def test_cancelling_stops_the_job_cleanly(self):
        async def scenario():
            task = asyncio.ensure_future(oe.run_learning_job(self.h.engine, interval_seconds=3600, first_delay_seconds=3600))
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        asyncio.run(scenario())

    def test_the_job_starts_only_when_scheduled_on_and_the_optimizer_is_not_off(self):
        async def scenario(env):
            with mock.patch.dict(os.environ, env), mock.patch.object(oe, "run_learning_job", new=mock.AsyncMock(return_value=0)):
                task = oe.start_learning_job()
                if task is not None:
                    await task
                await oe.stop_learning_job()
                return task
        for env in ({oe.SCHEDULE_ENV: "", oe.MODE_ENV: "on"}, {oe.SCHEDULE_ENV: "false"}, {oe.SCHEDULE_ENV: "on", oe.MODE_ENV: "off"}, {oe.SCHEDULE_ENV: "on", oe.MODE_ENV: "nonsense"}):
            self.assertIsNone(asyncio.run(scenario(env)), env)
        self.assertIsNotNone(asyncio.run(scenario({oe.SCHEDULE_ENV: "ON", oe.MODE_ENV: "on"})))
        self.assertIsNone(oe.start_learning_job())  # with no running loop it does nothing and does not raise

    def test_the_app_starts_and_stops_the_job_through_its_lifecycle_hooks(self):
        source = (BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8")
        self.assertIn("optimization_engine.start_learning_job()", source)
        self.assertIn("optimization_engine.stop_learning_job()", source)


class TheEngineStaysIsolatedTests(unittest.TestCase):
    def test_the_engine_calls_no_agent_and_no_model_and_changes_no_agent_file(self):
        source = (BACKEND_DIR / "app" / "orchestration" / "optimization_engine.py").read_text(encoding="utf-8")
        for name in ("anthropic", "cto_agent", "cao_agent", "coo_agent", "cmo_agent", "cso_agent", "load_answer_function", "llm_cache"):
            self.assertNotIn(name, source)
        for path in (BACKEND_DIR / "app" / "agents").glob("*_agent.py"):
            self.assertNotIn("optimization_engine", path.read_text(encoding="utf-8", errors="ignore"), path.name)

    def test_only_the_chief_of_staff_the_memory_controller_and_the_app_start_up_use_the_engine(self):
        importers = sorted(str(p.relative_to(BACKEND_DIR / "app")).replace("\\", "/") for p in (BACKEND_DIR / "app").rglob("*.py")
                           if p.name != "optimization_engine.py" and "optimization_engine" in p.read_text(encoding="utf-8", errors="ignore"))
        # memory_controller.py names the engine only for its default ParamStore (a deferred import, because the engine imports the controller): no agent file does.
        # api/founder_console.py is a READ-ONLY reader (GET /api/system/pulse reports the optimizer's mode and its stored tunings): it is not an agent and changes nothing.
        # agents/hotfix_support.py only NAMES the engine, as a path the CTO's hotfix tool must never modify (its CORE_INFRASTRUCTURE list): it does not import or call it.
        # agents/exec_retrieval.py and api/cso_outcomes.py only NAME the engine in a docstring (the record it harvests; the job that settles an uploaded outcome): neither imports or calls it.
        # rag/knowledge_retriever.py (B-088) is a READ-ONLY reader like founder_console: get_dynamic_rag_params asks the engine for the tuned RAG values (``gaussian_for``) through a deferred import, only while
        # ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on, and writes nothing. It is not an agent file (the test above still forbids every *_agent.py from naming the engine).
        self.assertEqual(importers, ["agents/exec_retrieval.py", "agents/hotfix_support.py", "api/cso_outcomes.py", "api/founder_console.py", "main.py", "orchestration/chief_of_staff.py",
                                     "orchestration/memory_controller.py", "rag/knowledge_retriever.py"])

    def test_every_threshold_only_makes_the_engine_more_reluctant_when_raised(self):
        self.assertGreaterEqual(oe.MIN_SAMPLES, 30)
        self.assertGreaterEqual(oe.MIN_SUCCESS_RATE, 0.95)
        self.assertLessEqual(oe.MAX_STEP_DOWN, 1)
        self.assertLessEqual(oe.SOURCE_FACTOR_MAX, 1.0)
        self.assertEqual(oe.OPTIMIZATION_TIERS, frozenset({"enterprise", "consultation"}))
        self.assertIn("strategic", oe.NEVER_DOWNGRADE_TYPES)


if __name__ == "__main__":
    unittest.main()
