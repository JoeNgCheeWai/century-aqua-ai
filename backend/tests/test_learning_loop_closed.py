"""
THE SELF-OPTIMIZING LEARNING LOOP IS CLOSED (Item 4 of 6 of the 2026-12-23 audit, backlog B-084):

    prediction -> store -> 24 h resolve against farm data -> epistemic weight update -> a caution on the NEXT forecast from that source

    python -m unittest tests.test_learning_loop_closed   (from backend/)

The audit found the legs were each tested but the chain was not, and that it could not START from the founder's console: the console sent the CAO and COO no tier, the endpoints
treat a missing tier as "pro", and record_prediction is offered from Enterprise up. The fix: the proxy names the tier "internal" for the CAO and COO (a server-set field, as for the CSO),
and prediction_tools / the memory controller / the 24 h job accept "internal" for the PREDICTIVE leg only (memory_controller.PREDICTION_TIERS). Consolidation and rule serving do not change.

  1. THE CHAIN      through the real CAO and COO loops (a scripted model), the real controller and the real 24 h job (fake prediction store and a fake farm outcome), for each tier that may log.
  2. ONCE           the job resolves a prediction once and moves the weight once, however many cycles run.
  3. NO OUTCOME     a forecast with no farm record (or no metric) stays open and moves nothing: no data is not a miss.
  4. THE TIERS      pro, free, none and unknown get no tool, store nothing and so teach nothing; the founder's internal tier does not widen consolidation or rule serving.
  5. THE WIRING     the console proxy names "internal" for the CAO and COO and for no other executive but the CSO; the endpoints pass a named tier through unchanged.

HONEST LIMITS. These prove code wiring with fakes. They do not prove a real model chooses to call record_prediction, that production has run the job, or that a real farm outcome has
been uploaded (POST /api/cso/upload_outcome is the only writer of FarmRecord; backlog B-070 stays open until the owner uploads one). No test reaches a database, Pinecone or Anthropic.
"""

import asyncio
import os
import re
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, coo_agent, prediction_tools  # noqa: E402
from app.api import cos_gateway  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from tests.test_memory_controller import McHarness  # noqa: E402
from tests.test_memory_layers_activation import clean_env  # noqa: E402
from tests.test_prediction_tools import Scripted, block, final_answer, future, good, text_reply, tool_reply  # noqa: E402

PROXY_TS = REPO_DIR / "frontend" / "src" / "lib" / "foundry-proxy.ts"
SOURCE = "general knowledge"  # what the agent loop tags a forecast with when no library excerpt was shown (use_rag=False)
FIRST = "Ammonia in pond 3 will stay below the safe limit for two weeks"
SECOND = "Nitrite in pond 4 will stay below the safe limit for two weeks"
# What each role may forecast: the CAO reads water_quality (and others), the COO only inventory or cost (prediction_tools.check_metric_kind). ``miss`` / ``hit`` are farm values that break / keep the threshold.
KINDS = {
    "cao": {"measurable_outcome": "Ammonia < 1.0 mg/L", "metric_kind": "water_quality", "miss": 2.5, "hit": 0.4},
    "coo": {"measurable_outcome": "Feed cost < 12000 USD", "metric_kind": "cost", "miss": 15000.0, "hit": 9000.0},
}


def run(coro):
    return asyncio.run(coro)


