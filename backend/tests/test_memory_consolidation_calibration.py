"""
Memory CONSOLIDATION and CALIBRATION (app/memory/controller.py: consolidate, calibrate, calibrate_for_audit) and their wiring: the COO's consolidate_memories tool, the
consolidation the COO's audit report triggers, and the calibration an approval or rejection makes.

    cd backend; python -m unittest tests.test_memory_consolidation_calibration

Groups. (1) the pure logic: clustering, the deterministic head, the word link between a decision and a memory. (2) the tool and the report, with the controller replaced
by a recorder. (3) the approval flow. (4) the REAL local database (skipped unless it has the calibrationScore column; never Neon): rows merged, archived and never deleted,
the audit rows, the counter clamped, a changed row refused. Every row group 4 makes carries the TAG and is removed.
"""

import asyncio
import json
import os
import random
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import coo_tools, exec_tools, memory_tools, operational_approval as oa  # noqa: E402
from app.api import authorization  # noqa: E402
from app.governance import admin_store, db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_mission_control_api import DB_READY, LOCAL_URL, _sql  # noqa: E402

TAG = "consol"
BASE = datetime(2026, 12, 1, 9, 0, 0)


def run(coro):
    return asyncio.run(coro)


def sig(n):
    return "mem-" + f"{n:032x}"


def mem(n, role="CAO", title="DO below 4.0 mg/L means no feed increase", insight="When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration",
        context=None, minutes=0):
    return {"vectorId": sig(n), "role": role, "title": title, "insight": insight, "context": context, "createdAt": BASE + timedelta(minutes=minutes)}


FEED_A = mem(1, title="Low oxygen stops feeding", insight="Never raise the feed ration when dissolved oxygen falls below 4.0 mg/L because fish cannot digest it", minutes=1)
FEED_B = mem(2, title="Oxygen under 4.0 mg/L: hold the feed", insight="Do not raise the feed ration when dissolved oxygen falls below 4.0 mg/L because fish cannot use it", minutes=2)
FEED_C = mem(3, title="No extra feed in low oxygen", insight="Never raise the feed ration when dissolved oxygen is below 4.0 mg/L, fish cannot digest it", minutes=3)
BELT = mem(4, title="Check belts weekly", insight="Always check the conveyor belts every week for wear and tension before the harvest", minutes=4)


# ================================================================================================ 1. THE PURE LOGIC
class ClusterTests(unittest.TestCase):
    def test_similar_memories_of_one_role_form_one_cluster_and_an_unrelated_one_stays_out(self):
        (cluster,) = ctl.cluster_episodes([FEED_A, FEED_B, FEED_C, BELT])
        self.assertEqual({m["vectorId"] for m in cluster["members"]}, {sig(1), sig(2), sig(3)})
        self.assertEqual(cluster["role"], "CAO")

    def test_different_roles_never_share_a_cluster_however_alike(self):
        twin = {**FEED_B, "vectorId": sig(9), "role": "CTO"}
        self.assertEqual(ctl.cluster_episodes([FEED_A, twin]), [])

    def test_a_lone_memory_is_not_a_cluster_and_nothing_gives_nothing(self):
        self.assertEqual(ctl.cluster_episodes([FEED_A]), [])
        self.assertEqual(ctl.cluster_episodes([]), [])

    def test_the_result_does_not_depend_on_the_order_the_rows_arrive_in(self):
        rows = [FEED_A, FEED_B, FEED_C, BELT, mem(5, minutes=5), mem(6, role="CTO", title="Pin versions", insight="Always pin dependency versions before a release", minutes=6)]
        want = None
        for seed in range(25):
            shuffled = rows[:]
            random.Random(seed).shuffle(shuffled)
            got = [(c["role"], c["head"]["vectorId"], sorted(m["vectorId"] for m in c["members"])) for c in ctl.cluster_episodes(shuffled)]
            want = want or got
            self.assertEqual(got, want, seed)

    def test_the_head_is_the_most_salient_and_then_the_oldest(self):
        rich = mem(7, title="Low oxygen stops feeding", insight="Never raise the feed ration when dissolved oxygen falls below 4.0 mg/L because fish cannot digest it",
                   context="Seen on a real tank in 2026 after a feed spike; the water stayed low for hours.", minutes=9)
        plain = {**rich, "vectorId": sig(8), "context": None, "createdAt": BASE}
        (cluster,) = ctl.cluster_episodes([plain, rich])
        self.assertEqual(cluster["head"]["vectorId"], sig(7))  # the extra context scores higher, so it wins over the older one
        same_a, same_b = mem(10, minutes=1), mem(11, minutes=2)
        (tie,) = ctl.cluster_episodes([same_b, same_a])
        self.assertEqual(tie["head"]["vectorId"], sig(10))  # equal salience: the oldest stays

    def test_the_merged_context_notes_the_episodes_and_keeps_the_original(self):
        text = ctl._merged_context("Seen on tank 4.", [sig(2), sig(3)], 3)
        self.assertIn("3 similar episodes", text)
        self.assertIn(sig(2), text)
        self.assertIn("Seen on tank 4.", text)
        self.assertLessEqual(len(ctl._merged_context("x" * 5000, [sig(i) for i in range(9)], 10)), memory_tools.MAX_CONTEXT)

    def test_the_coo_reviews_the_cao_cto_and_cmo_and_not_its_own_or_the_ceos(self):
        self.assertEqual(ctl._coo_roles(), ["CAO", "CMO", "CTO"])


