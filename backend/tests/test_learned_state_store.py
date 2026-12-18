"""
The orchestration memory controller's learned state in Postgres (app/governance/learned_state_store.py, optimization_engine.PgParamStore).

    cd backend; python -m unittest tests.test_learned_state_store

Distilled rules (table MemoryRule) and source reliability factors (table SourceReliability) used to live in backend/var/orchestration_params.json on Render's ephemeral disk
and were lost on every redeploy. Now PgParamStore keeps them in Postgres and the rest of that file (constraints, rag_config, memory_config, last_run) where it was.

Groups: (1) the entry <-> row mapping, pure; (2) the SQL, through a recording connection; (3) PgParamStore on an in-memory stand-in for the state module: reads, writes, the
cache, the fallback to the file when Postgres is missing or failing; (4) the real MemoryController and OptimizationEngine on that store: consolidation and the two source
factors survive a "redeploy" (a new store on a fresh, empty file); (5) the REAL local database (skipped unless the migration is applied there; never Neon).

What these tests cannot show: that the SQL runs on the production database (Neon), that the migration has been applied there, or how the 15 second read cache behaves under real load.
"""

import contextlib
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

from app.governance import db  # noqa: E402
from app.governance import learned_state_store as lss  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from tests.test_memory_controller import FakePredictionStore, T0, episode, mem_mode  # noqa: E402

NOW = datetime(2026, 12, 18, 12, 0, 0)
SIGS = [f"mem-{n:032x}" for n in range(1, 4)]


def rule(rid="rule-aaa", owner=mc.POOL_USER_ID, text="Pond 3 ammonia spikes follow evening feeds", episodes=3, status="active", sigs=None):
    return {"id": rid, "owner": owner, "role": "CAO", "rule": text, "episodes": episodes, "source_vector_ids": list(sigs or SIGS), "status": status,
            "created_at": NOW.isoformat(), "updated_at": NOW.isoformat()}


def source(factor=0.91, reception=1.0, prediction=0.91, **extra):
    return {"reception_factor": reception, "prediction_factor": prediction, "factor": factor, "claims": 12, "confirmed": 10, "rejected": 1, "resolved": 2, "missed": 1,
            "applied_predictions": ["pred-1"], "updated_at": NOW.isoformat(), **extra}


class FakeState:
    """An in-memory stand-in for app.governance.learned_state_store: the same three functions PgParamStore calls, a call log, and switchable failures."""

    def __init__(self, rules=None, sources=None, fail=None):
        self.rules, self.sources, self.fail = dict(rules or {}), dict(sources or {}), fail
        self.loads, self.saves = 0, []

    @staticmethod
    def is_missing_table(exc):
        return lss.is_missing_table(exc)

    def load_all(self):
        self.loads += 1
        if self.fail:
            raise self.fail
        return {k: dict(v) for k, v in self.rules.items()}, {k: dict(v) for k, v in self.sources.items()}

    def save_changes(self, rules, sources, now=None):
        if self.fail:
            raise self.fail
        self.saves.append((dict(rules), dict(sources)))
        self.rules.update({k: dict(v) for k, v in rules.items()})
        self.sources.update({k: dict(v) for k, v in sources.items()})
        return len(rules) + len(sources)


class Folder:
    def __init__(self):
        self._dir = tempfile.TemporaryDirectory()

    def path(self, name="params.json"):
        return Path(self._dir.name) / name

    def close(self):
        self._dir.cleanup()


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.folder = Folder()
        self.addCleanup(self.folder.close)
        self.state = FakeState()
        self.store = oe.PgParamStore(self.folder.path(), state=self.state)

    def on_file(self):
        return json.loads(self.folder.path().read_text(encoding="utf-8")) if self.folder.path().exists() else None

    def fresh(self, state=None):
        """A 'redeployed' process: a new store, a brand new EMPTY file, the same Postgres."""
        return oe.PgParamStore(self.folder.path("after_redeploy.json"), state=self.state if state is None else state)

