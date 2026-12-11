"""
backend/scripts/sustainable_fetcher.py: the COO-prioritized run plan (_build_plan), run_once's per-domain
time-slicing and crash containment using that plan, and summary_dict's JSON view.

    cd backend; python -m unittest tests.test_sustainable_fetcher

No network and no real database: _fetch_common.run_fetch_domain is replaced with a fake that records what it
was called with (including ``keywords``, the prioritizer's query override), and coo_prioritizer.plan_run is
replaced directly in most tests so the wiring is tested in isolation from the prioritizer's own scoring (that
is test_coo_prioritizer.py's job).
"""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import coo_prioritizer as prio  # noqa: E402
import sustainable_fetcher as sf  # noqa: E402
from _fetch_common import DomainRunResult  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def noop_log(message: str) -> None:
    pass


def fake_plan(**overrides):
    """A minimal, valid coo_prioritizer.plan_run()-shaped result: every domain present, non-empty queries, a time slice."""
    plan = {
        "generated_at": "2026-01-01T00:00:00+00:00", "window_days": 180, "coo_reviewed": False,
        "domain_gaps": {d.domain: 0 for d in sf.DOMAINS},
        "domains": {d.domain: {"queries": [f"{d.domain} prioritized query"], "seconds": 100.0} for d in sf.DOMAINS},
    }
    plan.update(overrides)
    return plan


def recording_fetcher(calls):
    async def fake(spec, *, limit, log, deadline, coo_prioritized, keywords):
        calls.append({"domain": spec.name, "coo_prioritized": coo_prioritized, "keywords": keywords})
        return DomainRunResult(domain=spec.name, papers_found=1, papers_ingested=1, chunks_upserted=2)
    return fake


class BuildPlanTests(unittest.TestCase):
    def test_a_valid_prioritizer_plan_is_used_and_marked_prioritized(self):
        with mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=fake_plan())):
            plan, prioritized = run(sf._build_plan(1.0, noop_log, use_coo_prioritizer=True))
        self.assertTrue(prioritized)
        for spec in sf.DOMAINS:
            self.assertEqual(plan[spec.domain]["queries"], [f"{spec.domain} prioritized query"])
            self.assertEqual(plan[spec.domain]["seconds"], 100.0)

    def test_use_coo_prioritizer_false_skips_the_prioritizer_and_uses_an_equal_plan(self):
        prioritizer = mock.AsyncMock(return_value=fake_plan())
        with mock.patch.object(prio, "plan_run", prioritizer):
            plan, prioritized = run(sf._build_plan(3.0, noop_log, use_coo_prioritizer=False))
        prioritizer.assert_not_called()
        self.assertFalse(prioritized)
        for spec in sf.DOMAINS:
            self.assertEqual(plan[spec.domain]["queries"], list(spec.keywords))
            self.assertAlmostEqual(plan[spec.domain]["seconds"], 3.0 * 3600 / len(sf.DOMAINS))

    def test_a_raising_prioritizer_falls_back_to_the_equal_plan(self):
        with mock.patch.object(prio, "plan_run", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            plan, prioritized = run(sf._build_plan(1.0, noop_log, use_coo_prioritizer=True))
        self.assertFalse(prioritized)
        for spec in sf.DOMAINS:
            self.assertEqual(plan[spec.domain]["queries"], list(spec.keywords))

    def test_a_plan_missing_a_domain_falls_back_to_the_equal_plan(self):
        incomplete = fake_plan()
        del incomplete["domains"][sf.DOMAINS[0].domain]
        with mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=incomplete)):
            plan, prioritized = run(sf._build_plan(1.0, noop_log, use_coo_prioritizer=True))
        self.assertFalse(prioritized)
        self.assertEqual(set(plan), {d.domain for d in sf.DOMAINS})

    def test_a_plan_with_an_empty_query_list_for_a_domain_falls_back_to_the_equal_plan(self):
        broken = fake_plan()
        broken["domains"][sf.DOMAINS[0].domain]["queries"] = []
        with mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=broken)):
            plan, prioritized = run(sf._build_plan(1.0, noop_log, use_coo_prioritizer=True))
        self.assertFalse(prioritized)

    def test_a_tiny_time_slice_is_floored_to_the_minimum(self):
        tiny = fake_plan()
        for info in tiny["domains"].values():
            info["seconds"] = 0.01
        with mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=tiny)):
            plan, prioritized = run(sf._build_plan(1.0, noop_log, use_coo_prioritizer=True))
        self.assertTrue(prioritized)
        for spec in sf.DOMAINS:
            self.assertEqual(plan[spec.domain]["seconds"], sf.MIN_DOMAIN_SLICE_SECONDS)