class BearsOnTests(unittest.TestCase):
    def test_a_request_that_covers_a_memory_bears_on_it(self):
        words = ctl.strategy_store.words("Do not raise the feed ration when dissolved oxygen falls: fish cannot use it, so hold the feed")
        self.assertIsNotNone(ctl.bears_on(FEED_B, words))

    def test_an_unrelated_request_and_a_thin_overlap_do_not(self):
        self.assertIsNone(ctl.bears_on(FEED_B, ctl.strategy_store.words("Publish the new brand video on the website")))
        self.assertIsNone(ctl.bears_on(FEED_B, ctl.strategy_store.words("feed ration")))  # two shared words: under min_shared

    def test_a_memory_with_no_words_never_matches(self):
        self.assertIsNone(ctl.bears_on({"title": "", "insight": ""}, ctl.strategy_store.words("anything at all here")))


class ScoreTests(unittest.TestCase):
    def test_the_score_is_clamped(self):
        self.assertEqual((ctl._clamp_score(11), ctl._clamp_score(-11), ctl._clamp_score(3)), (10, -10, 3))

    def test_a_bad_outcome_signature_or_actor_never_reaches_the_database(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", side_effect=AssertionError("reached the database")):
            for outcome, signature, actor, reason in (("maybe", sig(1), "a", "bad_outcome"), ("approved", "mem-short", "a", "bad_signature"), ("approved", None, "a", "bad_signature"),
                                                      ("approved", sig(1) + "'; DROP", "a", "bad_signature"), ("approved", sig(1), "  ", "actor_required")):
                self.assertEqual(run(ctl.calibrate(signature, outcome, actor)), {"ok": False, "reason": reason})

    def test_no_database_is_a_plain_reason_and_not_an_exception(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(run(ctl.calibrate(sig(1), "approved", "a"))["reason"], "database_not_configured")
            self.assertEqual(run(ctl.consolidate())["reason"], "database_not_configured")

    def test_the_policy_numbers_are_in_the_one_table(self):
        self.assertEqual(ctl.POLICY["calibration"]["step"], 1)
        self.assertEqual((ctl.POLICY["calibration"]["min"], ctl.POLICY["calibration"]["max"]), (-10, 10))
        self.assertEqual(ctl.POLICY["consolidate"]["min_cluster"], 2)

    def test_consolidate_refuses_a_role_the_coo_does_not_review_and_a_missing_actor(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", side_effect=AssertionError("reached the database")):
            for role in ("COO", "CEO", "intern", ""):
                self.assertEqual(run(ctl.consolidate(role))["reason"], "role_not_reviewed_by_coo", role)
            self.assertEqual(run(ctl.consolidate(actor=" "))["reason"], "actor_required")

    def test_the_render_never_prints_a_memory_text(self):
        text = ctl.render_consolidation({"ok": True, "applied": True, "considered": 3, "more_clusters": 0,
                                         "clusters": [{"role": "CAO", "merged": sig(1), "title": "Low oxygen stops feeding", "episodes": 3, "archive": [sig(2), sig(3)], "done": True}]})
        self.assertIn(sig(1), text)
        self.assertIn("[done]", text)
        self.assertNotIn("dissolved oxygen", text)
        self.assertIn("nothing to merge", ctl.render_consolidation({"ok": True, "considered": 4, "clusters": []}))
        self.assertIn("did not run (status_column_missing)", ctl.render_consolidation({"ok": False, "reason": "status_column_missing"}))


# ================================================================================================ 2. THE TOOL AND THE REPORT
class FakeController:
    """Stands in for controller.consolidate and records the calls."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result if result is not None else {"ok": True, "applied": True, "considered": 3, "more_clusters": 0, "reason": None, "clusters": [
            {"role": "CAO", "merged": sig(1), "title": "Low oxygen stops feeding", "episodes": 3, "archive": [sig(2), sig(3)], "done": True, "reason": None}]}

    async def consolidate(self, role=None, *, actor="ai_coo", apply=True):
        self.calls.append({"role": role, "actor": actor, "apply": apply})
        return {**self.result, "applied": apply and self.result.get("applied", True)}


class ToolCase(unittest.TestCase):
    switch = "on"

    def setUp(self):
        self.fake = FakeController()
        self.off = mock.AsyncMock(return_value=None)
        for patch in (mock.patch.dict(os.environ, {oa.ENV_SWITCH: self.switch}), mock.patch.object(db, "is_configured", return_value=True),
                      mock.patch.object(ctl, "consolidate", self.fake.consolidate), mock.patch.object(memory_tools, "switched_off", self.off), mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)

    def tool(self, *args):
        return run(coo_tools.consolidate_memories(*args))


class ConsolidateToolTests(ToolCase):
    def test_it_merges_through_the_controller_as_the_coo_and_says_what_was_merged(self):
        text, ok, target, rows = self.tool("CAO", False)
        self.assertEqual((ok, target, rows), (True, "memory:consolidate", 1))
        self.assertEqual(self.fake.calls, [{"role": "CAO", "actor": coo_tools.PROMOTE_ACTOR, "apply": True}])
        self.assertIn("merged 1 cluster", text)
        self.assertIn("archived 2", text)

    def test_with_no_role_it_covers_all_three(self):
        self.tool()
        self.assertEqual(self.fake.calls[0]["role"], None)

    def test_a_role_the_coo_does_not_review_or_a_bad_flag_is_refused_before_anything_runs(self):
        for role in ("COO", "CEO", "intern", 5, ["CAO"]):
            text, ok, _, _ = self.tool(role)
            self.assertFalse(ok, role)
            self.assertTrue(text.startswith("ERROR:"), role)
        self.assertFalse(self.tool("CAO", "yes")[1])
        self.assertEqual(self.fake.calls, [])

    def test_a_preview_changes_nothing_and_needs_no_switch(self):
        with mock.patch.dict(os.environ, {oa.ENV_SWITCH: "off"}):
            text, ok, _, _ = self.tool(None, True)
        self.assertTrue(ok)
        self.assertEqual(self.fake.calls, [{"role": None, "actor": coo_tools.PROMOTE_ACTOR, "apply": False}])
        self.assertIn("WOULD merge", text)

    def test_with_the_switch_off_it_will_not_merge_and_says_so(self):
        with mock.patch.dict(os.environ, {oa.ENV_SWITCH: "off"}):
            text, ok, _, _ = self.tool("CAO")
        self.assertFalse(ok)
        self.assertIn("switched OFF", text)
        self.assertEqual(self.fake.calls, [])

    def test_a_killed_coo_or_an_unreadable_kill_state_refuses_and_touches_nothing(self):
        self.off.return_value = memory_tools.SWITCHED_OFF
        text, ok, _, _ = self.tool("CAO")
        self.assertFalse(ok)
        self.assertIn("NOT CONSOLIDATED", text)
        self.off.return_value = memory_tools.KILL_UNREADABLE
        self.assertFalse(self.tool("CAO")[1])
        self.assertEqual(self.fake.calls, [])

    def test_no_database_is_a_plain_refusal(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertFalse(self.tool("CAO")[1])
        self.assertEqual(self.fake.calls, [])


class WiringTests(ToolCase):
    def test_only_the_coo_is_offered_the_tool_and_the_handler_refuses_everyone_else(self):
        self.assertIn("consolidate_memories", coo_tools.TOOL_NAMES)
        self.assertIn("consolidate_memories", exec_tools.tool_names("coo"))
        self.assertEqual({s["name"] for s in coo_tools.SPECS}, set(coo_tools.TOOL_NAMES))
        for role in ("cao", "cmo", "cto", "ceo", "intern", ""):
            self.assertNotIn("consolidate_memories", exec_tools.tool_names(role), role)
            self.assertFalse(run(coo_tools.handle(role, "consolidate_memories", {}, exec_tools.ExecOutcome(role or "x")))[1], role)
        self.assertEqual(self.fake.calls, [])

    def test_the_tool_is_reached_through_the_router_for_the_coo_and_is_bounded_per_answer(self):
        outcome = exec_tools.ExecOutcome("coo")
        for _ in range(coo_tools.MAX_CONSOLIDATIONS_PER_TURN + 2):
            run(coo_tools.handle("coo", "consolidate_memories", {"preview": True}, outcome))
        self.assertEqual(len(self.fake.calls), coo_tools.MAX_CONSOLIDATIONS_PER_TURN)
        block = SimpleNamespace(type="tool_use", id="t1", name="consolidate_memories", input={"preview": True})
        refused = run(exec_tools.handle_block("cao", block, exec_tools.ExecOutcome("cao")))
        self.assertTrue(refused["is_error"] and "not one of your tools" in refused["content"])

    def test_a_crash_inside_the_tool_never_escapes_the_handler(self):
        with mock.patch.object(coo_tools, "consolidate_memories", side_effect=RuntimeError("boom")):
            text, ok, _, _ = run(coo_tools.handle("coo", "consolidate_memories", {}, exec_tools.ExecOutcome("coo")))
        self.assertFalse(ok)
        self.assertIn("Nothing was changed", text)

    def test_the_audit_details_allowlist_knows_the_two_new_actions_and_drops_other_keys(self):
        for action in ("memory_consolidation", "memory_calibration"):
            self.assertIn(action, admin_store.DETAIL_KEYS)
        shown, redacted = admin_store.present_details("memory_calibration", {"outcome": "approved", "from": 1, "to": 2, "audit_id": 5, "x": "text"})
        self.assertEqual((shown, redacted), ({"outcome": "approved", "from": 1, "to": 2, "audit_id": 5}, False))


class AuditReportTriggersConsolidationTests(ToolCase):
    """generate_audit_report runs the consolidation after a SUCCESSFUL report: for real when the switch is on, as a preview when it is off."""

    def report(self, ok=True):
        with mock.patch.object(coo_tools.audit_report, "generate", mock.AsyncMock(return_value=("AUDIT REPORT: last 7 day(s)", ok))):
            return run(coo_tools.generate_audit_report("week"))

    def test_a_report_with_something_to_merge_says_so_and_merges_when_the_switch_is_on(self):
        text, ok, target, _ = self.report()
        self.assertEqual((ok, target), (True, "audit_report"))
        self.assertTrue(text.startswith("AUDIT REPORT: last 7 day(s)"))
        self.assertIn("Memory consolidation merged 1 cluster", text)
        self.assertEqual(self.fake.calls, [{"role": None, "actor": coo_tools.PROMOTE_ACTOR, "apply": True}])

    def test_with_the_switch_off_the_report_only_previews_and_says_nothing_was_merged(self):
        with mock.patch.dict(os.environ, {oa.ENV_SWITCH: "off"}):
            text, _, _, _ = self.report()
        self.assertEqual(self.fake.calls, [{"role": None, "actor": coo_tools.PROMOTE_ACTOR, "apply": False}])
        self.assertIn("WOULD merge", text)
        self.assertIn("Preview only", text)

    def test_nothing_to_merge_adds_no_line_to_the_report(self):
        self.fake.result = {"ok": True, "applied": False, "considered": 0, "clusters": [], "more_clusters": 0, "reason": None}
        self.assertEqual(self.report()[0], "AUDIT REPORT: last 7 day(s)")

    def test_a_failed_report_triggers_nothing(self):
        self.assertFalse(self.report(ok=False)[1])
        self.assertEqual(self.fake.calls, [])

    def test_a_killed_coo_triggers_nothing_and_a_crash_never_costs_the_report(self):
        self.off.return_value = memory_tools.SWITCHED_OFF
        self.assertEqual(self.report()[0], "AUDIT REPORT: last 7 day(s)")
        self.assertEqual(self.fake.calls, [])
        self.off.return_value = None
        with mock.patch.object(ctl, "consolidate", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            text, ok, _, _ = self.report()
        self.assertEqual((ok, text), (True, "AUDIT REPORT: last 7 day(s)"))


# ================================================================================================ 3. THE APPROVAL FLOW
from tests.test_approval_execution import ApprovalBase, stored_request  # noqa: E402


class ApprovalCalibratesTests(ApprovalBase):
    """A person's approve or reject, through the real endpoint, calibrates the memories the request bears on. A delegated decision does not."""

    def build_with_spy(self, human="Pending"):
        self.build(stored_request("cto"), human=human)
        self.spy = mock.AsyncMock(return_value={"ok": True, "outcome": "approved", "matched": [], "moved": [], "reason": None})
        patcher = mock.patch.object(ctl, "calibrate_for_audit", self.spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_approval_calibrates_with_the_outcome_approved_and_the_actor(self):
        self.build_with_spy()
        self.assertEqual(self.act("approve").status_code, 200)
        self.spy.assert_awaited_once_with(7, "approved", "joe")

    def test_a_rejection_calibrates_with_the_outcome_rejected(self):
        self.build_with_spy()
        self.assertEqual(self.act("reject").status_code, 200)
        self.spy.assert_awaited_once_with(7, "rejected", "joe")

    def test_a_refused_decision_calibrates_nothing(self):
        self.build_with_spy(human="Approved")  # already decided: the endpoint answers 409
        self.assertEqual(self.act("approve").status_code, 409)
        self.spy.assert_not_awaited()

    def test_a_crash_in_calibration_never_undoes_or_blocks_the_decision(self):
        self.build_with_spy()
        self.spy.side_effect = RuntimeError("boom")
        response = self.act("approve")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["human_action"], "Approved")

    def test_a_delegated_decision_is_not_the_ceos_own_and_does_not_calibrate(self):
        self.build_with_spy()
        run(authorization.apply_decision(7, "approve", oa.ACTOR, remember=False))
        self.spy.assert_not_awaited()

    def test_the_decision_is_still_final_and_the_learning_loop_still_runs(self):
        self.build_with_spy()
        self.act("approve")
        self.assertEqual(self.remembered, [(7, "joe")])  # the existing learning loop is untouched
        self.assertEqual(self.act("approve").status_code, 409)
        self.assertEqual(self.spy.await_count, 1)  # a second click calibrates nothing more


class CalibrateForAuditLogicTests(unittest.TestCase):
    """calibrate_for_audit with the two database reads replaced: which memories move, and when it refuses."""

    ROW = {"agentId": "cao", "query": "Should we raise the feed ration when dissolved oxygen is below 4.0 mg/L?", "humanAction": "Approved",
           "authorizationRequest": {"action_summary": "Hold the feed ration when dissolved oxygen falls below 4.0 mg/L", "impact": "Fish cannot digest feed in low oxygen water."}}

    def go(self, outcome="approved", row=None, memories=None):
        row = self.ROW if row is None else row
        memories = [FEED_A, FEED_B, BELT] if memories is None else memories
        seen = []

        async def fake_calibrate(signature, out, actor="x", *, audit_id=None):
            seen.append((signature, out, actor, audit_id))
            return {"ok": True, "from": 0, "to": 1 if out == "approved" else -1}

        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", mock.AsyncMock(return_value=(row, memories))), \
                mock.patch.object(ctl, "calibrate", fake_calibrate):
            return run(ctl.calibrate_for_audit(7, outcome, "joe")), seen

    def test_only_the_memories_the_request_covers_move_and_an_unrelated_one_does_not(self):
        result, seen = self.go()
        self.assertTrue(result["ok"])
        self.assertEqual({s[0] for s in seen}, {sig(1), sig(2)})
        self.assertNotIn(sig(4), result["matched"])
        self.assertTrue(all(s[1:] == ("approved", "ai_calibration:joe", 7) for s in seen))

    def test_a_rejection_moves_them_down_and_at_most_three_are_touched(self):
        many = [mem(30 + i, title=f"Low oxygen stops feeding {i}", insight="Never raise the feed ration when dissolved oxygen falls below 4.0 mg/L because fish cannot digest it") for i in range(6)]
        _, seen = self.go("rejected", row={**self.ROW, "humanAction": "Rejected"}, memories=many)
        self.assertEqual(len(seen), ctl.POLICY["calibration"]["max_memories"])
        self.assertTrue(all(s[1] == "rejected" for s in seen))

    def test_it_is_deterministic(self):
        first = self.go()[0]["matched"]
        for _ in range(5):
            self.assertEqual(self.go(memories=[BELT, FEED_B, FEED_A])[0]["matched"], first)

    def test_it_refuses_when_the_stored_decision_is_not_the_one_reported_and_moves_nothing(self):
        result, seen = self.go("rejected")  # the row says Approved
        self.assertEqual((result["ok"], result["reason"], seen), (False, "decision_mismatch", []))
        result, seen = self.go("approved", row={**self.ROW, "humanAction": "Pending"})
        self.assertEqual((result["reason"], seen), ("decision_mismatch", []))

    def test_no_row_no_request_or_no_matching_memory_is_a_quiet_nothing(self):
        for row, reason in ((None, "not_found"), ({**self.ROW, "authorizationRequest": None}, "no_request")):
            with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", mock.AsyncMock(return_value=(row, [FEED_A]))):
                self.assertEqual(run(ctl.calibrate_for_audit(7, "approved"))["reason"], reason)
        result, seen = self.go(memories=[BELT])
        self.assertEqual((result["ok"], result["matched"], seen), (True, [], []))

    def test_a_database_failure_or_a_bad_outcome_is_a_reason_and_not_an_exception(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", mock.AsyncMock(side_effect=RuntimeError("down"))):
            self.assertEqual(run(ctl.calibrate_for_audit(7, "approved"))["reason"], "database_error")
        self.assertEqual(run(ctl.calibrate_for_audit(7, "maybe"))["reason"], "bad_outcome")


# ================================================================================================ 4. THE REAL LOCAL DATABASE
def _ready():
    if not DB_READY or not LOCAL_URL:
        return False
    try:
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
            _sql('SELECT "status","calibrationScore" FROM "ExecutiveMemory" LIMIT 1')
        return True
    except Exception:
        return False


REAL_DB = _ready()
NEEDS_DB = "needs the LOCAL prisma dev database with ExecutiveMemory.status and .calibrationScore (apply both migrations). It never runs against Neon."


class RealDbCase(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch("builtins.print"), mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL})):  # the LOCAL database only: never Neon
            patcher.start()
            self.addCleanup(patcher.stop)
        self.first_log = _sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self._clean()
        self.addCleanup(self._clean)

    def _clean(self):
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" IN (%s,%s) AND "actorId" IN (%s,%s,%s)',
             (self.first_log, "memory_consolidation", "memory_calibration", "ai_coo", "ai_calibration", "ai_calibration:joe"))

    def add(self, n, role="CAO", status="probation", title=None, insight=None, context=None, minutes=0, score=0):
        _sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight","context","status","calibrationScore","createdAt") VALUES (gen_random_uuid()::text,%s,%s,%s,%s,%s,%s,%s,%s)',
             (sig(n), role, f"{TAG} {title or FEED_A['title']}", insight or FEED_A["insight"], context, status, score, BASE + timedelta(minutes=minutes)))

    def state(self):
        return {r["vectorId"]: (r["status"], r["calibrationScore"], r["context"]) for r in _sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))}

    def audit(self, action):
        return _sql('SELECT "actorId","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s ORDER BY "id"', (self.first_log, action))

    def seed_cluster(self):
        self.add(1, title=FEED_A["title"], insight=FEED_A["insight"], minutes=1)
        self.add(2, title=FEED_B["title"], insight=FEED_B["insight"], minutes=2)
        self.add(3, title=FEED_C["title"], insight=FEED_C["insight"], minutes=3)
        self.add(4, title=BELT["title"], insight=BELT["insight"], minutes=4)


