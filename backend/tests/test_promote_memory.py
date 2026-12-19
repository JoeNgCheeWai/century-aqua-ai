"""
promote_memory: the COO's memory review (app/agents/coo_tools.py), over app/memory/controller.promote.

    cd backend; python -m unittest tests.test_promote_memory

Three groups. (1) The tool's rules, on an in-memory stand-in for the ExecutiveMemory table and the audit log (no network, no database). (2) The tool wired in:
only the COO holds it, through the real router, bounded per answer, and the kill switch (the REAL kill_switch.py on FakePg). (3) The REAL local database
(skipped unless the local `prisma dev` server has the status migration; never Neon): a memory held on probation by the real enforce path is promoted through the
real tool, and the two audit rows are what the doc says. Every row these tests make is removed.

What these tests cannot show: that a model chooses a sensible signature. The tool is only as good as the signature it is given, which it cannot check against what
the memory SAYS (it never shows the text). That limit is stated in the tool's docstring and the design doc.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import coo_tools, exec_tools, memory_tools, operational_approval as oa  # noqa: E402
from app.governance import db, kill_switch  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_executive_memory import FakeIndex, FakeOpenAI, fake_world  # noqa: E402
from tests.test_llm_executor_governance import GovernanceTestCase  # noqa: E402
from tests.test_mission_control_api import DB_READY, _sql  # noqa: E402

SIG = "mem-" + "a" * 32
OTHER = "mem-" + "b" * 32
TAG = "memtest"


def run(coro):
    return asyncio.run(coro)


class FakeMemoryStore:
    """The ExecutiveMemory rows and the AdminAuditLog rows this tool touches, in memory, behind the same functions the tool reaches the database through."""

    def __init__(self):
        self.rows = {}
        self.audit = []
        self.promote_calls = []
        self.fail_note = False

    def add(self, signature=SIG, role="CAO", status="probation", title="Check belts weekly"):
        self.rows[signature] = {"role": role, "title": title, "status": status}

    def read(self, signature):
        return dict(self.rows[signature]) if signature in self.rows else None

    def note(self, signature, entry):
        if self.fail_note:
            raise RuntimeError("audit down")
        self.audit.append({"action": coo_tools.PROMOTE_LOG_ACTION, "actorId": coo_tools.PROMOTE_ACTOR, "targetId": signature, "details": entry})

    async def promote(self, key, actor, reason="", *, by_vector_id=False):
        self.promote_calls.append({"key": key, "actor": actor, "reason": reason, "by_vector_id": by_vector_id})
        row = self.rows.get(key)
        if row is None:
            return {"ok": False, "reason": "not_found"}
        previous, row["status"] = row["status"], "active"
        self.audit.append({"action": "memory_status_change", "actorId": actor, "targetId": key, "details": {"from": previous, "to": "active", "reason": reason}})
        return {"ok": True, "changed": previous != "active", "previous": previous, "status": "active"}


class PromoteCase(unittest.TestCase):
    """Env, database and controller replaced. COO_AUTO_APPROVAL is on and nothing is killed, unless a test says otherwise."""

    switch = "on"

    def setUp(self):
        self.store = FakeMemoryStore()
        self.off = mock.AsyncMock(return_value=None)
        patches = [mock.patch.dict(os.environ, {oa.ENV_SWITCH: self.switch}), mock.patch.object(db, "is_configured", return_value=True),
                   mock.patch.object(coo_tools, "_memory_row_sync", self.store.read), mock.patch.object(coo_tools, "_promotion_note_sync", self.store.note),
                   mock.patch.object(ctl, "promote", self.store.promote), mock.patch.object(memory_tools, "switched_off", self.off), mock.patch("builtins.print")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def promote(self, signature=SIG):
        return run(coo_tools.promote_memory(signature))

    def actions(self):
        return [a["action"] for a in self.store.audit]


# ================================================================================================ 1. THE TOOL'S RULES
class PromoteTests(PromoteCase):
    def test_a_probation_memory_is_promoted_through_the_controller_and_logged_twice(self):
        self.store.add()
        text, ok, target, rows = self.promote()
        self.assertEqual((ok, target, rows), (True, f"memory:{SIG}", 1))
        self.assertIn("is now active", text)
        self.assertEqual(self.store.rows[SIG]["status"], "active")
        self.assertEqual(self.store.promote_calls, [{"key": SIG, "actor": "ai_coo", "reason": coo_tools.PROMOTE_REASON, "by_vector_id": True}])
        self.assertEqual(self.actions(), ["memory_status_change", "coo_memory_promotion"])  # the controller's row, then the tool's own

    def test_the_tools_own_audit_row_names_the_signature_role_and_outcome_but_never_the_text(self):
        self.store.add(title="A SECRET-LOOKING TITLE THAT MUST NOT BE LOGGED")
        self.promote()
        own = [a for a in self.store.audit if a["action"] == coo_tools.PROMOTE_LOG_ACTION][0]
        self.assertEqual((own["actorId"], own["targetId"]), ("ai_coo", SIG))
        self.assertEqual(own["details"], {"signature": SIG, "role": "CAO", "previous_status": "probation", "outcome": "promoted"})
        self.assertNotIn("SECRET", json.dumps(self.store.audit))

    def test_the_result_names_the_role_and_title_it_promoted(self):
        self.store.add(role="CMO", title="Brand tone rule")
        text = self.promote()[0]
        self.assertIn("CMO memory", text)
        self.assertIn("Brand tone rule", text)

    def test_the_cao_cto_and_cmo_memories_can_be_promoted(self):
        for n, role in enumerate(("CAO", "CTO", "CMO")):
            sig = "mem-" + str(n) * 32
            self.store.add(sig, role)
            self.assertTrue(self.promote(sig)[1], role)

    def test_the_coos_own_memory_is_the_ceos_to_review_and_nothing_changes(self):
        self.store.add(role="COO")
        text, ok, _, rows = self.promote()
        self.assertEqual((ok, rows, self.store.rows[SIG]["status"]), (False, None, "probation"))
        self.assertIn("reviewed by the CEO", text)
        self.assertEqual(self.store.promote_calls, [])

    def test_a_ceo_memory_is_never_held_so_there_is_nothing_for_the_coo_to_promote(self):
        self.store.add(role="CEO")
        text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn("never held back", text)
        self.assertEqual(self.store.promote_calls, [])

    def test_an_unknown_role_in_the_table_is_refused_not_promoted(self):
        self.store.add(role="INTERN")
        self.assertFalse(self.promote()[1])
        self.assertEqual(self.store.promote_calls, [])

    def test_an_archived_memory_is_refused_logged_and_left_archived(self):
        self.store.add(status="archived")
        text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn("ARCHIVED", text)
        self.assertEqual(self.store.rows[SIG]["status"], "archived")
        self.assertEqual(self.store.promote_calls, [])
        self.assertEqual(self.store.audit[0]["details"]["outcome"], "refused_archived")

    def test_an_active_memory_is_a_no_op_that_says_so(self):
        self.store.add(status="active")
        text, ok, _, rows = self.promote()
        self.assertEqual((ok, rows), (True, 0))
        self.assertIn("already active", text)
        self.assertEqual((self.store.promote_calls, self.store.audit), ([], []))

    def test_an_unexpected_status_is_refused(self):
        self.store.add(status="candidate")
        self.assertFalse(self.promote()[1])
        self.assertEqual(self.store.promote_calls, [])

    def test_an_unknown_signature_is_refused_without_inventing_anything(self):
        text, ok, _, _ = self.promote(OTHER)
        self.assertFalse(ok)
        self.assertIn("no memory with the signature", text)
        self.assertEqual(self.store.audit, [])

    def test_a_signature_that_is_not_a_memory_id_never_reaches_the_database(self):
        for bad in (None, "", "   ", 42, [SIG], "mem-short", "mem-" + "A" * 32, "mem-" + "g" * 32, "mem-" + "a" * 33, "id-" + "a" * 32,
                    SIG + "'; DROP TABLE \"ExecutiveMemory\"; --", SIG + "\n x", "../" + SIG):
            with mock.patch.object(coo_tools, "_memory_row_sync", side_effect=AssertionError("reached the database")):
                text, ok, _, _ = self.promote(bad)
            self.assertFalse(ok, repr(bad))
            self.assertTrue(text.startswith("ERROR: signature must be a memory id"), repr(bad))

    def test_surrounding_spaces_are_trimmed(self):
        self.store.add()
        self.assertTrue(self.promote(f"  {SIG}  ")[1])

    def test_a_second_promotion_changes_nothing_and_says_it_is_already_active(self):
        self.store.add()
        self.promote()
        text, ok, _, rows = self.promote()
        self.assertEqual((ok, rows), (True, 0))
        self.assertIn("already active", text)
        self.assertEqual(self.actions().count("memory_status_change"), 1)

    def test_the_database_not_configured_is_a_plain_error(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            text, ok, _, _ = self.promote()
        self.assertEqual((ok, text.startswith("ERROR:")), (False, True))

    def test_a_controller_failure_is_reported_and_logged_and_changes_nothing(self):
        self.store.add()
        with mock.patch.object(ctl, "promote", mock.AsyncMock(return_value={"ok": False, "reason": "status_column_missing"})):
            text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn("status_column_missing", text)
        self.assertEqual(self.store.audit[0]["details"]["outcome"], "failed")

    def test_a_dead_audit_write_never_undoes_or_hides_the_promotion(self):
        self.store.add()
        self.store.fail_note = True
        with self.assertLogs("app.agents.coo_tools", level="ERROR"):
            text, ok, _, _ = self.promote()
        self.assertEqual((ok, self.store.rows[SIG]["status"]), (True, "active"))
        self.assertIn("is now active", text)


class OffSwitchTests(PromoteCase):
    switch = "off"

    def test_with_approval_authority_off_nothing_is_promoted(self):
        self.store.add()
        text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn("switched OFF", text)
        self.assertIn(oa.ENV_SWITCH, text)
        self.assertEqual((self.store.rows[SIG]["status"], self.store.promote_calls, self.store.audit), ("probation", [], []))

    def test_only_the_exact_on_values_turn_it_on(self):
        for value, expected in (("on", True), ("TRUE", True), ("1", True), ("yes", True), ("", False), ("enabled", False), ("0", False)):
            self.store.add()  # back to probation each time
            with mock.patch.dict(os.environ, {oa.ENV_SWITCH: value}):
                self.assertEqual(self.promote()[1], expected, value)


# ================================================================================================ 2. THE TOOL WIRED IN
class OnlyTheCooHoldsItTests(PromoteCase):
    def test_it_is_in_the_coos_list_after_the_other_authority_tools_and_before_memory(self):
        self.assertEqual(exec_tools.tool_names("coo"), ["read_farm_records", "read_audit_log", "read_operations_summary", "diagnose_operational_routing", "manage_fetch_queue",
                                                        "review_executive_task", "notify_ceo_of_critical_decision", "get_all_audit_logs", "generate_audit_report",
                                                        "promote_memory", "consolidate_memories", "review_immune_flags", "recommend_immune_tuning", "coo_approve_hotfix", "review_documentation_draft", "save_memory", "search_memory"])
        self.assertIn("promote_memory", coo_tools.TOOL_NAMES)
        self.assertEqual({s["name"] for s in coo_tools.SPECS}, set(coo_tools.TOOL_NAMES))

    def test_nobody_else_is_offered_it_and_the_handler_refuses_them_anyway(self):
        for role in ("cao", "cmo", "cto", "ceo", "intern", ""):
            self.assertNotIn("promote_memory", exec_tools.tool_names(role), role)
            text, ok, _, rows = run(coo_tools.handle(role, "promote_memory", {"signature": SIG}, exec_tools.ExecOutcome(role or "x")))
            self.assertEqual((ok, rows, text), (False, None, "promote_memory is not one of your tools"), role)

    def test_the_router_refuses_the_cao_and_cmo_before_the_tool_is_reached(self):
        for role in ("cao", "cmo"):
            block = SimpleNamespace(type="tool_use", id="t1", name="promote_memory", input={"signature": SIG})
            with mock.patch.object(coo_tools, "promote_memory", side_effect=AssertionError("reached the tool")):
                result = run(exec_tools.handle_block(role, block, exec_tools.ExecOutcome(role)))
            self.assertTrue(result["is_error"], role)
            self.assertIn("is not one of your tools", result["content"])

    def test_the_coo_reaches_it_through_the_real_router(self):
        self.store.add()
        block = SimpleNamespace(type="tool_use", id="t9", name="promote_memory", input={"signature": SIG})
        result = run(exec_tools.handle_block("coo", block, exec_tools.ExecOutcome("coo")))
        self.assertEqual((result["is_error"], result["tool_use_id"]), (False, "t9"))
        self.assertIn("is now active", result["content"])

    def test_a_model_written_role_or_extra_argument_changes_nothing(self):
        self.store.add(role="CAO")
        text, ok, _, _ = run(coo_tools.handle("coo", "promote_memory", {"signature": SIG, "role": "CEO", "actor": "joe", "status": "archived"}, exec_tools.ExecOutcome("coo")))
        self.assertTrue(ok)
        self.assertEqual(self.store.promote_calls[0]["actor"], "ai_coo")

    def test_promotions_per_answer_are_bounded(self):
        outcome = exec_tools.ExecOutcome("coo")
        sigs = ["mem-" + str(n) * 32 for n in range(coo_tools.MAX_PROMOTIONS_PER_TURN + 2)]
        for s in sigs:
            self.store.add(s)
        results = [run(coo_tools.handle("coo", "promote_memory", {"signature": s}, outcome)) for s in sigs]
        self.assertEqual([r[1] for r in results], [True] * coo_tools.MAX_PROMOTIONS_PER_TURN + [False, False])
        self.assertIn("Promotion limit reached", results[-1][0])
        self.assertEqual([self.store.rows[s]["status"] for s in sigs], ["active"] * coo_tools.MAX_PROMOTIONS_PER_TURN + ["probation", "probation"])

    def test_a_crash_inside_the_tool_never_escapes_the_handler(self):
        with mock.patch.object(coo_tools, "promote_memory", side_effect=RuntimeError("boom")):
            text, ok, _, _ = run(coo_tools.handle("coo", "promote_memory", {"signature": SIG}, exec_tools.ExecOutcome("coo")))
        self.assertFalse(ok)
        self.assertIn("Nothing was changed", text)

    def test_the_other_four_tools_are_unchanged(self):
        self.assertEqual(coo_tools.TOOL_NAMES[:4], ("review_executive_task", "notify_ceo_of_critical_decision", "get_all_audit_logs", "generate_audit_report"))

    def test_the_memory_promotion_is_not_one_of_the_read_tools_and_spends_no_read_budget(self):
        self.store.add()
        outcome = exec_tools.ExecOutcome("coo")
        block = SimpleNamespace(type="tool_use", id="t1", name="promote_memory", input={"signature": SIG})
        run(exec_tools.handle_block("coo", block, outcome))
        self.assertEqual(outcome.attempted(), 0)
        self.assertEqual(outcome.memory_promotions, 1)


class KillSwitchTests(GovernanceTestCase):
    """The REAL kill_switch.py on FakePg: a killed COO has no memory access, so it cannot promote; an unreadable kill state fails closed."""

    def setUp(self):
        super().setUp()
        self.store = FakeMemoryStore()
        self.store.add()
        for patch in (mock.patch.dict(os.environ, {oa.ENV_SWITCH: "on"}), mock.patch.object(coo_tools, "_memory_row_sync", self.store.read),
                      mock.patch.object(coo_tools, "_promotion_note_sync", self.store.note), mock.patch.object(ctl, "promote", self.store.promote), mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)

    def promote(self):
        return run(coo_tools.promote_memory(SIG))

    def test_a_killed_coo_cannot_promote(self):
        self.kill("coo")
        text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn(memory_tools.SWITCHED_OFF, text)
        self.assertEqual((self.store.rows[SIG]["status"], self.store.promote_calls), ("probation", []))

    def test_another_agent_being_killed_does_not_stop_the_coo(self):
        self.kill("cao")
        self.assertTrue(self.promote()[1])

    def test_a_restored_coo_can_promote_again(self):
        self.kill("coo")
        run(kill_switch.restore_agent("coo", "admin_2"))
        self.assertTrue(self.promote()[1])

    def test_an_unreadable_kill_state_fails_closed(self):
        self.pg.fail_kill_read = RuntimeError("connection reset")
        with self.assertLogs("app.agents.memory_tools", level="ERROR"), self.assertLogs("app.governance.kill_switch", level="ERROR"):
            text, ok, _, _ = self.promote()
        self.assertFalse(ok)
        self.assertIn(memory_tools.KILL_UNREADABLE, text)
        self.assertEqual(self.store.promote_calls, [])


# ================================================================================================ 3. THE REAL LOCAL DATABASE
NEEDS_DB = "needs the LOCAL prisma dev database with the add_executive_memory_status migration (never Neon)."
MODERATE = {"title": f"{TAG} belts", "insight": "Always check the belts weekly", "context": ""}  # 0.45: probation, in enforce mode


class RealDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not DB_READY:
            raise unittest.SkipTest(NEEDS_DB)
        try:
            _sql('SELECT "status" FROM "ExecutiveMemory" LIMIT 1')
        except Exception:
            raise unittest.SkipTest(NEEDS_DB)

    def setUp(self):
        self.index, self.openai = FakeIndex(), FakeOpenAI()
        for patcher in (*fake_world(self.index, self.openai), mock.patch.dict(os.environ, {oa.ENV_SWITCH: "on"}), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        for reset in (memory_tools._reset_log_breaker, ctl._reset_log_breaker):
            reset()
            self.addCleanup(reset)
        self.first_log_id = _sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self._clean()
        self.addCleanup(self._clean)

    def _clean(self):
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        # memtest_admin is the actor of the archive these tests make by hand (ctl.archive); ai_coo is the actor of a promotion and of the hold on probation.
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" IN (%s,%s,%s,%s) AND "actorId" IN (%s,%s,%s,%s,%s)', (
            self.first_log_id, "executive_memory", "memory_decision", "memory_status_change", "coo_memory_promotion", "ai_cao", "ai_coo", "ai_cto", "ai_cmo", "memtest_admin"))

    @staticmethod
    def rows():
        return _sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))

    def audit(self, action):
        return _sql('SELECT "actorId","targetType","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s ORDER BY "id"', (self.first_log_id, action))

    def save_held(self, role="cao"):
        """Save a memory through the REAL controller in enforce mode; it lands on probation. Returns its signature."""
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "enforce"}):
            run(ctl.handle(role, "save_memory", dict(MODERATE), SimpleNamespace(memory_saves=0, memory_searches=0)))
        (row,) = self.rows()
        self.assertEqual(row["status"], "probation")
        return row["vectorId"]

    def search(self, mode):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: mode}):
            return run(ctl.handle("cao", "search_memory", {"query": "check the belts weekly"}, SimpleNamespace(memory_saves=0, memory_searches=0)))[0]

    def test_a_memory_held_by_the_real_enforce_path_is_promoted_by_the_real_tool_and_then_served(self):
        sig = self.save_held()
        self.assertIn("No notes", self.search("enforce"))  # held back from readers
        text, ok, _, rows = run(coo_tools.promote_memory(sig))
        self.assertEqual((ok, rows), (True, 1), text)
        self.assertEqual(self.rows()[0]["status"], "active")
        self.assertIn("1 note(s)", self.search("enforce"))  # now served

    def test_the_two_audit_rows_are_in_the_real_table_with_who_what_and_no_text(self):
        sig = self.save_held()
        run(coo_tools.promote_memory(sig))
        (change,) = [r for r in self.audit("memory_status_change") if r["details"]["to"] == "active"]  # the hold on probation wrote the other one
        (own,) = self.audit("coo_memory_promotion")
        self.assertEqual((change["actorId"], change["targetId"], change["details"]["from"], change["details"]["to"]), ("ai_coo", sig, "probation", "active"))
        self.assertEqual(change["details"]["reason"], coo_tools.PROMOTE_REASON)
        self.assertEqual((own["actorId"], own["targetType"], own["targetId"]), ("ai_coo", "ExecutiveMemory", sig))
        self.assertEqual(own["details"], {"signature": sig, "role": "CAO", "previous_status": "probation", "outcome": "promoted"})
        self.assertNotIn(MODERATE["insight"], repr(self.audit("coo_memory_promotion")) + repr(self.audit("memory_status_change")))

    def test_the_row_is_kept_and_only_the_status_changed(self):
        sig = self.save_held()
        before = self.rows()[0]
        run(coo_tools.promote_memory(sig))
        after = self.rows()[0]
        self.assertEqual({k: v for k, v in after.items() if k != "status"}, {k: v for k, v in before.items() if k != "status"})

    def test_an_archived_memory_is_refused_by_the_real_tool_and_stays_archived(self):
        sig = self.save_held()
        run(ctl.archive(sig, "memtest_admin", "a deliberate archive", by_vector_id=True))
        text, ok, _, _ = run(coo_tools.promote_memory(sig))
        self.assertFalse(ok)
        self.assertEqual(self.rows()[0]["status"], "archived")
        self.assertEqual(self.audit("coo_memory_promotion")[0]["details"]["outcome"], "refused_archived")

    def test_the_coos_own_held_memory_is_refused_by_the_real_tool(self):
        sig = self.save_held("coo")
        text, ok, _, _ = run(coo_tools.promote_memory(sig))
        self.assertFalse(ok)
        self.assertIn("reviewed by the CEO", text)
        self.assertEqual(self.rows()[0]["status"], "probation")


if __name__ == "__main__":
    unittest.main()
