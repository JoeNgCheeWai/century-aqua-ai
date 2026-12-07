"""
CTO TELEMETRY: the execution metrics stored in AgentAuditLog.executionMeta with every CTO answer.

    cd backend; python -m unittest tests.test_cto_telemetry

WHAT IS PROVEN (scripted model, fake GitHub, no network; the last class uses the LOCAL database only and is skipped without it):
  1. the seven keys (tool_rounds, max_tool_rounds, hit_round_cap, duration_seconds, stop_reason, format_findings, is_routine_task) have the right value for a routine
     edit that uses a tool, an answer with no tools, a runaway loop cut off by the round cap, a format retry, a truncated answer and the no-tools review path;
  2. every value is plain JSON with a safe default, and building the metrics never raises (a failure means "no telemetry", never "no audit row");
  3. audit.record_response hands the metrics to the writer, names the executionMeta column in the INSERT ONLY when there are metrics (so every other agent's row is
     written exactly as before), and records the answer again WITHOUT them if the column does not exist yet (a database that has not had the migration);
  4. the real column round-trips the payload.
What it does NOT prove: that the numbers are the numbers a live model run would give. Compare them with the [CTO DEBUG] lines in Render's logs on the first real run.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent  # noqa: E402
from app.governance import audit, db  # noqa: E402
from app.governance.scoring import score_response  # noqa: E402
from tests.test_cao_reasoning import DB_READY, LOCAL_URL, _cleanup, _json, _query, fake_client, model_text  # noqa: E402
from tests.test_cto_agent import POOLING_ANSWER, POOLING_QUERY  # noqa: E402
from tests.test_cto_constraints import COMMENT_TASK  # noqa: E402
from tests.test_cto_format_enforcement import FORBIDDEN_CHAT, SHORT, reply  # noqa: E402
from tests.test_cto_plan_tool import plain_answer  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, text_reply, tool_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX")
COMPLEX_TASK = "Design a retry policy for the fetch queue"
KEYS = {"tool_rounds", "max_tool_rounds", "hit_round_cap", "duration_seconds", "stop_reason", "format_findings", "is_routine_task"}
TEST_AGENT = "testbot"


def run(coro):
    return asyncio.run(coro)


class CtoTelemetryCase(GuardedTestCase):
    """A scripted model, the fake repository, and a recorder standing in for audit.record_response (so the metrics it is handed can be read)."""

    def ask(self, task, replies, *, reader=True, audit_id=5):
        client = ScriptedClient(replies)
        env = {k: v for k, v in os.environ.items() if k not in NO_DB}
        recorded = mock.AsyncMock(return_value=(audit_id, SimpleNamespace(score=90, needs_review=False, findings=[])))
        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(cto_agent.audit_module, "record_response", recorded):
            result = run(cto_agent.get_cto_result(task, use_rag=False, audit=True, reader=reader))
        return result, client, recorded

    def meta(self, recorded):
        return recorded.await_args.kwargs["execution_meta"]


class TheMetricsOfARealRunTests(CtoTelemetryCase):
    def test_a_routine_edit_that_uses_one_tool_round(self):
        _, client, recorded = self.ask(COMMENT_TASK, [tool_reply("README.md"), text_reply(plain_answer())])
        meta = self.meta(recorded)
        self.assertEqual(set(meta), KEYS)
        self.assertEqual((meta["tool_rounds"], meta["max_tool_rounds"], meta["hit_round_cap"]), (1, 3, False))
        self.assertEqual((meta["is_routine_task"], meta["stop_reason"]), (True, "end_turn"))
        self.assertEqual(len(client.calls), 2)

    def test_an_answer_with_no_tool_use_is_zero_rounds_and_a_complex_task_carries_the_full_cap(self):
        _, _, recorded = self.ask(COMPLEX_TASK, [text_reply(plain_answer())])
        meta = self.meta(recorded)
        self.assertEqual((meta["tool_rounds"], meta["max_tool_rounds"], meta["hit_round_cap"], meta["is_routine_task"]), (0, 6, False, False))

    def test_a_complex_task_that_uses_two_rounds(self):
        _, _, recorded = self.ask(COMPLEX_TASK, [tool_reply("README.md"), tool_reply("README.md"), text_reply(plain_answer())])
        self.assertEqual((self.meta(recorded)["tool_rounds"], self.meta(recorded)["hit_round_cap"]), (2, False))

    def test_a_runaway_routine_edit_reports_the_cap_it_hit(self):
        replies = [tool_reply("README.md") for _ in range(cto_agent.ROUTINE_MAX_TOOL_ROUNDS + 1)] + [text_reply(plain_answer())]
        _, client, recorded = self.ask(COMMENT_TASK, replies)
        meta = self.meta(recorded)
        self.assertEqual((meta["tool_rounds"], meta["max_tool_rounds"], meta["hit_round_cap"]), (3, 3, True))
        self.assertEqual(meta["stop_reason"], "end_turn")  # the answer that was used came from the final call with tools off
        self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})

    def test_a_runaway_complex_task_reports_the_ceiling_it_hit(self):
        replies = [tool_reply("README.md") for _ in range(cto_agent.MAX_TOOL_ROUNDS + 1)] + [text_reply(plain_answer())]
        _, _, recorded = self.ask(COMPLEX_TASK, replies)
        meta = self.meta(recorded)
        self.assertEqual((meta["tool_rounds"], meta["max_tool_rounds"], meta["hit_round_cap"]), (6, 6, True))

    def test_a_format_retry_is_in_the_findings_and_is_not_counted_as_a_tool_round(self):
        first = reply(FORBIDDEN_CHAT["assumptions"], authorization_request=None)
        second = reply(SHORT, authorization_request=None)
        _, client, recorded = self.ask(COMPLEX_TASK, [first, second])
        meta = self.meta(recorded)
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(any("retried once and used the retry" in f for f in meta["format_findings"]), meta["format_findings"])
        self.assertEqual(meta["tool_rounds"], 0)

    def test_a_truncated_answer_reports_max_tokens(self):
        cut = [reply(SHORT, stop="max_tokens", authorization_request=None) for _ in range(2)]  # the retry is cut off too, so the first answer stands
        _, _, recorded = self.ask(COMPLEX_TASK, cut)
        meta = self.meta(recorded)
        self.assertEqual(meta["stop_reason"], "max_tokens")
        self.assertTrue(any("cut off at the token limit" in f for f in meta["format_findings"]), meta["format_findings"])

    def test_a_clean_answer_has_an_empty_findings_list_not_a_missing_key(self):
        _, _, recorded = self.ask(COMPLEX_TASK, [text_reply(plain_answer())])
        self.assertEqual(self.meta(recorded)["format_findings"], [])

    def test_the_no_tools_review_path_records_zero_rounds(self):
        _, client, recorded = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], reader=False)
        meta = self.meta(recorded)
        self.assertEqual((meta["tool_rounds"], meta["hit_round_cap"]), (0, False))
        self.assertNotIn("tools", client.calls[0])

    def test_the_duration_is_a_real_number_of_seconds_and_everything_is_plain_json(self):
        _, _, recorded = self.ask(COMMENT_TASK, [tool_reply("README.md"), text_reply(plain_answer())])
        meta = self.meta(recorded)
        self.assertIsInstance(meta["duration_seconds"], float)
        self.assertGreaterEqual(meta["duration_seconds"], 0.0)
        self.assertEqual(json.loads(json.dumps(meta, allow_nan=False)), meta)  # serialises and round-trips unchanged


class TheMetricsBuilderTests(unittest.TestCase):
    def build(self, **overrides):
        args = {"started": time.perf_counter(), "response": SimpleNamespace(stop_reason="end_turn"), "outcome": cto_agent.ToolOutcome(), "routine": False, "findings": []}
        return cto_agent._execution_meta(**{**args, **overrides})

    def test_the_duration_is_measured_from_the_start(self):
        meta = self.build(started=time.perf_counter() - 2.5)
        self.assertGreaterEqual(meta["duration_seconds"], 2.5)
        self.assertLess(meta["duration_seconds"], 3.5)

    def test_a_start_in_the_future_is_zero_never_negative(self):
        self.assertEqual(self.build(started=time.perf_counter() + 100)["duration_seconds"], 0.0)

    def test_defaults_when_nothing_is_known(self):
        meta = self.build(response=SimpleNamespace(), findings=None)  # no stop_reason on the response, no findings list
        self.assertEqual((meta["stop_reason"], meta["format_findings"], meta["tool_rounds"], meta["hit_round_cap"]), (None, [], 0, False))

    def test_the_routine_flag_sets_both_the_flag_and_the_cap(self):
        self.assertEqual((self.build(routine=True)["is_routine_task"], self.build(routine=True)["max_tool_rounds"]), (True, 3))
        self.assertEqual((self.build(routine=False)["is_routine_task"], self.build(routine=False)["max_tool_rounds"]), (False, 6))

    def test_findings_are_bounded_and_text_only(self):
        meta = self.build(findings=["x" * 1000] * 25 + [123])
        self.assertEqual(len(meta["format_findings"]), cto_agent.MAX_META_FINDINGS)
        self.assertTrue(all(isinstance(f, str) and len(f) <= cto_agent.MAX_META_FINDING_CHARS for f in meta["format_findings"]))

    def test_it_never_raises_a_failure_means_no_telemetry_and_a_logged_warning(self):
        with self.assertLogs("app.agents.cto_agent", level="WARNING") as logs:
            self.assertIsNone(self.build(outcome=object()))  # no tool_rounds attribute: the build fails
        self.assertIn("recorded without it", " ".join(logs.output))

    def test_a_fresh_outcome_starts_at_zero_rounds_and_no_cap_hit(self):
        outcome = cto_agent.ToolOutcome()
        self.assertEqual((outcome.tool_rounds, outcome.hit_round_cap), (0, False))



class FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=()):
        self.log.append((sql, params))

    def fetchone(self):
        return (7,)


class FakeConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return FakeCursor(self.log)


class TheAuditWriterTests(unittest.TestCase):
    def sql_for(self, request=None, meta=None):
        log = []

        @contextlib.contextmanager
        def transaction(*args, **kw):
            yield FakeConn(log)

        with mock.patch.object(audit.db, "transaction", transaction):
            audit._record_sync("cto", "u", "q", "r", [], score_response("r"), datetime.now(timezone.utc), [], None, None, request, meta)
        return log[0]

    def test_a_row_without_telemetry_does_not_name_the_column_so_every_other_agent_is_written_as_before(self):
        sql, params = self.sql_for()
        self.assertNotIn("executionMeta", sql)
        self.assertNotIn("authorizationRequest", sql)

    def test_a_row_with_telemetry_names_the_column_and_sends_the_json(self):
        meta = {"tool_rounds": 2, "stop_reason": "end_turn"}
        sql, params = self.sql_for(meta=meta)
        self.assertIn('"executionMeta"', sql)
        self.assertEqual(params[-3], db.json_param(meta))  # just before humanAction and the timestamp

    def test_telemetry_and_an_authorization_request_can_travel_together(self):
        request = {"action_summary": "x", "risk_level": "low", "status": "pending_human_approval"}
        sql, params = self.sql_for(request=request, meta={"tool_rounds": 1})
        self.assertLess(sql.index("authorizationRequest"), sql.index("executionMeta"))
        self.assertEqual((params[-4], params[-3]), (db.json_param(request), db.json_param({"tool_rounds": 1})))



class RecordResponseCarriesTheTelemetryTests(unittest.TestCase):
    TEXT = "Reasoning: x. Confidence: 80%."

    def record(self, writer, **kwargs):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(audit, "_record_sync", writer):
            return run(audit.record_response("cto", "u", "q", self.TEXT, [], **kwargs))

    def test_the_metrics_reach_the_writer(self):
        calls = []

        def writer(*args):
            calls.append(args)
            return 5

        audit_id, _ = self.record(writer, execution_meta={"tool_rounds": 2})
        self.assertEqual((audit_id, len(calls), calls[0][-1]), (5, 1, {"tool_rounds": 2}))

    def test_a_caller_that_sends_none_writes_none(self):
        calls = []
        self.record(lambda *args: calls.append(args) or 5)
        self.assertIsNone(calls[0][-1])

    def test_a_database_without_the_column_still_records_the_answer_without_telemetry(self):
        calls = []

        def writer(*args):
            calls.append(args[-1])
            if args[-1] is not None:
                raise Exception({"C": "42703", "M": 'column "executionMeta" of relation "AgentAuditLog" does not exist'})
            return 6

        with self.assertLogs("app.governance.audit", level="WARNING") as logs:
            audit_id, _ = self.record(writer, execution_meta={"tool_rounds": 1})
        self.assertEqual((audit_id, calls), (6, [{"tool_rounds": 1}, None]))  # tried with, then recorded without
        self.assertIn("without its telemetry", " ".join(logs.output))

    def test_any_other_database_error_is_swallowed_as_before_and_not_retried(self):
        calls = []

        def writer(*args):
            calls.append(1)
            raise RuntimeError("connection refused")

        with self.assertLogs("app.governance.audit", level="ERROR"):
            audit_id, _ = self.record(writer, execution_meta={"tool_rounds": 1})
        self.assertEqual((audit_id, len(calls)), (None, 1))

    def test_a_missing_column_error_without_telemetry_is_not_retried_either(self):
        calls = []

        def writer(*args):
            calls.append(1)
            raise Exception({"C": "42703", "M": 'column "authorizationRequest" does not exist'})

        with self.assertLogs("app.governance.audit", level="ERROR"):
            audit_id, _ = self.record(writer)
        self.assertEqual((audit_id, len(calls)), (None, 1))

    def test_the_cto_passes_its_metrics_by_the_execution_meta_keyword(self):
        self.assertIn("execution_meta", audit.record_response.__code__.co_varnames)
        self.assertIn("execution_meta=_execution_meta(", Path(cto_agent.__file__).read_text(encoding="utf-8"))



def _has_execution_meta():
    """DB_READY checks the Phase 1 columns only, so check this one too: the telemetry tests need AgentAuditLog.executionMeta."""
    if not DB_READY:
        return False
    with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
        try:
            with db.transaction() as conn:
                conn.cursor().execute('SELECT "executionMeta" FROM "AgentAuditLog" LIMIT 1')
            return True
        except Exception:
            return False


@unittest.skipUnless(_has_execution_meta(), "needs the local prisma dev database with the executionMeta migration applied")
class TheTelemetryIsStoredInTheRealColumnTests(unittest.IsolatedAsyncioTestCase):
    """The LOCAL database only, under the agent id 'testbot' (rows are deleted afterwards), never the real 'cto' history."""

    def setUp(self):
        for patcher in (mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}), mock.patch.object(cto_agent, "AGENT_ID", TEST_AGENT)):
            patcher.start()
            self.addCleanup(patcher.stop)
        _cleanup()
        self.addCleanup(_cleanup)
        from app.rag import retrieval

        rag = mock.patch.object(retrieval, "retrieve_context_with_sources", mock.AsyncMock(return_value=retrieval.RetrievalResult(context="", sources=[])))
        rag.start()
        self.addCleanup(rag.stop)

    async def test_the_payload_round_trips_through_the_jsonb_column(self):
        with mock.patch.object(cto_agent, "_client", fake_client(model_text(POOLING_ANSWER))):
            result = await cto_agent.get_cto_result(POOLING_QUERY, user_id="user_staff_1")
        self.assertIsInstance(result.audit_id, int)
        row = _query('SELECT "executionMeta" FROM "AgentAuditLog" WHERE id = %s', (result.audit_id,))[0]
        meta = _json(row["executionMeta"])
        self.assertEqual(set(meta), KEYS)
        self.assertEqual((meta["tool_rounds"], meta["max_tool_rounds"], meta["hit_round_cap"], meta["is_routine_task"]), (0, 6, False, False))
        self.assertIsInstance(meta["duration_seconds"], (int, float))
        self.assertEqual(meta["format_findings"], result.format_findings[: cto_agent.MAX_META_FINDINGS])

    async def test_an_answer_with_no_telemetry_leaves_the_column_sql_null(self):
        audit_id, _ = await audit.record_response(TEST_AGENT, "u", "q", "Reasoning: x. Confidence: 80%.", [])
        row = _query('SELECT "executionMeta" IS NULL AS is_null FROM "AgentAuditLog" WHERE id = %s', (audit_id,))[0]
        self.assertTrue(row["is_null"])


if __name__ == "__main__":
    unittest.main()

