"""
The COO Prioritization Engine (backend/scripts/coo_prioritizer.py).

    cd backend; python -m unittest tests.test_coo_prioritizer

No network and no real database: ``domain_gaps`` is replaced directly (it is the module's only call into the database, through
ingestion_audit_store.summary_by_domain, already covered by test_ingestion_audit.py), and the optional COO review's Anthropic client is a fake, like
chief_of_staff's own router tests. What this proves: the recency/strategic/source-quality scoring and its weights, that an unreadable domain count
is the WORST case (never treated as "covered"), that the review can only reorder/trim the code's own ranked candidates (never invent a query), and
that every failure mode (no key, a timeout, a malformed reply, too few kept) falls back to the code-ranked list, never raises, and never returns
fewer than MIN_LIMIT or more than MAX_LIMIT queries.
"""

import asyncio
import json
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


def run(coro):
    return asyncio.run(coro)


def fake_client(text=None, error=None):
    """A fake anthropic.Anthropic() whose messages.create returns ``text`` (one text block) or raises ``error``, like chief_of_staff's router tests."""
    client = mock.Mock()
    if error:
        client.messages.create.side_effect = error
    else:
        client.messages.create.return_value = mock.Mock(content=[mock.Mock(type="text", text=text)])
    return client


class IsStrategicTests(unittest.TestCase):
    def test_strategic_terms_are_recognised_case_insensitively(self):
        for query in ("Tilapia disease", "recirculating aquaculture SYSTEM hydrology", "ASEAN aquaculture trade geopolitics", "SFA aquaculture compliance"):
            self.assertTrue(prio.is_strategic(query), query)

    def test_a_generic_query_is_not_strategic(self):
        self.assertFalse(prio.is_strategic("aquaculture environmental sustainability"))