class LoopCase(unittest.TestCase):
    """A controller over a temporary store, ON, handed to the tool in place of the process-wide one; an engine over the same controller; a fake farm that answers from ``self.h.outcomes``."""

    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        for patcher in (mock.patch.dict(os.environ, {mc.MODE_ENV: "on", oe.MODE_ENV: "on"}), mock.patch.object(prediction_tools, "_controller", return_value=self.h.controller)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.engine = oe.OptimizationEngine(store=self.h.store, history=lambda: [], audit=self.h.audit.append, claims=lambda: {}, memory=self.h.controller)

    def ask(self, role, replies, tier):
        module, getter = (cao_agent, cao_agent.get_cao_result) if role == "cao" else (coo_agent, coo_agent.get_coo_result)
        client = Scripted(replies)
        with clean_env(ORCHESTRATION_MEMORY="on", ORCHESTRATION_OPTIMIZER="on"), mock.patch.object(module, "_client", client), mock.patch("builtins.print"):
            result = run(getter("Will ammonia stay under control in pond 3?", use_rag=False, audit=False, memory=False, user_id="u1", user_tier=tier))
        return result, client

    def forecast(self, role, tier, text=FIRST, confidence=90, **over):
        """One scripted answer in which the model logs ONE forecast. Returns the tool_result block the model was handed back."""
        kind = KINDS[role]
        args = good(prediction_text=text, resolution_date=future(days=3), measurable_outcome=kind["measurable_outcome"], metric_kind=kind["metric_kind"])
        args.update(over)
        _, client = self.ask(role, [tool_reply(block(**args)), text_reply(final_answer(confidence))], tier)
        return client.calls[1]["messages"][-1]["content"][0]

    def learn(self, when):
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"}):
            return self.engine.learn(now=when)

    def due_of(self, pid):
        return mc.naive_utc(self.h.predictions.rows[pid].context["resolution_date"])


# ================================================================================================ 1. THE CHAIN
class TheWholeChainTests(LoopCase):
    def chain(self, role, tier, text_one=FIRST, text_two=SECOND):
        # (1) the model logs a forecast: stored OPEN, with the answer's stated confidence, under the caller's tier
        told = self.forecast(role, tier, text=text_one)
        self.assertFalse(told["is_error"], told)
        self.assertNotIn("learned reliability", told["content"])  # no history yet: the tool's answer is what it always was
        (pid,) = [p for p, row in self.h.predictions.rows.items() if row.status == "open" and row.context["claim"] == text_one]
        saved = self.h.predictions.rows[pid].context
        self.assertEqual((saved["status"], saved["agent_id"], saved["tier"], saved["confidence_pct"], saved["source_id"]), ("open", role, tier, 90, SOURCE))
        due = self.due_of(pid)

        # (2) before its date the job touches nothing, even with the farm record already there
        self.h.outcomes[pid] = KINDS[role]["miss"]  # the farm measured a value that breaks the threshold: the forecast did NOT hold
        early = self.learn(due - timedelta(hours=2))
        self.assertEqual((early["memory"]["due"], early["memory"]["resolved"], self.h.predictions.rows[pid].status), (0, 0, "open"))

        # (3) after its date the job resolves it against the farm data and moves the source's weight
        before = self.h.controller.source_factor(SOURCE)
        summary = self.learn(due + timedelta(days=1))
        self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"], summary["memory"]["skipped_tier"]), (1, 1, 0), summary["memory"])
        self.assertEqual(self.h.predictions.rows[pid].status, "resolved_incorrect")
        weight = self.h.controller.source_factor(SOURCE)
        self.assertLess(weight, before)

        # (4) the next forecast from that source carries the caution, in the tool result the model reads
        told = self.forecast(role, tier, text=text_two)
        self.assertFalse(told["is_error"], told)
        self.assertIn("learned reliability factor", told["content"])
        self.assertIn(f"{weight:.2f}", told["content"])
        self.assertIn(SOURCE, told["content"])

        # (5) a later cycle neither resolves nor re-weights the first one: it is finished, so only the SECOND forecast (same date, no farm record yet) is listed, and it waits for data
        again = self.learn(due + timedelta(days=1, hours=1))
        self.assertEqual((again["memory"]["due"], again["memory"]["waiting_for_data"], again["memory"]["resolved"], again["memory"]["weights_updated"]), (1, 1, 0, 0))
        self.assertEqual(self.h.controller.source_factor(SOURCE), weight)

    def test_the_cao_on_enterprise_closes_the_loop(self):
        self.chain("cao", "enterprise")

    def test_the_coo_on_consultation_closes_the_loop(self):
        self.chain("coo", "consultation")

    def test_the_founders_console_cao_closes_the_loop_on_the_internal_tier(self):
        self.chain("cao", "internal")

    def test_the_founders_console_coo_closes_the_loop_on_the_internal_tier(self):
        self.chain("coo", "internal", text_one="Feed cost this month will stay under the agreed budget", text_two="Feed cost next month will also stay under the agreed budget")

    def test_a_weight_learned_from_one_executive_cautions_the_other_because_the_source_is_shared(self):
        self.forecast("cao", "internal")
        (pid,) = self.h.predictions.rows
        self.h.outcomes[pid] = KINDS["cao"]["miss"]
        self.learn(self.due_of(pid) + timedelta(days=1))
        told = self.forecast("coo", "internal", text="Feed cost this month will stay under the agreed budget")  # the COO's first forecast, from the same source
        self.assertIn("learned reliability factor", told["content"])


# ================================================================================================ 2. ONCE
class OnlyOnceTests(LoopCase):
    def test_a_hit_resolves_correct_and_is_never_applied_twice_however_many_cycles_run(self):
        self.forecast("cao", "internal")
        (pid,) = self.h.predictions.rows
        self.h.outcomes[pid] = KINDS["cao"]["hit"]  # ammonia < 1.0 held
        due = self.due_of(pid)
        first = self.learn(due + timedelta(hours=3))
        self.assertEqual(first["memory"]["resolved"], 1)
        self.assertEqual(self.h.predictions.rows[pid].status, "resolved_correct")
        for day in range(2, 6):
            later = self.learn(due + timedelta(days=day))
            self.assertEqual((later["memory"]["due"], later["memory"]["resolved"], later["memory"]["weights_updated"]), (0, 0, 0), day)  # finished: not even listed again
        self.assertEqual(self.h.controller.source_factor(SOURCE), 1.0)  # a hit on a clean source changes nothing
        self.assertNotIn("learned reliability", self.forecast("cao", "internal", text=SECOND)["content"])  # and no caution is added for it

    def test_a_miss_moves_the_weight_exactly_once_across_repeated_cycles(self):
        self.forecast("coo", "enterprise")
        (pid,) = self.h.predictions.rows
        self.h.outcomes[pid] = KINDS["coo"]["miss"]
        due = self.due_of(pid)
        self.learn(due + timedelta(days=1))
        weight = self.h.controller.source_factor(SOURCE)
        for day in range(2, 6):
            self.assertEqual(self.learn(due + timedelta(days=day))["memory"]["due"], 0, day)
        self.assertEqual(self.h.controller.source_factor(SOURCE), weight)
        self.assertEqual(self.h.decisions().count("epistemic_weight_updated"), 1)


# ================================================================================================ 3. NO OUTCOME
class NoOutcomeTests(LoopCase):
    def test_with_no_farm_record_yet_the_forecast_stays_open_and_moves_nothing(self):
        self.forecast("cao", "internal")
        (pid,) = self.h.predictions.rows
        due = self.due_of(pid)
        summary = self.learn(due + timedelta(days=1))
        self.assertEqual((summary["memory"]["waiting_for_data"], summary["memory"]["resolved"], summary["memory"]["weights_updated"]), (1, 0, 0))
        self.assertEqual((self.h.predictions.rows[pid].status, self.h.controller.source_factor(SOURCE)), ("open", 1.0))
        self.h.outcomes[pid] = KINDS["cao"]["miss"]  # the record arrives later: the next cycle then resolves it
        later = self.learn(due + timedelta(days=2))
        self.assertEqual((later["memory"]["resolved"], later["memory"]["weights_updated"]), (1, 1))

    def test_a_forecast_logged_without_a_metric_kind_is_not_linked_to_any_farm_record(self):
        told = self.forecast("cao", "internal", metric_kind=None)
        self.assertIn("a person must supply the result", told["content"])  # the model is told the truth
        (pid,) = self.h.predictions.rows
        self.assertIsNone(self.h.predictions.rows[pid].context["metric"])  # so the real fetch_farm_outcome returns None for it
        self.assertIsNone(mc.fetch_farm_outcome(self.h.predictions.rows[pid].context))
        self.assertEqual(self.h.predictions.rows[pid].status, "open")  # it expires after EXPIRE_AFTER_DAYS, moving no weight (no data is not a miss)


# ================================================================================================ 4. THE TIERS
class TierTests(LoopCase):
    def test_pro_free_none_and_unknown_tiers_log_nothing_so_they_teach_nothing(self):
        for role in ("cao", "coo"):
            for tier in ("pro", "free", None, "platinum", ""):
                _, client = self.ask(role, [text_reply(final_answer())], tier)
                self.assertNotIn("record_prediction", [t["name"] for t in client.calls[0].get("tools", [])], (role, tier))
        self.assertEqual(self.h.predictions.rows, {})

    def test_the_internal_tier_is_for_the_predictive_leg_only(self):
        self.assertEqual(mc.FULL_MEMORY_TIERS, frozenset({"enterprise", "consultation"}))
        self.assertEqual(mc.PREDICTION_TIERS, mc.FULL_MEMORY_TIERS | {"internal"})
        self.assertFalse(mc.tier_allowed("internal"))  # consolidation and rule serving are unchanged
        self.assertEqual(self.h.controller.rules_for("internal"), [])
        self.assertIn("enterprise and consultation", self.h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="internal"))

    def test_the_job_skips_a_stored_forecast_whose_tier_may_not_calibrate(self):
        self.forecast("cao", "enterprise")
        (pid,) = self.h.predictions.rows
        self.h.predictions.rows[pid].context["tier"] = "pro"  # a tampered or legacy entry
        self.h.outcomes[pid] = KINDS["cao"]["miss"]
        summary = self.learn(self.due_of(pid) + timedelta(days=1))
        self.assertEqual((summary["memory"]["skipped_tier"], summary["memory"]["resolved"]), (1, 0))
        self.assertEqual(self.h.controller.source_factor(SOURCE), 1.0)

    def test_with_the_orchestration_memory_off_nothing_is_offered_stored_or_learned(self):
        client = Scripted([text_reply(final_answer())])
        with clean_env(ORCHESTRATION_MEMORY="off"), mock.patch.object(cao_agent, "_client", client), mock.patch("builtins.print"):
            run(cao_agent.get_cao_result("Will ammonia stay under control in pond 3?", use_rag=False, audit=False, memory=False, user_id="u1", user_tier="internal"))
        self.assertNotIn("record_prediction", [t["name"] for t in client.calls[0].get("tools", [])])
        self.assertEqual(self.h.predictions.rows, {})


# ================================================================================================ 5. THE WIRING
class ProxyWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = PROXY_TS.read_text(encoding="utf-8")

    def line_of(self, agent):
        matches = [line for line in self.source.splitlines() if re.match(rf"\s*{agent}:\s*\{{ path:", line)]
        self.assertEqual(len(matches), 1, agent)
        return matches[0]

    def test_the_console_names_the_internal_tier_for_the_cao_coo_and_cso_only(self):
        for agent in ("cao", "coo", "cso"):
            self.assertIn('fixedFields: { user_tier: "internal" }', self.line_of(agent), agent)
        for agent in ("cto", "cmo", "cos", "dr_aqua"):
            self.assertNotIn("user_tier", self.line_of(agent), agent)

    def test_the_endpoints_pass_a_named_tier_to_the_agent_and_still_default_to_pro(self):
        self.assertEqual(cos_gateway.effective_tier("internal"), "internal")
        self.assertEqual(cos_gateway.effective_tier(None), "pro")
        self.assertEqual(cos_gateway.effective_tier("platinum"), "free")
        for name in ("cao", "coo"):
            text = (BACKEND_DIR / "app" / "api" / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn("user_tier=prepared.tier", text, name)


if __name__ == "__main__":
    unittest.main()