# ================================================================================================ 1. THE MAPPING (pure)
class MappingTests(unittest.TestCase):
    def test_a_rule_entry_becomes_a_row_and_back_without_losing_anything(self):
        params = lss.rule_params("rule-aaa", rule(), NOW)
        self.assertEqual(params[:5], ("rule-aaa", mc.POOL_USER_ID, "CAO", "Pond 3 ammonia spikes follow evening feeds", 3))
        self.assertEqual(params[5], db.text_array_param(SIGS))
        row = {"id": "rule-aaa", "owner": mc.POOL_USER_ID, "role": "CAO", "rule": params[3], "episodes": 3, "sourceVectorIds": SIGS, "status": "active", "createdAt": NOW, "updatedAt": NOW}
        self.assertEqual(lss.rule_entry(row), rule())

    def test_a_source_entry_keeps_both_factors_and_their_product(self):
        params = lss.source_params("Doc A", source(), NOW)
        self.assertEqual(params[:4], ("Doc A", 1.0, 0.91, 0.91))
        self.assertEqual(params[4:9], (12, 10, 1, 2, 1))
        self.assertEqual(params[9], db.text_array_param(["pred-1"]))

    def test_a_legacy_source_entry_with_only_a_factor_counts_as_its_reception_factor(self):
        params = lss.source_params("Old Doc", {"factor": 0.9}, NOW)
        self.assertEqual(params[1:4], (0.9, 1.0, 0.9))  # the same reading as memory_controller.apply_component
        self.assertEqual(mc.apply_component({"factor": 0.9})["reception_factor"], 0.9)

    def test_an_entry_with_nothing_is_a_neutral_source(self):
        self.assertEqual(lss.source_params("X", {}, NOW)[1:4], (1.0, 1.0, 1.0))

    def test_junk_values_become_safe_defaults_never_a_crash(self):
        params = lss.source_params("X", {"factor": "high", "claims": "many", "confirmed": True, "applied_predictions": "pred-1", "updated_at": "nonsense"}, NOW)
        self.assertEqual((params[1:4], params[4:9], params[9], params[11]), ((1.0, 1.0, 1.0), (0, 0, 0, 0, 0), db.text_array_param([]), NOW))
        bad = lss.rule_params("r", {"episodes": "3", "source_vector_ids": None, "created_at": 7}, NOW)
        self.assertEqual((bad[4], bad[5], bad[6], bad[7]), (0, db.text_array_param([]), "active", NOW))

    def test_lists_and_text_are_bounded(self):
        long_ids = [f"p{n}" for n in range(lss.MAX_LIST_ITEMS + 50)]
        self.assertEqual(len(lss.source_params("X", {"applied_predictions": long_ids}, NOW)[9].split(",")), lss.MAX_LIST_ITEMS)
        self.assertEqual(len(lss.source_params("s" * 500, {}, NOW)[0]), 200)
        self.assertEqual(len(lss.rule_params("r" * 200, {}, NOW)[0]), 60)

    def test_an_iso_text_date_with_a_zone_becomes_naive_utc(self):
        params = lss.rule_params("r", {"created_at": "2026-12-18T12:00:00+00:00", "updated_at": "2026-12-18T12:00:00Z"}, datetime(2000, 1, 1))
        self.assertEqual((params[7], params[8]), (NOW, NOW))
        self.assertIsNone(params[7].tzinfo)

    def test_only_postgres_42p01_is_a_missing_table(self):
        self.assertTrue(lss.is_missing_table(RuntimeError({"C": "42P01", "M": 'relation "MemoryRule" does not exist'})))
        for other in (RuntimeError({"C": "42703"}), RuntimeError({"C": "57P01"}), RuntimeError("boom"), RuntimeError()):
            self.assertFalse(lss.is_missing_table(other))

    def test_the_executive_controllers_entry_keys_all_have_a_column(self):
        # What memory_controller writes into a source entry and a rule entry, key by key: a key with no column would be lost on a redeploy.
        entry = mc.apply_component(None, prediction=0.9, applied_predictions=["p"], resolved=1, missed=1, updated_at="2026-12-18T00:00:00")
        stored_keys = {"reception_factor", "prediction_factor", "factor", "claims", "confirmed", "rejected", "resolved", "missed", "applied_predictions", "updated_at"}
        self.assertEqual(set(entry) - stored_keys, set())
        data = {"rules": {}}
        mc.MemoryController._save_rule(data, mc.POOL_USER_ID, "rule-x", "text", "CAO", SIGS, NOW)
        self.assertEqual(set(data["rules"]["rule-x"]) - set(rule()), set())