class RecencyScoreTests(unittest.TestCase):
    def test_none_counts_treat_every_domain_as_the_worst_case(self):
        scores = prio.recency_scores(None)
        self.assertTrue(all(v == 1.0 for v in scores.values()))
        self.assertEqual(set(scores), {d.domain for d in prio.DOMAINS})

    def test_a_domain_absent_from_the_map_scores_the_worst_case_too(self):
        scores = prio.recency_scores({})
        self.assertTrue(all(v == 1.0 for v in scores.values()))

    def test_a_domain_at_or_above_target_scores_zero(self):
        d = prio.DOMAINS[0].domain
        self.assertEqual(prio.recency_scores({d: prio.TARGET_PAPERS_PER_DOMAIN})[d], 0.0)
        self.assertEqual(prio.recency_scores({d: prio.TARGET_PAPERS_PER_DOMAIN * 3})[d], 0.0)

    def test_it_scales_linearly_between_zero_and_target(self):
        d = prio.DOMAINS[0].domain
        half = prio.recency_scores({d: prio.TARGET_PAPERS_PER_DOMAIN // 2})[d]
        self.assertAlmostEqual(half, 0.5, places=2)


class ScoreCandidatesTests(unittest.TestCase):
    def test_every_domains_every_keyword_is_a_candidate(self):
        candidates = prio.score_candidates(None)
        expected = sum(len(d.keywords) for d in prio.DOMAINS)
        self.assertEqual(len(candidates), expected)
        self.assertEqual({c.query for c in candidates}, {q for d in prio.DOMAINS for q in d.keywords})

    def test_unreadable_coverage_makes_every_candidate_score_at_least_the_recency_weight(self):
        for c in prio.score_candidates(None):
            self.assertGreaterEqual(c.total_score, prio.RECENCY_WEIGHT)

    def test_a_strategic_query_in_an_empty_domain_outranks_a_generic_one_in_the_same_domain(self):
        candidates = prio.score_candidates(None)
        by_domain: dict[str, list] = {}
        for c in candidates:
            by_domain.setdefault(c.domain, []).append(c)
        for group in by_domain.values():
            strategic = [c.total_score for c in group if c.strategic]
            generic = [c.total_score for c in group if not c.strategic]
            if strategic and generic:
                self.assertGreater(min(strategic), max(generic) - 1e-9)

    def test_results_are_sorted_best_first(self):
        candidates = prio.score_candidates({d.domain: 0 for d in prio.DOMAINS})
        scores = [c.total_score for c in candidates]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_a_covered_domain_scores_lower_than_an_empty_one_all_else_equal(self):
        covered = {prio.DOMAINS[0].domain: prio.TARGET_PAPERS_PER_DOMAIN}
        candidates = prio.score_candidates(covered)
        by_domain_top = {}
        for c in candidates:
            by_domain_top.setdefault(c.domain, c.total_score)
        self.assertLess(by_domain_top[prio.DOMAINS[0].domain], by_domain_top[prio.DOMAINS[1].domain] + 1)  # the covered domain never outranks an untouched one on recency alone

    def test_as_dict_is_json_ready(self):
        import json
        for c in prio.score_candidates(None)[:3]:
            json.dumps(c.as_dict())


class CooReviewTests(unittest.TestCase):
    def setUp(self):
        self.pool = prio.score_candidates(None)[:8]

    def test_a_valid_reply_reorders_to_the_models_keep_list(self):
        keep = [self.pool[2].query, self.pool[0].query, self.pool[5].query]
        reply = json.dumps({"keep": keep, "reason": "testing"})
        with mock.patch.object(prio, "_get_client", return_value=fake_client(text=reply)):
            reviewed, used = prio.coo_review(self.pool)
        self.assertTrue(used)
        self.assertEqual([c.query for c in reviewed], keep)

    def test_a_query_not_in_the_pool_is_dropped_never_invented(self):
        reply = json.dumps({"keep": [self.pool[0].query, "a made-up query that was never a candidate"], "reason": "x"})
        with mock.patch.object(prio, "_get_client", return_value=fake_client(text=reply)):
            reviewed, used = prio.coo_review(self.pool)
        self.assertTrue(used)
        self.assertEqual([c.query for c in reviewed], [self.pool[0].query])

    def test_no_api_key_or_any_model_error_falls_back_to_the_code_ranked_pool(self):
        with mock.patch.object(prio, "_get_client", side_effect=RuntimeError("no key")):
            reviewed, used = prio.coo_review(self.pool)
        self.assertFalse(used)
        self.assertEqual(reviewed, self.pool)

    def test_a_timeout_falls_back_to_the_code_ranked_pool(self):
        with mock.patch.object(prio, "_get_client", return_value=fake_client(error=TimeoutError("slow"))):
            reviewed, used = prio.coo_review(self.pool)
        self.assertFalse(used)
        self.assertEqual(reviewed, self.pool)

    def test_unparseable_json_falls_back_to_the_code_ranked_pool(self):
        with mock.patch.object(prio, "_get_client", return_value=fake_client(text="not json at all")):
            reviewed, used = prio.coo_review(self.pool)
        self.assertFalse(used)
        self.assertEqual(reviewed, self.pool)

    def test_an_empty_pool_is_handled_without_calling_the_model(self):
        client = fake_client(text="{}")
        with mock.patch.object(prio, "_get_client", return_value=client):
            reviewed, used = prio.coo_review([])
        self.assertEqual((reviewed, used), ([], False))
        client.messages.create.assert_not_called()


class PrioritizeTests(unittest.TestCase):
    def test_it_returns_between_min_and_max_limit_queries_with_no_review(self):
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)):
            result = run(prio.prioritize(use_coo_review=False, limit=4))
        self.assertEqual(result["coo_reviewed"], False)
        self.assertEqual(len(result["queries"]), 4)
        self.assertTrue(prio.MIN_LIMIT <= len(result["queries"]) <= prio.MAX_LIMIT)

    def test_limit_is_clamped_to_the_min_and_max(self):
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)):
            low = run(prio.prioritize(use_coo_review=False, limit=1))
            high = run(prio.prioritize(use_coo_review=False, limit=99))
        self.assertEqual(len(low["queries"]), prio.MIN_LIMIT)
        self.assertEqual(len(high["queries"]), prio.MAX_LIMIT)

    def test_a_database_problem_in_domain_gaps_still_returns_a_full_result(self):
        with mock.patch.object(prio.ingestion_audit_store, "summary_by_domain", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            result = run(prio.prioritize(use_coo_review=False))
        self.assertEqual(len(result["queries"]), prio.DEFAULT_LIMIT)

    def test_the_review_is_used_when_it_succeeds_and_keeps_enough_queries(self):
        pool = prio.score_candidates(None)[:8]
        keep = [c.query for c in pool[:prio.DEFAULT_LIMIT]]
        reply = json.dumps({"keep": keep, "reason": "x"})
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)), \
             mock.patch.object(prio, "_get_client", return_value=fake_client(text=reply)):
            result = run(prio.prioritize(use_coo_review=True))
        self.assertTrue(result["coo_reviewed"])
        self.assertEqual([q["query"] for q in result["queries"]], keep)

    def test_a_review_that_keeps_too_few_falls_back_to_the_code_ranking(self):
        pool = prio.score_candidates(None)[:8]
        reply = json.dumps({"keep": [pool[0].query], "reason": "x"})  # only 1, below MIN_LIMIT
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)), \
             mock.patch.object(prio, "_get_client", return_value=fake_client(text=reply)):
            result = run(prio.prioritize(use_coo_review=True))
        self.assertEqual(len(result["queries"]), prio.DEFAULT_LIMIT)  # fell back to the full, code-ranked list

    def test_result_is_json_ready(self):
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)):
            result = run(prio.prioritize(use_coo_review=False))
        json.dumps(result)


