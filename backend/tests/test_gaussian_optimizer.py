"""
THE GAUSSIAN OPTIMIZER (app/orchestration/gaussian_optimizer.py) and its wiring into the optimization engine and the Chief of Staff.

No database, no model, no network: runs come from a SYNTHETIC WORLD (a known relevance and cost for each top_k, plus noise), so the tests check that the optimizer finds the better
parameter set and refuses the worse one against a known answer. State files live in temporary folders.

What is proven:
  * it learns: with low relevance and a clear gain from more excerpts, Enterprise is moved to a higher top_k; when more excerpts only cost more, nothing changes;
  * it rejects worse sets: a world where more excerpts HURT never moves up; relevance never falls more than the allowed drop; a suggestion stays within one step;
  * the confidence gate (>90%) holds: pure noise yields no change; fewer than MIN_OBSERVATIONS runs yields no change;
  * SAFETY: Pro never spends more; Enterprise and Consultation may, only with a proportional relevance gain; top_k never exceeds the tier's cap;
  * persistence: observations survive a restart, a corrupt file reads as nothing learned, a bad observation is refused;
  * the engine writes rag_config and memory_config (tier, then query type) and touches no other section; shadow saves nothing; the Chief of Staff reads them, logs the line,
    passes top_k and threshold to retrieval, and a tuned salience floor can only tighten the memory write gate.

    python -m unittest tests.test_gaussian_optimizer   (from backend/)
"""

import asyncio
import json
import os
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import gaussian_optimizer as g  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402

NOW = datetime(2026, 12, 8, 12, 0, 0)


def world(base, slope, knee, penalty=0.03, cost_per_k=350.0, noise=0.02):
    """A synthetic world: relevance climbs ``slope`` per excerpt up to ``knee``, then falls ``penalty`` per extra one; cost is linear in top_k. Returns f(params, rng) -> (relevance, cost)."""
    def run(p, rng):
        k = p["top_k"]
        rel = base + slope * min(k, knee) - penalty * max(0, k - knee) + rng.gauss(0, noise)
        return min(1.0, max(0.0, rel)), max(0.0, 1500 + cost_per_k * k + rng.gauss(0, 40))
    return run


HELPS_A_LOT = world(base=0.10, slope=0.12, knee=7)  # low relevance now, and each extra excerpt buys a lot of it
SATURATED = world(base=0.60, slope=0.01, knee=7)  # already relevant: extra excerpts barely help and cost a lot
HURTS = world(base=0.70, slope=0.0, knee=1, penalty=0.06)  # each extra excerpt makes things WORSE
NOISE_ONLY = world(base=0.50, slope=0.0, knee=1, penalty=0.0, noise=0.30, cost_per_k=0.0)  # no signal at all, only noise


def trained(tier, query_type, the_world, n=40, seed=1, ks=range(2, 9), path=None):
    """An optimizer holding ``n`` runs from the world, at top_k values spread over ``ks``."""
    folder = path or Path(tempfile.mkdtemp()) / "state.json"
    opt, rng = g.GaussianOptimizer(folder), random.Random(seed)
    for _ in range(n):
        params = g.normalize_params({"top_k": rng.choice(list(ks))}, tier)
        relevance, cost = the_world(params, rng)
        assert opt.record_outcome(params, relevance, cost, tier=tier, query_type=query_type)
    return opt


class TheOptimizerFindsBetterParametersTests(unittest.TestCase):
    def test_after_low_relevance_on_strategic_queries_enterprise_is_moved_to_more_excerpts(self):
        result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertTrue(result["changed"], result["reason"])
        self.assertGreater(result["params"]["top_k"], 3)
        self.assertLessEqual(result["params"]["top_k"], g.TIER_POLICY["enterprise"]["max_top_k"])
        self.assertGreater(result["confidence"], g.CONFIDENCE_REQUIRED)
        self.assertGreater(result["predicted"]["relevance_gain"], 0)

    def test_the_rise_in_cost_is_bounded_and_buys_a_proportional_gain(self):
        result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 3})
        cost_rise = result["predicted"]["cost_change_pct"] / 100
        self.assertLessEqual(cost_rise, g.MAX_COST_INCREASE + 1e-9)
        self.assertGreaterEqual(result["predicted"]["relevance_gain"] / (0.10 + 0.12 * 3), g.MIN_GAIN_PER_COST * cost_rise - 0.02)  # a small tolerance for the model's own estimate

    def test_when_more_excerpts_only_cost_more_nothing_changes(self):
        result = trained("enterprise", "analytical", SATURATED).tune_parameters("enterprise", "analytical", {"top_k": 3})
        self.assertFalse(result["changed"])
        self.assertEqual(result["params"], result["current"])

    def test_a_world_where_more_excerpts_hurt_never_moves_up(self):
        for tier in ("enterprise", "consultation"):
            result = trained(tier, "strategic", HURTS).tune_parameters(tier, "strategic", {"top_k": 3})
            self.assertLessEqual(result["params"]["top_k"], 3, (tier, result))

    def test_a_worse_set_is_not_chosen_even_though_it_is_cheaper(self):
        result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 7})
        self.assertGreaterEqual(result["params"]["top_k"], 7)  # fewer excerpts are cheaper here but lose a lot of relevance

    def test_a_suggestion_moves_at_most_one_step_from_the_current_values(self):
        result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 2})
        span = g.SPACE["top_k"][1] - g.SPACE["top_k"][0]
        self.assertLessEqual(abs(result["params"]["top_k"] - 2), g.MAX_STEP * span + 1)

    def test_the_same_data_gives_the_same_suggestion(self):
        path = Path(tempfile.mkdtemp()) / "s.json"
        first = trained("enterprise", "strategic", HELPS_A_LOT, path=path).tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertEqual(first, g.GaussianOptimizer(path).tune_parameters("enterprise", "strategic", {"top_k": 3}))