# ================================================================================================ 2. THE SQL
class RecordingConnection:
    def __init__(self, rows_by_table=None, fail=None):
        self.rows_by_table, self.fail, self.statements, self.committed, self.description, self._rows = rows_by_table or {}, fail, [], False, None, []

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        if self.fail:
            raise self.fail
        self.statements.append((" ".join(sql.split()), tuple(params)))
        if sql.lstrip().upper().startswith("SELECT"):
            table = lss.RULES_TABLE if f'"{lss.RULES_TABLE}"' in sql else lss.SOURCES_TABLE
            self._rows = self.rows_by_table.get(table, [])
            self.description = [(name,) for name in (self._rows[0] if self._rows else {"x": 0})]

    def fetchall(self):
        return [tuple(row.values()) for row in self._rows]


def through(conn, function, *args):
    @contextlib.contextmanager
    def transaction():
        yield conn
        conn.committed = True

    with mock.patch.object(db, "transaction", transaction):
        return function(*args)


class SqlTests(unittest.TestCase):
    def test_saving_upserts_every_rule_and_source_in_one_transaction(self):
        conn = RecordingConnection()
        written = through(conn, lss.save_changes, {"rule-aaa": rule()}, {"Doc A": source(), "Doc B": source()}, NOW)
        self.assertEqual(written, 3)
        self.assertEqual([s.split()[0] for s, _ in conn.statements], ["INSERT"] * 3)
        self.assertTrue(all("ON CONFLICT" in s for s, _ in conn.statements))
        self.assertTrue(conn.committed)

    def test_an_upsert_never_overwrites_when_a_row_was_created(self):
        conn = RecordingConnection()
        through(conn, lss.save_changes, {"rule-aaa": rule()}, {}, NOW)
        sql = conn.statements[0][0]
        self.assertNotIn('"createdAt"=EXCLUDED', sql)  # the first creation time is kept

    def test_values_are_bound_parameters_never_part_of_the_sql(self):
        conn = RecordingConnection()
        evil = "x'); DROP TABLE \"MemoryRule\"; --"
        through(conn, lss.save_changes, {"rule-aaa": rule(text=evil)}, {evil: source()}, NOW)
        for sql, params in conn.statements:
            self.assertNotIn("DROP", sql)
            self.assertIn(evil, params)

    def test_no_statement_the_module_can_issue_is_a_delete(self):
        for sql in (lss._UPSERT_RULE, lss._UPSERT_SOURCE):  # the only two writes the module has: both are upserts
            self.assertTrue(sql.startswith("INSERT INTO"))
        conn = RecordingConnection()
        through(conn, lss.save_changes, {"rule-aaa": rule()}, {"Doc A": source()}, NOW)
        through(conn, lss.load_all)
        issued = {s.split()[0] for s, _ in conn.statements}
        self.assertEqual(issued, {"INSERT", "SELECT"})

    def test_nothing_to_save_still_commits_an_empty_transaction_and_writes_zero_rows(self):
        conn = RecordingConnection()
        self.assertEqual(through(conn, lss.save_changes, {}, {}, NOW), 0)
        self.assertEqual(conn.statements, [])

    def test_a_failing_statement_rolls_the_whole_batch_back(self):
        conn = RecordingConnection(fail=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            through(conn, lss.save_changes, {"rule-aaa": rule()}, {"Doc A": source()}, NOW)
        self.assertFalse(conn.committed)

    def test_loading_reads_both_tables_in_one_transaction_and_returns_entries(self):
        rule_row = {"id": "rule-aaa", "owner": "p", "role": "CAO", "rule": "r", "episodes": 3, "sourceVectorIds": SIGS, "status": "active", "createdAt": NOW, "updatedAt": NOW}
        source_row = {"source": "Doc A", "receptionFactor": 1.0, "predictionFactor": 0.91, "factor": 0.91, "claims": 12, "confirmed": 10, "rejected": 1, "resolved": 2,
                      "missed": 1, "appliedPredictions": ["pred-1"], "createdAt": NOW, "updatedAt": NOW}
        conn = RecordingConnection({lss.RULES_TABLE: [rule_row], lss.SOURCES_TABLE: [source_row]})
        rules, sources = through(conn, lss.load_all)
        self.assertEqual((list(rules), rules["rule-aaa"]["source_vector_ids"], list(sources), sources["Doc A"]["prediction_factor"]), (["rule-aaa"], SIGS, ["Doc A"], 0.91))
        self.assertEqual([s.split()[0] for s, _ in conn.statements], ["SELECT", "SELECT"])
        self.assertTrue(conn.committed)

    def test_loading_an_empty_database_is_two_empty_dicts(self):
        self.assertEqual(through(RecordingConnection(), lss.load_all), ({}, {}))

# ================================================================================================ 3. PgParamStore
class ReadTests(StoreCase):
    def test_rules_and_sources_come_from_postgres_and_the_rest_from_the_file(self):
        self.state.rules, self.state.sources = {"rule-aaa": rule()}, {"Doc A": source()}
        self.store.save({**oe._empty_params(), "version": 1, "constraints": {"routine_code": {"status": "active"}}, "rag_config": {"enterprise": {}}})
        data = self.store.load()
        self.assertEqual((list(data["rules"]), list(data["sources"]), list(data["constraints"]), list(data["rag_config"])), (["rule-aaa"], ["Doc A"], ["routine_code"], ["enterprise"]))
        self.assertEqual(set(data), set(oe._empty_params()))  # the exact shape every caller already relies on

    def test_postgres_is_the_authority_over_a_stale_file(self):
        self.folder.path().write_text(json.dumps({**oe._empty_params(), "rules": {"old": rule("old")}, "sources": {"Old Doc": source()}}), encoding="utf-8")
        self.state.rules = {"rule-new": rule("rule-new")}
        data = self.store.load()
        self.assertEqual((list(data["rules"]), data["sources"]), (["rule-new"], {}))

    def test_a_second_read_inside_the_cache_window_does_not_ask_postgres_again(self):
        self.store.load()
        self.store.load()
        self.assertEqual(self.state.loads, 1)

    def test_after_the_window_it_asks_again(self):
        self.store.load()
        with mock.patch.object(oe.time, "monotonic", return_value=oe.time.monotonic() + self.store.CACHE_SECONDS + 1):
            self.store.load()
        self.assertEqual(self.state.loads, 2)

    def test_a_caller_editing_what_it_read_cannot_corrupt_the_cache(self):
        self.state.rules = {"rule-aaa": rule()}
        self.store.load()["rules"]["rule-aaa"]["rule"] = "TAMPERED"
        self.assertEqual(self.store.load()["rules"]["rule-aaa"]["rule"], rule()["rule"])

    def test_reset_forgets_the_cache(self):
        self.store.load()
        self.store.reset()
        self.store.load()
        self.assertEqual(self.state.loads, 2)


class WriteTests(StoreCase):
    def test_a_rule_written_through_update_is_in_postgres_and_not_in_the_file(self):
        self.assertTrue(self.store.update(lambda d: d["rules"].__setitem__("rule-aaa", rule())))
        self.assertEqual(list(self.state.rules), ["rule-aaa"])
        self.assertEqual((self.on_file() or {}).get("rules", {}), {})

    def test_only_the_entries_a_change_touched_are_sent(self):
        self.state.rules, self.state.sources = {"rule-a": rule("rule-a"), "rule-b": rule("rule-b")}, {"Doc A": source(), "Doc B": source()}
        self.store.update(lambda d: d["sources"].__setitem__("Doc B", source(factor=0.8, prediction=0.8)))
        self.assertEqual([(list(r), list(s)) for r, s in self.state.saves], [([], ["Doc B"])])

    def test_a_change_that_changes_nothing_writes_nothing(self):
        self.state.sources = {"Doc A": source()}
        self.assertTrue(self.store.update(lambda d: d["sources"].get("Doc A")))
        self.assertEqual(self.state.saves, [])

    def test_a_change_to_the_files_own_sections_goes_to_the_file_only(self):
        self.state.rules = {"rule-aaa": rule()}
        self.assertTrue(self.store.update(lambda d: d["constraints"].__setitem__("routine_code", {"status": "active", "max_tool_rounds": 2})))
        self.assertEqual(self.state.saves, [])
        self.assertEqual(self.on_file()["constraints"]["routine_code"]["max_tool_rounds"], 2)

    def test_a_mixed_change_writes_each_part_to_its_own_place(self):
        def change(d):
            d["constraints"]["routine_code"] = {"status": "active"}
            d["sources"]["Doc A"] = source()

        self.store.update(change)
        self.assertEqual((list(self.state.sources), list(self.on_file()["constraints"])), (["Doc A"], ["routine_code"]))

    def test_the_files_own_rules_and_sources_are_left_exactly_as_found(self):
        legacy = {**oe._empty_params(), "rules": {"old": rule("old")}, "sources": {"Old Doc": source()}}
        self.folder.path().write_text(json.dumps(legacy), encoding="utf-8")
        self.store.update(lambda d: d["constraints"].__setitem__("routine_code", {"status": "active"}))
        self.store.update(lambda d: d["sources"].__setitem__("Doc A", source()))
        after = self.on_file()
        self.assertEqual((after["rules"], after["sources"]), (legacy["rules"], legacy["sources"]))  # still there for the one-off import

    def test_an_exception_in_the_change_saves_nothing_anywhere(self):
        def broken(d):
            d["sources"]["Doc A"] = source()
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.store.update(broken)
        self.assertEqual((self.state.saves, self.on_file()), ([], None))

    def test_save_of_a_whole_dict_sends_every_entry(self):
        self.store.save({**oe._empty_params(), "rules": {"rule-aaa": rule()}, "sources": {"Doc A": source()}})
        self.assertEqual([(list(r), list(s)) for r, s in self.state.saves], [(["rule-aaa"], ["Doc A"])])

    def test_a_write_is_visible_to_the_next_read_at_once_not_after_the_cache_window(self):
        self.store.load()
        self.store.update(lambda d: d["sources"].__setitem__("Doc A", source()))
        self.assertIn("Doc A", self.store.load()["sources"])

    def test_a_non_dict_entry_is_never_sent(self):
        self.store.update(lambda d: d["sources"].__setitem__("Doc A", "not a dict"))
        self.assertEqual(self.state.saves, [])


class FallbackTests(StoreCase):
    def test_with_no_database_configured_it_behaves_exactly_like_the_file_store(self):
        plain = oe.PgParamStore(self.folder.path("plain.json"))
        with mock.patch.object(db, "is_configured", return_value=False):
            plain.update(lambda d: d["sources"].__setitem__("Doc A", source()))
            plain.update(lambda d: d["rules"].__setitem__("rule-aaa", rule()))
            data = plain.load()
        on_disk = json.loads(self.folder.path("plain.json").read_text(encoding="utf-8"))
        self.assertEqual((list(data["sources"]), list(data["rules"]), list(on_disk["sources"]), list(on_disk["rules"])), (["Doc A"], ["rule-aaa"], ["Doc A"], ["rule-aaa"]))

    def test_a_missing_table_falls_back_to_the_file_and_says_so_once(self):
        self.state.fail = RuntimeError({"C": "42P01", "M": "relation does not exist"})
        with self.assertLogs("app.orchestration.optimization_engine", level="WARNING") as logs:
            self.store.update(lambda d: d["sources"].__setitem__("Doc A", source()))
            self.store.load()
        self.assertEqual(list(self.on_file()["sources"]), ["Doc A"])  # not lost
        self.assertEqual(sum("do not exist" in line for line in logs.output), 1)
        self.assertIn("add_memory_rule_and_source_reliability", " ".join(logs.output))

    def test_a_failing_database_is_not_asked_again_during_the_cooldown(self):
        self.state.fail = RuntimeError({"C": "57P01"})
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            self.store.load()
        self.store.load()
        self.store.load()
        self.assertEqual(self.state.loads, 1)

    def test_after_the_cooldown_it_tries_again_and_recovers(self):
        self.state.fail = RuntimeError({"C": "57P01"})
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            self.store.load()
        self.state.fail, self.state.rules = None, {"rule-aaa": rule()}
        with mock.patch.object(oe.time, "monotonic", return_value=oe.time.monotonic() + self.store.FAILURE_COOLDOWN_SECONDS + 1):
            self.assertEqual(list(self.store.load()["rules"]), ["rule-aaa"])

    def test_a_write_postgres_refuses_goes_to_the_file_so_it_is_not_silently_dropped(self):
        self.state.fail = RuntimeError({"C": "57P01"})
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR") as logs:
            self.assertTrue(self.store.update(lambda d: d["sources"].__setitem__("Doc A", source())))
        self.assertEqual(list(self.on_file()["sources"]), ["Doc A"])
        self.assertNotIn("postgres://", " ".join(logs.output))

    def test_the_error_text_is_never_logged_only_its_type(self):
        self.state.fail = RuntimeError("boom postgres://admin:secretpw@db.example.com/app")
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR") as logs:
            self.store.load()
        self.assertNotIn("secretpw", " ".join(logs.output))
        self.assertIn("RuntimeError", " ".join(logs.output))

    def test_a_corrupt_file_still_reads_as_nothing_learned_while_postgres_answers(self):
        self.folder.path().write_text("{not json", encoding="utf-8")
        self.state.rules = {"rule-aaa": rule()}
        with self.assertLogs("app.orchestration.optimization_engine", level="WARNING"):
            data = self.store.load()
        self.assertEqual((list(data["rules"]), data["constraints"]), (["rule-aaa"], {}))

    def test_the_default_store_is_the_postgres_one_and_the_old_class_is_untouched(self):
        self.assertIsInstance(oe.default_store(), oe.PgParamStore)
        self.assertTrue(issubclass(oe.PgParamStore, oe.ParamStore))
        with mock.patch.object(db, "is_configured", return_value=False):
            plain = oe.ParamStore(self.folder.path("p.json"))
            plain.update(lambda d: d["rules"].__setitem__("rule-aaa", rule()))
            self.assertEqual(list(plain.load()["rules"]), ["rule-aaa"])

    def test_the_engine_and_the_controller_use_the_postgres_store_unless_handed_one(self):
        with mock.patch.object(oe, "default_store", return_value=self.store):
            self.assertIs(oe.OptimizationEngine(history=lambda: [], audit=lambda e: None, claims=lambda: {}).store, self.store)
            self.assertIs(mc.MemoryController(audit=lambda e: None).store, self.store)
        own = oe.ParamStore(self.folder.path("own.json"))
        self.assertIs(oe.OptimizationEngine(store=own, history=lambda: [], audit=lambda e: None, claims=lambda: {}).store, own)

# ================================================================================================ 4. THE REAL CONTROLLER AND ENGINE ON THAT STORE: what was learned survives a redeploy
class Harness:
    """A real MemoryController on a PgParamStore, with injected episodes, outcomes and predictions (like test_memory_controller.McHarness, but on the Postgres-backed store)."""

    def __init__(self, state, folder, name="params.json", episodes=None, outcomes=None):
        self.store = oe.PgParamStore(folder.path(name), state=state)
        self.predictions, self.audit, self.archived = FakePredictionStore(), [], []
        self.episodes, self.outcomes = episodes or [], outcomes or {}
        self.controller = mc.MemoryController(store=self.store, episodes=lambda owner: self.episodes if owner == mc.POOL_USER_ID else [],
                                              outcome=lambda p: self.outcomes.get(p["id"]), archiver=lambda v, a, r: self.archived.append(v) or True,
                                              audit=self.audit.append, predictions=self.predictions)


class SurvivesARedeployTests(StoreCase):
    def test_a_distilled_rule_is_in_postgres_and_served_by_a_brand_new_process(self):
        h = Harness(self.state, self.folder, episodes=[episode(n) for n in range(1, 5)])
        with mem_mode("on"):
            report = h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
        self.assertIn("distilled 1 rule", report)
        self.assertEqual(len(self.state.rules), 1)
        self.assertEqual((self.on_file() or {}).get("rules", {}), {})  # nothing about it on the ephemeral disk
        after = Harness(self.state, self.folder, name="after_redeploy.json")  # a new process: a NEW empty file, the same Postgres
        with mem_mode("on"):
            served = after.controller.rules_for("enterprise", mc.POOL_USER_ID)
        self.assertEqual((len(served), set(served[0])), (1, {"id", "rule", "episodes", "role"}))
        self.assertEqual(served[0]["episodes"], 4)

    def test_a_retried_consolidation_refreshes_the_same_row_it_does_not_add_one(self):
        h = Harness(self.state, self.folder, episodes=[episode(n) for n in range(1, 5)])
        with mem_mode("on"):
            h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
            h.store.reset()
            h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0 + timedelta(days=1))
        self.assertEqual(len(self.state.rules), 1)

    def test_the_per_owner_quota_still_holds_on_the_postgres_state(self):
        h = Harness(self.state, self.folder)
        self.state.rules = {f"rule-{n}": rule(f"rule-{n}", owner="tenant-a") for n in range(mc.MAX_RULES_PER_OWNER)}
        data = h.store.load()
        with self.assertRaises(mc.MemoryControlError):
            mc.MemoryController._save_rule(data, "tenant-a", "rule-new", "text", "CAO", SIGS, NOW)

    def test_a_source_factor_moved_by_a_resolved_prediction_survives_the_redeploy(self):
        h = Harness(self.state, self.folder)
        with mem_mode("on"):
            result = h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise", prediction_id="pred-1")
        self.assertEqual((result["applied"], result["new_factor"]), (True, 0.91))
        self.assertEqual((self.state.sources["Blog X"]["prediction_factor"], self.state.sources["Blog X"]["factor"]), (0.91, 0.91))
        after = Harness(self.state, self.folder, name="after_redeploy.json")
        self.assertEqual(after.controller.source_factor("Blog X"), 0.91)
        with mem_mode("on"):
            again = after.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise", prediction_id="pred-1")
        self.assertFalse(again["applied"])  # the same prediction still moves the weight only ONCE, even across a redeploy
        self.assertEqual(after.controller.source_factor("Blog X"), 0.91)

    def test_shadow_mode_stores_nothing_in_postgres(self):
        h = Harness(self.state, self.folder, episodes=[episode(n) for n in range(1, 5)])
        with mem_mode("shadow"):
            h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise")
            h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
        self.assertEqual((self.state.saves, self.state.rules, self.state.sources), ([], {}, {}))

    def test_the_two_factors_do_not_undo_each_other_across_the_two_writers(self):
        # The prediction factor (memory controller) and the reception factor (optimization engine) share ONE row, and each write keeps the other's half.
        h = Harness(self.state, self.folder)
        engine = oe.OptimizationEngine(store=h.store, history=lambda: [], audit=lambda e: None, claims=lambda: {"Blog X": ["Approved"] * 10 + ["Rejected"] * 10}, memory=h.controller)
        with mem_mode("on"), mock.patch.dict(os.environ, {oe.MODE_ENV: "on"}):
            h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise", prediction_id="pred-1")
            engine.learn(now=NOW)
        row = self.state.sources["Blog X"]
        self.assertEqual((row["prediction_factor"], row["reception_factor"]), (0.91, 0.95))
        self.assertEqual(row["factor"], round(0.95 * 0.91, 4))
        self.assertEqual(self.fresh().load()["sources"]["Blog X"]["factor"], round(0.95 * 0.91, 4))

    def test_the_engines_own_sections_stay_in_the_file_and_the_learning_cycle_does_not_wipe_the_memory_state(self):
        self.state.rules, self.state.sources = {"rule-aaa": rule()}, {"Doc A": source()}
        engine = oe.OptimizationEngine(store=self.store, history=lambda: [], audit=lambda e: None, claims=lambda: {})
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"}):
            engine.learn(now=NOW)
        self.assertEqual((list(self.state.rules), list(self.state.sources)), (["rule-aaa"], ["Doc A"]))
        self.assertEqual((self.on_file() or {}).get("last_run", {}).get("mode"), "on")  # the file still holds ITS part

    def test_source_factor_reads_postgres_through_both_readers(self):
        self.state.sources = {"Doc A": source(factor=0.8, reception=0.8, prediction=1.0)}
        h = Harness(self.state, self.folder)
        engine = oe.OptimizationEngine(store=h.store, history=lambda: [], audit=lambda e: None, claims=lambda: {}, memory=h.controller)
        self.assertEqual((h.controller.source_factor("Doc A"), engine.source_factor("Doc A"), h.controller.source_factor("Unknown")), (0.8, 0.8, 1.0))

    def test_a_postgres_outage_in_the_middle_never_raises_into_the_learning_cycle(self):
        h = Harness(self.state, self.folder)
        self.state.fail = RuntimeError({"C": "57P01"})
        with mem_mode("on"), self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            result = h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise")
        self.assertTrue(result["applied"])
        self.assertEqual(h.controller.source_factor("Blog X"), 0.91)  # served from the file for now


