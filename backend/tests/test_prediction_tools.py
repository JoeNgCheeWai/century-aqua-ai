"""
The PREDICTIVE MEMORY INPUT LAYER: app/agents/prediction_tools.py (the CAO's and COO's record_prediction tool) and its wiring.

    cd backend; python -m unittest tests.test_prediction_tools

Groups:
  1. VALIDATION (pure): what counts as a measurable outcome and a real future date. Vague outcomes and impossible dates are refused.
  2. STORAGE: a prediction really lands in the parameters file with a unique id, status "open", its resolution date, its measurable outcome and its tags.
  3. TIER AND ROLE GATING: only Enterprise and Consultation, only the CAO and COO, and the model cannot change either.
  4. EPISTEMIC TAGS: sources come from what the answer used, the confidence from the finished answer, never from the model.
  5. THE CONTROLLER: threshold predictions resolve against a measured number, and a miss moves the source's weight.
  6. THE AGENTS: a scripted model through get_cao_result / get_coo_result: who is offered the tool, who gets the prompt rule, what is stored.

No database, no network and no model: the controller runs over a temporary parameters file (McHarness) and the model is a scripted stand-in.
HONEST LIMIT: whether a real model obeys the "you MUST log it" rule cannot be shown here; a prompt is an instruction, not a gate. These tests prove what CODE does with
whatever the model sends: the gates, the storage, the tags.
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, coo_agent, exec_tools, memory_tools  # noqa: E402
from app.agents import prediction_tools as pt  # noqa: E402
from app.agents.llm_cache import text_of  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from app.shared.utils import naive_utc  # noqa: E402
from app.prompts import exec_tools_prompt as prompts  # noqa: E402
from tests.test_memory_controller import McHarness, mem_mode  # noqa: E402

CLAIM = "Ammonia in pond 3 will stay below the safe limit for the next two weeks"
CAO_DIRECTIVE = "When making a forecast about future biological events (e.g., disease outbreaks, growth rates), you MUST use the record_prediction tool to formally log it with a resolution date."
COO_DIRECTIVE = "When forecasting operational metrics (e.g., CAPEX, OPEX, harvest timelines), you MUST use the record_prediction tool to formally log it."


def run(coro):
    return asyncio.run(coro)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def future(days=14):
    return (utcnow() + timedelta(days=days)).date().isoformat()


def good(**over):
    args = {"prediction_text": CLAIM, "resolution_date": future(), "measurable_outcome": "Ammonia < 1.0 mg/L", "metric_kind": "water_quality", "site": "pond 3"}
    args.update(over)
    return args


def block(**args):
    return SimpleNamespace(type="tool_use", id="tu_pred", name="record_prediction", input=args)


class PredictionCase(unittest.TestCase):
    """A controller over a temporary parameters file, switched ON, handed to the tool in place of the process-wide one."""

    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        for patcher in (mem_mode(), mock.patch.object(pt, "_controller", return_value=self.h.controller)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stored(self):
        """{prediction_id: entry} from the fake Postgres prediction store (predictions moved out of the JSON file on Dec 11, 2026)."""
        return {pid: row.context for pid, row in self.h.predictions.rows.items()}

    def outcome(self, role="cao", tier="enterprise", sources=("Doc A (2024)", "Doc B")):
        return exec_tools.ExecOutcome(role, user_tier=tier, user_id="u1", rag_sources=list(sources))

    def call(self, role="cao", tier="enterprise", outcome=None, **over):
        outcome = outcome or self.outcome(role, tier)
        text, ok = run(pt.handle(role, good(**over), outcome))
        return text, ok, outcome



# ================================================================================================ 1. VALIDATION (pure)
class OutcomeTests(unittest.TestCase):
    def test_a_threshold_is_a_metric_an_operator_a_number_and_a_unit(self):
        got = pt.parse_outcome("Ammonia < 1.0 mg/L")
        self.assertEqual((got["kind"], got["parameter"], got["operator"], got["value"], got["unit"], got["tolerance"]), ("threshold", "ammonia", "<", 1.0, "mg/L", None))
        for text, op, value in (("Dissolved oxygen >= 5 mg/L", ">=", 5.0), ("Survival rate > 85%", ">", 85.0), ("Feed cost <= 12,000 USD", "<=", 12000.0), ("Mortality \u2264 3 %", "<=", 3.0)):
            got = pt.parse_outcome(text)
            self.assertEqual((got["operator"], got["value"]), (op, value), text)

    def test_a_currency_symbol_becomes_the_unit(self):
        got = pt.parse_outcome("Monthly OPEX < $45000")
        self.assertEqual((got["value"], got["unit"], got["parameter"]), (45000.0, "USD", "monthly_opex"))

    def test_a_target_needs_a_tolerance_greater_than_zero(self):
        got = pt.parse_outcome("Harvest weight = 450 g", 25)
        self.assertEqual((got["kind"], got["value"], got["tolerance"]), ("target", 450.0, 25.0))
        for bad in (None, 0, -5, "25", True, float("nan"), float("inf")):
            with self.assertRaises(pt.PredictionRejected, msg=repr(bad)):
                pt.parse_outcome("Harvest weight = 450 g", bad)

    def test_a_tolerance_wider_than_the_target_is_refused_because_anything_would_pass(self):
        with self.assertRaises(pt.PredictionRejected):
            pt.parse_outcome("Harvest weight = 450 g", 500)

    def test_vague_outcomes_are_refused(self):
        for text in ("It will improve", "Performance will be good", "performance > good", "results < 5", "Overall performance > 80", "the situation = 3", "Ammonia",
                     "Ammonia is low", "< 1.0 mg/L", "Ammonia <", "Ammonia < one", "", "   ", None, 7, ["Ammonia < 1"], {"a": 1}):
            with self.assertRaises(pt.PredictionRejected, msg=repr(text)):
                pt.parse_outcome(text, 1)

    def test_an_absurd_number_is_refused(self):
        for text in ("Ammonia < 99999999999999999 mg/L", "Feed cost < 99999999999999999 USD"):
            with self.assertRaises(pt.PredictionRejected, msg=text):
                pt.parse_outcome(text)

    def test_a_tolerance_on_a_threshold_is_noted_and_ignored(self):
        got = pt.parse_outcome("Ammonia < 1.0 mg/L", 0.5)
        self.assertEqual((got["tolerance"], got["ignored_tolerance"]), (None, True))

    def test_a_secret_pasted_into_the_outcome_is_never_echoed(self):
        secret = "sk-ant-" + "Z" * 30
        try:
            got = pt.parse_outcome(f"Token {secret} < 5")
        except pt.PredictionRejected as exc:
            self.assertNotIn(secret, str(exc))
        else:
            self.assertNotIn(secret, got["text"])


class ClaimTests(unittest.TestCase):
    def test_a_real_forecast_sentence_passes_unchanged_apart_from_spacing(self):
        self.assertEqual(pt.check_claim("  Ammonia  in pond 3 will stay\nbelow the limit "), "Ammonia in pond 3 will stay below the limit")

    def test_a_fragment_an_empty_value_or_an_essay_is_refused(self):
        for bad in ("", "  ", None, 5, "Ammonia low", "x" * 12, "word " * 60):
            with self.assertRaises(pt.PredictionRejected, msg=repr(bad)[:30]):
                pt.check_claim(bad)

    def test_a_secret_is_masked(self):
        secret = "sk-ant-" + "Z" * 30
        self.assertNotIn(secret, pt.check_claim(f"The key {secret} will stay valid for two weeks"))


class DateTests(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 12, 0, 0)

    def test_a_date_only_means_the_end_of_that_day(self):
        self.assertEqual(pt.parse_date("2026-12-22", self.NOW), datetime(2026, 12, 22, 23, 59, 59))

    def test_a_full_iso_time_is_taken_as_given_and_converted_to_utc(self):
        self.assertEqual(pt.parse_date("2026-12-22T10:00:00", self.NOW), datetime(2026, 12, 22, 10, 0, 0))
        self.assertEqual(pt.parse_date("2026-12-22T10:00:00+02:00", self.NOW), datetime(2026, 12, 22, 8, 0, 0))
        self.assertEqual(pt.parse_date("2026-12-22T10:00:00Z", self.NOW), datetime(2026, 12, 22, 10, 0, 0))

    def test_a_past_or_nearly_now_date_is_refused(self):
        for bad in ("2026-12-07", "2020-01-01", "2026-12-08T12:30:00", "2026-12-08T12:00:00", "2026-12-08T11:00:00"):
            with self.assertRaises(pt.PredictionRejected, msg=bad):
                pt.parse_date(bad, self.NOW)
        self.assertEqual(pt.parse_date("2026-12-08T13:00:01", self.NOW), datetime(2026, 12, 8, 13, 0, 1))  # an hour and a second ahead is fine

    def test_today_is_accepted_as_a_date_because_it_means_the_end_of_today(self):
        self.assertEqual(pt.parse_date("2026-12-08", self.NOW), datetime(2026, 12, 8, 23, 59, 59))

    def test_an_impossible_or_far_off_date_is_refused(self):
        for bad in ("2026-02-30", "2026-13-01", "2026-00-10", "9999-01-01", "2099-01-01", "next week", "tomorrow", "12/25/2026", "", "   ", None, 20261222, ["2026-12-22"]):
            with self.assertRaises(pt.PredictionRejected, msg=repr(bad)):
                pt.parse_date(bad, self.NOW)

    def test_the_horizon_is_the_controllers(self):
        edge = self.NOW + timedelta(days=mc.MAX_RESOLUTION_DAYS)
        self.assertEqual(pt.parse_date(edge.isoformat(), self.NOW), edge)  # no tier given: the short horizon, as before
        with self.assertRaises(pt.PredictionRejected):
            pt.parse_date((edge + timedelta(seconds=1)).isoformat(), self.NOW)

    def test_the_horizon_follows_the_callers_tier_ten_years_for_consultation_and_internal(self):
        long_edge = self.NOW + timedelta(days=mc.MAX_RESOLUTION_DAYS_LONG)
        for tier in ("consultation", "internal"):
            self.assertEqual(pt.parse_date(long_edge.isoformat(), self.NOW, tier), long_edge, tier)
            with self.assertRaises(pt.PredictionRejected, msg=tier) as caught:
                pt.parse_date((long_edge + timedelta(seconds=1)).isoformat(), self.NOW, tier)
            self.assertIn("3650 days", str(caught.exception))
        for tier in ("enterprise", "pro", None):
            with self.assertRaises(pt.PredictionRejected, msg=str(tier)):
                pt.parse_date((self.NOW + timedelta(days=731)).isoformat(), self.NOW, tier)


class MetricKindTests(unittest.TestCase):
    def test_a_kind_the_role_may_read_is_accepted_and_none_means_a_person_supplies_it(self):
        self.assertEqual(pt.check_metric_kind("cao", " Water_Quality "), "water_quality")
        self.assertEqual(pt.check_metric_kind("coo", "cost"), "cost")
        for none in (None, "", "  "):
            self.assertIsNone(pt.check_metric_kind("cao", none))

    def test_a_kind_outside_the_roles_scope_is_refused(self):
        for role, kind in (("cao", "inventory"), ("cao", "cost"), ("coo", "water_quality"), ("coo", "mortality"), ("cao", "everything"), ("cao", 5), ("cmo", "cost"), ("", "cost")):
            with self.assertRaises(pt.PredictionRejected, msg=(role, kind)):
                pt.check_metric_kind(role, kind)

# __END__


# ================================================================================================ 2. STORAGE
class StorageTests(PredictionCase):
    def test_a_valid_threshold_prediction_is_stored_open_with_its_date_outcome_and_tags(self):
        text, ok, outcome = self.call()
        self.assertTrue(ok, text)
        self.assertIn("Prediction logged", text)
        (pid, saved), = self.stored().items()
        self.assertTrue(pid.startswith("pred-"))
        self.assertEqual(saved["id"], pid)
        self.assertEqual(saved["status"], "open")
        self.assertEqual(saved["resolution_date"][:10], future())
        self.assertEqual(saved["measurable_outcome"], "Ammonia < 1.0 mg/L")
        self.assertEqual(saved["condition"], {"operator": "<", "threshold": 1.0, "unit": "mg/L"})
        self.assertEqual((saved["predicted"], saved["tolerance"], saved["claim"], saved["agent_id"], saved["tier"], saved["user_id"]), (True, None, CLAIM, "cao", "enterprise", "u1"))
        self.assertEqual(saved["metric"], {"kind": "water_quality", "parameter": "ammonia", "site": "pond 3"})
        self.assertEqual(saved["query_id"], outcome.answer_id)
        self.assertTrue(saved["query_id"].startswith("ans-"))
        self.assertEqual(outcome.predictions, [{"id": pid, "claim": CLAIM}])

    def test_a_target_prediction_stores_the_number_and_its_tolerance(self):
        text, ok, _ = self.call(role="coo", measurable_outcome="Harvest weight = 450 g", tolerance=25, metric_kind="inventory", prediction_text="Average harvest weight will reach the target by the cycle end")
        self.assertTrue(ok, text)
        (saved,) = self.stored().values()
        self.assertEqual((saved["predicted"], saved["tolerance"], saved.get("condition"), saved["agent_id"]), (450.0, 25.0, None, "coo"))
        self.assertEqual(saved["metric"]["parameter"], "harvest_weight")

    def test_every_prediction_gets_its_own_unique_id(self):
        outcome = self.outcome()
        for n in range(3):
            _, ok, _ = self.call(outcome=outcome, prediction_text=f"Ammonia in pond {n} will stay below the safe limit for two weeks")
            self.assertTrue(ok)
        self.assertEqual(len(self.stored()), 3)
        self.assertEqual(len({p["id"] for p in self.stored().values()}), 3)

    def test_the_example_json_object_for_the_report(self):
        outcome = self.outcome(sources=("WOAH Aquatic Manual (2023)",))
        self.call(outcome=outcome)
        run(pt.finalize(outcome, 80))
        (saved,) = self.stored().values()
        print("\nSTORED PREDICTION:\n" + json.dumps(saved, indent=2, sort_keys=True))
        self.assertEqual((saved["confidence_pct"], saved["source_id"]), (80, "WOAH Aquatic Manual (2023)"))

    def test_without_a_farm_record_kind_nothing_is_linked_and_the_reply_says_a_person_resolves_it(self):
        text, ok, _ = self.call(metric_kind=None)
        self.assertTrue(ok)
        self.assertIn("a person must supply the result", text)
        (saved,) = self.stored().values()
        self.assertIsNone(saved["metric"])

    def test_the_stored_file_is_valid_json_and_keeps_the_other_sections(self):
        self.h.store.update(lambda d: d["sources"].update({"Doc A (2024)": {"factor": 0.9}}))
        self.call()
        data = json.loads(self.h.store.path.read_text(encoding="utf-8"))
        self.assertEqual(data["sources"]["Doc A (2024)"]["factor"], 0.9)
        self.assertEqual(data["predictions"], {})  # the JSON section still exists (ParamStore's fixed schema) but is never written to any more
        self.assertEqual(len(self.stored()), 1)  # the prediction itself is in Postgres (the fake store)

    def test_the_decision_is_audited_without_the_forecast_text(self):
        self.call()
        self.assertIn("prediction_recorded", self.h.decisions())
        self.assertNotIn(CLAIM, json.dumps(self.h.audit, default=str))

    def test_the_queue_of_open_predictions_is_bounded_and_says_so(self):
        with mock.patch.object(mc, "MAX_OPEN_PREDICTIONS", 1):
            self.call()
            text, ok, _ = self.call(prediction_text="Ammonia in pond 4 will stay below the safe limit for two weeks")
        self.assertFalse(ok)
        self.assertIn("NOT logged", text)
        self.assertEqual(len(self.stored()), 1)


# ================================================================================================ 2b. INVALID INPUTS ARE REJECTED, NOTHING IS STORED
class RejectionTests(PredictionCase):
    def refused(self, **over):
        text, ok, outcome = self.call(**over)
        self.assertFalse(ok, over)
        self.assertIn("NOT logged", text, over)
        self.assertEqual(self.stored(), {}, over)
        self.assertEqual(outcome.predictions, [], over)
        return text

    def test_a_date_in_the_past_is_refused(self):
        for bad in ("2020-01-01", future(-1), (utcnow() - timedelta(minutes=5)).isoformat()):
            self.assertIn("future", self.refused(resolution_date=bad))

    def test_an_impossible_date_is_refused(self):
        for bad in ("2026-02-30", "9999-12-31", "soon", "", None, 12345):
            self.refused(resolution_date=bad)

    def test_a_vague_outcome_is_refused_and_the_reply_shows_the_accepted_forms(self):
        for bad in ("It will improve", "Performance > good", "results", "", None):
            text = self.refused(measurable_outcome=bad)
            self.assertIn("Ammonia < 1.0 mg/L", text)

    def test_a_target_without_a_tolerance_is_refused(self):
        self.refused(measurable_outcome="Harvest weight = 450 g")

    def test_a_missing_or_tiny_forecast_sentence_is_refused(self):
        for bad in ("", None, "Ammonia low"):
            self.refused(prediction_text=bad)

    def test_a_farm_record_kind_the_role_cannot_read_is_refused(self):
        self.refused(role="cao", metric_kind="cost")
        self.refused(role="coo", metric_kind="water_quality", measurable_outcome="Feed cost < 100 USD")

    def test_a_missing_argument_never_raises(self):
        outcome = self.outcome()
        for args in ({}, {"prediction_text": CLAIM}, {"resolution_date": future()}, {"measurable_outcome": "Ammonia < 1 mg/L"}, {"prediction_text": None, "resolution_date": [], "measurable_outcome": {}}):
            text, ok = run(pt.handle("cao", args, outcome))
            self.assertFalse(ok, args)
            self.assertIn("NOT logged", text)
        self.assertEqual(self.stored(), {})

    def test_the_same_forecast_is_never_logged_twice_in_one_answer(self):
        outcome = self.outcome()
        self.assertTrue(self.call(outcome=outcome)[1])
        text, ok, _ = self.call(outcome=outcome, prediction_text=CLAIM.upper())
        self.assertFalse(ok)
        self.assertIn("already logged", text)
        self.assertEqual(len(self.stored()), 1)

    def test_an_answer_is_limited_to_a_few_predictions(self):
        outcome = self.outcome()
        for n in range(pt.MAX_PER_ANSWER):
            self.assertTrue(self.call(outcome=outcome, prediction_text=f"Ammonia in pond {n} will stay below the safe limit for two weeks")[1])
        text, ok, _ = self.call(outcome=outcome, prediction_text="Ammonia in pond 9 will stay below the safe limit for two weeks")
        self.assertFalse(ok)
        self.assertIn("limit reached", text)
        self.assertEqual(len(self.stored()), pt.MAX_PER_ANSWER)

    def test_a_refusal_never_echoes_a_secret_the_model_pasted(self):
        secret = "sk-ant-" + "Z" * 30
        text = self.refused(measurable_outcome=f"{secret} is fine")
        self.assertNotIn(secret, text)

# ================================================================================================ 3. TIER AND ROLE GATING
class TierGatingTests(PredictionCase):
    def test_enterprise_and_consultation_may_record_predictions(self):
        for tier in ("enterprise", "consultation", " Enterprise ", "CONSULTATION"):
            text, ok, _ = self.call(tier=tier, prediction_text=f"Ammonia in pond {abs(hash(tier)) % 99} will stay below the safe limit for two weeks")
            self.assertTrue(ok, (tier, text))

    def test_pro_and_free_get_a_standard_answer_with_no_tracking(self):
        for tier in ("pro", "free", "platinum", "", None, 3, ["enterprise"]):
            for role in ("cao", "coo"):
                text, ok, outcome = self.call(role=role, tier=tier)
                self.assertFalse(ok, (role, tier))
                self.assertIn("not available for this account", text)
                self.assertEqual(outcome.predictions, [])
        self.assertEqual(self.stored(), {})

    def test_the_founders_internal_console_may_record_predictions_for_both_roles(self):
        for role in ("cao", "coo"):
            kind = {"cao": {}, "coo": {"measurable_outcome": "Feed cost < 12000 USD", "metric_kind": "cost"}}[role]  # each role's own record kinds
            text, ok, outcome = self.call(role=role, tier="internal", prediction_text=f"Ammonia in the {role} pond will stay below the safe limit for two weeks", **kind)
            self.assertTrue(ok, (role, text))
            self.assertEqual(len(outcome.predictions), 1, role)
        self.assertEqual({row["tier"] for row in self.stored().values()}, {"internal"})

    def test_the_refusal_tells_the_model_not_to_claim_it_was_tracked(self):
        text, _, _ = self.call(tier="pro")
        self.assertIn("do NOT say it was logged", text)

    def test_only_the_cao_and_coo_may_record_predictions(self):
        for role in ("cmo", "cto", "cso", "ceo", "", None):
            text, ok, _ = self.call(role=role)
            self.assertFalse(ok, role)
        self.assertEqual(self.stored(), {})

    def test_the_tier_is_the_callers_and_the_model_cannot_change_it(self):
        outcome = self.outcome(tier="pro")
        text, ok = run(pt.handle("cao", {**good(), "tier": "enterprise", "user_tier": "consultation", "role": "coo", "user_id": "someone-else"}, outcome))
        self.assertFalse(ok)
        self.assertEqual(self.stored(), {})

    def test_the_user_id_and_query_id_a_model_supplies_are_ignored(self):
        outcome = self.outcome()
        run(pt.handle("cao", {**good(), "user_id": "someone-else", "query_id": "forged", "sources": ["Forged"], "confidence_pct": 1}, outcome))
        (saved,) = self.stored().values()
        self.assertEqual((saved["user_id"], saved["source_id"]), ("u1", "Doc A (2024)"))
        self.assertNotEqual(saved["query_id"], "forged")
        self.assertIsNone(saved["confidence_pct"])

    def test_the_memory_controller_refuses_a_low_tier_itself_as_a_second_gate(self):
        for tier in ("free", "pro", None):
            with self.assertRaises(mc.MemoryControlError, msg=str(tier)):
                self.h.controller.record_prediction("u1", CLAIM, True, utcnow() + timedelta(days=5), "Doc", tier=tier)
        self.assertEqual(self.stored(), {})

    def test_a_missing_prediction_list_means_no_tracking_never_a_crash(self):
        bare = SimpleNamespace(user_tier="enterprise", user_id="u1")
        text, ok = run(pt.handle("cao", good(), bare))
        self.assertFalse(ok)
        self.assertEqual(self.stored(), {})


class ControllerModeTests(PredictionCase):
    def test_in_shadow_mode_nothing_is_stored_and_the_model_is_told_the_truth(self):
        with mem_mode("shadow"):
            text, ok, outcome = self.call()
        self.assertFalse(ok)
        self.assertIn("NOT stored", text)
        self.assertIn("shadow mode", text)
        self.assertEqual((self.stored(), outcome.predictions), ({}, []))
        self.assertIn("shadow_prediction", self.h.decisions())

    def test_when_the_controller_is_off_the_tool_is_not_even_offered(self):
        with mem_mode("off"):
            self.assertEqual(pt.offered("cao", "enterprise"), [])
            self.assertEqual(pt.prompt_for("cao", "enterprise"), "")
            text, ok, _ = self.call()
        self.assertFalse(ok)
        self.assertEqual(self.stored(), {})

    def test_a_controller_error_is_reported_never_raised_and_never_claims_success(self):
        with mock.patch.object(self.h.controller, "record_prediction", side_effect=RuntimeError("disk on fire")):
            text, ok, outcome = self.call()
        self.assertFalse(ok)
        self.assertIn("NOT logged", text)
        self.assertNotIn("disk on fire", text)
        self.assertEqual(outcome.predictions, [])


# ================================================================================================ 4. EPISTEMIC TAGS
class EpistemicTagTests(PredictionCase):
    def test_the_sources_are_what_the_answer_used_with_the_first_one_carrying_the_weight(self):
        outcome = self.outcome(sources=("Doc A (2024)", "Doc B", "Doc A (2024)"))
        outcome.kb_sources.extend(["Doc C", "Doc B"])
        self.call(outcome=outcome)
        (saved,) = self.stored().values()
        self.assertEqual(saved["metadata"]["sources"], ["Doc A (2024)", "Doc B", "Doc C"])
        self.assertEqual(saved["source_id"], "Doc A (2024)")

    def test_the_farm_records_the_agent_actually_read_are_tagged_and_unread_ones_are_not(self):
        outcome = self.outcome()
        outcome.read_targets.update({"water_quality", "inventory", "knowledge_base"})
        self.call(outcome=outcome)
        (saved,) = self.stored().values()
        self.assertEqual(saved["metadata"]["farm_records_read"], ["water_quality"])  # the CAO read water quality; inventory is the COO's

    def test_with_no_source_at_all_the_forecast_is_filed_under_general_knowledge(self):
        self.call(outcome=self.outcome(sources=()))
        (saved,) = self.stored().values()
        self.assertEqual((saved["source_id"], saved["metadata"]["sources"]), (pt.NO_SOURCE_ID, []))

    def test_the_sources_are_bounded(self):
        self.call(outcome=self.outcome(sources=[f"Doc {n}" for n in range(30)]))
        (saved,) = self.stored().values()
        self.assertEqual(len(saved["metadata"]["sources"]), pt.MAX_SOURCES_TAGGED)

    def test_the_confidence_is_the_finished_answers_stated_one(self):
        outcome = self.outcome()
        self.call(outcome=outcome)
        (saved,) = self.stored().values()
        self.assertIsNone(saved["confidence_pct"])  # not known when the tool ran
        self.assertEqual(run(pt.finalize(outcome, 85)), 1)
        (saved,) = self.stored().values()
        self.assertEqual(saved["confidence_pct"], 85)
        self.assertTrue(saved["metadata"]["confidence_tagged"])
        self.assertIn("prediction_confidence_tagged", self.h.decisions())

    def test_no_stated_confidence_tags_nothing_and_a_number_is_never_invented(self):
        outcome = self.outcome()
        self.call(outcome=outcome)
        for bad in (None, "85", True, 85.5, [85]):
            self.assertEqual(run(pt.finalize(outcome, bad)), 0, repr(bad))
        (saved,) = self.stored().values()
        self.assertEqual((saved["confidence_pct"], saved["metadata"]["confidence_tagged"]), (None, False))

    def test_a_confidence_is_set_once_and_cannot_be_rewritten_or_applied_to_resolved_history(self):
        outcome = self.outcome()
        self.call(outcome=outcome)
        pid = outcome.predictions[0]["id"]
        self.assertTrue(self.h.controller.tag_confidence(pid, 70))
        self.assertFalse(self.h.controller.tag_confidence(pid, 10))
        self.assertEqual(self.stored()[pid]["confidence_pct"], 70)
        import dataclasses

        row = self.h.predictions.rows[pid]
        row.context.update(status="resolved", confidence_pct=None)
        self.h.predictions.rows[pid] = dataclasses.replace(row, status="resolved_correct")
        self.assertFalse(self.h.controller.tag_confidence(pid, 99))
        for bad in (-1, 101, None, True, "x", 5.5):
            self.assertFalse(self.h.controller.tag_confidence(pid, bad), repr(bad))
        self.assertFalse(self.h.controller.tag_confidence("pred-unknown", 50))
        self.assertFalse(self.h.controller.tag_confidence("shadow-pred-x", 50))

    def test_finalize_with_no_predictions_does_nothing_and_never_raises(self):
        self.assertEqual(run(pt.finalize(self.outcome(), 80)), 0)
        self.assertEqual(run(pt.finalize(None, 80)), 0)
        self.assertEqual(run(pt.finalize(SimpleNamespace(predictions=[{"id": "x"}]), 80, controller=SimpleNamespace(tag_confidence=mock.Mock(side_effect=RuntimeError)))), 0)

# ================================================================================================ 5. THE CONTROLLER: a threshold resolves against a measured number
class ThresholdResolutionTests(PredictionCase):
    def make(self, outcome_text="Ammonia < 1.0 mg/L", days=14, confidence=90, source="Blog X"):
        outcome = self.outcome(sources=(source,))
        text, ok = run(pt.handle("cao", good(measurable_outcome=outcome_text, resolution_date=future(days)), outcome))
        self.assertTrue(ok, text)
        run(pt.finalize(outcome, confidence))
        pid = outcome.predictions[0]["id"]
        return pid, naive_utc(self.stored()[pid]["resolution_date"])

    def test_the_condition_helper_reduces_a_number_to_held_or_not(self):
        lt = {"operator": "<", "threshold": 1.0}
        self.assertEqual((mc.condition_holds(lt, 0.5), mc.condition_holds(lt, 1.0), mc.condition_holds(lt, 2)), (True, False, False))
        self.assertEqual((mc.condition_holds({"operator": "<=", "threshold": 1.0}, 1.0), mc.condition_holds({"operator": ">", "threshold": 5}, 5.1)), (True, True))
        self.assertEqual(mc.condition_holds({"operator": ">=", "threshold": 5}, 4.9), False)
        for actual in (None, True, "0.5", float("nan"), [1]):
            self.assertIsNone(mc.condition_holds(lt, actual), repr(actual))
        for bad in (None, {}, {"operator": "!=", "threshold": 1}, {"operator": "<"}, {"operator": "<", "threshold": "1"}, "<1"):
            self.assertIsNone(mc.condition_holds(bad, 0.5), repr(bad))

    def test_a_threshold_that_held_scores_one_and_one_that_failed_scores_zero(self):
        pid, due = self.make()
        self.assertEqual(self.h.controller.resolve_prediction(pid, 0.4, now=due + timedelta(hours=1)), 1.0)
        pid2, due2 = self.make(source="Blog Y")
        self.assertEqual(self.h.controller.resolve_prediction(pid2, 2.3, now=due2 + timedelta(hours=1)), 0.0)
        self.assertEqual(self.stored()[pid2]["status"], "resolved")

    def test_a_threshold_is_not_resolved_before_its_date(self):
        pid, due = self.make()
        with self.assertRaises(mc.PredictionNotDue):
            self.h.controller.resolve_prediction(pid, 0.4, now=due - timedelta(seconds=1))
        self.assertEqual(self.stored()[pid]["status"], "open")

    def test_a_threshold_needs_a_measured_number_a_label_or_bool_leaves_it_open(self):
        pid, due = self.make()
        for actual in ("low", True, None):
            with self.assertRaises(mc.MemoryControlError, msg=repr(actual)):
                self.h.controller.resolve_prediction(pid, actual, now=due + timedelta(hours=1))
        self.assertEqual(self.stored()[pid]["status"], "open")

    def test_a_confident_miss_lowers_the_sources_weight_and_a_hedged_miss_lowers_it_less(self):
        for source, confidence in ((("Confident"), 95), (("Hedged"), 55)):
            pid, due = self.make(source=source, confidence=confidence)
            accuracy = self.h.controller.resolve_prediction(pid, 3.0, now=due + timedelta(hours=1))
            self.h.controller.update_epistemic_weight(source, accuracy, confidence_pct=self.stored()[pid]["confidence_pct"], prediction_id=pid)
        self.assertLess(self.h.controller.source_factor("Confident"), self.h.controller.source_factor("Hedged"))
        self.assertLess(self.h.controller.source_factor("Hedged"), 1.0)
        self.assertGreaterEqual(self.h.controller.source_factor("Confident"), mc.FACTOR_MIN)

    def test_a_forecast_that_held_does_not_lower_the_weight(self):
        pid, due = self.make(source="Good Doc")
        accuracy = self.h.controller.resolve_prediction(pid, 0.2, now=due + timedelta(hours=1))
        self.h.controller.update_epistemic_weight("Good Doc", accuracy, confidence_pct=90, prediction_id=pid)
        self.assertEqual(self.h.controller.source_factor("Good Doc"), 1.0)

    def test_the_daily_cycle_resolves_a_stored_threshold_from_farm_data_and_moves_the_weight(self):
        pid, due = self.make(source="Cycle Doc", confidence=90)
        outcomes = {pid: 2.5}  # the farm data: ammonia was 2.5 mg/L, so "Ammonia < 1.0 mg/L" did not hold
        controller = mc.MemoryController(store=self.h.store, outcome=lambda p: outcomes.get(p["id"]), audit=self.h.audit.append, episodes=lambda owner: [],
                                         predictions=self.h.predictions)  # the SAME fake prediction store, or this would reach the real database
        engine = oe.OptimizationEngine(store=self.h.store, history=lambda: [], audit=self.h.audit.append, claims=lambda: {}, memory=controller)
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"}):
            early = engine.learn(now=due - timedelta(hours=2))
            self.assertEqual((early["memory"]["due"], self.stored()[pid]["status"]), (0, "open"))  # nothing is touched before the date
            summary = engine.learn(now=due + timedelta(days=1))
        self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"]), (1, 1))
        saved = self.stored()[pid]
        self.assertEqual((saved["status"], saved["accuracy"], saved["actual"], saved["weight_applied"]), ("resolved", 0.0, 2.5, True))
        self.assertLess(controller.source_factor("Cycle Doc"), 1.0)
        self.assertGreaterEqual(controller.source_factor("Cycle Doc"), mc.FACTOR_MIN)
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"}):
            before = controller.source_factor("Cycle Doc")
            engine.learn(now=due + timedelta(days=2))
        self.assertEqual(controller.source_factor("Cycle Doc"), before)  # the same prediction never moves the weight twice

    def test_the_controller_refuses_a_bad_condition_or_a_threshold_that_predicts_false(self):
        due = utcnow() + timedelta(days=5)
        c = self.h.controller
        for bad in ({"operator": "!=", "threshold": 1}, {"operator": "<"}, {"threshold": 1}, {"operator": "<", "threshold": "x"}, "<1", 5):
            with self.assertRaises(mc.MemoryControlError, msg=repr(bad)):
                c.record_prediction("u1", CLAIM, True, due, "Doc", tier="enterprise", condition=bad)
        for predicted in (False, 0.5, "yes"):
            with self.assertRaises(mc.MemoryControlError, msg=repr(predicted)):
                c.record_prediction("u1", CLAIM, predicted, due, "Doc", tier="enterprise", condition={"operator": "<", "threshold": 1})
        self.assertEqual(self.stored(), {})

    def test_metadata_is_cleaned_bounded_and_json_safe(self):
        clean = mc._clean_metadata({"ok": 1, "flag": True, "text": "x" * 500, "list": ["a", 5, "b", ""], "nan": float("nan"), "obj": object(), "": "blank", **{f"k{n}": n for n in range(40)}})
        self.assertLessEqual(len(clean), mc.MAX_METADATA_KEYS)
        self.assertEqual((clean["ok"], clean["flag"], len(clean["text"]), clean["list"]), (1, True, mc.MAX_METADATA_TEXT, ["a", "b"]))
        self.assertNotIn("obj", clean)
        self.assertNotIn("nan", clean)
        json.dumps(clean)
        for junk in (None, 5, "x", [1]):
            self.assertEqual(mc._clean_metadata(junk), {})

# ================================================================================================ 6. THE AGENTS (scripted model, no database)
def text_reply(payload):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=payload)], stop_reason="end_turn")


def tool_reply(*blocks):
    return SimpleNamespace(content=list(blocks), stop_reason="tool_use")


class Scripted:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def final_answer(confidence=80):
    return json.dumps({"response": f"Bottom line: ammonia should stay low. Confidence: {confidence}%.\n\nRecommendation for human review: your call.",
                       "reasoning_chain": ["Step 1: the trend.", "Step 2: options.", "Step 3: best path.", "Data and sources: the records.", "Assumptions: none.", "Limitations: none."],
                       "scenarios": None, "pre_consultation_requests": {"coo_query": None, "cto_query": None}, "authorization_request": None})


class AgentTests(PredictionCase):
    def ask(self, role, replies, tier="enterprise", **over):
        module, getter = (cao_agent, cao_agent.get_cao_result) if role == "cao" else (coo_agent, coo_agent.get_coo_result)
        client = Scripted(replies)
        env = {k: v for k, v in os.environ.items() if k not in ("PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "COO_AUTO_APPROVAL")}
        with mock.patch.object(module, "_client", client), mock.patch.dict(os.environ, env, clear=True), mock.patch("builtins.print"):
            result = run(getter("Will ammonia stay under control in pond 3?", use_rag=False, audit=False, memory=False, user_id="u1", user_tier=tier, **over))
        return result, client

    def names(self, client, call=0):
        return [t["name"] for t in client.calls[call]["tools"]]

    def test_enterprise_cao_and_coo_are_offered_the_tool_after_their_existing_tools(self):
        for role in ("cao", "coo"):
            _, client = self.ask(role, [text_reply(final_answer())])
            self.assertEqual(self.names(client), [*exec_tools.tool_names(role), "record_prediction"], role)

    def test_consultation_gets_it_too(self):
        _, client = self.ask("cao", [text_reply(final_answer())], tier="consultation")
        self.assertIn("record_prediction", self.names(client))

    def test_pro_free_unknown_and_no_tier_get_exactly_the_old_tools_and_the_old_prompt(self):
        for role in ("cao", "coo"):
            for tier in ("pro", "free", "platinum", "", None):
                _, client = self.ask(role, [text_reply(final_answer())], tier=tier)
                self.assertEqual(self.names(client), exec_tools.tool_names(role), (role, tier))
                self.assertNotIn("record_prediction", text_of(client.calls[0]["system"]), (role, tier))
                self.assertNotIn("PREDICTION TRACKING", text_of(client.calls[0]["system"]), (role, tier))

    def test_the_static_tool_lists_are_unchanged_so_nothing_else_can_see_the_tool(self):
        for role in ("cao", "coo", "cmo"):
            self.assertNotIn("record_prediction", exec_tools.tool_names(role), role)
        _, client = self.ask("cao", [text_reply(final_answer())], tools=False)
        self.assertNotIn("tools", client.calls[0])  # a cross-check review has no tools, whatever the tier
        self.assertNotIn("PREDICTION TRACKING", text_of(client.calls[0]["system"]))

    def test_the_prompt_rule_is_the_ceos_wording_for_each_role_and_only_where_the_tool_is_offered(self):
        _, cao = self.ask("cao", [text_reply(final_answer())])
        _, coo = self.ask("coo", [text_reply(final_answer())])
        cao_system, coo_system = text_of(cao.calls[0]["system"]), text_of(coo.calls[0]["system"])
        self.assertIn(CAO_DIRECTIVE, cao_system)
        self.assertIn(COO_DIRECTIVE, coo_system)
        self.assertNotIn(COO_DIRECTIVE, cao_system)
        self.assertNotIn(CAO_DIRECTIVE, coo_system)
        self.assertEqual((prompts.CAO_PREDICTION_PROMPT.count(CAO_DIRECTIVE), prompts.COO_PREDICTION_PROMPT.count(COO_DIRECTIVE)), (1, 1))
        for text in (prompts.CAO_TOOLS_PROMPT, prompts.COO_TOOLS_PROMPT, cao_agent.BASE_SYSTEM_PROMPT, coo_agent.BASE_SYSTEM_PROMPT):
            self.assertNotIn("record_prediction", text)  # the permanent prompts are untouched

    def test_a_scripted_forecast_is_stored_with_the_answers_sources_and_stated_confidence(self):
        call = block(**good(), )
        result, client = self.ask("cao", [tool_reply(call), text_reply(final_answer(confidence=72))])
        (saved,) = self.stored().values()
        self.assertEqual((saved["status"], saved["agent_id"], saved["user_id"], saved["tier"], saved["confidence_pct"]), ("open", "cao", "u1", "enterprise", 72))
        self.assertEqual(saved["measurable_outcome"], "Ammonia < 1.0 mg/L")
        self.assertEqual(saved["resolution_date"][:10], future())
        self.assertTrue(saved["metadata"]["confidence_tagged"])
        sent_back = client.calls[1]["messages"][-1]["content"][0]
        self.assertFalse(sent_back["is_error"])
        self.assertIn(saved["id"], sent_back["content"])
        self.assertIn("Recommendation for human review", result.reply)

    def test_a_coo_forecast_is_stored_under_the_coo_with_its_own_record_kind(self):
        call = block(**good(measurable_outcome="Feed cost < 12000 USD", metric_kind="cost", prediction_text="Monthly feed cost will stay under budget through the harvest"))
        self.ask("coo", [tool_reply(call), text_reply(final_answer(65))])
        (saved,) = self.stored().values()
        self.assertEqual((saved["agent_id"], saved["metric"]["kind"], saved["metric"]["parameter"], saved["confidence_pct"]), ("coo", "cost", "feed_cost", 65))

    def test_a_refused_forecast_stores_nothing_and_the_model_is_told_why(self):
        call = block(**good(measurable_outcome="It will improve"))
        _, client = self.ask("cao", [tool_reply(call), text_reply(final_answer())])
        self.assertEqual(self.stored(), {})
        sent_back = client.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(sent_back["is_error"])
        self.assertIn("NOT logged", sent_back["content"])

    def test_a_model_that_calls_the_tool_on_a_pro_account_anyway_is_refused_by_the_handler(self):
        call = block(**good())
        _, client = self.ask("cao", [tool_reply(call), text_reply(final_answer())], tier="pro")
        self.assertEqual(self.stored(), {})
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])
        self.assertIn("not available", client.calls[1]["messages"][-1]["content"][0]["content"])

    def test_an_answer_with_no_stated_confidence_leaves_the_confidence_empty(self):
        call = block(**good())
        no_confidence = json.dumps({"response": "Bottom line: it should hold.\n\nRecommendation for human review: your call.", "reasoning_chain": ["Step 1: x"], "scenarios": None})
        self.ask("cao", [tool_reply(call), text_reply(no_confidence)])
        (saved,) = self.stored().values()
        self.assertEqual((saved["confidence_pct"], saved["metadata"]["confidence_tagged"]), (None, False))

    def test_the_agents_without_a_tier_argument_still_work_exactly_as_before(self):
        import inspect

        for function in (cao_agent.get_cao_result, coo_agent.get_coo_result):
            self.assertIsNone(inspect.signature(function).parameters["user_tier"].default)
        for function in (cao_agent.get_cao_answer, coo_agent.get_coo_answer):
            self.assertNotIn("user_tier", inspect.signature(function).parameters)


if __name__ == "__main__":
    unittest.main()