class TheConfidenceAndTheEvidenceGatesHoldTests(unittest.TestCase):
    def test_pure_noise_never_produces_a_change_whatever_the_seed(self):
        for seed in range(8):
            result = trained("consultation", "strategic", NOISE_ONLY, seed=seed).tune_parameters("consultation", "strategic", {"top_k": 5})
            self.assertFalse(result["changed"], (seed, result))

    def test_too_few_runs_means_no_change_and_says_how_many_are_needed(self):
        opt = trained("enterprise", "strategic", HELPS_A_LOT, n=g.MIN_OBSERVATIONS - 1)
        result = opt.tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertFalse(result["changed"])
        self.assertEqual(result["observations"], g.MIN_OBSERVATIONS - 1)
        self.assertIn(str(g.MIN_OBSERVATIONS), result["reason"])

    def test_the_confidence_bar_is_ninety_percent_and_every_change_clears_it(self):
        self.assertEqual(g.CONFIDENCE_REQUIRED, 0.90)
        for tier in ("enterprise", "consultation"):
            result = trained(tier, "strategic", HELPS_A_LOT).tune_parameters(tier, "strategic", {"top_k": 3})
            if result["changed"]:
                self.assertGreater(result["confidence"], 0.90)

    def test_raising_the_bar_to_certainty_suppresses_every_change(self):
        opt = trained("enterprise", "strategic", HELPS_A_LOT)
        self.assertTrue(opt.tune_parameters("enterprise", "strategic", {"top_k": 3})["changed"])  # with the real bar it moves...
        with mock.patch.object(g, "CONFIDENCE_REQUIRED", 1.0):  # ...and with a bar nothing can clear (a probability never exceeds 1) it does not
            self.assertFalse(opt.tune_parameters("enterprise", "strategic", {"top_k": 3})["changed"])

    def test_an_unknown_tier_or_query_type_changes_nothing_and_never_raises(self):
        opt = trained("enterprise", "strategic", HELPS_A_LOT)
        for tier, qt in (("free", "strategic"), ("internal", "strategic"), ("enterprise", "bogus"), (None, None), (5, [])):
            self.assertFalse(opt.tune_parameters(tier, qt, {"top_k": 3})["changed"], (tier, qt))

    def test_bad_current_parameters_are_normalised_never_trusted(self):
        result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": "many", "similarity_threshold": float("nan"), "bogus": 1})
        self.assertEqual(result["current"], g.normalize_params({}, "enterprise"))

    def test_a_model_that_cannot_be_fitted_is_a_no_change_not_an_error(self):
        opt = trained("enterprise", "strategic", HELPS_A_LOT)
        with mock.patch.object(g, "_cholesky", side_effect=ValueError("singular")), self.assertLogs("app.orchestration.gaussian_optimizer", level="WARNING"):
            result = opt.tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertFalse(result["changed"])
        self.assertIn("could not be fitted", result["reason"])