# ================================================================================================ 5. THE REAL LOCAL DATABASE
from tests.test_mission_control_api import DB_READY, _sql  # noqa: E402

NEEDS_DB = "needs the LOCAL prisma dev database with the add_memory_rule_and_source_reliability migration (never Neon)."
TAG = "lsstest"


class RealDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not DB_READY:
            raise unittest.SkipTest(NEEDS_DB)
        try:
            _sql('SELECT 1 FROM "MemoryRule" LIMIT 1')
            _sql('SELECT 1 FROM "SourceReliability" LIMIT 1')
        except Exception:
            raise unittest.SkipTest(NEEDS_DB)

    def setUp(self):
        self.folder = Folder()
        self.addCleanup(self.folder.close)
        self._clean()
        self.addCleanup(self._clean)

    @staticmethod
    def _clean():
        _sql('DELETE FROM "MemoryRule" WHERE "owner" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "SourceReliability" WHERE "source" LIKE %s', (f"{TAG}%",))

    def test_rules_and_sources_round_trip_through_the_real_tables(self):
        lss.save_changes({f"rule-{TAG}": rule(f"rule-{TAG}", owner=f"{TAG}-owner")}, {f"{TAG} Doc": source()}, NOW)
        rules, sources = lss.load_all()
        self.assertEqual(rules[f"rule-{TAG}"], rule(f"rule-{TAG}", owner=f"{TAG}-owner"))
        self.assertEqual({k: v for k, v in sources[f"{TAG} Doc"].items() if k != "updated_at"}, {k: v for k, v in source().items() if k != "updated_at"})

    def test_an_upsert_updates_the_row_and_keeps_the_first_creation_time(self):
        first = datetime(2026, 12, 1, 8, 0, 0)
        lss.save_changes({}, {f"{TAG} Doc": source(factor=0.95, prediction=0.95)}, first)
        lss.save_changes({}, {f"{TAG} Doc": source(factor=0.8, prediction=0.8)}, NOW)
        row = _sql('SELECT "factor","createdAt","updatedAt" FROM "SourceReliability" WHERE "source" = %s', (f"{TAG} Doc",))
        self.assertEqual((len(row), row[0]["factor"], row[0]["createdAt"]), (1, 0.8, first))

    def test_text_with_quotes_and_unicode_survives(self):
        odd = f"{TAG} Doc \"A\" it's 100% \u00e9\u00e8 \u2014 done"
        lss.save_changes({}, {odd: source(applied_predictions=['p"1', "p'2", "p,3"])}, NOW)
        self.assertEqual(lss.load_all()[1][odd]["applied_predictions"], ['p"1', "p'2", "p,3"])

    def test_a_real_store_survives_a_redeploy_and_serves_the_rule(self):
        store = oe.PgParamStore(self.folder.path())
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": db.database_url()}):
            store.update(lambda d: d["rules"].__setitem__(f"rule-{TAG}", rule(f"rule-{TAG}", owner=f"{TAG}-owner")))
            reborn = oe.PgParamStore(self.folder.path("after.json"))  # a new process, a new empty file
            self.assertEqual(list(reborn.load()["rules"]), [f"rule-{TAG}"])
            controller = mc.MemoryController(store=reborn, audit=lambda e: None)
            with mem_mode("on"):
                self.assertEqual([r["id"] for r in controller.rules_for("enterprise", f"{TAG}-owner")], [f"rule-{TAG}"])


if __name__ == "__main__":
    unittest.main()
