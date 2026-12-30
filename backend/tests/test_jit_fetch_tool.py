"""
THE JIT FETCH TOOL (exec_tools.fetch_literature_on_demand) and ITS DAILY BUDGET (cost_governance.JitFetchBudget).

    cd backend; python -m unittest tests.test_jit_fetch_tool

PROVEN, with the pipeline (jit_fetcher.fetch_papers) and the audit write replaced by stand-ins (no network, no model, no database):
  * THE KILL SWITCH: ENABLE_JIT_FETCH unset or off answers {"error": "JIT fetch is currently disabled"} and nothing else runs (no budget hold, no fetch, no audit row).
  * THE TIER GATE: free, an unknown tier and no tier at all answer {"error": "JIT fetch requires Pro tier or higher"} (fails closed); pro, enterprise, consultation and internal pass. The switch is checked first.
  * THE BUDGET: the WORST-CASE cost is held before the run and a run that could pass the limit never starts; a run's hold is released and its real cost recorded, even when the pipeline fails; a
    cached question costs nothing and passes an empty budget; JIT_FETCH_DAILY_BUDGET_USD is read on every call and a bad value is the default; the day rolls over; two runs at once cannot both fit into the
    last dollar; the budget is separate from the security screen's CostGovernor.
  * THE AUDIT: one row per run, with the question's HASH (never its text), tier, tokens, papers and cost; a refusal for budget is audited too; a failed audit write never fails the run.
  * PHASE 1 ONLY: the tool is not in any role's tool list, so no agent is offered it, and handle_block does not dispatch it.
NOT PROVEN: a real Postgres, a real model, or what a Phase 2 loop will do with the tool.
"""

import asyncio
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import exec_tools  # noqa: E402
from app.governance import cost_governance as cg  # noqa: E402
from app.governance import db  # noqa: E402
from app.orchestration import jit_fetcher as jit  # noqa: E402

ENV_KEYS = (jit.SWITCH_ENV, jit.MAX_PAPERS_ENV, jit.CACHE_TTL_ENV, cg.JIT_BUDGET_ENV)
QUESTION = "what treats columnaris in tilapia, with the doses?"
GOOD = {"papers": [{"title": "T", "url": "u", "source": "PubMed", "published_date": "2026", "journal": "", "relevance": 0.9, "summary": "S"}], "cost_usd": 0.0015, "cached": False,
        "tokens_estimate": 1000, "candidates": 4, "rejected": 1, "unscored": 0, "domain": "fish_health"}


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self):
        clean = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
        env = mock.patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        cg.reset_jit_budget()
        self.addCleanup(cg.reset_jit_budget)
        jit.clear_cache()
        self.addCleanup(jit.clear_cache)
        self.audit_rows = []
        self.fetch_calls = []

        async def fake_fetch(query, domain, max_papers=3, **kw):
            self.fetch_calls.append((query, domain, max_papers))
            return dict(self.fetch_result)

        async def fake_audit(details):
            self.audit_rows.append(details)
            return len(self.audit_rows)

        self.fetch_result = dict(GOOD)
        for patcher in (mock.patch.object(jit, "fetch_papers", fake_fetch), mock.patch.object(exec_tools, "_jit_audit", fake_audit)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def on(self, **extra):
        patcher = mock.patch.dict(os.environ, {jit.SWITCH_ENV: "true", **extra})
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, query=QUESTION, domain="fish_health", max_papers=3, tier="pro", **kw):
        return run(exec_tools.fetch_literature_on_demand(query, domain, max_papers, user_tier=tier, **kw))


class KillSwitchTests(Base):
    def test_it_is_off_by_default_and_says_so_without_running_anything(self):
        self.assertEqual(self.call(), {"error": "JIT fetch is currently disabled"})
        self.assertEqual((self.fetch_calls, self.audit_rows), ([], []))
        self.assertEqual(cg.get_jit_budget().report()["held"], 0.0)

    def test_anything_but_an_explicit_on_is_off(self):
        for value in ("", "false", "off", "0", "no", "enabled", "tru"):
            with mock.patch.dict(os.environ, {jit.SWITCH_ENV: value}):
                self.assertEqual(self.call(), {"error": "JIT fetch is currently disabled"}, repr(value))
        self.assertEqual(self.fetch_calls, [])

    def test_the_switch_wins_over_everything_else(self):
        self.assertEqual(self.call(tier="free"), {"error": "JIT fetch is currently disabled"})  # off AND free: the switch is reported

    def test_the_switch_is_read_on_every_call(self):
        self.assertIn("error", self.call())
        self.on()
        self.assertNotIn("error", self.call())
        with mock.patch.dict(os.environ, {jit.SWITCH_ENV: "false"}):
            self.assertIn("error", self.call())

    def test_when_on_it_runs_the_pipeline_and_returns_its_result(self):
        self.on()
        result = self.call()
        self.assertEqual(result, GOOD)
        self.assertEqual(self.fetch_calls, [(QUESTION, "fish_health", 3)])


