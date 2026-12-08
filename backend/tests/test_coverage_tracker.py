"""
The COVERAGE TRACKER (Phase 4): documents per domain, under-served domains, and priorities that move with the count.

    cd backend; python -m unittest tests.test_coverage_tracker

No network and no real database: the pure functions are called directly, and the database half runs against a fake cursor that records the SQL. What it proves: the
ratio and priority thresholds, that the emptiest domain is ranked first, that a covered domain is never queued, that an unreadable count is reported as unavailable and NEVER
as zeros, and that untagged pages count toward no domain. It does NOT prove the SQL against a real Postgres.
"""

import asyncio
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.orchestration import coverage_tracker as cov  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402

G, H, T, S = reg.CORE_DOMAINS  # the four core domains; the three strategic ones are the sweep's (tests/test_fetch_scheduler.py)
TARGET = {k: c.target_documents for k, c in reg.REGISTRY.items()}
STRATEGIC_COVERED = {k: TARGET[k] for k in reg.STRATEGIC_DOMAINS}  # the three strategic domains at their target, so they drop out of a ranking about the core four


def run(coro):
    return asyncio.run(coro)


def counts_at(ratio, **overrides):
    """A {domain: count} map with every domain at ``ratio`` of its target, except those overridden."""
    out = {k: int(TARGET[k] * ratio) for k in TARGET}
    out.update(overrides)
    return out


class PriorityTests(unittest.TestCase):
    def test_the_thresholds(self):
        for ratio, expected in ((0.0, "HIGH"), (0.249, "HIGH"), (0.25, "MED"), (0.749, "MED"), (0.75, "LOW"), (0.999, "LOW"), (1.0, None), (3.0, None)):
            self.assertEqual(cov.priority_for(ratio), expected, ratio)

    def test_priorities_are_words_the_queue_accepts(self):
        for ratio in (0.0, 0.5, 0.9):
            self.assertIn(cov.priority_for(ratio), cov.PRIORITIES)


