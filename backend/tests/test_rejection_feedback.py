"""
THE REJECTION FEEDBACK LOOP: a person says WHY a plan was rejected, and the CTO can read it back instead of being told again.

Proven here, with an in-memory store and a scripted model (no database, no network):
  * POST /api/authorization/{id}/reject takes an OPTIONAL body {"reason": ...}. No body, an empty body, null and a blank reason all behave exactly as
    before (200, Rejected, nothing stored, no extra keys in the response); a reason is trimmed, secret-masked, capped and stored;
  * a reason that cannot be stored never undoes or blocks the rejection; an approval never stores one; a decision that is refused (409) stores nothing;
  * get_rejection_feedback(audit_id) answers "Rejection reason for audit N: ..." or a plain "No rejection reason found for this audit_id." sentence for every
    missing case (no such row, not rejected, no reason, bad id, no database, a database error), and it never raises;
  * the tool is on the CTO's list, is dispatched by the tool loop, and rule 7 is in the CTO's prompt.

    python -m unittest tests.test_rejection_feedback   (from backend/)
"""

import asyncio
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent, cto_tools  # noqa: E402
from app.api import authorization  # noqa: E402
from app.governance import admin_store, db  # noqa: E402
from app.prompts import cto_prompt  # noqa: E402

from tests.test_approval_execution import ApprovalBase, stored_request  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, answer, text_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

NO_REASON = "No rejection reason found for this audit_id."


def run(coro):
    return asyncio.run(coro)


def rejected_row(request=None, human="Rejected", by="joe"):
    return {"id": 7, "humanAction": human, "humanActionBy": by, "authorizationRequest": request}


