"""
THE MEMORY LIFECYCLE: CONSOLIDATION AND DECAY (Item 5 of 6 of the 2026-12-23 audit, backlog B-086, DeepAqua Doctrine Part 7.3)

    python -m unittest tests.test_memory_consolidation_decay   (from backend/)

What the audit found, and what these tests pin:
  * CONSOLIDATION was already scheduled (inside the 24 h job, ORCHESTRATION_OPTIMIZER_SCHEDULE=true on both services) but its archive switch is off by the owner's decision, so raw episodes never
    shrank. That stays: no production flag changed.
  * DECAY did not exist: nothing archived an old episode ("nothing decays", app/memory/controller.py). It is now a step of the same job: memory_controller.decay_stale_episodes, behind its OWN
    switch ORCHESTRATION_MEMORY_DECAY (default off: the job only REPORTS what it would archive).
  * A failed episode read looked like "nothing to distil". It now leaves an AdminAuditLog row.

  1. LIFECYCLE   200+ raw episodes of the shared pool -> ONE rule, the raw rows archived (soft), the rule keeps its source ids; old rows decayed; nothing deleted; the order is rule first.
  2. TIERS       Free, Pro, unknown and no tier are skipped by both jobs (the pinned policy is enterprise and consultation: Pro is NOT eligible, see SYSTEM_MANUAL 6.10); no owner but the pool is read.
  3. SWITCHES    shadow and off change nothing; without the decay switch the job only previews; a CEO lesson is never touched; one cycle archives at most MAX_DECAY_PER_CYCLE.
  4. SQL         the real queries, through a fake connection: pool only (ownerId IS NULL), user_interaction only, no CEO, no DELETE, with the migration fallbacks.
  5. FAILURES    a database error is an audit row and never an exception; the job's cycle goes on; the audit write is a real AdminAuditLog INSERT.
  6. SCHEDULE    render.yaml: one 24 h job on both services, the two archive switches unset, no second scheduler.

HONEST LIMITS. The lifecycle runs on an in-memory table that applies the same filters as the SQL (the SQL itself is pinned in section 4). Nothing here reaches Postgres, Pinecone or a model, so it
does not prove the job has run in production, that the migrations are applied there, or what a real backlog looks like. A user's OWN episodes (ownerId set) are never consolidated or decayed, by design.
"""

import asyncio
import contextlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from tests.test_memory_controller import FakePredictionStore  # noqa: E402  (the in-memory Prediction table the other memory tests use: the cycle also expires stale predictions)

NOW = datetime(2026, 12, 24, 12, 0, 0)
OLD = NOW - timedelta(days=mc.DECAY_AFTER_DAYS + 30)  # past the decay age
FRESH = NOW - timedelta(days=10)
SWITCHES = (mc.MODE_ENV, mc.ARCHIVE_ENV, mc.DECAY_ENV, oe.MODE_ENV)


@contextlib.contextmanager
def switches(memory="on", archive=None, decay=None, optimizer="on"):
    """The orchestration switches exactly as given; every one not given is REMOVED, so a developer's .env cannot decide a test."""
    with mock.patch.dict(os.environ, {}):
        for key in SWITCHES:
            os.environ.pop(key, None)
        for key, value in ((mc.MODE_ENV, memory), (mc.ARCHIVE_ENV, archive), (mc.DECAY_ENV, decay), (oe.MODE_ENV, optimizer)):
            if value is not None:
                os.environ[key] = value
        yield


def vid(n):
    return f"mem-{n:032x}"


class Table:
    """
    An in-memory ExecutiveMemory with the SAME filters the two SQL reads use (active, user_interaction, never a CEO lesson, ownerId NULL only) and a SOFT archive (status only, the row stays).
    ``deleted`` counts DELETEs: the controller has no way to issue one, so it must stay 0.
    """

    def __init__(self):
        self.rows, self.archived_calls, self.deleted = {}, [], 0

    def add(self, n, created, role="CAO", owner=None, status="active", source="user_interaction", insight=None):
        self.rows[vid(n)] = {"vectorId": vid(n), "role": role, "title": "Pond 3 ammonia spike after evening feed", "context": "", "createdAt": created, "status": status,
                             "ownerId": owner, "sourceType": source,
                             "insight": insight or f"Pond 3 ammonia spikes after the evening feed and an aeration fix resolved it (incident {n})"}

    def _pool(self):
        return [r for r in self.rows.values() if r["status"] == "active" and r["sourceType"] == "user_interaction" and r["ownerId"] is None and r["role"] != "CEO"]

    def episodes(self, owner):
        return sorted(self._pool(), key=lambda r: (r["createdAt"], r["vectorId"])) if owner == mc.POOL_USER_ID else []

    def stale(self, owner, now):
        cutoff = now - timedelta(days=mc.DECAY_AFTER_DAYS)
        return [r for r in self.episodes(owner) if r["createdAt"] < cutoff][:mc.MAX_DECAY_PER_CYCLE]

    def archive(self, signature, actor, reason):
        self.archived_calls.append((signature, actor, reason))
        row = self.rows.get(signature)
        if row is None:
            return False
        row["status"] = "archived"
        return True

    def count(self, status):
        return sum(1 for r in self.rows.values() if r["status"] == status)


