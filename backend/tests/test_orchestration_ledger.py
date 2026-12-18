"""
Tests for the orchestration cost ledger (app/orchestration/orchestration_ledger.py).

    cd backend; python -m unittest tests.test_orchestration_ledger

NO network, NO model, NO database: the ledger is pure bookkeeping. The ledger OWNS its prices (its PRICING table, dollars per million tokens), so the expected figures here are written out as
LITERALS: a change to the table is then a deliberate change to these tests too. What is proven:
  * the four ledger models are priced from the table: Qwen, Haiku and Sonnet at their own rates, Opus at the SONNET rate for now (understated; pinned so the fix is a visible change);
  * the table is read at call time, a model with no usable price is recorded at 0.0 and marked unpriced (warned about once, never raising), and a price of 0 is a price;
  * nothing is imported from cost_governance, qwen_client or tier4_classifier any more, and SONNET_PER_TOKEN_USD is ignored;
  * the cost maths, the breakdown by phase and by model (and its stable shape), a call that cannot be recorded (counted, logged, 0.0), and reset;
  * isolation: two threads, two asyncio tasks and nested runs each see only their own ledger, and many threads can write to one ledger without losing a call;
  * sync_to_governor is a no-op, and the ledger never writes to the cost governor.
NOT proven here: real spend, or that the table matches a provider's price list. Every figure is an estimate.
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import cost_governance as cg  # noqa: E402  (only to prove the ledger never writes to it)
from app.orchestration import orchestration_ledger as ol  # noqa: E402

LOGGER = "app.orchestration.orchestration_ledger"
DELTA = 1e-8  # the ledger rounds to 8 decimals
HAIKU_RATES, SONNET_RATES, QWEN_RATES = (0.10, 0.50), (2.00, 10.00), (0.05, 0.40)  # dollars per million (input, output) tokens: the PRICING table, as literals


def _cost(rates: tuple[float, float], tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * rates[0] + tokens_out * rates[1]) / 1_000_000


def haiku_expected(tokens_in: int, tokens_out: int) -> float:
    return _cost(HAIKU_RATES, tokens_in, tokens_out)


def sonnet_expected(tokens_in: int, tokens_out: int) -> float:
    return _cost(SONNET_RATES, tokens_in, tokens_out)


def qwen_expected(tokens_in: int, tokens_out: int) -> float:
    return _cost(QWEN_RATES, tokens_in, tokens_out)


opus_expected = sonnet_expected  # Opus is priced at the Sonnet rates FOR NOW (MODEL_ALIASES["opus"])


class LedgerCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ledger = ol.OrchestrationLedger()


class PricingTests(LedgerCase):
    def test_the_pricing_table_and_aliases_are_the_ones_the_owner_set(self):
        self.assertEqual(ol.PRICING, {"claude-haiku-5-5": {"input_per_million": 0.10, "output_per_million": 0.50},
                                      "claude-sonnet-5-5": {"input_per_million": 2.00, "output_per_million": 10.00},
                                      "qwen": {"input_per_million": 0.05, "output_per_million": 0.40}})
        self.assertEqual(ol.MODEL_ALIASES, {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-sonnet-5-5"})

    def test_qwen_is_priced_from_the_table(self):
        cost = self.ledger.record_call("qwen", "router", 1000, 200)
        self.assertAlmostEqual(cost, qwen_expected(1000, 200), delta=DELTA)
        self.assertAlmostEqual(self.ledger.get_total_cost(), 0.00013, delta=DELTA)

    def test_haiku_is_priced_per_token_and_no_longer_one_flat_price_per_call(self):
        small, large = self.ledger.record_call("claude-haiku", "router", 10, 5), self.ledger.record_call("claude-haiku", "router", 100_000, 50_000)
        self.assertAlmostEqual(small, haiku_expected(10, 5), delta=DELTA)
        self.assertAlmostEqual(large, haiku_expected(100_000, 50_000), delta=DELTA)
        self.assertAlmostEqual(large, 0.035, delta=DELTA)  # 100,000 in at $0.10/M plus 50,000 out at $0.50/M
        self.assertGreater(large, small)

    def test_sonnet_is_priced_per_million_tokens_with_different_input_and_output_rates(self):
        self.assertAlmostEqual(self.ledger.record_call("claude-sonnet", "decomposer", 1_000_000, 0), 2.00, delta=DELTA)
        self.assertAlmostEqual(self.ledger.record_call("claude-sonnet", "decomposer", 0, 1_000_000), 10.00, delta=DELTA)
        self.assertAlmostEqual(self.ledger.record_call("claude-sonnet", "decomposer", 1000, 500), sonnet_expected(1000, 500), delta=DELTA)
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((breakdown["unpriced_models"], breakdown["by_model"]["claude-sonnet"]["unpriced_calls"]), ([], 0))

    def test_opus_is_priced_at_the_sonnet_rates_for_now_and_stays_visible_as_opus(self):
        cost = self.ledger.record_call("claude-opus", "synthesizer", 10_000, 2_000)
        self.assertAlmostEqual(cost, sonnet_expected(10_000, 2_000), delta=DELTA)
        self.assertAlmostEqual(cost, 0.04, delta=DELTA)
        self.assertEqual(self.ledger.get_breakdown()["by_model"]["claude-opus"]["calls"], 1)  # still filed under claude-opus, not merged into Sonnet

    def test_all_four_models_in_one_run_add_up(self):
        self.ledger.record_call("qwen", "router", 500, 20)
        self.ledger.record_call("claude-haiku", "router", 300, 10)
        self.ledger.record_call("claude-sonnet", "decomposer", 800, 300)
        self.ledger.record_call("claude-opus", "synthesizer", 4000, 900)
        expected = qwen_expected(500, 20) + haiku_expected(300, 10) + sonnet_expected(800, 300) + opus_expected(4000, 900)
        self.assertAlmostEqual(self.ledger.get_total_cost(), expected, delta=DELTA)
        self.assertEqual([m for m, v in self.ledger.get_breakdown()["by_model"].items() if v["calls"]], list(ol.MODELS))

    def test_the_old_price_sources_are_gone_and_the_sonnet_env_var_is_ignored(self):
        for name in ("cost_governance", "qwen_client", "tier4_classifier", "SONNET_PRICE_ENV", "_sonnet_rate"):
            self.assertFalse(hasattr(ol, name), name)
        os.environ["SONNET_PER_TOKEN_USD"] = "999"
        self.assertAlmostEqual(self.ledger.record_call("claude-sonnet", "specialist", 1000, 500), sonnet_expected(1000, 500), delta=DELTA)
        self.assertEqual(self.ledger.get_breakdown()["unpriced_models"], [])

    def test_the_tier_names_and_loose_spelling_are_accepted_and_filed_under_the_ledger_names(self):
        for name in ("haiku", "  Claude-Haiku ", "SONNET", "opus", " QWEN "):
            self.ledger.record_call(name, "router", 1, 1)
        by_model = self.ledger.get_breakdown()["by_model"]
        self.assertEqual({m: v["calls"] for m, v in by_model.items()}, {"qwen": 1, "claude-haiku": 2, "claude-sonnet": 1, "claude-opus": 1})

    def test_the_table_is_read_at_call_time(self):
        changed = {"claude-haiku-5-5": {"input_per_million": 1.0, "output_per_million": 2.0}, "claude-sonnet-5-5": {"input_per_million": 3.0, "output_per_million": 4.0},
                   "qwen": {"input_per_million": 5.0, "output_per_million": 6.0}}
        with mock.patch.object(ol, "PRICING", changed):
            self.assertAlmostEqual(self.ledger.record_call("claude-haiku", "router", 1_000_000, 1_000_000), 3.0, delta=DELTA)
            self.assertAlmostEqual(self.ledger.record_call("claude-sonnet", "specialist", 1_000_000, 1_000_000), 7.0, delta=DELTA)
            self.assertAlmostEqual(self.ledger.record_call("claude-opus", "specialist", 1_000_000, 1_000_000), 7.0, delta=DELTA)  # opus follows its alias
            self.assertAlmostEqual(self.ledger.record_call("qwen", "router", 1_000_000, 1_000_000), 11.0, delta=DELTA)

    def test_a_model_with_no_usable_price_is_recorded_at_zero_marked_unpriced_and_warned_about_once(self):
        with mock.patch.object(ol, "PRICING", {}), self.assertLogs(LOGGER, level="WARNING") as logged:
            first = self.ledger.record_call("claude-sonnet", "decomposer", 1000, 500)
            second = self.ledger.record_call("claude-sonnet", "specialist", 2000, 800)
        self.assertEqual((first, second, self.ledger.get_total_cost()), (0.0, 0.0, 0.0))
        self.assertEqual(len(logged.records), 1)  # one warning per ledger and model, not one per call
        self.assertIn("PRICING", logged.output[0])
        breakdown = self.ledger.get_breakdown()
        sonnet = breakdown["by_model"]["claude-sonnet"]
        self.assertEqual(breakdown["unpriced_models"], ["claude-sonnet"])
        self.assertEqual((breakdown["calls"], sonnet["calls"], sonnet["unpriced_calls"]), (2, 2, 2))
        self.assertEqual((sonnet["tokens_in"], sonnet["tokens_out"]), (3000, 1300))  # the tokens are still counted

    def test_a_price_that_is_not_an_amount_makes_the_model_unpriced_and_never_raises(self):
        good = {"input_per_million": 1.0, "output_per_million": 1.0}
        for label, entry in (("text", {"input_per_million": "x", "output_per_million": 1.0}), ("negative", {"input_per_million": -1.0, "output_per_million": 1.0}),
                             ("nan", {"input_per_million": float("nan"), "output_per_million": 1.0}), ("inf", {"input_per_million": 1.0, "output_per_million": float("inf")}),
                             ("bool", {"input_per_million": True, "output_per_million": 1.0}), ("missing key", {"input_per_million": 1.0}), ("not a dict", 5), ("none", None)):
            with self.subTest(entry=label):
                with mock.patch.object(ol, "PRICING", {"claude-sonnet-5-5": entry, "claude-haiku-5-5": good, "qwen": good}), self.assertLogs(LOGGER, level="WARNING"):
                    self.assertEqual(ol.OrchestrationLedger().record_call("claude-sonnet", "specialist", 10, 10), 0.0)

    def test_a_price_of_zero_is_a_price_not_a_missing_one(self):
        free = {"input_per_million": 0.0, "output_per_million": 0.0}
        with mock.patch.object(ol, "PRICING", {"claude-sonnet-5-5": free}):
            self.assertEqual(self.ledger.record_call("claude-sonnet", "specialist", 10, 10), 0.0)
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((breakdown["unpriced_models"], breakdown["by_model"]["claude-sonnet"]["unpriced_calls"]), ([], 0))

    def test_a_call_that_cannot_be_recorded_is_counted_logged_costs_nothing_and_never_raises(self):
        bad = [("gpt-4", "router", 1, 1), ("qwen4-max", "router", 1, 1), (None, "router", 1, 1), ("qwen", "planner", 1, 1), ("qwen", None, 1, 1), ("qwen", "router", -1, 1),
               ("qwen", "router", 1.5, 1), ("qwen", "router", True, 1), ("qwen", "router", "10", 1), ("qwen", "router", 1, None)]
        with self.assertLogs(LOGGER, level="WARNING") as logged:
            for args in bad:
                self.assertEqual(self.ledger.record_call(*args), 0.0, args)
        self.assertEqual(len(logged.records), len(bad))
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((breakdown["calls"], breakdown["rejected_calls"], breakdown["total_cost_usd"]), (0, len(bad), 0.0))


class BreakdownTests(LedgerCase):
    def fill(self):
        self.ledger.record_call("qwen", "router", 400, 10)
        self.ledger.record_call("claude-haiku", "router", 400, 10)
        self.ledger.record_call("claude-sonnet", "decomposer", 1000, 400)
        self.ledger.record_call("claude-sonnet", "specialist", 2000, 900)
        self.ledger.record_call("claude-opus", "specialist", 3000, 700)
        self.ledger.record_call("claude-opus", "synthesizer", 5000, 1200)

    def test_cost_by_phase(self):
        self.fill()
        by_phase = self.ledger.get_breakdown()["by_phase"]
        self.assertAlmostEqual(by_phase["router"]["cost_usd"], qwen_expected(400, 10) + haiku_expected(400, 10), delta=DELTA)
        self.assertAlmostEqual(by_phase["decomposer"]["cost_usd"], sonnet_expected(1000, 400), delta=DELTA)
        self.assertAlmostEqual(by_phase["specialist"]["cost_usd"], sonnet_expected(2000, 900) + opus_expected(3000, 700), delta=DELTA)
        self.assertAlmostEqual(by_phase["synthesizer"]["cost_usd"], opus_expected(5000, 1200), delta=DELTA)
        self.assertEqual({p: v["calls"] for p, v in by_phase.items()}, {"router": 2, "decomposer": 1, "specialist": 2, "synthesizer": 1})
        self.assertEqual((by_phase["specialist"]["tokens_in"], by_phase["specialist"]["tokens_out"]), (5000, 1600))

    def test_cost_by_model_and_by_phase_and_model(self):
        self.fill()
        breakdown = self.ledger.get_breakdown()
        self.assertAlmostEqual(breakdown["by_model"]["claude-opus"]["cost_usd"], opus_expected(8000, 1900), delta=DELTA)
        self.assertEqual(breakdown["by_model"]["claude-opus"]["calls"], 2)
        self.assertEqual(sorted(breakdown["by_phase_model"]["router"]), ["claude-haiku", "qwen"])
        self.assertEqual(sorted(breakdown["by_phase_model"]["specialist"]), ["claude-opus", "claude-sonnet"])
        self.assertAlmostEqual(breakdown["by_phase_model"]["specialist"]["claude-opus"]["cost_usd"], opus_expected(3000, 700), delta=DELTA)

    def test_the_parts_add_up_to_the_total(self):
        self.fill()
        breakdown = self.ledger.get_breakdown()
        total = self.ledger.get_total_cost()
        self.assertEqual(breakdown["total_cost_usd"], total)
        self.assertAlmostEqual(math.fsum(v["cost_usd"] for v in breakdown["by_phase"].values()), total, delta=DELTA)
        self.assertAlmostEqual(math.fsum(v["cost_usd"] for v in breakdown["by_model"].values()), total, delta=DELTA)
        self.assertEqual((breakdown["calls"], sum(v["calls"] for v in breakdown["by_phase"].values())), (6, 6))

    def test_an_empty_ledger_has_the_full_shape_with_zeros(self):
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((list(breakdown["by_phase"]), list(breakdown["by_model"])), (list(ol.PHASES), list(ol.MODELS)))
        for row in (*breakdown["by_phase"].values(), *breakdown["by_model"].values()):
            self.assertEqual(row, {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "unpriced_calls": 0})
        self.assertEqual((breakdown["calls"], breakdown["total_cost_usd"], breakdown["by_phase_model"], breakdown["unpriced_models"], breakdown["rejected_calls"]), (0, 0.0, {}, [], 0))
        self.assertEqual(self.ledger.get_total_cost(), 0.0)
        self.assertIn("Estimates only", breakdown["pricing_note"])

    def test_the_breakdown_is_a_copy(self):
        self.fill()
        breakdown = self.ledger.get_breakdown()
        breakdown["by_phase"]["router"]["cost_usd"] = 999.0
        breakdown["by_model"].clear()
        self.assertNotEqual(self.ledger.get_breakdown()["by_phase"]["router"]["cost_usd"], 999.0)
        self.assertEqual(len(self.ledger.get_breakdown()["by_model"]), 4)

    def test_reset_clears_the_calls_the_rejections_and_the_warnings_but_keeps_the_run_id(self):
        self.ledger.record_call("qwen", "router", 100, 10)
        with mock.patch.object(ol, "PRICING", {}), self.assertLogs(LOGGER, level="WARNING"):
            self.ledger.record_call("nope", "router", 1, 1)
            self.ledger.record_call("claude-sonnet", "specialist", 1, 1)
        run_id = self.ledger.run_id
        self.ledger.reset()
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((breakdown["calls"], breakdown["total_cost_usd"], breakdown["rejected_calls"], breakdown["unpriced_models"], breakdown["by_phase_model"]), (0, 0.0, 0, [], {}))
        self.assertEqual((self.ledger.get_total_cost(), self.ledger.run_id), (0.0, run_id))
        with mock.patch.object(ol, "PRICING", {}), self.assertLogs(LOGGER, level="WARNING") as again:  # the once-per-ledger unpriced warning starts over
            self.ledger.record_call("claude-sonnet", "specialist", 1, 1)
        self.assertEqual(len(again.records), 1)

    def test_the_run_id_is_the_one_given_or_a_fresh_one(self):
        self.assertEqual(ol.OrchestrationLedger("  run-1  ").run_id, "run-1")
        self.assertEqual(len(ol.OrchestrationLedger("x" * 500).run_id), ol.MAX_RUN_ID_CHARS)
        self.assertNotEqual(ol.OrchestrationLedger().run_id, ol.OrchestrationLedger().run_id)
        self.assertTrue(ol.OrchestrationLedger("   ").run_id.strip())


class IsolationTests(LedgerCase):
    def test_two_threads_each_see_only_their_own_ledger(self):
        barrier = threading.Barrier(2)
        results: dict[str, tuple] = {}
        errors: list[BaseException] = []

        def run(tag: str, model: str, calls: int) -> None:
            try:
                with ol.run_ledger(f"run-{tag}") as ledger:
                    barrier.wait(timeout=10)  # both runs are open at the same time
                    for _ in range(calls):
                        ledger.record_call(model, "specialist", 100, 50)
                    barrier.wait(timeout=10)  # and both have finished writing before either reads
                    results[tag] = (ol.current_ledger() is ledger, ledger.get_breakdown())
            except BaseException as exc:  # noqa: BLE001 - reported by the test thread below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=("a", "qwen", 3)), threading.Thread(target=run, args=("b", "claude-opus", 5))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        (a_bound, a), (b_bound, b) = results["a"], results["b"]
        self.assertTrue(a_bound and b_bound)
        self.assertEqual((a["run_id"], a["calls"], a["by_model"]["qwen"]["calls"], a["by_model"]["claude-opus"]["calls"]), ("run-a", 3, 3, 0))
        self.assertEqual((b["run_id"], b["calls"], b["by_model"]["claude-opus"]["calls"], b["by_model"]["qwen"]["calls"]), ("run-b", 5, 5, 0))
        self.assertAlmostEqual(a["total_cost_usd"], 3 * qwen_expected(100, 50), delta=DELTA)
        self.assertAlmostEqual(b["total_cost_usd"], 5 * opus_expected(100, 50), delta=DELTA)
        self.assertIsNone(ol.current_ledger())  # nothing leaked into this thread

    def test_a_thread_started_inside_a_run_does_not_inherit_its_ledger(self):
        seen: list = []
        with ol.run_ledger() as outer:
            thread = threading.Thread(target=lambda: seen.append(ol.current_ledger()))
            thread.start()
            thread.join(timeout=10)
            self.assertIs(ol.current_ledger(), outer)
        self.assertEqual(seen, [None])

    def test_two_asyncio_tasks_each_see_only_their_own_ledger(self):
        async def job(tag: str, model: str):
            with ol.run_ledger(tag) as ledger:
                for _ in range(3):
                    ledger.record_call(model, "specialist", 10, 10)
                    await asyncio.sleep(0)  # let the other task run in between
                return ol.current_ledger() is ledger, ledger.get_breakdown()

        async def both():
            return await asyncio.gather(job("a", "qwen"), job("b", "claude-opus"))

        (a_bound, a), (b_bound, b) = asyncio.run(both())
        self.assertTrue(a_bound and b_bound)
        self.assertEqual((a["run_id"], a["by_model"]["qwen"]["calls"], a["by_model"]["claude-opus"]["calls"]), ("a", 3, 0))
        self.assertEqual((b["run_id"], b["by_model"]["claude-opus"]["calls"], b["by_model"]["qwen"]["calls"]), ("b", 3, 0))
        self.assertIsNone(ol.current_ledger())

    def test_runs_nest_and_each_exit_restores_what_was_bound_before(self):
        self.assertIsNone(ol.current_ledger())
        with ol.run_ledger("outer") as outer:
            with ol.run_ledger("inner") as inner:
                self.assertIs(ol.current_ledger(), inner)
            self.assertIs(ol.current_ledger(), outer)
        self.assertIsNone(ol.current_ledger())

    def test_a_run_that_raises_still_unbinds_its_ledger(self):
        with self.assertRaises(RuntimeError):
            with ol.run_ledger():
                raise RuntimeError("boom")
        self.assertIsNone(ol.current_ledger())

    def test_many_threads_can_write_to_one_ledger_without_losing_a_call(self):
        def worker() -> None:
            for _ in range(200):
                self.ledger.record_call("qwen", "specialist", 10, 10)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        breakdown = self.ledger.get_breakdown()
        self.assertEqual((breakdown["calls"], breakdown["by_model"]["qwen"]["tokens_in"]), (1600, 16000))
        self.assertAlmostEqual(breakdown["total_cost_usd"], 1600 * qwen_expected(10, 10), delta=DELTA)


class SyncHookTests(LedgerCase):
    def test_sync_to_governor_is_a_no_op_that_returns_none_and_never_raises(self):
        self.ledger.record_call("claude-opus", "synthesizer", 1000, 500)
        self.ledger.record_call("qwen", "router", 100, 10)
        before = self.ledger.get_breakdown()
        with mock.patch.object(cg.CostGovernor, "record_spend") as record_spend:
            for args in ((), (None,), ([],), (["claude-opus", "qwen4-max"],), (["qwen"],), (["not-a-model"],)):
                with self.subTest(args=args):
                    self.assertIsNone(self.ledger.sync_to_governor(*args))
            self.assertEqual(self.ledger.get_breakdown(), before)  # it changed nothing in the ledger either
        record_spend.assert_not_called()

    def test_the_ledger_never_writes_to_the_cost_governor(self):
        governor = cg.get_cost_governor()
        before = (governor.get_spend_report()["total"], governor.get_tier4_report()["total"])
        with mock.patch.object(cg.CostGovernor, "record_spend") as record_spend:
            for model in ol.MODELS:
                self.ledger.record_call(model, "specialist", 1000, 500)
            self.ledger.get_total_cost()
            self.ledger.get_breakdown()
        record_spend.assert_not_called()
        self.assertEqual((governor.get_spend_report()["total"], governor.get_tier4_report()["total"]), before)


if __name__ == "__main__":
    unittest.main()