class ComputeTests(unittest.TestCase):
    def test_every_domain_is_reported_in_registry_order_with_its_target(self):
        report = cov.compute_coverage({})
        self.assertEqual([d.domain for d in report], list(reg.domain_keys()))
        self.assertEqual([d.target for d in report], [TARGET[k] for k in reg.domain_keys()])

    def test_an_empty_knowledge_base_is_every_domain_high_and_under_served(self):
        for d in cov.compute_coverage({}):
            self.assertEqual((d.documents, d.ratio, d.priority, d.under_served, d.covered, d.deficit), (0, 0.0, "HIGH", True, False, d.target))

    def test_ratio_and_deficit_come_from_the_count_and_the_target(self):
        d = cov.compute_coverage({H: TARGET[H] // 2})[1]
        self.assertAlmostEqual(d.ratio, (TARGET[H] // 2) / TARGET[H])
        self.assertEqual(d.deficit, TARGET[H] - TARGET[H] // 2)
        self.assertEqual((d.priority, d.under_served), ("MED", False))  # exactly half is MED, and not under the 0.50 line

    def test_a_domain_at_or_over_target_is_covered_and_not_queued(self):
        reports = {d.domain: d for d in cov.compute_coverage({G: TARGET[G], H: TARGET[H] * 2})}
        for key in (G, H):
            self.assertTrue(reports[key].covered)
            self.assertIsNone(reports[key].priority)
            self.assertEqual(reports[key].deficit, 0)
        self.assertGreater(reports[H].ratio, 1.0)  # not capped: it holds twice its target

    def test_a_bad_count_is_treated_as_zero_never_as_covered(self):
        for bad in (-5, None, "100", 2.5, True, [], float("inf")):
            d = cov.compute_coverage({G: bad})[0]
            self.assertEqual((d.documents, d.priority), (0, "HIGH"), repr(bad))

    def test_a_non_mapping_is_an_empty_knowledge_base(self):
        self.assertTrue(all(d.documents == 0 for d in cov.compute_coverage(None)))

    def test_a_domain_the_registry_does_not_know_is_ignored(self):
        self.assertEqual(len(cov.compute_coverage({"made_up": 999})), len(reg.domain_keys()))


class RankingTests(unittest.TestCase):
    def test_the_emptiest_domain_comes_first(self):
        ranked = cov.rank_domains(cov.compute_coverage({G: int(TARGET[G] * 0.6), H: 0, T: int(TARGET[T] * 0.3), S: int(TARGET[S] * 0.9), **STRATEGIC_COVERED}))
        self.assertEqual([d.domain for d in ranked], [H, T, G, S])

    def test_a_tie_is_broken_by_registry_order(self):
        self.assertEqual([d.domain for d in cov.rank_domains(cov.compute_coverage({}))], list(reg.domain_keys()))

    def test_covered_domains_are_left_out(self):
        ranked = cov.rank_domains(cov.compute_coverage({G: TARGET[G], T: TARGET[T], **STRATEGIC_COVERED}))
        self.assertEqual([d.domain for d in ranked], [H, S])
        self.assertEqual(cov.rank_domains(cov.compute_coverage({k: TARGET[k] for k in TARGET})), [])

    def test_under_served_means_below_half_of_target(self):
        coverage = cov.compute_coverage({G: int(TARGET[G] * 0.49), H: int(TARGET[H] * 0.5), T: int(TARGET[T] * 0.9), S: 0, **STRATEGIC_COVERED})
        self.assertEqual([d.domain for d in cov.under_served(coverage)], [S, G])

    def test_nothing_is_under_served_when_everything_is_half_full(self):
        self.assertEqual(cov.under_served(cov.compute_coverage(counts_at(0.5))), [])


class AdjustTests(unittest.TestCase):
    def test_priorities_move_down_as_a_domain_fills_up(self):
        history = []
        for ratio in (0.0, 0.3, 0.8, 1.0):
            history.append(cov.adjust_priorities(cov.compute_coverage({H: int(TARGET[H] * ratio)})).get(H))
        self.assertEqual(history, ["HIGH", "MED", "LOW", None])

    def test_a_covered_domain_has_no_priority_at_all(self):
        priorities = cov.adjust_priorities(cov.compute_coverage({G: TARGET[G]}))
        self.assertNotIn(G, priorities)
        self.assertEqual(set(priorities), {H, T, S, *reg.STRATEGIC_DOMAINS})  # the strategic three are empty here, so they have a priority

    def test_each_domain_is_judged_on_its_own_target(self):
        counts = {k: 60 for k in TARGET}  # the same count, against different targets
        ratios = {d.domain: d.ratio for d in cov.compute_coverage(counts)}
        self.assertGreater(ratios[T], ratios[S])  # technology's target is smaller than scholar's


class FakeCounts:
    """A fake database for the count: returns the given rows, or raises the given error."""

    def __init__(self, rows=(), error=None):
        self.rows, self.error, self.sql = list(rows), error, []

    @contextmanager
    def transaction(self, *args, **kwargs):
        fake = self

        class Cursor:
            description = [("domain",), ("n",)]

            def execute(self, sql, params=()):
                fake.sql.append((sql, tuple(params)))
                if fake.error:
                    raise fake.error

            def fetchall(self):
                return fake.rows

        yield type("Conn", (), {"cursor": staticmethod(lambda: Cursor())})()


def with_db(fake, configured=True):
    return [mock.patch.object(db, "transaction", fake.transaction), mock.patch.object(db, "is_configured", return_value=configured)]


def run_with(fake, fn, configured=True):
    patchers = with_db(fake, configured)
    for p in patchers:
        p.start()
    try:
        return fn()
    finally:
        for p in patchers:
            p.stop()


class CountTests(unittest.TestCase):
    def test_documents_are_counted_per_domain_and_untagged_pages_have_their_own_key(self):
        fake = FakeCounts([(H, 12), (G, 7), (cov.UNTAGGED, 30)])
        self.assertEqual(run_with(fake, cov.count_documents_by_domain), {H: 12, G: 7, cov.UNTAGGED: 30})
        sql = fake.sql[0][0]
        self.assertIn('"chunks" > 0', sql)  # a claim still in flight (chunks = 0) is not a document
        self.assertIn("GROUP BY", sql)
        self.assertEqual(fake.sql[0][1], (cov.UNTAGGED,))

    def test_without_a_database_it_says_so_and_does_not_return_zeros(self):
        result = run_with(FakeCounts(), cov.count_documents_by_domain, configured=False)
        self.assertEqual(result[0], None)
        self.assertIn("not configured", result[1])

    def test_a_missing_migration_is_reported_as_that_and_not_as_an_empty_knowledge_base(self):
        error = Exception({"C": "42703", "M": 'column "domain" does not exist'})
        result = run_with(FakeCounts(error=error), cov.count_documents_by_domain)
        self.assertIsNone(result[0])
        self.assertIn("migration", result[1])

    def test_any_other_error_is_unavailable_and_never_carries_the_error_text(self):
        error = Exception({"C": "08006", "M": "connection to postgresql://user:SECRET@host failed"})
        result = run_with(FakeCounts(error=error), cov.count_documents_by_domain)
        self.assertIsNone(result[0])
        self.assertNotIn("SECRET", result[1])


class ReportTests(unittest.TestCase):
    def test_a_report_from_counts_carries_untagged_and_other_apart_from_the_domains(self):
        report = cov.report_from_counts({H: 5, cov.UNTAGGED: 40, "retired_domain": 3})
        self.assertTrue(report.ok)
        self.assertEqual((report.untagged, report.other), (40, 3))
        self.assertEqual(report.get(H).documents, 5)
        self.assertEqual(sum(d.documents for d in report.domains), 5)  # untagged and other count toward no domain
        self.assertIsNone(report.get("made_up"))

    def test_the_dict_view_is_plain_json(self):
        import json
        view = cov.report_from_counts({H: 5}).as_dict()
        json.dumps(view)
        self.assertEqual([d["domain"] for d in view["domains"]], list(reg.domain_keys()))
        self.assertEqual(set(view["domains"][0]), {"domain", "documents", "target", "ratio", "priority", "under_served", "deficit"})

    def test_get_coverage_is_ok_with_a_count(self):
        report = run_with(FakeCounts([(S, 10)]), lambda: run(cov.get_coverage()))
        self.assertTrue(report.ok)
        self.assertEqual(report.get(S).documents, 10)

    def test_get_coverage_is_not_ok_without_a_count_and_has_no_domains_to_misread(self):
        report = run_with(FakeCounts(), lambda: run(cov.get_coverage()), configured=False)
        self.assertFalse(report.ok)
        self.assertEqual(report.domains, [])
        self.assertTrue(report.error)


if __name__ == "__main__":
    unittest.main()