class Lifecycle(unittest.TestCase):
    """A controller and an engine over a temporary parameter file and the in-memory table. Every external service is a fake."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.table, self.audit = Table(), []
        self.store = oe.ParamStore(Path(self.folder.name) / "params.json")
        self.controller = mc.MemoryController(store=self.store, episodes=self.table.episodes, outcome=lambda p: None, archiver=self.table.archive, audit=self.audit.append,
                                              predictions=FakePredictionStore(), stale_episodes=self.table.stale)
        self.engine = oe.OptimizationEngine(store=self.store, history=lambda: [], audit=self.audit.append, claims=lambda: {}, memory=self.controller)
        no_db = mock.patch.object(db, "is_configured", return_value=False)  # nothing here may write a real row
        no_db.start()
        self.addCleanup(no_db.stop)

    def decisions(self):
        return [e["decision"] for e in self.audit]

    def rules(self):
        return self.store.load()["rules"]

    def consolidate(self, tier="enterprise", **flags):
        with switches(**flags):
            return self.controller.consolidate_episodes(mc.POOL_USER_ID, tier=tier, now=NOW)

    def decay(self, tier="enterprise", **flags):
        with switches(**flags):
            return self.controller.decay_stale_episodes(mc.POOL_USER_ID, tier=tier, now=NOW)

    def cycle(self, **flags):
        with switches(**flags):
            return self.engine.learn(now=NOW)


# ================================================================================================ 1. LIFECYCLE
class LifecycleTests(Lifecycle):
    def test_two_hundred_raw_episodes_become_one_rule_and_are_archived_softly_once_the_rule_exists(self):
        for n in range(1, 241):
            self.table.add(n, FRESH - timedelta(minutes=n))
        self.table.add(900, FRESH, owner="user-42")  # a user's own episode, similar in every way
        order = []
        original = self.table.archive
        self.controller._archiver = lambda s, a, r: order.append(len(self.rules())) or original(s, a, r)  # how many rules existed when each episode was archived
        report = self.consolidate(archive="on")
        (rule,) = self.rules().values()
        self.assertEqual((rule["owner"], rule["role"], rule["status"], rule["episodes"]), (mc.POOL_USER_ID, "CAO", "active", 240))
        self.assertEqual(sorted(rule["source_vector_ids"]), sorted(vid(n) for n in range(1, 241)))  # the rule keeps every id it replaced
        self.assertEqual((self.table.count("archived"), self.table.count("active")), (240, 1))
        self.assertEqual(set(order), {1})  # never an episode archived before its rule was saved
        self.assertEqual(self.table.rows[vid(900)]["status"], "active")  # the user's own episode is untouched
        self.assertIn("240 raw episode(s) archived (kept, never deleted)", report)
        self.assertEqual(self.table.deleted, 0)
        self.assertEqual(len(self.controller.rules_for("enterprise")), 1)  # and the rule is what an agent is served

    def test_without_the_archive_switch_the_rule_is_saved_and_the_raw_episodes_stay(self):
        for n in range(1, 201):
            self.table.add(n, FRESH)
        report = self.consolidate()
        self.assertEqual((len(self.rules()), self.table.count("archived")), (1, 0))
        self.assertIn("NOT archived", report)

    def test_a_second_cycle_finds_nothing_left_to_distil_and_does_not_duplicate_the_rule(self):
        for n in range(1, 201):
            self.table.add(n, FRESH)
        self.consolidate(archive="on")
        self.assertIn("nothing to distil", self.consolidate(archive="on"))
        self.assertEqual(len(self.rules()), 1)

    def test_old_episodes_are_decayed_with_the_decay_switch_and_only_the_old_ones(self):
        for n in range(1, 31):
            self.table.add(n, OLD - timedelta(days=n))
        for n in range(31, 41):
            self.table.add(n, FRESH)
        result = self.decay(decay="on")
        self.assertEqual((result["ran"], result["preview"], result["stale"], result["archived"], result["failed"]), (True, False, 30, 30, 0))
        self.assertEqual((self.table.count("archived"), self.table.count("active")), (30, 10))
        self.assertTrue(all(row["status"] == "archived" for n, row in ((n, self.table.rows[vid(n)]) for n in range(1, 31))))
        self.assertEqual({call[1] for call in self.table.archived_calls}, {"chief_of_staff"})
        self.assertIn(f"older than {mc.DECAY_AFTER_DAYS} days", self.table.archived_calls[0][2])
        self.assertIn("episodes_decayed", self.decisions())
        self.assertEqual(self.table.deleted, 0)

    def test_without_the_decay_switch_it_only_reports_what_it_would_archive(self):
        for n in range(1, 11):
            self.table.add(n, OLD)
        result = self.decay()
        self.assertEqual((result["preview"], result["stale"], result["archived"]), (True, 10, 0))
        self.assertIn("not on", result["reason"])
        self.assertEqual(self.table.count("archived"), 0)

    def test_the_whole_job_consolidates_first_then_decays_and_the_summary_says_both(self):
        for n in range(1, 61):
            self.table.add(n, OLD - timedelta(days=n))  # old AND similar: consolidation gets them first
        summary = self.cycle(archive="on", decay="on")["memory"]
        self.assertEqual((len(self.rules()), self.table.count("archived")), (1, 60))
        self.assertTrue(summary["consolidation"])
        self.assertEqual((summary["decay"]["stale"], summary["decay"]["archived"]), (0, 0))  # already retired by the consolidation, so nothing is left to decay
        self.assertLess(self.decisions().index("episodes_consolidated"), self.decisions().index("episodes_decayed"))

    def test_the_job_decays_what_no_rule_covers_and_the_audit_line_counts_it(self):
        for n in range(1, 6):
            self.table.add(n, OLD, insight=f"Unrelated note number {n} about feed price {n * 7} and the weather")  # too few and too different to become a rule
        summary = self.cycle(decay="on")["memory"]
        self.assertEqual((summary["decay"]["archived"], self.table.count("archived")), (5, 5))
        cycle = next(e for e in self.audit if e["decision"] == "memory_cycle")
        self.assertEqual((cycle["decayed"], cycle["decay_preview"]), (5, 0))

    def test_an_archived_episode_is_kept_and_a_rule_that_cites_it_still_stands(self):
        for n in range(1, 21):
            self.table.add(n, OLD)
        self.cycle(archive="on", decay="on")
        (rule,) = self.rules().values()
        for signature in rule["source_vector_ids"]:
            self.assertIn(signature, self.table.rows)  # the row is still there, status archived
            self.assertEqual(self.table.rows[signature]["status"], "archived")
        self.assertEqual(len(self.controller.rules_for("consultation")), 1)


# ================================================================================================ 2. TIERS, 3. SWITCHES
class TierAndSwitchTests(Lifecycle):
    def fill(self):
        for n in range(1, 41):
            self.table.add(n, OLD)

    def test_free_pro_unknown_and_no_tier_are_skipped_by_both_jobs(self):
        self.fill()
        for tier in ("free", "pro", "internal", "platinum", "", None, 3):
            report = self.consolidate(tier=tier, archive="on")
            self.assertIn("enterprise and consultation", report, tier)
            result = self.decay(tier=tier, decay="on")
            self.assertEqual((result["ran"], result["archived"]), (False, 0), tier)
            self.assertIn("enterprise and consultation", result["reason"], tier)
        self.assertEqual((self.rules(), self.table.count("archived"), self.table.archived_calls), ({}, 0, []))

    def test_enterprise_and_consultation_are_the_eligible_tiers_and_that_is_what_the_policy_pins(self):
        self.assertEqual(mc.FULL_MEMORY_TIERS, frozenset({"enterprise", "consultation"}))
        for tier in ("enterprise", "consultation"):
            self.assertTrue(mc.tier_allowed(tier))
            self.assertTrue(self.decay(tier=tier)["ran"], tier)
        self.assertFalse(mc.tier_allowed("pro"))  # the brief names Pro; the policy does not: an owner decision (SYSTEM_MANUAL 6.10), not a silent change

    def test_the_job_itself_uses_the_enterprise_tier_for_the_pools_rules_and_decay(self):
        self.fill()
        summary = self.cycle(archive="on", decay="on")["memory"]
        self.assertTrue(summary["consolidation"])
        self.assertTrue(summary["decay"]["ran"])

    def test_only_the_shared_pool_has_an_episode_source_a_tenant_is_never_read(self):
        self.table.add(1, OLD, owner="user-42")
        for owner in ("user-42", "someone-else", "unknown", ""):
            self.assertEqual(self.controller.decay_stale_episodes(owner, "enterprise", NOW)["stale"], 0, owner)
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(mc, "_stale_pool_sync") as read:
            self.assertEqual(mc.fetch_stale_pool_episodes("user-42", NOW), [])
            read.assert_not_called()
        self.assertEqual(self.table.rows[vid(1)]["status"], "active")

    def test_shadow_and_off_change_nothing(self):
        self.fill()
        for value in ("shadow", "off"):
            self.consolidate(memory=value, archive="on")
            result = self.decay(memory=value, decay="on")
            self.assertEqual((result["archived"], result["preview"] or result["ran"] is False), (0, True), value)
        self.assertEqual((self.rules(), self.table.count("archived")), ({}, 0))
        self.assertEqual(self.decay(memory="off")["reason"], "the memory controller is switched off")

    def test_a_typo_in_the_decay_switch_never_turns_it_on(self):
        self.fill()
        for typo in ("yes please", "onn", "enabled", "false", "0", ""):
            self.assertEqual(self.decay(decay=typo)["archived"], 0, typo)
        self.assertEqual(self.table.count("archived"), 0)
        for good in ("on", "true", "1", "yes", " ON "):
            self.assertTrue(self.decay(decay=good)["archived"] > 0 or self.table.count("archived") > 0, good)

    def test_a_ceo_lesson_a_users_own_row_and_a_non_episode_are_never_decayed(self):
        self.table.add(1, OLD, role="CEO")
        self.table.add(2, OLD, owner="user-42")
        self.table.add(3, OLD, source="system_observation")
        self.table.add(4, OLD, status="probation")
        self.table.add(5, OLD)
        self.decay(decay="on")
        self.assertEqual([self.table.rows[vid(n)]["status"] for n in (1, 2, 3, 4, 5)], ["active", "active", "active", "probation", "archived"])
        self.controller._stale = lambda owner, now: [self.table.rows[vid(1)]]  # even a reader that wrongly returned a CEO row cannot get it archived
        self.decay(decay="on")
        self.assertEqual(self.table.rows[vid(1)]["status"], "active")

    def test_one_cycle_archives_at_most_the_cap_and_the_rest_wait_for_the_next(self):
        for n in range(1, 11):
            self.table.add(n, OLD, insight=f"Distinct fact {n} about topic {n * 13} unrelated to anything else here")
        self.controller._stale = lambda owner, now: self.table.episodes(owner)  # a reader that ignores the cap: the CONTROLLER must still hold it
        with mock.patch.object(mc, "MAX_DECAY_PER_CYCLE", 4):
            first = self.decay(decay="on")
            self.assertEqual((first["archived"], self.table.count("archived")), (4, 4))
            second = self.decay(decay="on")
        self.assertEqual(self.table.count("archived"), 8)
        self.assertEqual(second["archived"], 4)

    def test_a_failing_archive_leaves_the_episode_active_and_is_counted(self):
        self.table.add(1, OLD)
        self.table.add(2, OLD)
        calls = []

        def flaky(signature, actor, reason):
            calls.append(signature)
            if len(calls) == 1:
                raise RuntimeError("database down")
            return self.table.archive(signature, actor, reason)

        self.controller._archiver = flaky
        with self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
            result = self.decay(decay="on")
        self.assertEqual((result["archived"], result["failed"]), (1, 1))
        self.assertEqual(sorted(self.table.rows[vid(n)]["status"] for n in (1, 2)), ["active", "archived"])  # the failed one is retried by the next cycle, never lost


# ================================================================================================ 4. THE SQL
class FakeConn:
    """Records the SQL of one transaction and answers with ``rows``. ``fail_on`` names a column whose presence in a statement raises Postgres 42703 (that migration is not applied)."""

    def __init__(self, rows=(), fail_on=(), boom=False):
        self.statements, self.rows, self.fail_on, self.boom = [], list(rows), tuple(fail_on), boom
        self.description = [(c,) for c in ("vectorId", "role", "createdAt")]

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.statements.append((sql, tuple(params)))
        if self.boom:
            raise RuntimeError("connection reset")
        for column in self.fail_on:
            if column in sql:
                raise RuntimeError({"C": "42703", "M": f'column "{column}" does not exist'})

    def fetchall(self):
        return [tuple(row.get(c[0]) for c in self.description) for row in self.rows]


def transactions(*conns):
    queue = list(conns)

    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        yield queue.pop(0)

    return transaction


class SqlTests(unittest.TestCase):
    def read(self, *conns):
        with mock.patch.object(db, "transaction", transactions(*conns)):
            return mc._stale_pool_sync(NOW - timedelta(days=mc.DECAY_AFTER_DAYS), 50)

    def test_the_stale_read_is_the_pools_user_interaction_rows_only_and_never_a_ceo_lesson(self):
        conn = FakeConn(rows=[{"vectorId": vid(1), "role": "CAO", "createdAt": OLD}])
        self.assertEqual(len(self.read(conn)), 1)
        sql, params = conn.statements[0]
        for fragment in ('"status" = %s', '"sourceType" = %s', '"role" NOT IN (%s)', '"ownerId" IS NULL', 'COALESCE("lastVerifiedAt","createdAt") < %s', "LIMIT %s"):
            self.assertIn(fragment, sql)
        self.assertEqual(params[:3], ("active", "user_interaction", "CEO"))
        self.assertEqual((params[-1], sql.count("%s"), len(params)), (50, len(params), 5))
        self.assertTrue(sql.lstrip().upper().startswith("SELECT"))
        self.assertNotIn("DELETE", sql.upper())

    def test_a_database_without_the_verified_column_ages_a_row_by_its_creation_date(self):
        failing, working = FakeConn(fail_on=("lastVerifiedAt",)), FakeConn(rows=[{"vectorId": vid(1), "role": "CAO", "createdAt": OLD}])
        self.assertEqual(len(self.read(failing, working)), 1)
        self.assertIn('"ownerId" IS NULL', working.statements[0][0])  # still the pool only
        self.assertNotIn("lastVerifiedAt", working.statements[0][0])

    def test_a_database_without_the_owner_column_falls_back_last_where_every_row_is_the_pools(self):
        first, second, third = FakeConn(fail_on=("lastVerifiedAt",)), FakeConn(fail_on=("ownerId",)), FakeConn(rows=[{"vectorId": vid(1), "role": "CAO", "createdAt": OLD}])
        self.assertEqual(len(self.read(first, second, third)), 1)
        self.assertNotIn("ownerId", third.statements[0][0])

    def test_any_other_database_error_is_raised_not_swallowed(self):
        with self.assertRaises(RuntimeError):
            self.read(FakeConn(boom=True))

    def test_the_controller_module_issues_no_delete_of_any_kind(self):
        source = (BACKEND_DIR / "app" / "orchestration" / "memory_controller.py").read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM", source.upper())

    def test_the_archive_step_is_the_executives_soft_archive_by_vector_id(self):
        calls = []

        async def fake_archive(key, actor, reason="", *, by_vector_id=False):
            calls.append((key, actor, reason, by_vector_id))
            return {"ok": True}

        with mock.patch.object(ctl, "archive", fake_archive):
            self.assertTrue(mc._archive_default(vid(1), "chief_of_staff", "decayed: older than 365 days"))
        self.assertEqual(calls, [(vid(1), "chief_of_staff", "decayed: older than 365 days", True)])
        source = (BACKEND_DIR / "app" / "memory" / "controller.py").read_text(encoding="utf-8")
        self.assertIn('"memory_status_change"', source)  # ctl.set_status writes this AdminAuditLog row in the same transaction as the status change
        self.assertIn('UPDATE "ExecutiveMemory" SET "status"=%s WHERE "id"=%s', source)


# ================================================================================================ 5. FAILURES
class FailureTests(Lifecycle):
    def test_an_unreadable_stale_read_is_an_audit_row_and_not_an_exception(self):
        def broken(owner, now):
            raise RuntimeError("connection reset by peer postgres://user:secret@host/db")

        self.controller._stale = broken
        with self.assertLogs("app.orchestration.memory_controller", level="ERROR") as logs:
            result = self.decay(decay="on")
        self.assertEqual((result["ran"], result["archived"], result["reason"]), (False, 0, "the stale episodes could not be read"))
        row = next(e for e in self.audit if e["decision"] == "episodes_decay_failed")
        self.assertEqual((row["owner"], row["error"]), (mc.POOL_USER_ID, "RuntimeError"))
        self.assertNotIn("secret", str(self.audit) + "\n".join(logs.output))  # only the exception TYPE is ever recorded

    def test_an_unreadable_episode_read_is_an_audit_row_not_nothing_to_distil(self):
        written = []
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(mc, "_pool_episodes_sync", side_effect=RuntimeError("boom")), \
                mock.patch.object(mc, "_default_audit", side_effect=written.append), self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
            self.assertEqual(mc.fetch_pool_episodes(mc.POOL_USER_ID), [])
        self.assertEqual([(e["decision"], e["error"]) for e in written], [("episodes_read_failed", "RuntimeError")])

    def test_the_audit_write_is_a_real_admin_audit_log_insert_and_a_failing_write_never_raises(self):
        conn = FakeConn()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "transaction", transactions(conn)):
            mc._default_audit({"decision": "episodes_decayed", "owner": mc.POOL_USER_ID, "stale": 3})
        sql, params = conn.statements[0]
        self.assertIn('INSERT INTO "AdminAuditLog"', sql)
        self.assertEqual(params[:3], (mc.AUDIT_ACTOR, mc.AUDIT_ACTION, mc.AUDIT_TARGET))
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "transaction", side_effect=RuntimeError("down")), \
                self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
            mc._default_audit({"decision": "x"})  # logged, not raised

    def test_a_broken_decay_step_never_costs_the_cycle_and_the_next_cycle_runs(self):
        self.table.add(1, OLD)
        self.controller.decay_stale_episodes = mock.Mock(side_effect=RuntimeError("bug"))
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            self.cycle(decay="on")  # learn() never raises
        self.assertIn("memory_step_failed", self.decisions())
        self.assertIn("learning_cycle", self.decisions())  # the constraint learning above it was saved first
        del self.controller.decay_stale_episodes
        self.assertEqual(self.cycle(decay="on")["memory"]["decay"]["archived"], 1)  # the next cycle does the work

    def test_the_job_loop_survives_a_failing_cycle(self):
        engine = mock.Mock()
        engine.learn.side_effect = [RuntimeError("cycle failed"), {"ok": True}]
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            ran = asyncio.run(oe.run_learning_job(engine, interval_seconds=0, first_delay_seconds=0, max_cycles=2))
        self.assertEqual((ran, engine.learn.call_count), (2, 2))


# ================================================================================================ 6. THE SCHEDULE
@unittest.skipIf(yaml is None, "PyYAML is not installed")
class ScheduleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        doc = yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))
        cls.web = {s["name"]: {v["key"]: v.get("value") for v in s["envVars"]} for s in doc["services"] if s["type"] == "web"}
        cls.crons = [s for s in doc["services"] if s["type"] == "cron"]

    def test_the_lifecycle_runs_inside_the_24h_job_that_both_services_schedule(self):
        self.assertEqual(sorted(self.web), ["caip-backend", "caip-backend-staging"])
        for env in self.web.values():
            self.assertEqual(str(env["ORCHESTRATION_OPTIMIZER_SCHEDULE"]).lower(), "true")
        self.assertEqual(oe.LEARN_INTERVAL_SECONDS, 24 * 3600)

    def test_both_archive_switches_are_unset_so_nothing_is_archived_in_production_by_the_owners_decision(self):
        for env in self.web.values():
            self.assertNotIn("ORCHESTRATION_MEMORY_ARCHIVE", env)
            self.assertNotIn("ORCHESTRATION_MEMORY_DECAY", env)
        with switches():
            self.assertEqual((mc.archive_enabled(), mc.decay_enabled()), (False, False))

    def test_there_is_no_second_scheduler_for_the_memory_lifecycle(self):
        self.assertEqual([c["name"] for c in self.crons], ["caip-sustainable-fetcher"])

    def test_the_job_is_started_by_the_app_and_runs_the_memory_step_with_decay(self):
        import inspect

        self.assertIn("self._learn_memory(", inspect.getsource(oe.OptimizationEngine.learn))
        self.assertIn("decay_stale_episodes", inspect.getsource(oe.OptimizationEngine._learn_memory))
        self.assertIn("start_learning_job", (BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8"))

    def test_the_decay_age_is_the_read_gates_so_decay_hides_nothing_a_reader_could_see(self):
        self.assertEqual(mc.DECAY_AFTER_DAYS, ctl.POLICY["read"]["max_age_days"])


if __name__ == "__main__":
    unittest.main()
