"""
The Gaussian Optimizer's DURABLE STATE (app/governance/gaussian_state_store.py, tables GaussianState and GaussianHarvestState) and the ENABLE_GAUSSIAN_RAG_OPTIMIZATION flag
(Part 1 of the Gaussian RAG sweep, backlog B-071).

    cd backend; python -m unittest tests.test_gaussian_state_store

Groups: (1) the flag and the effective tiers, pure; (2) the internal tier through the optimizer, the engine and the Chief of Staff; (3) the safe store wrapper on an in-memory
stand-in: cache, failure cooldown, missing table; (4) the SQL through a recording connection, and the allow-list that keeps text out of the tables; (5) the optimizer on that store;
(6) the engine's PgParamStore and the daily cycle on that store; (7) the REAL local database (skipped unless the add_gaussian_rag_state migration is applied there; never Neon).

What these tests cannot show: that the SQL runs on the production database (Neon), that the migration has been applied there, or how the 15 second read cache behaves under real load.
"""

import contextlib
import copy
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

from app.governance import db  # noqa: E402
from app.governance import gaussian_state_store as gss  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import gaussian_optimizer as g  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from tests.test_gaussian_optimizer import HELPS_A_LOT, HURTS, NOW, SATURATED, history_from, seeded_store, trained  # noqa: E402
from tests.test_learned_state_store import FakeState  # noqa: E402

FLAG, MODE = g.GAUSSIAN_RAG_ENV, oe.MODE_ENV
TODAYS_TIERS = ("pro", "enterprise", "consultation")
STAMP = "2026-12-19T10:00:00"
MOMENT = datetime(2026, 12, 19, 10, 0, 0)
GONE = RuntimeError({"C": "57P01", "M": "terminating connection"})  # the database is down
NO_TABLE = RuntimeError({"C": "42P01", "M": 'relation "GaussianState" does not exist'})


def obs(top_k=4, relevance=0.6, cost=900.0, at=STAMP):
    return {"params": {"top_k": top_k}, "relevance": relevance, "cost": cost, "at": at}


def item(tier="enterprise", query_type="strategic", top_k=4):
    return {"params": {"top_k": top_k}, "relevance_score": 0.6, "token_cost": 900, "tier": tier, "query_type": query_type}