@unittest.skipUnless(REAL_DB, NEEDS_DB)
class RealConsolidationTests(RealDbCase):
    def test_it_merges_into_one_active_memory_archives_the_rest_and_deletes_nothing(self):
        self.seed_cluster()
        result = run(ctl.consolidate("CAO", actor="ai_coo"))
        mine = [c for c in result["clusters"] if sig(1) in [c["merged"], *c["archive"]]]
        self.assertTrue(result["ok"] and result["applied"] and len(mine) == 1 and mine[0]["done"], result)
        state = self.state()
        self.assertEqual(len(state), 4)  # nothing was deleted
        statuses = {s: v[0] for s, v in state.items()}
        self.assertEqual(sorted(statuses.values()), ["active", "archived", "archived", "probation"])
        self.assertEqual(statuses[sig(4)], "probation")  # the unrelated one is untouched
        head = mine[0]["merged"]
        self.assertEqual(statuses[head], "active")
        self.assertIn("3 similar episodes", state[head][2])

    def test_one_audit_row_per_merge_with_ids_and_no_text(self):
        self.seed_cluster()
        run(ctl.consolidate("CAO", actor="ai_coo"))
        (row,) = self.audit("memory_consolidation")
        details = row["details"] if isinstance(row["details"], dict) else json.loads(row["details"])
        self.assertEqual((row["actorId"], details["episodes"], details["applied"], details["role"]), ("ai_coo", 3, True, "CAO"))
        self.assertEqual(sorted([details["merged"], *details["archived"]]), [sig(1), sig(2), sig(3)])
        self.assertNotIn("dissolved oxygen", json.dumps(details))

    def test_a_preview_changes_nothing_and_logs_nothing(self):
        self.seed_cluster()
        before = self.state()
        result = run(ctl.consolidate("CAO", apply=False))
        self.assertTrue(result["ok"] and not result["applied"] and result["clusters"])
        self.assertEqual(self.state(), before)
        self.assertEqual(self.audit("memory_consolidation"), [])

    def test_running_it_twice_merges_nothing_more(self):
        self.seed_cluster()
        run(ctl.consolidate("CAO"))
        after_first = self.state()
        again = run(ctl.consolidate("CAO"))
        self.assertEqual([c for c in again["clusters"] if sig(1) in [c["merged"], *c["archive"]]], [])
        self.assertEqual(self.state(), after_first)

    def test_a_memory_that_changed_since_it_was_read_refuses_the_merge_and_touches_nothing(self):
        self.seed_cluster()
        _sql('UPDATE "ExecutiveMemory" SET "status" = %s WHERE "vectorId" = %s', ("active", sig(2)))  # someone promoted it first
        before = self.state()
        self.assertEqual(ctl._merge_sync("CAO", sig(1), [sig(2), sig(3)], "ai_coo"), {"ok": False, "reason": "changed_meanwhile"})
        self.assertEqual(self.state(), before)
        self.assertEqual(self.audit("memory_consolidation"), [])

    def test_the_coos_own_memories_are_never_merged(self):
        for n in (1, 2, 3):
            self.add(n, role="COO", title=FEED_A["title"], insight=FEED_A["insight"], minutes=n)
        self.assertEqual([c for c in run(ctl.consolidate())["clusters"] if c["role"] == "COO"], [])
        self.assertTrue(all(v[0] == "probation" for v in self.state().values()))