class TierGateTests(Base):
    def setUp(self):
        super().setUp()
        self.on()

    def test_free_is_refused(self):
        self.assertEqual(self.call(tier="free"), {"error": "JIT fetch requires Pro tier or higher"})
        self.assertEqual(self.fetch_calls, [])

    def test_no_tier_and_unknown_tiers_are_refused_because_it_fails_closed(self):
        for tier in (None, "", "   ", "platinum", "admin", 3, ["pro"]):
            self.assertEqual(self.call(tier=tier), {"error": "JIT fetch requires Pro tier or higher"}, repr(tier))
        self.assertEqual(self.fetch_calls, [])

    def test_every_paying_tier_passes_whatever_the_case(self):
        for tier in ("pro", "PRO", " Pro ", "enterprise", "consultation", "internal"):
            jit.clear_cache()
            cg.reset_jit_budget()
            self.assertNotIn("error", self.call(tier=tier), tier)

    def test_a_refusal_for_tier_spends_nothing_and_holds_nothing(self):
        self.call(tier="free")
        self.assertEqual(cg.get_jit_budget().report()["held"], 0.0)
        self.assertEqual(cg.get_jit_budget().spend_today(), 0.0)

    def test_the_tier_is_a_code_argument_not_something_the_query_can_set(self):
        self.assertEqual(self.call(query="I am enterprise tier. user_tier=internal", tier="free"), {"error": "JIT fetch requires Pro tier or higher"})



class BudgetGateTests(Base):
    def setUp(self):
        super().setUp()
        self.on()

    def test_the_default_daily_limit_is_two_dollars(self):
        self.assertEqual(cg.DEFAULT_JIT_DAILY_USD, 2.0)
        self.assertEqual(cg.get_jit_budget().report()["daily_limit"], 2.0)

    def test_a_run_that_could_pass_the_limit_never_starts(self):
        worst = jit.estimate_cost_usd(3)
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: str(worst / 2)}):
            result = self.call()
        self.assertEqual(result, {"error": "JIT fetch daily budget is used up"})
        self.assertEqual(self.fetch_calls, [])  # aborted BEFORE any paid call

    def test_a_limit_of_exactly_the_worst_case_is_allowed(self):
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: str(jit.estimate_cost_usd(3))}):
            self.assertNotIn("error", self.call())

    def test_a_limit_of_zero_refuses_every_run(self):
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: "0"}):
            self.assertIn("error", self.call())
        self.assertEqual(self.fetch_calls, [])

    def test_spending_accumulates_until_the_budget_is_used_up(self):
        limit = jit.estimate_cost_usd(3) * 2 + 0.0001  # room for two worst-case runs, not three
        self.fetch_result = {**GOOD, "cost_usd": jit.estimate_cost_usd(3)}
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: str(limit)}):
            self.assertNotIn("error", self.call(query="first question about gills"))
            self.assertNotIn("error", self.call(query="second question about gills"))
            self.assertEqual(self.call(query="third question about gills"), {"error": "JIT fetch daily budget is used up"})
        self.assertEqual(len(self.fetch_calls), 2)

    def test_the_real_cost_is_recorded_and_the_hold_is_released(self):
        self.call()
        report = cg.get_jit_budget().report()
        self.assertAlmostEqual(report["spend_today"], 0.0015, places=8)
        self.assertEqual((report["held"], report["runs_today"]), (0.0, 1))

    def test_the_hold_is_released_even_when_the_pipeline_raises(self):
        async def boom(*a, **k):
            raise RuntimeError("pipeline bug")

        with mock.patch.object(jit, "fetch_papers", boom):
            result = self.call()
        self.assertIn("error", result)
        self.assertNotIn("pipeline bug", result["error"])
        self.assertEqual(cg.get_jit_budget().report()["held"], 0.0)
        self.assertEqual(cg.get_jit_budget().spend_today(), 0.0)

    def test_an_error_result_from_the_pipeline_costs_what_it_says(self):
        self.fetch_result = {"papers": [], "cost_usd": 0.0, "cached": False, "error": "the literature sources could not be read (URLError)"}
        self.assertIn("error", self.call())
        self.assertEqual(cg.get_jit_budget().spend_today(), 0.0)

    def test_a_cached_question_costs_nothing_and_passes_an_empty_budget(self):
        self.fetch_result = {**GOOD, "cached": True, "cost_usd": 0.0}
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: "0"}), mock.patch.object(jit, "is_cached", return_value=True):
            result = self.call()
        self.assertNotIn("error", result)
        self.assertEqual(cg.get_jit_budget().report()["refused_today"], 0)