class TheSafetyRulesAreEnforcedPerTierTests(unittest.TestCase):
    def test_pro_never_spends_more_whatever_the_data_says(self):
        for the_world in (HELPS_A_LOT, SATURATED, HURTS):
            result = trained("pro", "factual", the_world).tune_parameters("pro", "factual", {"top_k": 3})
            for name in ("top_k", "chunk_size"):
                self.assertLessEqual(result["params"][name], result["current"][name], (name, result))
            for name in ("similarity_threshold", "salience_threshold"):
                self.assertGreaterEqual(result["params"][name], result["current"][name], (name, result))
            if result["changed"]:
                self.assertLessEqual(result["predicted"]["cost_change_pct"], 0.0)

    def test_pro_is_tightened_when_extra_excerpts_buy_nothing(self):
        result = trained("pro", "factual", SATURATED).tune_parameters("pro", "factual", {"top_k": 3})
        self.assertTrue(result["changed"], result["reason"])
        self.assertLess(result["params"]["top_k"], 3)
        self.assertLess(result["predicted"]["cost_change_pct"], 0)

    def test_pro_is_not_moved_to_more_excerpts_even_when_they_would_help_a_lot(self):
        result = trained("pro", "factual", HELPS_A_LOT).tune_parameters("pro", "factual", {"top_k": 3})
        self.assertLessEqual(result["params"]["top_k"], 3)

    def test_enterprise_and_consultation_may_spend_more_only_with_a_proportional_gain(self):
        self.assertTrue(g.TIER_POLICY["enterprise"]["may_spend_more"])
        self.assertTrue(g.TIER_POLICY["consultation"]["may_spend_more"])
        self.assertFalse(g.TIER_POLICY["pro"]["may_spend_more"])
        with mock.patch.object(g, "MIN_GAIN_PER_COST", 50.0):  # demand an absurd gain per unit of cost: no spending rise can qualify
            result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertLessEqual(result["params"]["top_k"], 3)

    def test_a_cost_rise_above_the_cap_is_refused(self):
        with mock.patch.object(g, "MAX_COST_INCREASE", 0.0):
            result = trained("enterprise", "strategic", HELPS_A_LOT).tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertLessEqual(result["params"]["top_k"], 3)

    def test_top_k_never_exceeds_the_tiers_cap_and_the_tiers_differ_as_asked(self):
        caps = {tier: g.TIER_POLICY[tier]["max_top_k"] for tier in g.OPTIMIZED_TIERS}
        self.assertLess(caps["pro"], caps["enterprise"])  # Pro needs speed, Enterprise needs depth
        self.assertLess(caps["enterprise"], caps["consultation"])
        self.assertGreater(g.TIER_POLICY["pro"]["cost_weight"], g.TIER_POLICY["enterprise"]["cost_weight"])
        self.assertGreater(g.TIER_POLICY["enterprise"]["cost_weight"], g.TIER_POLICY["consultation"]["cost_weight"])
        for tier, cap in caps.items():
            self.assertEqual(g.normalize_params({"top_k": 10}, tier)["top_k"], cap)

    def test_tiers_are_tuned_separately_from_their_own_runs(self):
        opt = trained("enterprise", "strategic", HELPS_A_LOT)
        self.assertEqual(len(opt.observations("enterprise", "strategic")), 40)
        self.assertEqual(opt.observations("consultation", "strategic"), [])  # enterprise runs teach nothing to another tier
        self.assertFalse(opt.tune_parameters("consultation", "strategic", {"top_k": 3})["changed"])


class PersistenceAndBadInputTests(unittest.TestCase):
    def test_the_model_survives_a_restart(self):
        path = Path(tempfile.mkdtemp()) / "s.json"
        before = trained("enterprise", "strategic", HELPS_A_LOT, path=path).tune_parameters("enterprise", "strategic", {"top_k": 3})
        after = g.GaussianOptimizer(path).tune_parameters("enterprise", "strategic", {"top_k": 3})  # a new object, the same file: a new process
        self.assertEqual(before, after)
        self.assertTrue(after["changed"])

    def test_the_file_is_plain_json_and_is_written_atomically(self):
        path = Path(tempfile.mkdtemp()) / "deep" / "s.json"
        self.assertTrue(g.GaussianOptimizer(path).record_outcome({"top_k": 4}, 0.7, 2500, tier="pro", query_type="factual"))
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["observations"]["pro|factual"]), 1)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["s.json"])  # no temp file left behind

    def test_a_corrupt_or_foreign_file_reads_as_nothing_learned_and_learning_can_restart(self):
        for text in ("{not json", "[]", '{"version": 2, "observations": {}}', '{"version": 1, "observations": 5}', ""):
            path = Path(tempfile.mkdtemp()) / "s.json"
            path.write_text(text, encoding="utf-8")
            opt = g.GaussianOptimizer(path)
            self.assertEqual(opt.observations("pro", "factual"), [], text)
            self.assertFalse(opt.tune_parameters("pro", "factual", {})["changed"])
            self.assertTrue(opt.record_outcome({"top_k": 3}, 0.5, 100, tier="pro", query_type="factual"))

    def test_a_bad_observation_is_refused_and_stores_nothing(self):
        opt = g.GaussianOptimizer(Path(tempfile.mkdtemp()) / "s.json")
        bad = [({"top_k": 3}, 1.5, 100), ({"top_k": 3}, -0.1, 100), ({"top_k": 3}, float("nan"), 100), ({"top_k": 3}, 0.5, -1), ({"top_k": 3}, 0.5, float("inf")),
               ({"top_k": 3}, True, 100), ({"top_k": 3}, "0.5", 100), ("params", 0.5, 100), (None, 0.5, 100)]
        for params, relevance, cost in bad:
            self.assertFalse(opt.record_outcome(params, relevance, cost, tier="enterprise", query_type="strategic"), (params, relevance, cost))
        self.assertFalse(opt.record_outcome({"top_k": 3}, 0.5, 100, tier="free", query_type="strategic"))
        self.assertFalse(opt.record_outcome({"top_k": 3}, 0.5, 100, tier="enterprise", query_type="bogus"))
        self.assertEqual(opt.observations("enterprise", "strategic"), [])

    def test_only_the_newest_runs_are_kept(self):
        opt = g.GaussianOptimizer(Path(tempfile.mkdtemp()) / "s.json")
        for i in range(g.MAX_OBSERVATIONS + 15):
            opt.record_outcome({"top_k": 3}, 0.5, 1000 + i, tier="pro", query_type="factual")
        rows = opt.observations("pro", "factual")
        self.assertEqual(len(rows), g.MAX_OBSERVATIONS)
        self.assertEqual(rows[-1]["cost"], 1000 + g.MAX_OBSERVATIONS + 14)  # the newest is last, the oldest were dropped

    def test_recorded_parameters_are_normalised_into_range(self):
        opt = g.GaussianOptimizer(Path(tempfile.mkdtemp()) / "s.json")
        opt.record_outcome({"top_k": 99, "similarity_threshold": -4, "chunk_size": "x"}, 0.5, 100, tier="pro", query_type="factual")
        stored = opt.observations("pro", "factual")[0]["params"]
        self.assertEqual((stored["top_k"], stored["similarity_threshold"], stored["chunk_size"]), (5, 0.0, 500))  # Pro's cap, the floor, the default

    def test_a_batch_is_one_write_skips_bad_items_and_keeps_the_watermark(self):
        opt = g.GaussianOptimizer(Path(tempfile.mkdtemp()) / "s.json")
        items = [{"params": {"top_k": 4}, "relevance_score": 0.6, "token_cost": 900, "tier": "enterprise", "query_type": "factual"},
                 {"params": {"top_k": 4}, "relevance_score": 9, "token_cost": 900, "tier": "enterprise", "query_type": "factual"}, "junk", None]
        self.assertEqual(opt.record_batch(items, harvested_until="2026-12-08T10:00:00"), 1)
        self.assertEqual(opt.harvested_until(), "2026-12-08T10:00:00")
        self.assertEqual(g.GaussianOptimizer(opt.path).harvested_until(), "2026-12-08T10:00:00")