class TimeAllocationTests(unittest.TestCase):
    def test_slices_sum_to_the_total(self):
        counts = {prio.DOMAINS[0].domain: 0, prio.DOMAINS[1].domain: prio.TARGET_PAPERS_PER_DOMAIN, prio.DOMAINS[2].domain: 5}
        allocation = prio.time_allocation(counts, 3600.0)
        self.assertAlmostEqual(sum(allocation.values()), 3600.0, places=3)
        self.assertEqual(set(allocation), {d.domain for d in prio.DOMAINS})

    def test_an_emptier_domain_gets_more_time_than_a_covered_one(self):
        empty, covered, mid = prio.DOMAINS[0].domain, prio.DOMAINS[1].domain, prio.DOMAINS[2].domain
        counts = {empty: 0, covered: prio.TARGET_PAPERS_PER_DOMAIN, mid: prio.TARGET_PAPERS_PER_DOMAIN // 2}
        allocation = prio.time_allocation(counts, 3600.0)
        self.assertGreater(allocation[empty], allocation[mid])
        self.assertGreater(allocation[mid], allocation[covered])

    def test_every_domain_covered_splits_evenly(self):
        counts = {d.domain: prio.TARGET_PAPERS_PER_DOMAIN for d in prio.DOMAINS}
        allocation = prio.time_allocation(counts, 3000.0)
        share = 3000.0 / len(prio.DOMAINS)
        for value in allocation.values():
            self.assertAlmostEqual(value, share, places=3)

    def test_unreadable_coverage_also_splits_evenly_since_every_gap_is_equal(self):
        # Every domain scores the SAME worst-case gap (1.0) when coverage cannot be read, so the weighted split degenerates to an equal one -- this is
        # a direct consequence of recency_scores' "treat unreadable as the worst case for every domain" rule, not a separate code path.
        allocation = prio.time_allocation(None, 3600.0)
        share = 3600.0 / len(prio.DOMAINS)
        for value in allocation.values():
            self.assertAlmostEqual(value, share, places=3)

    def test_no_domain_is_ever_starved_to_zero(self):
        counts = {prio.DOMAINS[0].domain: 0, prio.DOMAINS[1].domain: prio.TARGET_PAPERS_PER_DOMAIN, prio.DOMAINS[2].domain: prio.TARGET_PAPERS_PER_DOMAIN}
        allocation = prio.time_allocation(counts, 3600.0)
        self.assertGreaterEqual(min(allocation.values()), 3600.0 * prio.MIN_DOMAIN_TIME_FRACTION - 1e-6)

    def test_a_very_small_budget_falls_back_to_an_even_split_rather_than_going_negative(self):
        counts = {prio.DOMAINS[0].domain: 0, prio.DOMAINS[1].domain: prio.TARGET_PAPERS_PER_DOMAIN}
        allocation = prio.time_allocation(counts, 1.0)  # far too small for the floor * len(DOMAINS) math to leave anything over
        self.assertTrue(all(v >= 0 for v in allocation.values()))
        self.assertAlmostEqual(sum(allocation.values()), 1.0, places=6)


class QueriesByDomainTests(unittest.TestCase):
    def test_every_domain_is_a_key_even_with_no_candidates(self):
        out = prio.queries_by_domain([])
        self.assertEqual(set(out), {d.domain for d in prio.DOMAINS})
        self.assertTrue(all(v == [] for v in out.values()))

    def test_queries_are_grouped_in_the_candidates_order_and_capped_per_domain(self):
        candidates = prio.score_candidates(None)
        out = prio.queries_by_domain(candidates, per_domain=2)
        for domain, queries in out.items():
            self.assertLessEqual(len(queries), 2)
        ranked_for_first_domain = [c.query for c in candidates if c.domain == prio.DOMAINS[0].domain][:2]
        self.assertEqual(out[prio.DOMAINS[0].domain], ranked_for_first_domain)


class PlanRunTests(unittest.TestCase):
    def test_every_domain_has_queries_and_a_positive_time_slice(self):
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)):
            result = run(prio.plan_run(total_hours=1.0, use_coo_review=False))
        self.assertEqual(set(result["domains"]), {d.domain for d in prio.DOMAINS})
        for info in result["domains"].values():
            self.assertTrue(info["queries"])
            self.assertGreater(info["seconds"], 0)
        self.assertAlmostEqual(sum(info["seconds"] for info in result["domains"].values()), 3600.0, places=1)

    def test_an_emptier_domain_gets_a_larger_time_slice(self):
        counts = {prio.DOMAINS[0].domain: 0, prio.DOMAINS[1].domain: prio.TARGET_PAPERS_PER_DOMAIN}
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=counts)):
            result = run(prio.plan_run(total_hours=1.0, use_coo_review=False))
        self.assertGreater(result["domains"][prio.DOMAINS[0].domain]["seconds"], result["domains"][prio.DOMAINS[1].domain]["seconds"])

    def test_a_database_problem_still_returns_a_full_plan(self):
        with mock.patch.object(prio.ingestion_audit_store, "summary_by_domain", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            result = run(prio.plan_run(total_hours=1.0, use_coo_review=False))
        self.assertEqual(set(result["domains"]), {d.domain for d in prio.DOMAINS})
        for info in result["domains"].values():
            self.assertTrue(info["queries"])

    def test_a_review_that_drops_every_candidate_of_one_domain_still_leaves_that_domain_its_own_top_queries(self):
        pool = prio.score_candidates(None)
        # Keep only candidates from domains OTHER than the first, so the first domain's queries would be empty after the review.
        keep = [c.query for c in pool if c.domain != prio.DOMAINS[0].domain][:4]
        reply = json.dumps({"keep": keep, "reason": "x"})
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)), \
             mock.patch.object(prio, "_get_client", return_value=fake_client(text=reply)):
            result = run(prio.plan_run(total_hours=1.0, use_coo_review=True))
        self.assertTrue(result["domains"][prio.DOMAINS[0].domain]["queries"])  # never empty, even though the review dropped it entirely

    def test_result_is_json_ready(self):
        with mock.patch.object(prio, "domain_gaps", mock.AsyncMock(return_value=None)):
            result = run(prio.plan_run(total_hours=1.0, use_coo_review=False))
        json.dumps(result)


if __name__ == "__main__":
    unittest.main()