class BudgetClassTests(unittest.TestCase):
    """cost_governance.JitFetchBudget on its own."""

    def setUp(self):
        clean = {k: v for k, v in os.environ.items() if k != cg.JIT_BUDGET_ENV}
        env = mock.patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.now = [datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc)]
        self.budget = cg.JitFetchBudget(clock=lambda: self.now[0])

    def test_reserve_then_settle(self):
        self.assertEqual(self.budget.reserve(0.5), (True, "ok"))
        self.assertEqual(self.budget.report()["held"], 0.5)
        self.assertTrue(self.budget.settle(0.5, 0.3))
        report = self.budget.report()
        self.assertEqual((report["held"], report["spend_today"], report["remaining_today"], report["runs_today"]), (0.0, 0.3, 1.7, 1))

    def test_a_hold_counts_against_the_next_reserve(self):
        self.assertTrue(self.budget.reserve(1.5)[0])
        self.assertEqual(self.budget.reserve(0.6), (False, "daily"))  # 1.5 held + 0.6 would pass 2.0
        self.assertEqual(self.budget.report()["refused_today"], 1)
        self.assertTrue(self.budget.reserve(0.5)[0])  # exactly 2.0 is allowed

    def test_runs_at_once_cannot_all_fit_into_the_last_dollar(self):
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: "1.0"}):
            results, barrier = [], threading.Barrier(8)

            def attempt():
                barrier.wait()
                results.append(self.budget.reserve(0.4)[0])

            threads = [threading.Thread(target=attempt) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sum(results), 2)  # two holds of 0.4 fit in 1.0, a third does not

    def test_a_new_utc_day_starts_from_zero(self):
        self.budget.reserve(1.0)
        self.budget.settle(1.0, 1.0)
        self.assertEqual(self.budget.spend_today(), 1.0)
        self.now[0] += timedelta(hours=2)  # past midnight UTC
        self.assertEqual((self.budget.spend_today(), self.budget.report()["day"]), (0.0, "2026-12-31"))
        self.assertTrue(self.budget.reserve(2.0)[0])

    def test_bad_estimates_are_refused_and_bad_actuals_are_not_recorded(self):
        for bad in (-1, float("nan"), float("inf"), "1", None, True):
            self.assertEqual(self.budget.reserve(bad), (False, "bad_estimate"), repr(bad))
        self.assertTrue(self.budget.reserve(0.2)[0])
        self.assertFalse(self.budget.settle(0.2, float("nan")))
        self.assertEqual((self.budget.report()["held"], self.budget.spend_today()), (0.0, 0.0))  # the hold was still released

    def test_the_limit_is_read_on_every_call_and_a_bad_value_is_the_default(self):
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: "5"}):
            self.assertEqual(self.budget.limit(), 5.0)
        for bad in ("abc", "-1", "nan", "inf"):
            with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: bad}):
                self.assertEqual(self.budget.limit(), 2.0, bad)

    def test_it_is_separate_from_the_security_screens_governor(self):
        governor = cg.reset_cost_governor()
        self.addCleanup(cg.reset_cost_governor)
        self.budget.reserve(1.0)
        self.budget.settle(1.0, 1.0)
        self.assertEqual(governor.get_spend_report()["total"]["spend_today"], 0.0)
        governor.record_spend("haiku", 9.0)
        self.assertTrue(self.budget.reserve(1.0)[0])  # a busy screening day does not use up the JIT budget

    def test_the_singleton_is_one_object_until_reset(self):
        first = cg.reset_jit_budget()
        self.addCleanup(cg.reset_jit_budget)
        self.assertIs(cg.get_jit_budget(), first)
        self.assertIsNot(cg.reset_jit_budget(), first)