def audit_row(when, tier, query_type, params, relevance, cost, action=None):
    """An AgentAuditLog row in the shape the engine reads: the Chief of Staff's own plan record plus the retrieval record the answering agent left under applied.retrieval."""
    meta = {"chief_of_staff": {"plan": {"query_type": query_type, "user_tier": tier, "status": "ready"},
                               "applied": {"retrieval": {"params": params, "relevance_score": relevance, "token_cost": cost}}}}
    return {"agentId": "cto", "timestamp": when, "executionMeta": json.dumps(meta), "humanAction": action}


def history_from(the_world, tier, query_type, n=40, seed=3, start=NOW - timedelta(days=20)):
    rng, rows = random.Random(seed), []
    for i in range(n):
        params = g.normalize_params({"top_k": rng.randint(2, 8)}, tier)
        relevance, cost = the_world(params, rng)
        rows.append(audit_row((start + timedelta(hours=i)).isoformat(), tier, query_type, params, relevance, cost))
    return rows


class EngineHarness(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        self.store = oe.ParamStore(folder / "orchestration_params.json")
        self.optimizer = g.GaussianOptimizer(folder / "gaussian_optimizer.json")
        self.audit = []
        self.history = []
        self.engine = oe.OptimizationEngine(store=self.store, history=lambda: self.history, audit=self.audit.append, claims=lambda: {}, gaussian=self.optimizer)
        env = mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "off"})
        env.start()
        self.addCleanup(env.stop)

    def learn(self):
        return self.engine.learn(now=NOW)