@unittest.skipUnless(REAL_DB, NEEDS_DB)
class RealCalibrationTests(RealDbCase):
    def test_it_counts_up_and_down_logs_each_event_and_clamps_at_both_ends(self):
        self.add(1, status="active")
        self.assertEqual(run(ctl.calibrate(sig(1), "approved", "ai_calibration:joe", audit_id=5)), {"ok": True, "from": 0, "to": 1, "changed": True})
        self.assertEqual(run(ctl.calibrate(sig(1), "approved"))["to"], 2)
        self.assertEqual(run(ctl.calibrate(sig(1), "rejected"))["to"], 1)
        rows = self.audit("memory_calibration")
        self.assertEqual(len(rows), 3)
        first = rows[0]["details"] if isinstance(rows[0]["details"], dict) else json.loads(rows[0]["details"])
        self.assertEqual((rows[0]["targetId"], first), (sig(1), {"outcome": "approved", "from": 0, "to": 1, "audit_id": 5}))
        for _ in range(15):
            run(ctl.calibrate(sig(1), "approved"))
        self.assertEqual(self.state()[sig(1)][1], 10)
        self.assertFalse(run(ctl.calibrate(sig(1), "approved"))["changed"])  # already at the ceiling
        self.add(2, status="active", score=-10)
        self.assertEqual(run(ctl.calibrate(sig(2), "rejected"))["to"], -10)

    def test_an_archived_or_missing_memory_is_not_calibrated(self):
        self.add(1, status="archived")
        self.assertEqual(run(ctl.calibrate(sig(1), "approved"))["reason"], "archived")
        self.assertEqual(run(ctl.calibrate(sig(99), "approved"))["reason"], "not_found")
        self.assertEqual(self.state()[sig(1)][1], 0)
        self.assertEqual(self.audit("memory_calibration"), [])

    def test_the_new_column_defaults_to_zero_so_an_insert_that_names_neither_column_still_works(self):
        _sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight") VALUES (gen_random_uuid()::text,%s,%s,%s,%s)',
             (sig(1), "CAO", f"{TAG} bare", "A bare insert that names neither column"))
        self.assertEqual(self.state()[sig(1)][:2], ("active", 0))

    def test_an_approval_moves_the_memory_it_bears_on_and_not_the_one_it_does_not(self):
        self.add(1, status="active", title=FEED_B["title"], insight=FEED_B["insight"])
        self.add(2, status="active", title=BELT["title"], insight=BELT["insight"])
        request = {"action_summary": "Hold the feed ration when dissolved oxygen falls below 4.0 mg/L", "impact": "Fish cannot digest feed in low oxygen water."}
        audit_id = _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","sourcesCited","reasoningChain","authorizationRequest","humanAction") '
                        "VALUES ('cao',%s,%s,'r',90,CAST('{}' AS text[]),CAST('{}' AS text[]),CAST(%s AS jsonb),'Approved') RETURNING \"id\"",
                        (TAG, f"{TAG} Should we raise the feed ration when dissolved oxygen is below 4.0 mg/L?", json.dumps(request)))[0]["id"]
        self.addCleanup(lambda: _sql('DELETE FROM "AgentAuditLog" WHERE "id" = %s', (audit_id,)))
        result = run(ctl.calibrate_for_audit(audit_id, "approved", "joe"))
        self.assertTrue(result["ok"], result)
        scores = {s: v[1] for s, v in self.state().items()}
        self.assertEqual((scores[sig(1)], scores[sig(2)]), (1, 0))
        self.assertEqual(run(ctl.calibrate_for_audit(audit_id, "rejected", "joe"))["reason"], "decision_mismatch")
        self.assertEqual({s: v[1] for s, v in self.state().items()}[sig(1)], 1)

    def test_the_calibration_migration_is_additive_only(self):
        sql = (BACKEND_DIR.parent / "frontend/prisma/migrations/20261204100000_add_executive_memory_calibration_score/migration.sql").read_text(encoding="utf-8")
        code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--")).upper()
        self.assertIn('ADD COLUMN IF NOT EXISTS "CALIBRATIONSCORE" INTEGER NOT NULL DEFAULT 0', code)
        for word in ("DROP", "DELETE", "TRUNCATE", "RENAME", "ALTER COLUMN"):
            self.assertNotIn(word, code)


if __name__ == "__main__":
    unittest.main()