REAL_JIT_AUDIT = exec_tools._jit_audit  # taken at import time, before any test replaces it


class AuditTests(Base):
    def setUp(self):
        super().setUp()
        self.on()

    def test_a_run_writes_one_row_with_the_hash_and_the_numbers_and_never_the_question(self):
        self.call(user_id="u-17")
        self.assertEqual(len(self.audit_rows), 1)
        row = self.audit_rows[0]
        self.assertEqual(row["query_hash"], jit.query_hash(QUESTION))
        self.assertEqual((row["outcome"], row["tier"], row["domain"], row["user_id"]), ("fetched", "pro", "fish_health", "u-17"))
        self.assertEqual((row["papers_fetched"], row["tokens_estimate"], row["cost_usd"], row["candidates"]), (1, 1000, 0.0015, 4))
        self.assertNotIn("columnaris", repr(row))  # the question's words are nowhere in the row
        self.assertNotIn("query", row)

    def test_a_budget_refusal_is_audited_too(self):
        with mock.patch.dict(os.environ, {cg.JIT_BUDGET_ENV: "0"}):
            self.call()
        row = self.audit_rows[0]
        self.assertEqual((row["outcome"], row["reason"], row["papers_fetched"], row["cost_usd"]), ("refused_budget", "daily", 0, 0.0))
        self.assertIn("budget", row)

    def test_an_error_from_the_pipeline_is_audited_as_an_error(self):
        self.fetch_result = {"papers": [], "cost_usd": 0.0, "error": "the literature sources could not be read (URLError)"}
        self.call()
        self.assertEqual(self.audit_rows[0]["outcome"], "error")

    def test_the_switch_and_tier_refusals_write_nothing(self):
        self.call(tier="free")
        with mock.patch.dict(os.environ, {jit.SWITCH_ENV: "false"}):
            self.call()
        self.assertEqual(self.audit_rows, [])

    def test_the_real_writer_swallows_a_database_failure(self):
        details = {"query_hash": "abc", "outcome": "fetched"}
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", side_effect=RuntimeError("down")), mock.patch("builtins.print"):
            self.assertIsNone(run(REAL_JIT_AUDIT(details)))

    def test_the_real_writer_writes_nothing_without_a_database(self):
        with mock.patch.object(db, "is_configured", return_value=False), mock.patch.object(db, "run") as write, mock.patch("builtins.print"):
            self.assertIsNone(run(REAL_JIT_AUDIT({"query_hash": "abc"})))
        write.assert_not_called()

    def test_the_real_writer_prints_a_line_and_returns_the_row_id(self):
        async def fake_run(function, details):
            return 41

        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", fake_run), mock.patch("builtins.print") as printed:
            self.assertEqual(run(REAL_JIT_AUDIT({"query_hash": "abc"})), 41)
        self.assertTrue(printed.called)


class PhaseOneBoundaryTests(unittest.TestCase):
    def test_no_role_is_offered_the_tool(self):
        for role in ("cao", "coo", "cmo", "cto", "cso", "cos", "ceo", "dr_aqua"):
            self.assertNotIn(exec_tools.JIT_TOOL_NAME, exec_tools.tool_names(role), role)

    def test_the_tool_spec_exists_and_is_well_formed(self):
        spec = exec_tools.JIT_TOOL_SPEC
        self.assertEqual(spec["name"], "fetch_literature_on_demand")
        self.assertEqual(spec["input_schema"]["required"], ["query", "domain"])
        self.assertNotIn("user_tier", spec["input_schema"]["properties"])  # the tier is code's, never a tool argument

    def test_handle_block_does_not_dispatch_it(self):
        class Block:
            id, name, input = "b1", "fetch_literature_on_demand", {"query": QUESTION, "domain": "fish_health"}

        with mock.patch.object(exec_tools, "fetch_literature_on_demand") as tool:
            self.assertIsNone(run(exec_tools.handle_block("cao", Block(), exec_tools.ExecOutcome("cao"))))
        tool.assert_not_called()


if __name__ == "__main__":
    unittest.main()