class Env(unittest.TestCase):
    """Every test starts with BOTH switches unset (their defaults: the flag off, the optimizer on) and the memory step off, so no test reaches a database."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {mc.MODE_ENV: "off"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (FLAG, MODE):
            os.environ.pop(name, None)

    @staticmethod
    def switches(flag=None, mode=None):
        for name, value in ((FLAG, flag), (MODE, mode)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class FakeModule:
    """An in-memory stand-in for the gaussian_state_store MODULE (what GaussianStateStore calls): the same four functions, a call log and a switchable failure."""

    def __init__(self, fail=None):
        self.observations, self.harvested, self.rag, self.memory = {}, None, {}, {}
        self.fail, self.loads, self.saved = fail, 0, []

    @staticmethod
    def is_missing_table(exc):
        return gss.is_missing_table(exc)

    def load_all(self):
        self.loads += 1
        if self.fail:
            raise self.fail
        return copy.deepcopy(self.observations), self.harvested, copy.deepcopy(self.rag), copy.deepcopy(self.memory)

    def save_observations(self, observations, harvested_until=None):
        if self.fail:
            raise self.fail
        self.saved.append(("observations", sorted(observations), harvested_until))
        for key, rows in observations.items():
            self.observations[key] = gss.clean_observations(rows)
        if harvested_until:
            self.harvested = harvested_until
        return len(observations)

    def save_configs(self, rag, memory, keys):
        if self.fail:
            raise self.fail
        self.saved.append(("configs", list(keys)))
        for tier, query_type in keys:
            for source, target in ((rag, self.rag), (memory, self.memory)):
                entry = gss.clean_entry(((source or {}).get(tier) or {}).get(query_type))
                if entry is not None:
                    target.setdefault(tier, {})[query_type] = entry
        return len(keys)


# ================================================================================================ 1. THE FLAG AND THE EFFECTIVE TIERS (pure)
class TheFlagTests(Env):
    def test_it_is_off_by_default_and_has_the_documented_name(self):
        self.assertEqual(FLAG, "ENABLE_GAUSSIAN_RAG_OPTIMIZATION")
        self.assertFalse(g.rag_flag_on())
        self.assertEqual(g.active_tiers(), TODAYS_TIERS)

    def test_exactly_on_true_1_and_yes_turn_it_on(self):
        for value in ("on", "true", "1", "yes", " TRUE ", "On"):
            self.switches(flag=value)
            self.assertTrue(g.rag_flag_on(), value)
        for value in ("", "0", "false", "off", "enabled", "tru", "y"):
            self.switches(flag=value)
            self.assertFalse(g.rag_flag_on(), value)

    def test_the_optimizer_off_keeps_the_extension_off_whatever_its_own_flag_says(self):
        for mode, expected in (("off", False), ("nonsense", False), ("", True), ("on", True), ("shadow", True), ("ON", True)):
            self.switches(flag="true", mode=mode)
            self.assertEqual(g.rag_flag_on(), expected, mode)

    def test_the_flags_reading_of_the_optimizer_mode_agrees_with_the_engines_own(self):
        for value in (None, "", "  ", "on", "shadow", "off", "ON", " Shadow ", "nonsense", "1", "true"):
            self.switches(flag="true", mode=value)
            self.assertEqual(g._optimizer_not_off(), oe.mode() != "off", repr(value))

    def test_the_parameter_names_the_store_allows_are_the_optimizers_own(self):
        self.assertEqual(gss.PARAM_NAMES, g.NAMES)


class TheEffectiveTiersTests(Env):
    def test_with_the_flag_off_the_tiers_are_exactly_todays_whatever_the_optimizer_says(self):
        for mode in (None, "on", "shadow", "off"):
            self.switches(mode=mode)
            self.assertEqual(oe.effective_optimized_tiers(), TODAYS_TIERS, mode)

    def test_with_the_flag_on_internal_is_added_unless_the_optimizer_is_off(self):
        for mode in (None, "on", "shadow"):
            self.switches(flag="true", mode=mode)
            self.assertEqual(oe.effective_optimized_tiers(), (*TODAYS_TIERS, "internal"), mode)
        self.switches(flag="true", mode="off")
        self.assertEqual(oe.effective_optimized_tiers(), TODAYS_TIERS)

    def test_the_module_constants_do_not_change_with_the_flag(self):
        self.switches(flag="true")
        self.assertEqual(g.OPTIMIZED_TIERS, TODAYS_TIERS)
        self.assertEqual(tuple(g.TIER_POLICY), TODAYS_TIERS)
        self.assertEqual(oe.OPTIMIZATION_TIERS, frozenset({"enterprise", "consultation"}))  # the tiers whose CONSTRAINTS are tightened: a different list, untouched

    def test_no_tier_is_mapped_to_another(self):
        self.switches(flag="true")
        self.assertEqual(set(g.active_tiers()), {*TODAYS_TIERS, "internal"})
        for other in ("free", "external", "Internal", "internal ", "", None, 5):
            self.assertIsNone(g.policy_for(other), repr(other))
        self.assertIs(g.policy_for("pro"), g.TIER_POLICY["pro"])
        self.assertIs(g.policy_for("internal"), g.INTERNAL_TIER_POLICY)

    def test_internal_has_no_policy_with_the_flag_off(self):
        self.assertIsNone(g.policy_for("internal"))

    def test_the_internal_policy_never_spends_more_and_matches_enterprise_otherwise(self):
        self.assertFalse(g.INTERNAL_TIER_POLICY["may_spend_more"])
        for key in ("cost_weight", "max_top_k"):
            self.assertEqual(g.INTERNAL_TIER_POLICY[key], g.TIER_POLICY["enterprise"][key])

    def test_the_starvation_premise_still_holds_the_cto_runs_on_the_internal_tier(self):
        from app.api import cto as cto_api

        self.assertEqual(cto_api.COS_PILOT_TIER, "internal")
        self.assertNotIn("internal", g.OPTIMIZED_TIERS)


# ================================================================================================ 2. THE INTERNAL TIER THROUGH THE OPTIMIZER, THE ENGINE AND THE CHIEF OF STAFF
class TheInternalTierInTheOptimizerTests(Env):
    @staticmethod
    def optimizer():
        return g.GaussianOptimizer(Path(tempfile.mkdtemp()) / "g.json")

    def test_flag_off_an_internal_observation_is_refused_as_it_is_today(self):
        opt = self.optimizer()
        self.assertFalse(opt.record_outcome({"top_k": 4}, 0.5, 900, tier="internal", query_type="strategic"))
        self.assertEqual(opt.record_batch([item("internal")]), 0)
        self.assertFalse(opt.path.exists())
        result = opt.tune_parameters("internal", "strategic", {"top_k": 3})
        self.assertFalse(result["changed"])
        self.assertIn("not an optimized tier", result["reason"])

    def test_flag_off_normalising_for_internal_is_what_it_always_was(self):
        self.assertEqual(g.normalize_params({"top_k": 10}, "internal")["top_k"], 10)  # not a tuned tier: no cap

    def test_flag_on_internal_is_stored_and_capped_like_enterprise(self):
        self.switches(flag="true")
        opt = self.optimizer()
        self.assertTrue(opt.record_outcome({"top_k": 10}, 0.5, 900, tier="internal", query_type="strategic"))
        self.assertEqual(opt.observations("internal", "strategic")[0]["params"]["top_k"], 8)

    def test_flag_on_internal_may_tighten_but_never_spends_more(self):
        self.switches(flag="true")
        for the_world in (HELPS_A_LOT, SATURATED, HURTS):
            result = trained("internal", "factual", the_world).tune_parameters("internal", "factual", {"top_k": 3})
            for name in ("top_k", "chunk_size"):
                self.assertLessEqual(result["params"][name], result["current"][name], (name, result))
            for name in ("similarity_threshold", "salience_threshold"):
                self.assertGreaterEqual(result["params"][name], result["current"][name], (name, result))
            if result["changed"]:
                self.assertLessEqual(result["predicted"]["cost_change_pct"], 0.0)


class DurableHarness(Env):
    """An engine on a PgParamStore whose three Postgres stand-ins are in memory: learned_state_store (FakeState), the Gaussian module (FakeModule) and the safe wrapper over it."""

    def setUp(self):
        super().setUp()
        self.module, self.state, self.history, self.audit = FakeModule(), FakeState(), [], []
        self.gstore = gss.GaussianStateStore(self.module)
        self.folder = Path(tempfile.mkdtemp())
        self.build(self.folder)

    def build(self, folder):
        """A 'redeployed' process: a new store and engine on a fresh, EMPTY folder, the same Postgres."""
        self.folder = folder
        self.store = oe.PgParamStore(folder / "params.json", state=self.state, gaussian_state=self.gstore)
        self.engine = oe.OptimizationEngine(store=self.store, history=lambda: self.history, audit=self.audit.append, claims=lambda: {})

    def plan_config(self, tier="internal", query_type="strategic"):
        with mock.patch("app.orchestration.chief_of_staff.optimizer.get_engine", return_value=self.engine), mock.patch.object(oe, "_now", return_value=NOW):
            return cos._gaussian_config(query_type, tier, ["cto"], False)


class TheInternalTierInTheEngineAndTheChiefOfStaffTests(DurableHarness):
    def row(self):
        return history_from(SATURATED, "internal", "factual", n=1)[0]

    def test_flag_off_an_internal_audit_row_teaches_nothing_and_nothing_is_tuned(self):
        self.assertIsNone(oe.retrieval_observation(self.row()))
        seeded_store(self.engine, tier="internal")
        with mock.patch.object(oe, "_now", return_value=NOW):
            self.assertIsNone(self.engine.gaussian_for("internal", "strategic"))
        rag, memory, record = self.plan_config()
        self.assertEqual((rag, memory, record["decision"]), ({}, {}, "skipped"))
        self.assertIn("does not tune the internal tier", record["reason"])

    def test_flag_on_an_internal_audit_row_is_a_training_observation(self):
        self.switches(flag="true")
        found = oe.retrieval_observation(self.row())
        self.assertEqual((found["tier"], found["query_type"]), ("internal", "factual"))
        observations, newest = oe.harvest_observations([self.row()], None)
        self.assertEqual(len(observations), 1)

    def test_flag_on_but_the_optimizer_off_an_internal_row_teaches_nothing(self):
        self.switches(flag="true", mode="off")
        self.assertIsNone(oe.retrieval_observation(self.row()))

    def test_flag_on_the_chief_of_staff_applies_a_tuned_internal_entry_capped_at_the_tiers_limit(self):
        self.switches(flag="true")
        seeded_store(self.engine, tier="internal", top_k=10, threshold=0.2)
        rag, memory, record = self.plan_config()
        self.assertEqual((record["decision"], rag), ("applied", {"top_k": g.INTERNAL_TIER_POLICY["max_top_k"], "similarity_threshold": 0.2}))

    def test_flag_on_shadow_mode_reads_and_logs_but_applies_nothing(self):
        self.switches(flag="true", mode="shadow")
        seeded_store(self.engine, tier="internal")
        rag, memory, record = self.plan_config()
        self.assertEqual((rag, memory, record["decision"]), ({}, {}, "shadow"))

    def test_flag_on_the_optimizer_off_the_reason_is_the_optimizer_not_the_tier(self):
        self.switches(flag="true", mode="off")
        record = self.plan_config()[2]
        self.assertEqual((record["decision"], record["reason"]), ("skipped", "the optimizer is switched off"))

    def test_a_tier_that_is_not_tuned_is_still_skipped_with_the_flag_on(self):
        self.switches(flag="true")
        seeded_store(self.engine, tier="internal")
        for tier in ("free", "external"):
            self.assertEqual(self.plan_config(tier=tier)[0], {}, tier)

    def test_turning_the_flag_on_does_not_import_what_the_file_holds_and_off_again_brings_it_back(self):
        seeded_store(self.engine, tier="enterprise")  # flag off: written to the file
        self.assertEqual(self.plan_config(tier="enterprise")[2]["decision"], "applied")
        self.switches(flag="true")  # Postgres is the authority now, and it is empty: nothing tuned yet, the file's entry is not looked at
        self.assertEqual(self.plan_config(tier="enterprise")[2]["decision"], "withheld")
        self.switches()  # rollback: the flag off again, the file's entry is served as before
        self.assertEqual(self.plan_config(tier="enterprise")[2]["decision"], "applied")

    def test_with_postgres_down_the_file_carries_the_tuned_entry_and_the_plan_still_gets_it(self):
        self.switches(flag="true")
        self.module.fail = GONE
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            seeded_store(self.engine, tier="internal")
            self.assertEqual(self.plan_config()[2]["decision"], "applied")
        self.assertEqual(self.module.rag, {})  # nothing reached Postgres
        self.assertIn("internal", json.loads(self.store.path.read_text(encoding="utf-8"))["rag_config"])

    def test_the_tuned_entry_flows_from_the_store_through_the_plan_to_the_ctos_retrieval_arguments(self):
        from app.agents import cto_agent

        self.switches(flag="true")
        seeded_store(self.engine, tier="internal", top_k=6, threshold=0.25)
        rag = self.plan_config()[0]
        self.assertEqual(cto_agent.tuned_retrieval({"status": "ready", "rag_config": rag}), {"top_k": 6, "similarity_threshold": 0.25})
        self.assertEqual(self.module.rag["internal"]["strategic"]["params"]["top_k"], 6)  # and it is in Postgres, not only in this process
        self.build(Path(tempfile.mkdtemp()))  # a redeploy
        self.assertEqual(self.plan_config()[0], rag)


# ================================================================================================ 3. THE SAFE STORE WRAPPER
class TheStoreWrapperTests(Env):
    def setUp(self):
        super().setUp()
        self.module = FakeModule()
        self.store = gss.GaussianStateStore(self.module)

    def test_an_empty_database_answers_nothing_learned_not_unusable(self):
        self.assertEqual(self.store.load(), {"observations": {}, "harvested_until": None})
        self.assertEqual(self.store.load_configs(), ({}, {}))

    def test_reads_are_cached_and_the_cache_expires(self):
        self.store.load()
        self.store.load_configs()
        self.assertEqual(self.module.loads, 1)
        with mock.patch.object(gss.time, "monotonic", return_value=gss.time.monotonic() + self.store.CACHE_SECONDS + 1):
            self.store.load()
        self.assertEqual(self.module.loads, 2)

    def test_a_read_is_a_private_copy(self):
        self.module.observations = {"pro|factual": [obs()]}
        first = self.store.load()
        first["observations"]["pro|factual"].clear()
        self.assertEqual(len(self.store.load()["observations"]["pro|factual"]), 1)

    def test_a_write_clears_the_cache_so_the_next_read_sees_it(self):
        self.store.load()
        self.assertTrue(self.store.save_observations({"pro|factual": [obs()]}, STAMP))
        loaded = self.store.load()
        self.assertEqual((len(loaded["observations"]["pro|factual"]), loaded["harvested_until"]), (1, STAMP))
        self.assertEqual(self.module.loads, 2)

    def test_a_failing_database_answers_none_and_false_never_raises_and_is_not_asked_again_during_the_cooldown(self):
        self.module.fail = GONE
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            self.assertIsNone(self.store.load())
        self.assertIsNone(self.store.load())
        self.assertIsNone(self.store.load_configs())
        self.assertFalse(self.store.save_observations({"pro|factual": [obs()]}))
        self.assertFalse(self.store.save_configs({}, {}, [("pro", "factual")]))
        self.assertEqual((self.module.loads, self.module.saved), (1, []))

    def test_after_the_cooldown_it_tries_again_and_recovers(self):
        self.module.fail = GONE
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            self.store.load()
        self.module.fail, self.module.observations = None, {"pro|factual": [obs()]}
        with mock.patch.object(gss.time, "monotonic", return_value=gss.time.monotonic() + self.store.FAILURE_COOLDOWN_SECONDS + 1):
            self.assertEqual(list(self.store.load()["observations"]), ["pro|factual"])

    def test_a_missing_table_is_said_once_with_the_migration_name_and_is_a_fallback_not_an_error(self):
        self.module.fail = NO_TABLE
        with self.assertLogs("app.governance.gaussian_state_store", level="WARNING") as logs:
            self.assertIsNone(self.store.load())
            self.assertIsNone(self.store.load())
        self.assertEqual(sum("do not exist" in line for line in logs.output), 1)
        self.assertIn("add_gaussian_rag_state", " ".join(logs.output))
        self.assertEqual(gss.MIGRATION_NAME, "add_gaussian_rag_state")

    def test_any_kind_of_failure_is_absorbed(self):
        for failure in (ValueError("x"), KeyError("x"), OSError("x"), RuntimeError()):
            store = gss.GaussianStateStore(FakeModule(fail=failure))
            with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
                self.assertIsNone(store.load())

    def test_with_no_database_configured_and_no_stand_in_it_is_unusable_and_touches_nothing(self):
        store = gss.GaussianStateStore()
        with mock.patch.object(db, "is_configured", return_value=False), mock.patch.object(db, "transaction") as transaction:
            self.assertIsNone(store.load())
            self.assertIsNone(store.load_configs())
            self.assertFalse(store.save_observations({"pro|factual": [obs()]}, STAMP))
            self.assertFalse(store.save_configs({}, {}, []))
        transaction.assert_not_called()

    def test_by_default_it_talks_to_this_module_and_the_shared_instance_can_be_replaced(self):
        self.assertIs(gss.GaussianStateStore().state, gss)
        self.assertIs(gss.get_store(), gss.get_store())
        first = gss.get_store()
        self.assertIsNot(gss.reset_store(), first)
        gss.reset_store()

    def test_configs_round_trip_and_a_missing_half_keeps_the_other(self):
        rag = {"internal": {"factual": {"status": "active", "params": {"top_k": 3}}}}
        memory = {"internal": {"factual": {"status": "active", "params": {"salience_threshold": 0.4}}}}
        self.assertTrue(self.store.save_configs(rag, memory, [("internal", "factual")]))
        self.assertEqual(self.store.load_configs(), (rag, memory))
        self.assertTrue(self.store.save_configs({"internal": {"factual": {"status": "retired", "params": {"top_k": 2}}}}, {}, [("internal", "factual")]))
        loaded_rag, loaded_memory = self.store.load_configs()
        self.assertEqual((loaded_rag["internal"]["factual"]["status"], loaded_memory), ("retired", memory))


# ================================================================================================ 4. THE SQL AND THE ALLOW-LIST
class RecordingConnection:
    def __init__(self, rows_by_table=None, fail=None):
        self.rows_by_table, self.fail, self.statements, self.committed, self.rolled_back, self.description, self._rows = rows_by_table or {}, fail, [], False, False, None, []

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        if self.fail:
            raise self.fail
        self.statements.append((" ".join(sql.split()), tuple(params)))
        if sql.lstrip().upper().startswith("SELECT"):
            table = gss.HARVEST_TABLE if f'"{gss.HARVEST_TABLE}"' in sql else gss.STATE_TABLE
            self._rows = self.rows_by_table.get(table, [])
            self.description = [(name,) for name in (self._rows[0] if self._rows else {"x": 0})]

    def fetchall(self):
        return [tuple(row.values()) for row in self._rows]


def through(conn, function, *args):
    @contextlib.contextmanager
    def transaction():
        try:
            yield conn
        except BaseException:
            conn.rolled_back = True
            raise
        conn.committed = True

    with mock.patch.object(db, "transaction", transaction):
        return function(*args)


class TheSqlTests(unittest.TestCase):
    def test_saving_observations_and_the_watermark_is_one_transaction_of_upserts(self):
        conn = RecordingConnection()
        written = through(conn, gss.save_observations, {"pro|factual": [obs()], "internal|strategic": [obs(2)]}, STAMP, MOMENT)
        self.assertEqual(written, 3)
        self.assertEqual([s.split()[0] for s, _ in conn.statements], ["INSERT"] * 3)
        self.assertTrue(all("ON CONFLICT" in s for s, _ in conn.statements))
        self.assertTrue(conn.committed)
        self.assertEqual(conn.statements[-1][1][:2], (gss.HARVEST_KEY, STAMP))

    def test_a_failure_rolls_back_so_the_watermark_cannot_run_ahead_of_the_observations(self):
        class FailsOnTheMarker(RecordingConnection):
            def execute(self, sql, params=()):
                if gss.HARVEST_TABLE in sql:
                    raise GONE
                super().execute(sql, params)

        conn = FailsOnTheMarker()
        with self.assertRaises(RuntimeError):
            through(conn, gss.save_observations, {"pro|factual": [obs()]}, STAMP, MOMENT)
        self.assertEqual((conn.committed, conn.rolled_back), (False, True))

    def test_with_no_watermark_given_none_is_written(self):
        conn = RecordingConnection()
        through(conn, gss.save_observations, {"pro|factual": [obs()]}, None, MOMENT)
        self.assertFalse(any(gss.HARVEST_TABLE in s for s, _ in conn.statements))

    def test_a_bad_key_is_skipped_and_nothing_is_a_delete(self):
        conn = RecordingConnection()
        through(conn, gss.save_observations, {"nonsense": [obs()], "a|b|c": [obs()], "|x": [obs()], "pro|factual": [obs()]}, None, MOMENT)
        self.assertEqual(len(conn.statements), 1)
        for sql in (gss._UPSERT_OBSERVATIONS, gss._UPSERT_CONFIGS, gss._UPSERT_HARVEST):
            self.assertTrue(sql.startswith("INSERT INTO"))
        through(conn, gss.load_all)
        self.assertEqual({s.split()[0] for s, _ in conn.statements}, {"INSERT", "SELECT"})

    def test_an_upsert_keeps_the_first_creation_time_and_a_config_write_keeps_the_other_half(self):
        self.assertNotIn('"createdAt"=EXCLUDED', gss._UPSERT_OBSERVATIONS + gss._UPSERT_CONFIGS)
        self.assertIn('COALESCE(EXCLUDED."ragConfig"', gss._UPSERT_CONFIGS)
        self.assertIn('COALESCE(EXCLUDED."memoryConfig"', gss._UPSERT_CONFIGS)

    def test_values_are_bound_parameters_never_part_of_the_sql(self):
        conn = RecordingConnection()
        evil = "x'); DROP TABLE \"GaussianState\"; --"
        through(conn, gss.save_observations, {"pro|factual": [obs()]}, evil, MOMENT)
        for sql, params in conn.statements:
            self.assertNotIn("DROP", sql)
        self.assertEqual(conn.statements[-1][1][1], evil[:40])  # the marker is text bound as a parameter, cut to its bound

    def test_saving_configs_writes_only_the_pairs_asked_for_and_skips_empty_ones(self):
        conn = RecordingConnection()
        rag = {"internal": {"factual": {"status": "active", "params": {"top_k": 3}}, "strategic": {"status": "active"}}}
        written = through(conn, gss.save_configs, rag, {}, [("internal", "factual"), ("internal", "chitchat"), (None, "x")], MOMENT)
        self.assertEqual((written, len(conn.statements)), (1, 1))

    def test_loading_reads_both_tables_in_one_transaction_and_returns_clean_entries(self):
        state_row = {"tier": "internal", "queryType": "factual", "observations": [obs(), {"params": {"top_k": 1}, "relevance": "bad", "cost": 1}], "ragConfig": {"status": "active", "params": {"top_k": 3}},
                     "memoryConfig": None}
        conn = RecordingConnection({gss.STATE_TABLE: [state_row], gss.HARVEST_TABLE: [{"harvestedUntil": STAMP}]})
        observations, harvested, rag, memory = through(conn, gss.load_all)
        self.assertEqual((list(observations), len(observations["internal|factual"]), harvested), (["internal|factual"], 1, STAMP))
        self.assertEqual((rag["internal"]["factual"]["params"], memory), ({"top_k": 3}, {}))
        self.assertEqual([s.split()[0] for s, _ in conn.statements], ["SELECT", "SELECT"])
        self.assertTrue(conn.committed)

    def test_loading_an_empty_database_is_empty(self):
        self.assertEqual(through(RecordingConnection(), gss.load_all), ({}, None, {}, {}))

    def test_jsonb_text_is_accepted_and_junk_is_nothing(self):
        row = {"tier": "pro", "queryType": "factual", "observations": json.dumps([obs()]), "ragConfig": "not json", "memoryConfig": None}
        observations, _, rag, _ = through(RecordingConnection({gss.STATE_TABLE: [row]}), gss.load_all)
        self.assertEqual((len(observations["pro|factual"]), rag), (1, {}))

    def test_only_postgres_42p01_is_a_missing_table(self):
        self.assertTrue(gss.is_missing_table(NO_TABLE))
        for other in (RuntimeError({"C": "42703"}), GONE, RuntimeError("boom"), RuntimeError()):
            self.assertFalse(gss.is_missing_table(other))


class NothingButNumbersAndLabelsIsStoredTests(unittest.TestCase):
    SECRET = "What is our ammonia plan for pond 3? <private excerpt> sk-live-abc123"

    def test_an_observation_keeps_only_its_four_fields_and_only_numbers_in_params(self):
        dirty = {"params": {"top_k": 4, "query": self.SECRET, "similarity_threshold": float("nan"), "chunk_size": True}, "relevance": 0.5, "cost": 900, "at": STAMP,
                 "query": self.SECRET, "answer": self.SECRET, "excerpt": self.SECRET, "text": self.SECRET}
        clean = gss.clean_observation(dirty)
        self.assertEqual(clean, {"params": {"top_k": 4}, "relevance": 0.5, "cost": 900, "at": STAMP})
        self.assertNotIn("sk-live", json.dumps(clean))

    def test_a_row_without_a_usable_relevance_or_cost_is_dropped(self):
        for bad in (None, "x", [], {}, {"relevance": 0.5}, {"cost": 1}, {"relevance": "0.5", "cost": 1}, {"relevance": True, "cost": 1}, {"relevance": float("inf"), "cost": 1}):
            self.assertIsNone(gss.clean_observation(bad), repr(bad))

    def test_a_config_entry_keeps_only_the_documented_keys_and_no_free_text(self):
        entry = {"status": "active", "adopted_at": STAMP, "renewed_at": STAMP, "confidence": 0.95, "observations": 40, "predicted": {"relevance_gain": 0.1, "note": self.SECRET},
                 "params": {"top_k": 7, "prompt": self.SECRET}, "previous": {"top_k": 5}, "reason": self.SECRET, "query": self.SECRET, "nested": {"text": self.SECRET}}
        clean = gss.clean_entry(entry)
        self.assertEqual(set(clean), {"status", "adopted_at", "renewed_at", "confidence", "observations", "predicted", "params", "previous"})
        self.assertEqual((clean["predicted"], clean["params"]), ({"relevance_gain": 0.1}, {"top_k": 7}))
        self.assertNotIn("sk-live", json.dumps(clean))
        self.assertNotIn("ammonia", json.dumps(clean))

    def test_a_long_label_is_cut_and_a_non_string_is_dropped(self):
        self.assertEqual(gss.clean_entry({"status": "x" * 500, "adopted_at": 5, "renewed_at": ["a"]}), {"status": "x" * 20})

    def test_what_reaches_the_connection_is_the_clean_form_only(self):
        conn = RecordingConnection()
        through(conn, gss.save_observations, {"pro|factual": [{**obs(), "query": self.SECRET, "params": {"top_k": 4, "query": self.SECRET}}]}, None, MOMENT)
        through(conn, gss.save_configs, {"pro": {"factual": {"status": "active", "reason": self.SECRET, "params": {"top_k": 3, "q": self.SECRET}}}}, {}, [("pro", "factual")], MOMENT)
        sent = json.dumps([list(map(str, params)) for _, params in conn.statements])
        self.assertNotIn("ammonia", sent)
        self.assertNotIn("sk-live", sent)

    def test_the_observations_per_row_are_bounded(self):
        self.assertEqual(len(gss.clean_observations([obs(at=str(i)) for i in range(gss.MAX_OBSERVATIONS + 30)])), gss.MAX_OBSERVATIONS)

    def test_the_schema_and_the_migration_agree_with_the_sql_and_hold_no_text_column_for_a_query(self):
        schema = (BACKEND_DIR.parent / "frontend" / "prisma" / "schema.prisma").read_text(encoding="utf-8")
        body = schema.split("model GaussianState {", 1)[1].split("\n}", 1)[0]
        for column in ("tier", "queryType", "observations", "ragConfig", "memoryConfig"):
            self.assertIn(column, body)
        self.assertIn("@@unique([tier, queryType])", body)
        columns = {line.split()[0] for line in body.splitlines() if line.strip() and not line.strip().startswith(("//", "@@"))}
        self.assertEqual(columns, {"id", "tier", "queryType", "observations", "ragConfig", "memoryConfig", "createdAt", "updatedAt"})
        migration = (BACKEND_DIR.parent / "frontend" / "prisma" / "migrations" / "20261219120000_add_gaussian_rag_state" / "migration.sql").read_text(encoding="utf-8")
        for needle in ('CREATE TABLE "GaussianState"', 'CREATE TABLE "GaussianHarvestState"', 'CREATE UNIQUE INDEX "GaussianState_tier_queryType_key"'):
            self.assertIn(needle, migration)
        statements = [line for line in migration.splitlines() if line.strip() and not line.strip().startswith("--")]
        self.assertFalse([line for line in statements if line.split()[0].upper() in ("DROP", "ALTER", "DELETE", "UPDATE", "TRUNCATE")])


# ================================================================================================ 5. THE OPTIMIZER ON THE DURABLE STORE
class TheOptimizerOnTheDurableStoreTests(Env):
    def setUp(self):
        super().setUp()
        self.module = FakeModule()
        self.gstore = gss.GaussianStateStore(self.module)
        self.path = Path(tempfile.mkdtemp()) / "g.json"

    def optimizer(self, path=None):
        return g.GaussianOptimizer(path or self.path, durable=self.gstore)

    def on_file(self):
        return json.loads(self.path.read_text(encoding="utf-8"))["observations"]

    def test_flag_off_the_durable_store_is_never_touched_and_the_file_is_the_state(self):
        opt = self.optimizer()
        self.assertTrue(opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual"))
        self.assertEqual(opt.record_batch([item()], harvested_until=STAMP), 1)
        self.assertEqual((self.module.loads, self.module.saved), (0, []))
        self.assertEqual({key: len(rows) for key, rows in self.on_file().items()}, {"enterprise|factual": 1, "enterprise|strategic": 1})
        self.assertEqual(opt.harvested_until(), STAMP)

    def test_flag_on_observations_and_the_watermark_go_to_postgres_and_not_to_the_file(self):
        self.switches(flag="true")
        opt = self.optimizer()
        self.assertTrue(opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual"))
        self.assertEqual(opt.record_batch([item(query_type="strategic")], harvested_until=STAMP), 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(sorted(self.module.observations), ["enterprise|factual", "enterprise|strategic"])
        self.assertEqual(self.module.harvested, STAMP)
        self.assertEqual(len(opt.observations("enterprise", "factual")), 1)

    def test_flag_on_a_second_process_on_a_fresh_disk_sees_the_same_state_a_redeploy(self):
        self.switches(flag="true")
        self.optimizer().record_batch([item() for _ in range(3)], harvested_until=STAMP)
        again = self.optimizer(Path(tempfile.mkdtemp()) / "after_redeploy.json")
        self.assertEqual((len(again.observations("enterprise", "strategic")), again.harvested_until()), (3, STAMP))

    def test_flag_on_only_the_touched_pairs_are_written(self):
        self.switches(flag="true")
        opt = self.optimizer()
        opt.record_outcome({"top_k": 4}, 0.6, 900, tier="pro", query_type="factual")
        self.module.saved.clear()
        opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="strategic")
        self.assertEqual(self.module.saved, [("observations", ["enterprise|strategic"], None)])

    def test_flag_on_tuning_works_on_what_postgres_holds_and_not_on_the_file(self):
        self.switches(flag="true")
        trained("enterprise", "strategic", HELPS_A_LOT, path=self.path)  # a plain optimizer: the data goes to the FILE, which a flag-on optimizer does not read
        opt = self.optimizer()
        self.assertFalse(opt.tune_parameters("enterprise", "strategic", {"top_k": 3})["changed"])  # nothing in Postgres: nothing learned
        rng = random.Random(1)  # the same draw as tests.test_gaussian_optimizer.trained, so the same data
        for _ in range(40):
            params = g.normalize_params({"top_k": rng.choice(list(range(2, 9)))}, "enterprise")
            relevance, cost = HELPS_A_LOT(params, rng)
            self.assertTrue(opt.record_outcome(params, relevance, cost, tier="enterprise", query_type="strategic"))
        result = opt.tune_parameters("enterprise", "strategic", {"top_k": 3})
        self.assertTrue(result["changed"], result["reason"])
        self.assertGreater(result["params"]["top_k"], 3)
        self.assertEqual(result["observations"], 40)

    def test_flag_on_only_the_newest_observations_are_kept(self):
        self.switches(flag="true")
        opt = self.optimizer()
        for i in range(g.MAX_OBSERVATIONS + 5):
            opt.record_outcome({"top_k": 3}, 0.5, 1000 + i, tier="pro", query_type="factual")
        rows = opt.observations("pro", "factual")
        self.assertEqual((len(rows), rows[-1]["cost"]), (g.MAX_OBSERVATIONS, 1000 + g.MAX_OBSERVATIONS + 4))

    def test_flag_on_with_postgres_down_the_file_is_the_fallback_and_nothing_raises(self):
        self.switches(flag="true")
        self.module.fail = GONE
        opt = self.optimizer()
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            self.assertTrue(opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual"))
        self.assertEqual(opt.record_batch([item()], harvested_until=STAMP), 1)
        self.assertEqual(opt.harvested_until(), STAMP)
        self.assertEqual({key: len(rows) for key, rows in self.on_file().items()}, {"enterprise|factual": 1, "enterprise|strategic": 1})
        self.assertEqual(self.module.saved, [])

    def test_flag_on_a_missing_table_is_the_same_fallback(self):
        self.switches(flag="true")
        self.module.fail = NO_TABLE
        opt = self.optimizer()
        with self.assertLogs("app.governance.gaussian_state_store", level="WARNING"):
            self.assertTrue(opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual"))
        self.assertTrue(self.path.exists())

    def test_flag_on_when_postgres_comes_back_it_is_the_authority_again_and_file_only_runs_are_invisible(self):
        self.switches(flag="true")
        self.module.fail = GONE
        opt = self.optimizer()
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual")
        self.module.fail = None
        with mock.patch.object(gss.time, "monotonic", return_value=gss.time.monotonic() + self.gstore.FAILURE_COOLDOWN_SECONDS + 1):
            self.assertEqual(opt.observations("enterprise", "factual"), [])  # documented limit: the run went to the file and Postgres is empty

    def test_a_corrupt_file_with_the_flag_off_still_reads_as_nothing_learned(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{ not json", encoding="utf-8")
        opt = self.optimizer()
        with self.assertLogs("app.orchestration.gaussian_optimizer", level="WARNING"):
            self.assertEqual(opt.observations("pro", "factual"), [])
        self.assertTrue(opt.record_outcome({"top_k": 3}, 0.5, 100, tier="pro", query_type="factual"))

    def test_an_optimizer_built_without_a_durable_store_ignores_the_flag(self):
        self.switches(flag="true")
        opt = g.GaussianOptimizer(self.path)
        self.assertTrue(opt.record_outcome({"top_k": 4}, 0.6, 900, tier="enterprise", query_type="factual"))
        self.assertTrue(self.path.exists())

    def test_the_optimizer_with_the_flag_on_still_refuses_a_bad_observation(self):
        self.switches(flag="true")
        opt = self.optimizer()
        for bad in (("enterprise", "bogus", 0.5, 100), ("free", "factual", 0.5, 100), ("enterprise", "factual", 1.5, 100), ("enterprise", "factual", 0.5, -1)):
            self.assertFalse(opt.record_outcome({"top_k": 3}, bad[2], bad[3], tier=bad[0], query_type=bad[1]), bad)
        self.assertEqual(self.module.saved, [])


# ================================================================================================ 6. THE ENGINE'S STORE AND THE DAILY CYCLE ON THE DURABLE STATE
class ThePgParamStoreTests(DurableHarness):
    def test_flag_off_rag_and_memory_config_stay_in_the_file_and_postgres_is_never_asked(self):
        seeded_store(self.engine)
        self.assertEqual((self.module.loads, self.module.saved), (0, []))
        self.assertIn("rag_config", json.loads(self.store.path.read_text(encoding="utf-8")))
        self.assertEqual(self.store.load()["rag_config"]["enterprise"]["strategic"]["status"], "active")

    def test_flag_on_the_tuned_entries_go_to_postgres_and_the_file_keeps_its_own_copy_untouched(self):
        self.switches(flag="true")
        seeded_store(self.engine)
        self.assertEqual(self.module.rag["enterprise"]["strategic"]["params"]["top_k"], 7)
        self.assertEqual(self.module.memory["enterprise"]["strategic"]["params"]["salience_threshold"], 0.45)
        self.assertEqual(self.store.load()["rag_config"]["enterprise"]["strategic"]["params"]["top_k"], 7)
        on_file = json.loads(self.store.path.read_text(encoding="utf-8")) if self.store.path.exists() else {}
        self.assertEqual(on_file.get("rag_config", {}), {})

    def test_flag_on_an_update_that_changes_nothing_in_those_sections_writes_nothing_to_them(self):
        self.switches(flag="true")
        seeded_store(self.engine)
        self.module.saved.clear()
        self.store.update(lambda d: d["constraints"].__setitem__("routine_code", {"status": "active", "max_tool_rounds": 2}))
        self.assertEqual([s for s in self.module.saved if s[0] == "configs"], [])
        self.assertEqual(self.store.load()["constraints"]["routine_code"]["max_tool_rounds"], 2)
        self.assertEqual(self.store.load()["rag_config"]["enterprise"]["strategic"]["params"]["top_k"], 7)

    def test_flag_on_only_the_changed_pairs_are_sent(self):
        self.switches(flag="true")
        seeded_store(self.engine)
        self.module.saved.clear()
        self.store.update(lambda d: d["rag_config"].setdefault("pro", {}).__setitem__("factual", {"status": "active", "params": {"top_k": 2}}))
        self.assertEqual(self.module.saved, [("configs", [("pro", "factual")])])

    def test_flag_on_with_postgres_down_the_file_carries_the_change_and_it_is_not_lost(self):
        self.switches(flag="true")
        self.module.fail = GONE
        with self.assertLogs(level="ERROR"):
            seeded_store(self.engine)
        self.assertEqual(json.loads(self.store.path.read_text(encoding="utf-8"))["rag_config"]["enterprise"]["strategic"]["params"]["top_k"], 7)
        self.assertEqual(self.store.load()["rag_config"]["enterprise"]["strategic"]["params"]["top_k"], 7)

    def test_a_store_with_an_injected_state_and_no_gaussian_stand_in_never_reaches_the_real_database(self):
        plain = oe.PgParamStore(self.folder / "plain.json", state=self.state)
        self.assertIsNone(plain.gaussian_state)
        self.switches(flag="true")
        with mock.patch.object(db, "transaction") as transaction:
            plain.update(lambda d: d["rag_config"].__setitem__("enterprise", {"strategic": {"status": "active", "params": {"top_k": 3}}}))
            self.assertEqual(plain.load()["rag_config"]["enterprise"]["strategic"]["params"]["top_k"], 3)
        transaction.assert_not_called()

    def test_the_default_store_shares_the_one_gaussian_store_with_the_optimizer(self):
        default = oe.PgParamStore(self.folder / "d.json")
        self.assertIs(default.gaussian_state, gss.get_store())
        engine = oe.OptimizationEngine(store=default, history=lambda: [], audit=lambda e: None, claims=lambda: {})
        self.assertIs(engine.gaussian._durable, gss.get_store())

    def test_the_engines_gaussian_optimizer_has_no_durable_store_on_a_plain_file_store(self):
        engine = oe.OptimizationEngine(store=oe.ParamStore(self.folder / "p.json"), history=lambda: [], audit=lambda e: None, claims=lambda: {})
        self.assertIsNone(engine.gaussian._durable)

    def test_reset_clears_the_gaussian_cache_and_cooldown_too(self):
        self.switches(flag="true")
        self.module.fail = GONE
        with self.assertLogs("app.governance.gaussian_state_store", level="ERROR"):
            self.store.load()
        self.module.fail = None
        self.store.reset()
        self.module.rag = {"pro": {"factual": {"status": "active", "params": {"top_k": 2}}}}
        self.assertEqual(self.store.load()["rag_config"]["pro"]["factual"]["params"]["top_k"], 2)


class TheDailyCycleOnTheDurableStateTests(DurableHarness):
    def rows(self, n=40, tier="enterprise"):
        return history_from(HELPS_A_LOT, tier, "strategic", n=n)

    def test_flag_off_the_cycle_is_exactly_todays_three_tiers_and_files_only(self):
        self.history = self.rows()
        summary = self.engine.learn(now=NOW)
        self.assertEqual(summary["gaussian"]["tuned"], len(TODAYS_TIERS) * len(g.QUERY_TYPES))
        self.assertEqual((self.module.loads, self.module.saved), (0, []))
        self.assertTrue(self.engine.gaussian.path.exists())

    def test_flag_on_the_cycle_harvests_tunes_four_tiers_and_saves_everything_to_postgres(self):
        self.switches(flag="true", mode="on")
        self.history = self.rows()
        report = self.engine.learn(now=NOW)["gaussian"]
        self.assertEqual((report["harvested"], report["tuned"], report["saved"]), (40, 4 * len(g.QUERY_TYPES), True))
        self.assertEqual(len(self.module.observations["enterprise|strategic"]), 40)
        self.assertTrue(self.module.harvested)
        self.assertEqual(self.module.rag["enterprise"]["strategic"]["status"], "active")
        self.assertFalse(self.engine.gaussian.path.exists())

    def test_flag_on_the_cycle_learns_from_internal_rows_that_the_flag_off_cycle_discards(self):
        self.history = history_from(SATURATED, "internal", "factual", n=40)
        self.assertEqual(self.engine.learn(now=NOW)["gaussian"]["harvested"], 0)
        self.switches(flag="true")
        self.assertEqual(self.engine.learn(now=NOW)["gaussian"]["harvested"], 40)
        self.assertEqual(len(self.module.observations["internal|factual"]), 40)

    def test_flag_on_a_second_cycle_reads_only_new_rows_even_after_a_redeploy(self):
        self.switches(flag="true")
        self.history = self.rows()
        self.engine.learn(now=NOW)
        self.build(Path(tempfile.mkdtemp()))  # a redeploy: a fresh empty disk, the same Postgres
        self.assertEqual(self.engine.learn(now=NOW)["gaussian"]["harvested"], 0)
        self.history = self.history + history_from(HELPS_A_LOT, "enterprise", "strategic", n=5, start=NOW - timedelta(days=1))
        self.assertEqual(self.engine.learn(now=NOW)["gaussian"]["harvested"], 5)

    def test_flag_on_a_failed_harvest_write_never_advances_the_postgres_watermark(self):
        self.switches(flag="true")
        self.history = self.rows()
        self.module.fail = GONE
        with self.assertLogs(level="ERROR"):
            self.engine.learn(now=NOW)
        self.assertEqual((self.module.harvested, self.module.observations), (None, {}))  # neither the marker nor the rows reached Postgres
        on_file = json.loads(self.engine.gaussian.path.read_text(encoding="utf-8"))
        self.assertTrue(on_file["harvested_until"])  # the file carried the run, marker and rows together, so a fallback run is not double counted
        self.assertEqual(len(on_file["observations"]["enterprise|strategic"]), 40)

    def test_flag_on_the_optimizer_in_shadow_mode_records_nothing_and_saves_nothing(self):
        self.switches(flag="true", mode="shadow")
        self.history = self.rows()
        summary = self.engine.learn(now=NOW)
        self.assertEqual((self.module.observations, self.module.rag, self.module.harvested, summary["gaussian"]["saved"]), ({}, {}, None, False))

    def test_flag_on_but_the_optimizer_off_the_cycle_does_nothing_at_all(self):
        self.switches(flag="true", mode="off")
        self.history = self.rows()
        self.engine.learn(now=NOW)
        self.assertEqual((self.module.loads, self.module.saved, self.module.observations), (0, [], {}))


# ================================================================================================ 7. THE REAL LOCAL DATABASE
from tests.test_mission_control_api import DB_READY, LOCAL_URL, _sql  # noqa: E402

NEEDS_DB = "needs the LOCAL prisma dev database with the add_gaussian_rag_state migration (never Neon)."
TAG = "gsstest"


class RealDatabaseTests(unittest.TestCase):
    """Writes only rows whose tier starts with ``gsstest`` (the store accepts any label), removes them afterwards, and never touches a row that was there before."""

    @classmethod
    def setUpClass(cls):
        if not DB_READY or not LOCAL_URL:  # LOCAL_URL is None unless the configured host is localhost / 127.0.0.1 / ::1: Neon can never get here
            raise unittest.SkipTest(NEEDS_DB)
        cls._env = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL})
        cls._env.start()
        try:
            _sql(f'SELECT 1 FROM "{gss.STATE_TABLE}" LIMIT 1')
            _sql(f'SELECT 1 FROM "{gss.HARVEST_TABLE}" LIMIT 1')
        except Exception:
            cls._env.stop()
            raise unittest.SkipTest(NEEDS_DB)

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()

    def setUp(self):
        self.tier = f"{TAG}-tier"
        self._clean()
        self.addCleanup(self._clean)

    @staticmethod
    def _clean():
        _sql(f'DELETE FROM "{gss.STATE_TABLE}" WHERE "tier" LIKE %s', (f"{TAG}%",))

    def test_observations_and_configs_round_trip_through_the_real_tables(self):
        tier = self.tier
        gss.save_observations({f"{tier}|factual": [obs(), obs(5, 0.7, 1200.5)]}, None, MOMENT)
        entry = {"status": "active", "adopted_at": STAMP, "confidence": 0.95, "predicted": {"relevance_gain": 0.1}, "params": {"top_k": 7}}
        gss.save_configs({tier: {"factual": entry}}, {tier: {"factual": {"status": "active", "params": {"salience_threshold": 0.4}}}}, [(tier, "factual")], MOMENT)
        observations, _, rag, memory = gss.load_all()
        self.assertEqual([row["params"]["top_k"] for row in observations[f"{tier}|factual"]], [4, 5])
        self.assertEqual((rag[tier]["factual"], memory[tier]["factual"]["params"]), (entry, {"salience_threshold": 0.4}))

    def test_an_upsert_updates_the_row_keeps_the_first_creation_time_and_the_unique_pair(self):
        first = datetime(2026, 12, 1, 8, 0, 0)
        gss.save_observations({f"{self.tier}|factual": [obs()]}, None, first)
        gss.save_observations({f"{self.tier}|factual": [obs(), obs(6)]}, None, MOMENT)
        rows = _sql(f'SELECT "createdAt","updatedAt" FROM "{gss.STATE_TABLE}" WHERE "tier" = %s', (self.tier,))
        self.assertEqual((len(rows), rows[0]["createdAt"], rows[0]["updatedAt"]), (1, first, MOMENT))

    def test_a_config_write_keeps_the_observations_of_the_same_row(self):
        gss.save_observations({f"{self.tier}|chitchat": [obs()]}, None, MOMENT)
        gss.save_configs({self.tier: {"chitchat": {"status": "active", "params": {"top_k": 2}}}}, {}, [(self.tier, "chitchat")], MOMENT)
        observations, _, rag, memory = gss.load_all()
        self.assertEqual((len(observations[f"{self.tier}|chitchat"]), rag[self.tier]["chitchat"]["params"], memory.get(self.tier)), (1, {"top_k": 2}, None))

    def test_the_watermark_round_trips_and_is_put_back_as_it_was_found(self):
        found = _sql(f'SELECT "harvestedUntil" FROM "{gss.HARVEST_TABLE}" WHERE "key" = %s', (gss.HARVEST_KEY,))
        self.addCleanup(lambda: gss.save_observations({}, found[0]["harvestedUntil"], MOMENT) if found and found[0]["harvestedUntil"]
                        else _sql(f'DELETE FROM "{gss.HARVEST_TABLE}" WHERE "key" = %s', (gss.HARVEST_KEY,)))
        gss.save_observations({}, STAMP, MOMENT)
        self.assertEqual(gss.load_all()[1], STAMP)

    def test_the_wrapper_on_the_real_tables_serves_what_a_previous_process_wrote(self):
        self.assertTrue(gss.GaussianStateStore().save_observations({f"{self.tier}|factual": [obs()]}, None))
        fresh = gss.GaussianStateStore()  # a redeploy: a new process, an empty cache
        self.assertEqual(len(fresh.load()["observations"][f"{self.tier}|factual"]), 1)


if __name__ == "__main__":
    unittest.main()