class TheDailyCycleStoresTunedParametersTests(EngineHarness):
    def test_the_cycle_turns_audit_rows_into_a_tuned_rag_and_memory_config_per_tier_and_query_type(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        summary = self.learn()
        self.assertEqual(summary["gaussian"]["harvested"], 40)
        self.assertEqual(summary["gaussian"]["tuned"], len(g.OPTIMIZED_TIERS) * len(g.QUERY_TYPES))
        self.assertTrue(summary["gaussian"]["saved"])
        stored = self.store.load()
        rag = stored["rag_config"]["enterprise"]["strategic"]
        memory = stored["memory_config"]["enterprise"]["strategic"]
        self.assertEqual(rag["status"], "active")
        self.assertEqual(set(rag["params"]), {"top_k", "chunk_size", "similarity_threshold"})
        self.assertEqual(set(memory["params"]), {"salience_threshold", "decay_rate"})
        self.assertGreater(rag["params"]["top_k"], g.SPACE["top_k"][2] - 3)
        self.assertGreater(rag["confidence"], 0.90)
        self.assertEqual(stored["rag_config"].get("pro", {}), {})  # nothing was learned for the other tiers
        self.assertEqual(stored["rag_config"].get("consultation", {}), {})

    def test_the_engines_other_sections_are_left_exactly_as_found(self):
        data = self.store.load()
        data["rules"] = {"rule-1": {"id": "rule-1", "status": "active", "rule": "keep me"}}
        data["predictions"] = {"p1": {"id": "p1"}}
        data["sources"] = {"doc": {"factor": 0.9}}
        self.store.save(data)
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        self.learn()
        after = self.store.load()
        self.assertEqual((after["rules"], after["predictions"], after["sources"]), (data["rules"], data["predictions"], data["sources"]))

    def test_the_new_sections_are_in_the_stores_schema_and_an_old_file_still_loads(self):
        self.assertIn("rag_config", oe.PARAM_SECTIONS)
        self.assertIn("memory_config", oe.PARAM_SECTIONS)
        self.store.path.write_text(json.dumps({"version": 1, "constraints": {}, "sources": {}, "predictions": {}, "rules": {}}), encoding="utf-8")
        loaded = self.store.load()
        self.assertEqual((loaded["rag_config"], loaded["memory_config"]), ({}, {}))

    def test_a_second_cycle_reads_only_new_rows_so_nothing_is_counted_twice(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        self.learn()
        self.assertEqual(self.learn()["gaussian"]["harvested"], 0)
        self.assertEqual(len(self.optimizer.observations("enterprise", "strategic")), 40)

    def test_with_too_little_history_nothing_is_stored(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic", n=g.MIN_OBSERVATIONS - 5)
        summary = self.learn()
        self.assertEqual((summary["gaussian"]["changed"], summary["gaussian"]["saved"]), ([], False))
        self.assertEqual(self.store.load()["rag_config"], {})

    def test_shadow_mode_computes_and_logs_but_records_and_saves_nothing(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "shadow"}):
            summary = self.learn()
        self.assertEqual(self.store.load()["rag_config"], {})
        self.assertEqual(self.optimizer.observations("enterprise", "strategic"), [])
        self.assertFalse(summary["gaussian"]["saved"])

    def test_off_mode_skips_the_step_and_a_failing_step_never_costs_the_cycle(self):
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "off"}):
            self.assertNotIn("gaussian", self.learn())
        with mock.patch.object(g.GaussianOptimizer, "tune_parameters", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            summary = self.learn()
        self.assertEqual(summary["mode"], "on")
        self.assertTrue(any(e["decision"] == "gaussian_step_failed" for e in self.audit))


class FeedbackAndExpiryTests(EngineHarness):
    def test_a_reviewers_verdict_is_blended_into_the_runs_relevance(self):
        row = audit_row(NOW.isoformat(), "enterprise", "strategic", {"top_k": 4}, 0.80, 900, action="Rejected")
        self.assertAlmostEqual(oe.retrieval_observation(row)["relevance_score"], 0.80 * (1 - oe.FEEDBACK_WEIGHT))
        row["humanAction"] = "Approved"
        self.assertAlmostEqual(oe.retrieval_observation(row)["relevance_score"], 0.80 * (1 - oe.FEEDBACK_WEIGHT) + oe.FEEDBACK_WEIGHT)
        for action in ("Pending", None, "bogus"):
            row["humanAction"] = action
            self.assertEqual(oe.retrieval_observation(row)["relevance_score"], 0.80, action)  # no verdict, no change

    def test_a_row_without_a_retrieval_record_a_label_or_an_optimized_tier_yields_nothing(self):
        good = audit_row(NOW.isoformat(), "enterprise", "strategic", {"top_k": 4}, 0.8, 900)
        self.assertIsNotNone(oe.retrieval_observation(good))
        meta = json.loads(good["executionMeta"])
        for change in (lambda m: m["chief_of_staff"]["applied"].pop("retrieval"), lambda m: m["chief_of_staff"]["plan"].pop("query_type"),
                       lambda m: m["chief_of_staff"]["plan"].update(user_tier="free"), lambda m: m["chief_of_staff"]["plan"].update(user_tier="internal"),
                       lambda m: m["chief_of_staff"]["applied"]["retrieval"].update(relevance_score=3), lambda m: m["chief_of_staff"]["applied"]["retrieval"].update(token_cost=-1)):
            broken = json.loads(json.dumps(meta))
            change(broken)
            self.assertIsNone(oe.retrieval_observation({**good, "executionMeta": json.dumps(broken)}))
        for junk in (None, "row", 5, {}, {"executionMeta": "{not json"}):
            self.assertIsNone(oe.retrieval_observation(junk))

    def test_tuned_parameters_are_read_back_while_fresh_and_not_after_they_expire(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        self.learn()
        tuned = self.engine.gaussian_for("enterprise", "strategic", now=NOW)
        self.assertIsNotNone(tuned)
        self.assertEqual(set(tuned["rag"]), {"top_k", "chunk_size", "similarity_threshold"})
        self.assertIsNone(self.engine.gaussian_for("enterprise", "strategic", now=NOW + timedelta(days=oe.GAUSSIAN_MAX_AGE_DAYS + 1)))  # a stopped job leaves no stale tuning
        self.assertIsNone(self.engine.gaussian_for("enterprise", "factual", now=NOW))  # another query type
        for tier in ("free", "internal", "bogus", None):
            self.assertIsNone(self.engine.gaussian_for(tier, "strategic", now=NOW), tier)

    def test_a_still_supported_entry_is_renewed_so_it_does_not_expire(self):
        self.history = history_from(HELPS_A_LOT, "enterprise", "strategic")
        self.learn()
        later = NOW + timedelta(days=oe.GAUSSIAN_MAX_AGE_DAYS - 2)
        self.engine.learn(now=later)
        self.assertIsNotNone(self.engine.gaussian_for("enterprise", "strategic", now=later + timedelta(days=oe.GAUSSIAN_MAX_AGE_DAYS - 2)))

    def test_a_hand_edited_store_cannot_widen_anything_a_request_uses(self):
        data = self.store.load()
        data["rag_config"] = {"enterprise": {"strategic": {"status": "active", "renewed_at": NOW.isoformat(), "params": {"top_k": 9999, "similarity_threshold": "high"}}}}
        self.store.save(data)
        with mock.patch.object(oe, "get_engine", return_value=self.engine):
            rag, _, record = cos._gaussian_config("strategic", "enterprise", ["cto"], False)
        self.assertEqual(rag, {"top_k": g.TIER_POLICY["enterprise"]["max_top_k"], "similarity_threshold": 0.0})  # clamped to the tier's cap; the junk threshold became the default
        self.assertEqual(cto_agent.tuned_retrieval({"status": "ready", "rag_config": {"top_k": 9999, "similarity_threshold": "high"}}), {})  # and the CTO re-checks it


def seeded_store(engine, tier="enterprise", query_type="strategic", top_k=7, threshold=0.2, salience=0.45, age_days=0):
    """Put an ACTIVE tuned entry in the engine's store, as the daily job would have."""
    stamp = (NOW - timedelta(days=age_days)).isoformat()
    data = engine.store.load()
    facts = {"status": "active", "adopted_at": stamp, "renewed_at": stamp, "confidence": 0.95}
    data["rag_config"] = {tier: {query_type: {**facts, "params": {"top_k": top_k, "chunk_size": 500, "similarity_threshold": threshold}}}}
    data["memory_config"] = {tier: {query_type: {**facts, "params": {"salience_threshold": salience, "decay_rate": 0.0077}}}}
    engine.store.save(data)


class TheChiefOfStaffReadsTheTunedParametersTests(EngineHarness):
    def config(self, tier="enterprise", agents=("cto",), refused=False, query_type="strategic"):
        with mock.patch.object(oe, "get_engine", return_value=self.engine), mock.patch("app.orchestration.chief_of_staff.optimizer.get_engine", return_value=self.engine):
            return cos._gaussian_config(query_type, tier, list(agents), refused)

    def test_the_tuned_values_are_read_and_the_exact_log_line_is_written(self):
        seeded_store(self.engine)
        with self.assertLogs("app.orchestration.chief_of_staff", level="INFO") as logs:
            rag, memory, record = self.config()
        self.assertEqual(rag, {"top_k": 7, "similarity_threshold": 0.2})
        self.assertEqual(memory, {"salience_threshold": 0.45})
        self.assertEqual(record["decision"], "applied")
        self.assertIn("Gaussian Optimizer applied: top_k=7, threshold=0.2", " ".join(logs.output))

    def test_nothing_is_applied_for_a_tier_that_is_not_tuned_a_refused_request_or_when_off(self):
        seeded_store(self.engine)
        for tier in ("free", "internal"):
            self.assertEqual(self.config(tier=tier)[0], {}, tier)
        self.assertEqual(self.config(refused=True)[0], {})
        self.assertEqual(self.config(agents=())[0], {})
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "off"}):
            self.assertEqual(self.config()[2]["decision"], "skipped")

    def test_nothing_is_applied_when_nothing_was_tuned_or_the_entry_has_expired(self):
        self.assertEqual(self.config()[2]["decision"], "withheld")
        seeded_store(self.engine, age_days=oe.GAUSSIAN_MAX_AGE_DAYS + 5)
        with mock.patch.object(oe, "_now", return_value=NOW):
            self.assertEqual(self.config()[2]["decision"], "withheld")

    def test_shadow_mode_reads_and_logs_but_applies_nothing(self):
        seeded_store(self.engine)
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "shadow"}):
            rag, memory, record = self.config()
        self.assertEqual((rag, memory, record["decision"]), ({}, {}, "shadow"))

    def test_a_broken_engine_leaves_the_baseline_and_never_raises(self):
        with mock.patch("app.orchestration.chief_of_staff.optimizer.get_engine", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            rag, memory, record = cos._gaussian_config("strategic", "enterprise", ["cto"], False)
        self.assertEqual((rag, memory, record["decision"]), ({}, {}, "skipped"))

    def test_the_plan_carries_the_tuned_parameters_and_the_note(self):
        seeded_store(self.engine)
        classified = cos.Classification("strategic", "llm", False, 1) if hasattr(cos, "Classification") else None
        with mock.patch("app.orchestration.chief_of_staff.optimizer.get_engine", return_value=self.engine), \
                mock.patch.object(cos, "classify", return_value=classified or mock.Mock(query_type="strategic", source="llm", high_risk=False, llm_calls=1)), \
                mock.patch.object(cos, "_decompose", return_value=([], "simple", 0)):
            plan = cos.orchestrate_request("Design the 5-year architecture of the orchestration layer", "enterprise", [])
        self.assertEqual((plan["rag_config"], plan["memory_config"]), ({"top_k": 7, "similarity_threshold": 0.2}, {"salience_threshold": 0.45}))
        self.assertEqual(plan["gaussian"]["decision"], "applied")
        self.assertIn("Gaussian Optimizer applied: top_k=7, threshold=0.2.", plan["notes"])
        json.dumps(plan)  # still plain JSON


class TheTunedValuesReachRetrievalAndTheMemoryGateTests(unittest.TestCase):
    LESSON = {"title": "Feeding", "insight": "Never feed shrimp after dark in summer because DO falls below 4 mg/L overnight."}

    def matches(self, *scores):
        return [{"id": str(i), "score": s, "metadata": {"text": f"excerpt {i}", "source_file": "x.pdf", "document_type": "other"}} for i, s in enumerate(scores)]

    def retrieve(self, **kwargs):
        from app.rag import retrieval

        search = mock.AsyncMock(return_value=self.matches(0.9, 0.5, 0.2))
        with mock.patch.object(retrieval, "_search", search), mock.patch.object(retrieval.embeddings, "is_configured", return_value=True), \
                mock.patch.object(retrieval.vector_db, "is_configured", return_value=True):
            return asyncio.run(retrieval.retrieve_context_with_sources("q", **kwargs)), search

    def test_the_threshold_drops_weak_matches_and_top_k_is_passed_to_the_search(self):
        result, search = self.retrieve(top_k=7, similarity_threshold=0.4)
        self.assertEqual(len(result.sources), 2)  # 0.9 and 0.5 stay; 0.2 is below the threshold
        self.assertEqual(search.await_args.args, ("q", 7))

    def test_with_no_threshold_retrieval_is_exactly_what_it_always_was(self):
        result, search = self.retrieve()
        self.assertEqual(len(result.sources), 3)
        self.assertEqual(search.await_args.args, ("q", 5))
        for bad in (0, -1, 1.5, "0.4", True, float("nan")):
            self.assertEqual(len(self.retrieve(similarity_threshold=bad)[0].sources), 3, repr(bad))  # an unusable value is ignored, never trusted

    def test_a_tuned_salience_floor_can_only_tighten_the_write_gate(self):
        self.assertTrue(mc.should_save_memory("strategic", "cao", self.LESSON))
        self.assertFalse(mc.should_save_memory("strategic", "cao", self.LESSON, salience_floor=1.01))  # a high floor refuses a real lesson
        self.assertTrue(mc.should_save_memory("strategic", "cao", self.LESSON, salience_floor=0.0))  # a LOW floor can never loosen the policy's own 0.30
        self.assertFalse(mc.should_save_memory("strategic", "cao", {"insight": "ok"}, salience_floor=0.0))  # still refused: below the policy floor
        for junk in (None, "high", True, float("nan")):
            self.assertTrue(mc.should_save_memory("strategic", "cao", self.LESSON, salience_floor=junk), repr(junk))

    def test_the_floor_never_opens_a_gate_that_the_query_type_keeps_shut(self):
        for query_type in ("routine_code", "chitchat", "factual", "analytical"):
            self.assertFalse(mc.should_save_memory(query_type, "cao", self.LESSON, salience_floor=0.0), query_type)

    def test_the_cto_passes_only_valid_tuned_arguments_and_nothing_without_a_plan(self):
        ready = {"status": "ready", "rag_config": {"top_k": 7, "similarity_threshold": 0.2}}
        self.assertEqual(cto_agent.tuned_retrieval(ready), {"top_k": 7, "similarity_threshold": 0.2})
        for bad in (None, "plan", {"status": "refused", "rag_config": {"top_k": 7}}, {"status": "ready"}, {"status": "ready", "rag_config": "x"},
                    {"status": "ready", "rag_config": {"top_k": 0, "similarity_threshold": 0}}, {"status": "ready", "rag_config": {"top_k": True}}):
            self.assertEqual(cto_agent.tuned_retrieval(bad), {}, repr(bad))
        self.assertEqual(cto_agent.tuned_retrieval({"status": "ready", "rag_config": {"top_k": cto_agent.MAX_TUNED_TOP_K + 1}}), {})

    def test_the_cto_hands_the_tuned_top_k_and_threshold_to_the_library_search(self):
        from app.rag.retrieval import RetrievalResult

        fetch = mock.AsyncMock(return_value=RetrievalResult())
        with mock.patch("app.rag.retrieval.retrieve_context_with_sources", fetch):
            asyncio.run(cto_agent._build_system_prompt("what is the best stocking density for tilapia", True, {"top_k": 7, "similarity_threshold": 0.2}))
            self.assertEqual(fetch.await_args.kwargs, {"top_k": 7, "similarity_threshold": 0.2})
            fetch.reset_mock()
            asyncio.run(cto_agent._build_system_prompt("what is the best stocking density for tilapia", True))
            self.assertEqual((fetch.await_args.args, fetch.await_args.kwargs), (("what is the best stocking density for tilapia",), {}))  # no plan: the call it always made


class TheCtoRecordFeedsTheEnginesHarvestTests(unittest.TestCase):
    SOURCES = [mock.Mock(score=0.8), mock.Mock(score=0.6)]

    def test_the_record_holds_the_params_used_the_mean_similarity_and_an_estimated_cost(self):
        record = cto_agent.retrieval_record(self.SOURCES, "x" * 4000, {"top_k": 7, "similarity_threshold": 0.2})
        self.assertEqual(record, {"params": {"top_k": 7, "similarity_threshold": 0.2}, "relevance_score": 0.7, "token_cost": 1000})
        self.assertEqual(cto_agent.retrieval_record(self.SOURCES, "", {})["params"], {"top_k": 5, "similarity_threshold": 0.0})  # the defaults when nothing was tuned

    def test_nothing_retrieved_or_bad_scores_leave_no_record_and_never_raise(self):
        for sources in ([], [mock.Mock(score=None)], [mock.Mock(score=True)], None, "x"):
            self.assertIsNone(cto_agent.retrieval_record(sources, "x", {}), repr(sources))

    def test_a_record_the_cto_wrote_is_read_back_by_the_engine_as_an_observation(self):
        record = cto_agent.retrieval_record(self.SOURCES, "x" * 4000, {"top_k": 7})
        plan = {"status": "ready", "query_type": "strategic", "user_tier": "enterprise", "constraints": {}}
        meta = cto_agent.cos_meta(plan, cto_agent.ToolOutcome(), model_used="m", retrieval=record)
        row = {"agentId": "cto", "timestamp": NOW.isoformat(), "executionMeta": json.dumps({"chief_of_staff": meta}), "humanAction": None}
        found = oe.retrieval_observation(row)
        self.assertEqual((found["tier"], found["query_type"], found["params"]["top_k"], found["relevance_score"], found["token_cost"]), ("enterprise", "strategic", 7, 0.7, 1000))

    def test_a_run_without_retrieval_is_stored_exactly_as_before(self):
        meta = cto_agent.cos_meta({"status": "ready"}, cto_agent.ToolOutcome(), model_used="m")
        self.assertNotIn("retrieval", meta["applied"])


class TheModuleStaysWhereItWasMeantToBeTests(unittest.TestCase):
    def test_the_optimizer_is_pure_python_and_imports_no_agent_or_database(self):
        source = Path(g.__file__).read_text(encoding="utf-8")
        for needle in ("import numpy", "import scipy", "from app.agents", "from app.governance", "import requests", "anthropic", "openai"):
            self.assertNotIn(needle, source, needle)

    def test_the_default_state_file_is_under_backend_var_which_git_ignores_and_the_env_can_move_it(self):
        with mock.patch.dict(os.environ, {g.STATE_PATH_ENV: ""}):
            self.assertTrue(str(g.state_path()).replace("\\", "/").endswith("backend/var/gaussian_optimizer.json"))
        with mock.patch.dict(os.environ, {g.STATE_PATH_ENV: "/tmp/elsewhere.json"}):
            self.assertEqual(g.state_path(), Path("/tmp/elsewhere.json"))
        self.assertIn("backend/var/", (BACKEND_DIR.parent / ".gitignore").read_text(encoding="utf-8"))

    def test_an_engine_on_a_temporary_store_gets_a_temporary_optimizer_file(self):
        folder = Path(tempfile.mkdtemp())
        engine = oe.OptimizationEngine(store=oe.ParamStore(folder / "p.json"), history=lambda: [], audit=lambda e: None, claims=lambda: {})
        with mock.patch.dict(os.environ, {g.STATE_PATH_ENV: ""}):
            self.assertEqual(engine.gaussian.path, folder / "gaussian_optimizer.json")


if __name__ == "__main__":
    unittest.main()