class TheRejectEndpointTakesAnOptionalReasonTests(ApprovalBase):
    def build_with_store(self, human="Pending"):
        self.build(stored_request("cto"), human=human)
        self.saved = []
        self.fail_save = False

        async def fake_record(audit_id, reason, actor):
            if self.fail_save:
                raise RuntimeError("db down")
            self.saved.append((audit_id, reason, actor))
            return True

        patcher = mock.patch.object(admin_store, "record_rejection_reason", fake_record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reject(self, **kwargs):
        return self.client.post("/api/authorization/7/reject", headers=self.admin, **kwargs)

    def test_a_legacy_call_with_no_body_still_works_and_stores_nothing(self):
        self.build_with_store()
        response = self.reject()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["human_action"], "Rejected")
        self.assertNotIn("rejection_reason", body)  # the response is exactly what it always was
        self.assertNotIn("rejection_reason_saved", body)
        self.assertNotIn("execution", body)
        self.assertEqual(self.saved, [])

    def test_an_empty_object_null_and_a_blank_reason_are_all_the_same_as_no_reason(self):
        for payload in ({}, {"reason": None}, {"reason": ""}, {"reason": "   \n "}):
            self.build_with_store()
            response = self.reject(json=payload)
            self.assertEqual(response.status_code, 200, (payload, response.text))
            self.assertEqual(response.json()["human_action"], "Rejected", payload)
            self.assertNotIn("rejection_reason", response.json(), payload)
            self.assertEqual(self.saved, [], payload)

    def test_a_reason_is_stored_against_the_audit_id_and_the_person_who_rejected(self):
        self.build_with_store()
        response = self.reject(json={"reason": "  Too risky: it touches the schema.  "})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.saved, [(7, "Too risky: it touches the schema.", "joe")])
        body = response.json()
        self.assertEqual((body["human_action"], body["rejection_reason"], body["rejection_reason_saved"]), ("Rejected", "Too risky: it touches the schema.", True))
        self.assertIs(body["executed"], False)
        self.assertEqual(len(self.gh.prs), 0)  # a rejection still never executes anything

    def test_a_secret_in_a_reason_is_masked_and_a_long_reason_is_cut_not_refused(self):
        self.build_with_store()
        response = self.reject(json={"reason": "do not use key sk-ant-" + "A" * 40 + " here. " + "x" * 3000})
        self.assertEqual(response.status_code, 200, response.text)
        stored = self.saved[0][1]
        self.assertNotIn("sk-ant-" + "A" * 40, stored)
        self.assertLessEqual(len(stored), authorization.MAX_REASON_CHARS)

    def test_a_reason_that_is_not_text_is_a_422_and_nothing_is_decided(self):
        self.build_with_store()
        response = self.reject(json={"reason": {"why": "no"}})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.store.human, "Pending")  # the decision was not recorded
        self.assertEqual(self.saved, [])

    def test_a_reason_that_cannot_be_stored_never_undoes_the_rejection(self):
        self.build_with_store()
        self.fail_save = True
        with self.assertLogs("app.api.authorization", level="ERROR"):
            response = self.reject(json={"reason": "Not needed."})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["human_action"], "Rejected")
        self.assertIs(response.json()["rejection_reason_saved"], False)  # and it says so honestly
        self.assertEqual(self.store.human, "Rejected")

    def test_an_approval_never_stores_a_reason_even_if_a_body_is_sent(self):
        self.build_with_store()
        response = self.client.post("/api/authorization/7/approve", headers=self.admin, json={"reason": "looks fine"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.saved, [])
        self.assertNotIn("rejection_reason", response.json())

    def test_a_decision_that_is_refused_stores_no_reason(self):
        self.build_with_store(human="Approved")
        response = self.reject(json={"reason": "too late"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.saved, [])

    def test_the_keys_are_still_checked_first(self):
        self.build_with_store()
        response = self.client.post("/api/authorization/7/reject", json={"reason": "x"})  # no council key, no admin id
        self.assertIn(response.status_code, (401, 403, 503))
        self.assertEqual(self.saved, [])
        self.assertEqual(self.store.human, "Pending")

    def test_the_reason_is_also_on_the_task_event_so_the_audit_trail_says_why(self):
        from app.governance import task_events

        events = []

        async def fake_record(audit_id, agent_id, event, **details):
            events.append((event, details))
            return True

        with mock.patch.object(task_events, "record", fake_record), mock.patch.object(db, "is_configured", return_value=True):
            run(authorization._log_task_events(7, "cto", "reject", "joe", None, reason="Too risky."))
            run(authorization._log_task_events(8, "cto", "reject", "joe", None))
        self.assertEqual(events[0], ("ceo_decision", {"decision": "reject", "by": "joe", "reason": "Too risky."}))
        self.assertEqual(events[1], ("ceo_decision", {"decision": "reject", "by": "joe"}))  # no reason: the event is what it always was


class TheStorageSqlTests(unittest.TestCase):
    def test_the_reason_is_written_only_onto_a_rejected_row_inside_the_request_json(self):
        log = []

        class Cursor:
            description = [("id",)]

            def execute(self, sql, params=()):
                log.append((sql, params))

            def fetchall(self):
                return [(7,)]

        @contextlib.contextmanager
        def transaction():
            yield SimpleNamespace(cursor=lambda: Cursor())

        with mock.patch.object(db, "transaction", transaction):
            self.assertTrue(admin_store._record_rejection_sync(7, {"reason": "Too risky.", "by": "joe", "at": "t"}))
        sql, params = log[0]
        self.assertIn("jsonb_set", sql)
        self.assertIn("'{rejection}'", sql)
        self.assertIn('"humanAction"=CAST(%s AS "HumanAction")', sql)
        self.assertEqual(params[1:], (7, "Rejected"))
        self.assertEqual(json.loads(params[0])["reason"], "Too risky.")


class TheToolAnswersEveryCaseInPlainWordsTests(unittest.TestCase):
    def ask(self, audit_id, row=None, configured=True, error=None):
        read = mock.AsyncMock(return_value=row, side_effect=error)
        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(admin_store, "read_rejection_row", read):
            return run(cto_tools.get_rejection_feedback(audit_id)), read

    def test_a_stored_reason_is_returned_in_the_documented_wording(self):
        row = rejected_row({"rejection": {"reason": "Do not touch the schema.", "by": "joe", "at": "t"}})
        text, read = self.ask("7", row)
        self.assertEqual(text, "Rejection reason for audit 7: Do not touch the schema. (rejected by joe)")
        read.assert_awaited_once_with(7)

    def test_the_audit_id_may_be_written_the_way_the_model_is_likely_to_write_it(self):
        row = rejected_row({"rejection": {"reason": "No.", "by": "joe"}})
        for raw in ("7", " 7 ", "#7", 7):
            self.assertTrue(self.ask(raw, row)[0].startswith("Rejection reason for audit 7: No."), raw)

    def test_the_request_json_may_come_back_as_text_as_a_driver_can_return_it(self):
        row = rejected_row(json.dumps({"rejection": {"reason": "Wrong file.", "by": "joe"}}))
        self.assertIn("Wrong file.", self.ask("7", row)[0])

    def test_the_coos_rejection_reasoning_is_used_when_a_person_gave_none(self):
        history = [{"decision": "escalate", "outcome": "escalated", "reasoning": "Critical.", "by": "ai_coo"},
                   {"decision": "reject", "outcome": "rejected", "reasoning": "No rollback plan.", "by": "ai_coo"}]
        text, _ = self.ask("7", rejected_row({"coo_decisions": history}, by="ai_coo"))
        self.assertEqual(text, "Rejection reason for audit 7: No rollback plan. (rejected by ai_coo)")

    def test_a_persons_reason_wins_over_the_coos(self):
        request = {"rejection": {"reason": "CEO says no.", "by": "joe"}, "coo_decisions": [{"outcome": "rejected", "reasoning": "COO says no.", "by": "ai_coo"}]}
        self.assertIn("CEO says no.", self.ask("7", rejected_row(request))[0])

    def test_a_rejection_without_a_reason_says_so(self):
        for request in ({}, {"rejection": {"reason": "  "}}, {"rejection": "oops"}, None, [1], {"coo_decisions": "x"}):
            text, _ = self.ask("7", rejected_row(request))
            self.assertTrue(text.startswith(NO_REASON), (request, text))
            self.assertIn("without a reason", text)

    def test_an_id_that_does_not_exist_and_a_task_that_was_not_rejected_say_so_and_do_not_crash(self):
        self.assertEqual(self.ask("999", None)[0], NO_REASON + " There is no audit entry #999.")
        for human in ("Pending", "Approved"):
            text, _ = self.ask("7", rejected_row({"rejection": {"reason": "stale"}}, human=human))
            self.assertTrue(text.startswith(NO_REASON), text)
            self.assertIn(human, text)
            self.assertNotIn("stale", text)  # a reason on a row that is not rejected is not reported as one

    def test_a_bad_audit_id_never_reaches_the_database(self):
        for raw in (None, "", "abc", "-1", "0", "7; DROP TABLE x", True, 1.5, [], {}, "9" * 30):
            text, read = self.ask(raw, rejected_row({}))
            self.assertTrue(text.startswith(NO_REASON), (raw, text))
            read.assert_not_called()

    def test_no_database_and_a_database_error_are_answers_not_crashes(self):
        text, read = self.ask("7", rejected_row({}), configured=False)
        self.assertTrue(text.startswith(NO_REASON))
        self.assertIn("not configured", text)
        read.assert_not_called()
        with self.assertLogs("app.agents.cto_tools", level="ERROR"):
            text, _ = self.ask("7", error=RuntimeError("password=hunter2"))
        self.assertTrue(text.startswith(NO_REASON))
        self.assertIn("RuntimeError", text)
        self.assertNotIn("hunter2", text)  # the error's own text is never passed on

    def test_a_long_reason_is_cut(self):
        text, _ = self.ask("7", rejected_row({"rejection": {"reason": "word " * 1000, "by": "joe"}}))
        self.assertLess(len(text), cto_tools.MAX_REASON_CHARS + 200)

    def test_the_tool_only_reads(self):
        with mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(admin_store, "read_rejection_row", mock.AsyncMock(return_value=rejected_row({}))), \
                mock.patch.object(db, "transaction", side_effect=AssertionError("the tool must go through admin_store only")):
            run(cto_tools.get_rejection_feedback("7"))


class TheToolIsRegisteredAndTheRuleIsInThePromptTests(GuardedTestCase):
    def test_the_spec_names_the_tool_and_requires_the_audit_id(self):
        spec = cto_tools.FEEDBACK_SPEC
        self.assertEqual(spec["name"], "get_rejection_feedback")
        self.assertEqual(spec["input_schema"]["required"], ["audit_id"])
        self.assertEqual(spec["input_schema"]["properties"]["audit_id"]["type"], "string")

    def test_rule_7_is_in_the_ctos_critical_rules_word_for_word_and_the_first_six_are_unchanged(self):
        rule = ("7. Learn from Rejection: If a previous task or plan was rejected, you MUST call the get_rejection_feedback tool with the relevant audit_id "
                "before proposing a new plan, so you understand exactly what to fix.")
        self.assertEqual(cto_prompt.CTO_CRITICAL_RULES.count(rule), 1)
        self.assertTrue(cto_prompt.CTO_CRITICAL_RULES.endswith(rule))
        self.assertEqual(cto_agent.BASE_SYSTEM_PROMPT.count(rule), 1)  # and it is in what is really sent
        for number in "123456":
            self.assertIn(f"\n{number}. ", cto_prompt.CTO_CRITICAL_RULES)

    def test_nobody_but_the_cto_is_offered_it(self):
        from app.agents import exec_tools

        for role in ("cao", "coo", "cmo", "ceo", ""):
            self.assertNotIn("get_rejection_feedback", exec_tools.tool_names(role), role)

    def test_the_model_can_call_it_in_the_tool_loop_and_gets_the_reason_back(self):
        call = SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="tu_fb", name="get_rejection_feedback", input={"audit_id": "7"})], stop_reason="tool_use")
        client = ScriptedClient([call, text_reply(answer({}))])
        row = rejected_row({"rejection": {"reason": "Keep it to one file.", "by": "joe"}})
        with mock.patch.object(cto_agent, "_client", client), mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(admin_store, "read_rejection_row", mock.AsyncMock(return_value=row)), contextlib.redirect_stdout(io.StringIO()):
            run(cto_agent.get_cto_result("The plan in request #7 was rejected. Try again.", use_rag=False, audit=False))
        self.assertEqual(len(client.calls), 2)
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((result["tool_use_id"], result["is_error"]), ("tu_fb", False))
        self.assertEqual(result["content"], "Rejection reason for audit 7: Keep it to one file. (rejected by joe)")

    def test_a_call_with_no_audit_id_is_answered_not_crashed(self):
        call = SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="tu_fb", name="get_rejection_feedback", input={})], stop_reason="tool_use")
        client = ScriptedClient([call, text_reply(answer({}))])
        with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            run(cto_agent.get_cto_result("Try again.", use_rag=False, audit=False))
        content = client.calls[1]["messages"][-1]["content"][0]["content"]
        self.assertTrue(content.startswith(NO_REASON), content)


if __name__ == "__main__":
    unittest.main()