class RunOnceTests(unittest.TestCase):
    def test_the_prioritizer_is_called_and_its_queries_and_label_flow_to_every_domain(self):
        calls = []
        with mock.patch.object(sf, "run_fetch_domain", recording_fetcher(calls)), \
             mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=fake_plan())) as prioritizer:
            results = run(sf.run_once(0.01, noop_log))
        prioritizer.assert_awaited_once()
        self.assertEqual([c["domain"] for c in calls], [d.name for d in sf.DOMAINS])
        for spec, call in zip(sf.DOMAINS, calls):
            self.assertTrue(call["coo_prioritized"])
            self.assertEqual(call["keywords"], (f"{spec.domain} prioritized query",))
        self.assertEqual(len(results), len(sf.DOMAINS))

    def test_with_the_prioritizer_disabled_every_domain_gets_its_default_keywords_and_coo_prioritized_false(self):
        calls = []
        with mock.patch.object(sf, "run_fetch_domain", recording_fetcher(calls)):
            run(sf.run_once(0.01, noop_log, use_coo_prioritizer=False))
        for spec, call in zip(sf.DOMAINS, calls):
            self.assertFalse(call["coo_prioritized"])
            self.assertEqual(call["keywords"], spec.keywords)

    def test_a_prioritizer_failure_falls_back_to_default_keywords_and_coo_prioritized_false(self):
        calls = []
        with mock.patch.object(sf, "run_fetch_domain", recording_fetcher(calls)), \
             mock.patch.object(prio, "plan_run", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            run(sf.run_once(0.01, noop_log))
        for spec, call in zip(sf.DOMAINS, calls):
            self.assertFalse(call["coo_prioritized"])
            self.assertEqual(call["keywords"], spec.keywords)

    def test_an_explicit_coo_prioritized_override_wins_over_the_plans_own_outcome(self):
        calls = []
        with mock.patch.object(sf, "run_fetch_domain", recording_fetcher(calls)), \
             mock.patch.object(prio, "plan_run", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            run(sf.run_once(0.01, noop_log, coo_prioritized=True))
        self.assertTrue(all(c["coo_prioritized"] for c in calls))  # forced True even though the plan fell back

    def test_domains_with_larger_time_slices_get_a_later_deadline(self):
        # A domain whose plan gives it MORE seconds must still be allowed to run past a domain with fewer: this proves the per-domain
        # slice from the plan (not an equal split) is what becomes each call's deadline.
        plan = fake_plan()
        plan["domains"][sf.DOMAINS[0].domain]["seconds"] = 5.0
        plan["domains"][sf.DOMAINS[1].domain]["seconds"] = 5000.0
        plan["domains"][sf.DOMAINS[2].domain]["seconds"] = 5.0
        deadlines = {}

        async def fake(spec, *, limit, log, deadline, coo_prioritized, keywords):
            deadlines[spec.name] = deadline
            return DomainRunResult(domain=spec.name)

        with mock.patch.object(sf, "run_fetch_domain", fake), mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=plan)):
            run(sf.run_once(10.0, noop_log))  # a big overall budget so the per-domain seconds, not the overall deadline, dominate
        self.assertGreater(deadlines[sf.DOMAINS[1].name], deadlines[sf.DOMAINS[0].name])
        self.assertGreater(deadlines[sf.DOMAINS[1].name], deadlines[sf.DOMAINS[2].name])

    def test_a_domain_that_raises_does_not_stop_the_others(self):
        async def fake(spec, *, limit, log, deadline, coo_prioritized, keywords):
            if spec.name == sf.DOMAINS[0].name:
                raise RuntimeError("boom")
            return DomainRunResult(domain=spec.name, papers_ingested=1)

        with mock.patch.object(sf, "run_fetch_domain", fake), mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=fake_plan())):
            results = run(sf.run_once(0.01, noop_log))
        self.assertEqual(len(results), len(sf.DOMAINS))
        crashed = next(r for r in results if r.domain == sf.DOMAINS[0].name)
        self.assertTrue(any("crashed" in f for f in crashed.failures))
        others_ingested = sum(r.papers_ingested for r in results if r.domain != sf.DOMAINS[0].name)
        self.assertEqual(others_ingested, len(sf.DOMAINS) - 1)


