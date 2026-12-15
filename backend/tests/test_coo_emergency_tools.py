"""
The COO's emergency approval tool (Step 3 of the Emergency Response Team): coo_approve_hotfix in app/agents/coo_emergency_tools.py, and the status record it reads and writes (hotfix_io).

    cd backend; python -m unittest tests.test_coo_emergency_tools

No network, no real database and NOTHING is written to the real backend/emergency_fixes/: every test runs against a MINIATURE REPOSITORY in a temporary directory (the same one the Step 2 tests use),
and the database is a fake that records every statement. The kill switch and the COO switch are patched, never read from a real server.
Groups: 1. approve  2. reject  3. refused (no hotfix, bad input, switches)  4. COO ONLY (registry and exec_tools)  5. the evidence an approval needs  6. no audit, no decision.
What these tests cannot show: how a real model phrases its comments, or the real COO's prompt; the tool is called directly or through exec_tools.handle_block with a scripted block.
"""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import coo_emergency_tools as coo  # noqa: E402
from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import exec_tools, memory_tools  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.agents import operational_approval as oa  # noqa: E402
from app.orchestration import agent_registry  # noqa: E402
from tests.test_cto_hotfix_tools import FAKE_KEY, GOOD_PATCH, NOW, TARGET, HotfixTestCase  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class CooTestCase(HotfixTestCase):
    """A mini repository, a fake AdminAuditLog, the COO switch ON and nobody killed. ``proposed`` makes a pending hotfix; ``tested`` also runs the sandbox so the approval has its evidence."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(oa, "enabled", return_value=True), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def proposed(self):
        result = self.propose()
        self.assertTrue(result["ok"], result)
        return result

    def tested(self):
        self.proposed()
        result = self.sandbox()
        self.assertTrue(result["passed_all"], result)

    def decide(self, approved=True, comments="looks right", incident="22820", **kw):
        return run(coo.coo_approve_hotfix(incident, approved, comments, now=NOW, **kw))

    def status(self):
        return hio.read_status("22820")


class ApproveTests(CooTestCase):
    def test_approving_a_tested_hotfix_updates_the_status_and_writes_one_audit_row(self):
        self.tested()
        result = self.decide(True, "Reviewed the report: safe to ship.")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["incident_id"], result["status"], result["comments"]), ("22820", "approved", "Reviewed the report: safe to ship."))
        record = self.status()
        self.assertEqual((record["status"], record["decided_by"], record["comments"]), ("approved", "ai_coo", "Reviewed the report: safe to ship."))
        self.assertEqual([h["status"] for h in record["history"]], ["pending_review", "approved"])
        rows = self.db.audits("coo_approve_hotfix")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actorId"], rows[0]["targetType"], rows[0]["targetId"]), ("ai_coo", "HotfixProposal", "22820"))
        self.assertEqual((rows[0]["details"]["outcome"], rows[0]["details"]["status"], rows[0]["details"]["comments"]), ("ok", "approved", "Reviewed the report: safe to ship."))
        self.assertEqual(result["audit_id"], rows[0]["id"])
        self.assertEqual(self.db.audits("coo_reject_hotfix"), [])

    def test_approval_changes_no_code_and_runs_no_git(self):
        self.tested()
        before = {p: p.read_bytes() for p in self.repo.repo.rglob("*") if p.is_file() and p.parent != self.repo.fixes}
        with mock.patch("subprocess.run", side_effect=AssertionError("git must not run")), mock.patch("subprocess.Popen", side_effect=AssertionError("no process")):
            self.assertTrue(self.decide()["ok"])
        self.assertEqual([p for p, b in before.items() if p.read_bytes() != b], [])

    def test_the_decision_is_final_for_that_proposal(self):
        self.tested()
        self.assertTrue(self.decide()["ok"])
        again = self.decide(False, "changed my mind")
        self.assertFalse(again["ok"])
        self.assertEqual((again["error"], again["status"]), ("wrong_status", "refused"))
        self.assertEqual(self.status()["status"], "approved")

    def test_a_proposal_from_before_step_3_with_no_status_file_is_pending_and_needs_a_fresh_test(self):
        self.tested()
        hio.status_path("22820").unlink()  # a Step 2 proposal has only the patch and the report
        self.assertEqual(hio.hotfix_state("22820")["status"], "pending_review")
        self.assertEqual(self.decide()["error"], "evidence_missing")  # no sandbox record: it must be tested again
        self.assertTrue(self.sandbox()["passed_all"])
        self.assertTrue(self.decide()["ok"])
        self.assertEqual(self.status()["status"], "approved")


class RejectTests(CooTestCase):
    def test_rejecting_updates_the_status_and_writes_the_reject_audit_row(self):
        self.proposed()  # a rejection needs no test run
        result = self.decide(False, "Too risky: touches the greeting path.")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["status"], result["comments"]), ("rejected", "Too risky: touches the greeting path."))
        self.assertEqual(self.status()["status"], "rejected")
        rows = self.db.audits("coo_reject_hotfix")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actorId"], rows[0]["details"]["status"], rows[0]["details"]["comments"]), ("ai_coo", "rejected", "Too risky: touches the greeting path."))
        self.assertEqual(self.db.audits("coo_approve_hotfix"), [])

    def test_a_rejected_hotfix_can_be_proposed_again_but_an_approved_one_cannot_be_replaced(self):
        self.proposed()
        self.assertTrue(self.decide(False, "no")["ok"])
        self.assertTrue(self.propose()["ok"])  # a fresh proposal replaces the rejected one
        self.assertEqual(self.status()["status"], "pending_review")
        self.assertTrue(self.sandbox()["passed_all"])
        self.assertTrue(self.decide(True, "ok now")["ok"])
        again = self.propose()
        self.assertFalse(again["ok"])
        self.assertIn("already has a hotfix with status approved", again["message"])


class RefusedTests(CooTestCase):
    def test_an_incident_with_no_hotfix_is_refused_and_audited(self):
        result = self.decide(True, "x", incident="99999")
        self.assertEqual((result["ok"], result["error"], result["status"]), (False, "not_found", "refused"))
        self.assertEqual(self.db.audits("coo_approve_hotfix")[0]["details"]["outcome"], "refused")
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_bad_incident_ids_and_non_boolean_decisions_are_refused(self):
        for bad in ("abc", "", "../etc", "1; DROP", None, True):
            with self.subTest(bad=bad):
                self.assertEqual(self.decide(True, "x", incident=bad)["error"], "invalid_request")
        self.proposed()
        for bad in ("yes", 1, None, "true"):
            with self.subTest(approved=bad):
                self.assertEqual(self.decide(bad)["error"], "invalid_request")
        self.assertEqual(self.status()["status"], "pending_review")

    def test_comments_are_redacted_and_bounded(self):
        self.proposed()
        result = self.decide(False, f"key {FAKE_KEY} " + "x" * 3000)
        self.assertTrue(result["ok"])
        self.assertNotIn(FAKE_KEY, json.dumps(result) + json.dumps(self.db.inserted) + json.dumps(self.status()))
        self.assertLessEqual(len(result["comments"]), coo.MAX_COMMENT_CHARS)

    def test_the_off_switch_and_the_kill_switch_stop_a_decision(self):
        self.tested()
        with mock.patch.object(oa, "enabled", return_value=False):
            self.assertEqual(self.decide()["error"], "switched_off")
        with mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value="Memory is unavailable: this agent is switched off (kill switch).")):
            self.assertEqual(self.decide()["error"], "kill_switch")
        self.assertEqual(self.status()["status"], "pending_review")
        self.assertEqual([r["details"]["error"] for r in self.db.audits("coo_approve_hotfix")], ["switched_off", "kill_switch"])


class OnlyTheCooTests(CooTestCase):
    def test_every_non_coo_agent_is_refused_and_the_refusal_is_audited(self):
        self.tested()
        for agent in ("cto", "cao", "cmo", "cso", "dr_aqua", "ceo", "", None, "COO ", "nobody"):
            with self.subTest(agent=agent):
                result = self.decide(True, "let me approve my own fix", caller=agent)
                self.assertEqual((result["ok"], result["error"], result["status"]), (False, "not_authorized", "refused"))
        self.assertEqual(self.status()["status"], "pending_review")
        refused = self.db.audits("coo_approve_hotfix")
        self.assertEqual(len(refused), 10)
        self.assertTrue(all(r["details"]["outcome"] == "refused" for r in refused))
        self.assertEqual({r["actorId"] for r in refused if r["details"]["caller"] == "cto"}, {"ai_cto"})  # the audit names who tried

    def test_the_agent_registry_gives_the_tool_to_the_coo_and_to_no_one_else(self):
        holders = [a.agent_id for a in agent_registry.list_agents() if coo.TOOL_NAME in a.tools]
        self.assertEqual(holders, ["coo"])
        self.assertTrue(coo.caller_may_decide("coo"))
        self.assertFalse(any(coo.caller_may_decide(a) for a in ("cto", "cao", "cmo", "cso", "dr_aqua")))

    def test_exec_tools_offers_it_to_the_coo_only_and_refuses_another_role_a_second_time(self):
        self.assertIn(coo.TOOL_NAME, exec_tools.tool_names("coo"))
        for role in ("cao", "cmo", "cto"):
            self.assertNotIn(coo.TOOL_NAME, exec_tools.tool_names(role))
            block = SimpleNamespace(type="tool_use", id="tu_x", name=coo.TOOL_NAME, input={"incident_id": "22820", "approved": True})
            result = run(exec_tools.handle_block(role, block, exec_tools.ExecOutcome(role)))
            self.assertTrue(result["is_error"])
            self.assertIn("not one of your tools", result["content"])
        self.assertEqual(self.db.audits("coo_approve_hotfix"), [])  # refused before the tool: nothing was even attempted

    def test_the_cto_has_neither_the_approval_tool_nor_a_way_to_set_the_status(self):
        from app.agents import cto_agent

        names = [t["name"] for t in (cto_agent.tools.READ_TOOL_SPEC, cto_agent.diagnostics.TOOL_SPEC, cto_agent.cto_tools.SPEC, cto_agent.cto_tools.FEEDBACK_SPEC, cto_agent.cto_tools.RESEARCH_SPEC,
                                     et.SPEC, et.HOTFIX_SPEC, et.SANDBOX_SPEC, et.PR_SPEC, et.ROLLBACK_SPEC, *cto_agent.memory_tools.SPECS)]
        self.assertNotIn(coo.TOOL_NAME, names)
        for spec in (et.HOTFIX_SPEC, et.SANDBOX_SPEC, et.PR_SPEC, et.ROLLBACK_SPEC):
            self.assertFalse({"status", "approved", "approve"} & set(spec["input_schema"]["properties"]), spec["name"])

    def test_the_model_through_the_coo_loop_approves_and_gets_the_structured_answer(self):
        self.tested()
        block = SimpleNamespace(type="tool_use", id="tu_c", name=coo.TOOL_NAME, input={"incident_id": "22820", "approved": True, "comments": "ship it", "status": "approved", "x": 1})
        result = run(exec_tools.handle_block("coo", block, exec_tools.ExecOutcome("coo")))
        self.assertFalse(result["is_error"], result)
        self.assertEqual(json.loads(result["content"])["status"], "approved")
        second = run(exec_tools.handle_block("coo", block, exec_tools.ExecOutcome("coo")))  # a fresh answer, but the decision is final
        self.assertTrue(second["is_error"])

    def test_at_most_one_decision_per_answer(self):
        self.tested()
        outcome = exec_tools.ExecOutcome("coo")
        first = run(coo.handle("coo", {"incident_id": "22820", "approved": True}, outcome))
        second = run(coo.handle("coo", {"incident_id": "22820", "approved": True}, outcome))
        self.assertTrue(first[1])
        self.assertFalse(second[1])
        self.assertIn("limit reached", second[0])


class EvidenceTests(CooTestCase):
    def test_an_untested_hotfix_cannot_be_approved(self):
        self.proposed()
        result = self.decide()
        self.assertEqual((result["ok"], result["error"]), (False, "evidence_missing"))
        self.assertIn("sandbox tests have not been run", result["message"])
        self.assertEqual(self.status()["status"], "pending_review")

    def test_a_failing_sandbox_run_blocks_the_approval_but_not_a_rejection(self):
        self.proposed()
        with mock.patch.object(et.hio, "run_child", return_value={"exit_code": 1, "timed_out": False, "output": "Ran 2 tests in 0.1s\n\nFAILED (failures=1)\n", "output_truncated": False, "seconds": 0.1, "started": True}):
            self.assertFalse(self.sandbox()["passed_all"])
        result = self.decide()
        self.assertEqual((result["ok"], result["error"]), (False, "evidence_missing"))
        self.assertIn("did not pass", result["message"])
        self.assertTrue(self.decide(False, "tests fail")["ok"])

    def test_a_patch_edited_after_it_was_proposed_cannot_be_approved(self):
        self.tested()
        patch = hio.patch_path("22820")
        patch.write_text(patch.read_text(encoding="utf-8").replace("hello", "hullo"), encoding="utf-8")
        self.assertTrue(hio.hotfix_state("22820")["patch_changed"])
        result = self.decide()
        self.assertEqual((result["ok"], result["error"]), (False, "evidence_missing"))
        self.assertIn("changed after the CTO proposed it", result["message"])

    def test_a_sandbox_run_on_an_older_patch_does_not_count(self):
        self.tested()
        record = self.status()
        hio.write_status("22820", {**record, "sandbox": {**record["sandbox"], "patch_sha": "0" * 16}})
        self.assertIn("different patch", self.decide()["message"])


class NoAuditNoDecisionTests(CooTestCase):
    def test_if_the_audit_row_cannot_be_written_the_status_is_put_back(self):
        self.tested()
        before = self.status()
        self.db.fail_insert = True
        result = self.decide()
        self.assertEqual((result["ok"], result["error"], result["audit_id"]), (False, "audit_unavailable", None))
        self.assertEqual(self.status(), before)  # exactly as it was, history included
        self.db.fail_insert = False
        self.assertTrue(self.decide()["ok"])

    def test_the_tool_never_raises_even_when_the_status_file_is_unwritable(self):
        self.tested()
        with mock.patch.object(hio, "write_status", side_effect=OSError("disk full")):
            result = self.decide()
        self.assertEqual((result["ok"], result["error"]), (False, "unavailable"))
        self.assertEqual(self.status()["status"], "pending_review")


if __name__ == "__main__":
    unittest.main()