class SummaryDictTests(unittest.TestCase):
    def test_it_is_json_ready_and_sums_totals(self):
        import json
        results = [
            DomainRunResult(domain="a", papers_found=3, papers_ingested=2, papers_duplicate=1, chunks_upserted=4),
            DomainRunResult(domain="b", papers_found=1, papers_ingested=1, papers_failed=0, chunks_upserted=2),
        ]
        summary = sf.summary_dict(results)
        json.dumps(summary)
        self.assertEqual(summary["totals"], {"papers_found": 4, "papers_ingested": 3, "papers_duplicate": 1, "papers_failed": 0, "chunks_upserted": 6})
        self.assertEqual([d["domain"] for d in summary["domains"]], ["a", "b"])

    def test_an_empty_result_list_is_zero_totals(self):
        self.assertEqual(sf.summary_dict([])["totals"], {"papers_found": 0, "papers_ingested": 0, "papers_duplicate": 0, "papers_failed": 0, "chunks_upserted": 0})


class CliTests(unittest.TestCase):
    def test_hours_must_be_positive(self):
        self.assertEqual(sf.main(["--hours", "0"]), 2)
        self.assertEqual(sf.main(["--hours", "-1"]), 2)

    def test_exit_code_reflects_paper_level_failures(self):
        import tempfile

        async def ok(spec, *, limit, log, deadline, coo_prioritized, keywords):
            return DomainRunResult(domain=spec.name, papers_ingested=1)

        async def failing(spec, *, limit, log, deadline, coo_prioritized, keywords):
            return DomainRunResult(domain=spec.name, papers_failed=1, failures=["x"])

        with tempfile.TemporaryDirectory() as tmp:
            log_path = str(Path(tmp) / "_test.log")
            with mock.patch.object(sf, "run_fetch_domain", ok), mock.patch("builtins.print"):
                self.assertEqual(sf.main(["--hours", "0.001", "--log", log_path, "--no-coo-prioritizer"]), 0)
            with mock.patch.object(sf, "run_fetch_domain", failing), mock.patch("builtins.print"):
                self.assertEqual(sf.main(["--hours", "0.001", "--log", log_path, "--no-coo-prioritizer"]), 1)

    def test_no_coo_prioritizer_flag_disables_the_prioritizer(self):
        import tempfile

        calls = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sf, "run_fetch_domain", recording_fetcher(calls)), \
             mock.patch.object(prio, "plan_run", mock.AsyncMock(return_value=fake_plan())) as prioritizer, mock.patch("builtins.print"):
            sf.main(["--hours", "0.001", "--log", str(Path(tmp) / "_test.log"), "--no-coo-prioritizer"])
        prioritizer.assert_not_called()
        self.assertTrue(all(not c["coo_prioritized"] for c in calls))


if __name__ == "__main__":
    unittest.main()
