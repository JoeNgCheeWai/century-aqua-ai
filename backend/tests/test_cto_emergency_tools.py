"""
The CTO's emergency triage tool (app/agents/cto_emergency_tools.py): emergency_fetch. Step 1 of 3 of the Emergency Response Team artery.

    cd backend; python -m unittest tests.test_cto_emergency_tools

No network, no real database: db.transaction is replaced by a fake connection that records EVERY statement and its parameters (so the real SQL text is exercised and inspected), and the store
functions behind token_metrics and system_health are scripted. Groups: 1. validation  2. each data type  3. max_results  4. the audit trail  5. safety  6. the CTO wiring.
What these tests cannot show: that the SQL runs on a real Postgres (the live test in the Step 1 report does that).
"""

import asyncio
import contextlib
import io
import json
import re
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent  # noqa: E402
from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import registry  # noqa: E402
from app.governance import admin_store, db, immune_review, kill_switch  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, answer, text_reply  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
NAIVE_NOW = NOW.replace(tzinfo=None)
FAKE_KEY = "sk-" + "Ab3dE6gH" + "9jK2mN5p" + "Q8sT1vX4" + "Zk4Wq8Rt" + "2Yx7Lp3M"  # a realistic length (the shared redactor matches sk- plus 32 or more); built from pieces so no whole key is in this file


def run(coro):
    return asyncio.run(coro)


class FakeDB:
    """
    A stand-in for the governance database. ``transaction`` yields a connection whose cursor records every (sql, params) and answers by the statement's shape. ``audit_rows`` is what was inserted into
    AdminAuditLog; ``fail_audit`` makes that insert raise; ``fail_reads`` makes every read raise.
    """

    def __init__(self, rows=(), fail_audit=False, fail_reads=None, configured=True):
        self.statements, self.audit_rows, self.next_id = [], [], 100
        self.rows, self.fail_audit, self.fail_reads, self.configured = list(rows), fail_audit, fail_reads, configured

    @contextmanager
    def transaction(self, *args, **kwargs):
        fake = self

        class Cursor:
            description = None

            def __init__(self):
                self.result = []

            def execute(self, sql, params=()):
                params = list(params)
                fake.statements.append((sql, params))
                if sql.startswith('INSERT INTO "AdminAuditLog"'):
                    if fake.fail_audit:
                        raise RuntimeError("audit table down")
                    fake.next_id += 1
                    fake.audit_rows.append({"id": fake.next_id, "actorId": params[0], "action": params[1], "targetType": params[2], "targetId": params[3], "details": json.loads(params[4])})
                    self.description, self.result = [("id",)], [(fake.next_id,)]
                    return
                if fake.fail_reads is not None:
                    raise fake.fail_reads
                self.description, self.result = fake.answer(sql, params)

            def fetchone(self):
                return self.result[0]

            def fetchall(self):
                return self.result

        yield SimpleNamespace(cursor=lambda: Cursor())

    def answer(self, sql, params):
        """(description, rows) for one SELECT, by its shape."""
        if sql.startswith("SELECT COUNT(*)"):
            return [("count",)], [(len(self.rows),)]
        if " GROUP BY 1 " in sql:
            column = re.match(r"SELECT (.+?) AS k,", sql).group(1)
            key = {'"agentId"': "agentId", 'CAST("humanAction" AS text)': "humanAction", "\"executionMeta\"->>'status'": "st", "\"executionMeta\"->>'error'": "err"}[column]
            counts = {}
            for r in self.rows:
                counts[r.get(key)] = counts.get(r.get(key), 0) + 1
            return [("k",), ("n",)], list(counts.items())
        names = list(self.rows[0].keys()) if self.rows else ["id"]
        return [(n,) for n in names], [tuple(r[n] for n in names) for r in self.rows[: params[-1]]]

    def patchers(self):
        return [mock.patch.object(db, "transaction", self.transaction), mock.patch.object(db, "is_configured", return_value=self.configured)]


def audit_row(n, agent="coo", human="Pending", status=None, minutes_ago=10):
    """The columns _audit_sync SELECTs (ids, agent, decision, status: never a question or an answer)."""
    return {"id": n, "agentId": agent, "timestamp": NAIVE_NOW - timedelta(minutes=minutes_ago), "humanAction": human, "constitutionalScore": 90, "exec_status": status,
            "risk_level": "low" if n % 2 else None, "has_request": n % 2 == 1, "st": status}


def error_row(n, agent="cao", status="failed", err="RuntimeError"):
    return {"id": n, "agentId": agent, "timestamp": NAIVE_NOW - timedelta(minutes=n), "st": status, "err": err, "model": "claude-sonnet", "attempts": 2, "orch": f"orch-{n}"}


def fetch(fake, data_type="agent_audit", *args, **kwargs):
    patchers = fake.patchers()
    for p in patchers:
        p.start()
    try:
        return run(et.emergency_fetch(data_type, *args, now=NOW, **kwargs))
    finally:
        for p in patchers:
            p.stop()


class ValidationTests(unittest.TestCase):
    def test_the_four_data_types_are_accepted(self):
        for data_type in ("error_logs", "token_metrics", "agent_audit", "system_health"):
            self.assertEqual(et.validate(data_type).data_type, data_type)
        self.assertEqual(et.DATA_TYPES, ("error_logs", "token_metrics", "agent_audit", "system_health"))

    def test_anything_else_is_refused_with_a_message_that_lists_the_four(self):
        for bad in ("Error_Logs", "errors", "", " agent_audit", "agent_audit ", "sql", "../../etc/passwd", "'; DROP TABLE \"AgentAuditLog\"; --", None, 7, ["agent_audit"], {"a": 1}):
            with self.subTest(bad=bad), self.assertRaises(et.RequestError) as caught:
                et.validate(bad)
            self.assertIn("error_logs, token_metrics, agent_audit, system_health", str(caught.exception))
            self.assertLessEqual(len(str(caught.exception)), 200)  # the message never echoes more than a clipped name

    def test_defaults_are_two_hours_and_fifty_results(self):
        req = et.validate("agent_audit")
        self.assertEqual((req.hours, req.max_results, req.filters, req.notes), (2, 50, {}, ()))

    def test_numbers_are_clamped_and_the_request_says_so(self):
        req = et.validate("agent_audit", 9999, None, 5000)
        self.assertEqual((req.hours, req.max_results), (168, 200))
        self.assertEqual(len(req.notes), 2)
        low = et.validate("agent_audit", 0, None, -3)
        self.assertEqual((low.hours, low.max_results), (1, 1))
        self.assertEqual(et.validate("agent_audit", "24", None, "10").hours, 24)  # a string of digits is accepted: models send them

    def test_a_number_that_is_not_a_whole_number_is_refused(self):
        for bad in (True, 1.5, "soon", [1], {"h": 1}, "2.5"):
            with self.subTest(bad=bad), self.assertRaises(et.RequestError):
                et.validate("agent_audit", bad)
        with self.assertRaises(et.RequestError):
            et.validate("agent_audit", 2, None, False)

    def test_filters_are_allow_listed_per_data_type(self):
        self.assertEqual(et.validate("agent_audit", 2, {"agent": "COO", "action": "pending"}).filters, {"agent": "coo", "action": "Pending"})
        self.assertEqual(et.validate("error_logs", 2, {"agent": "cao", "severity": "ERROR"}).filters, {"agent": "cao", "severity": "error"})
        self.assertEqual(et.validate("token_metrics", 2, {"agent": "cto"}).filters, {"agent": "cto"})
        for data_type, key in (("system_health", "agent"), ("token_metrics", "severity"), ("token_metrics", "action"), ("error_logs", "action"), ("agent_audit", "severity"), ("agent_audit", "sql")):
            with self.subTest(data_type=data_type, key=key), self.assertRaises(et.RequestError) as caught:
                et.validate(data_type, 2, {key: "x"})
            self.assertIn("not allowed", str(caught.exception))

    def test_filter_values_must_come_from_fixed_sets(self):
        for data_type, filters in (("agent_audit", {"agent": "ceo"}), ("agent_audit", {"agent": "coo' OR '1'='1"}), ("agent_audit", {"action": "Deleted"}), ("error_logs", {"severity": "fatal"}),
                                   ("agent_audit", {"agent": ""}), ("agent_audit", {"agent": 5}), ("agent_audit", {"agent": ["coo"]})):
            with self.subTest(filters=filters), self.assertRaises(et.RequestError):
                et.validate(data_type, 2, filters)

    def test_none_valued_filters_are_ignored_and_a_non_object_is_refused(self):
        self.assertEqual(et.validate("agent_audit", 2, {"agent": None}).filters, {})
        for bad in ("coo", ["agent"], 3):
            with self.subTest(bad=bad), self.assertRaises(et.RequestError):
                et.validate("agent_audit", 2, bad)

    def test_every_registered_agent_is_a_valid_agent_filter(self):
        for agent in (*registry.AGENTS, *registry.PUBLIC_AGENTS):
            self.assertEqual(et.validate("agent_audit", 2, {"agent": agent}).filters["agent"], agent)
        self.assertIn("dr_aqua", registry.PUBLIC_AGENTS)


class AgentAuditTests(unittest.TestCase):
    def test_a_valid_query_returns_a_structured_summary_and_clean_items(self):
        fake = FakeDB([audit_row(3, "coo", "Approved"), audit_row(2, "coo", "Pending"), audit_row(1, "coo", "Pending", status="success")])
        result = fetch(fake, "agent_audit", 24, {"agent": "coo"})
        self.assertTrue(result["ok"])
        self.assertEqual((result["data_type"], result["returned"], result["total_matching"], result["truncated"]), ("agent_audit", 3, 3, False))
        self.assertEqual(result["window"]["hours"], 24)
        self.assertEqual(result["filters"], {"agent": "coo"})
        self.assertEqual(result["summary"]["total_entries"], 3)
        self.assertEqual(result["summary"]["by_agent"], {"coo": 3})
        self.assertEqual(result["summary"]["by_human_decision"], {"Approved": 1, "Pending": 2})
        item = result["items"][0]
        self.assertEqual(set(item), {"audit_id", "agent", "at", "human_decision", "constitutional_score", "execution_status", "has_authorization_request", "risk_level"})
        self.assertEqual((item["audit_id"], item["agent"], item["human_decision"]), (3, "coo", "Approved"))
        self.assertTrue(item["at"].endswith("Z"))
        self.assertIsInstance(result["audit_id"], int)
        json.dumps(result)  # JSON-ready

    def test_the_agent_and_action_filters_reach_sql_as_parameters_only(self):
        fake = FakeDB([audit_row(1)])
        fetch(fake, "agent_audit", 2, {"agent": "coo", "action": "pending"})
        reads = [(s, p) for s, p in fake.statements if s.startswith("SELECT")]
        self.assertTrue(reads)
        for sql, params in reads:
            self.assertIn('"agentId" = %s', sql)
            self.assertIn('"humanAction" = CAST(%s AS "HumanAction")', sql)
            self.assertIn("coo", params)
            self.assertIn("Pending", params)
            self.assertNotIn("coo", sql.replace('"agentId"', ""))  # the value is never part of the statement

    def test_the_window_is_the_requested_hours_ending_now(self):
        fake = FakeDB([audit_row(1)])
        fetch(fake, "agent_audit", 6)
        start, end = fake.statements[0][1][0], fake.statements[0][1][1]
        self.assertEqual((end, end - start), (NAIVE_NOW, timedelta(hours=6)))

    def test_no_question_or_answer_column_is_ever_selected_and_nothing_is_written_but_the_audit_row(self):
        fake = FakeDB([audit_row(1), error_row(2)])
        for data_type in ("agent_audit", "error_logs"):
            fetch(fake, data_type)
        for sql, _ in fake.statements:
            self.assertNotRegex(sql, r'"query"|"response"|"reasoningChain"|"sourcesCited"|"userId"|SELECT \*')
            self.assertNotRegex(sql, r"\b(?:DELETE|UPDATE|DROP|ALTER|TRUNCATE)\b")
            if not sql.startswith("SELECT"):
                self.assertTrue(sql.startswith('INSERT INTO "AdminAuditLog"'), sql)

    def test_an_empty_window_is_an_honest_empty_result_not_an_error(self):
        result = fetch(FakeDB([]), "agent_audit", 2)
        self.assertTrue(result["ok"])
        self.assertEqual((result["returned"], result["total_matching"], result["items"], result["summary"]["total_entries"]), (0, 0, [], 0))


class ErrorLogsTests(unittest.TestCase):
    def test_failures_and_kill_switch_blocks_come_back_with_a_severity(self):
        fake = FakeDB([error_row(1, "cao", "failed", "RuntimeError"), error_row(2, "cto", "blocked_by_kill_switch", None), error_row(3, "cao", "failed", "TimeoutError")])
        result = fetch(fake, "error_logs", 2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["total_errors"], 3)
        self.assertEqual(result["summary"]["by_severity"], {"error": 2, "warning": 1})
        self.assertEqual(result["summary"]["by_agent"], {"cao": 2, "cto": 1})
        self.assertEqual(result["summary"]["by_error_code"], {"RuntimeError": 1, "TimeoutError": 1})
        by_id = {i["audit_id"]: i for i in result["items"]}
        self.assertEqual((by_id[1]["severity"], by_id[2]["severity"]), ("error", "warning"))
        self.assertEqual(by_id[1]["error_code"], "RuntimeError")
        self.assertIn("stdout logs are not stored", result["source"])  # the limit is stated, not hidden

    def test_the_severity_filter_chooses_the_status_as_a_parameter(self):
        fake = FakeDB([error_row(1)])
        fetch(fake, "error_logs", 2, {"severity": "warning"})
        sql, params = next((s, p) for s, p in fake.statements if s.startswith("SELECT COUNT"))
        self.assertIn("IN (%s)", sql)
        self.assertIn("blocked_by_kill_switch", params)
        self.assertNotIn("failed", params)
        fake = FakeDB([error_row(1)])
        fetch(fake, "error_logs", 2)
        sql, params = next((s, p) for s, p in fake.statements if s.startswith("SELECT COUNT"))
        self.assertIn("IN (%s, %s)", sql)

    def test_a_secret_in_a_stored_error_is_redacted(self):
        result = fetch(FakeDB([error_row(1, err=f"auth failed for {FAKE_KEY}")]), "error_logs", 2)
        self.assertNotIn(FAKE_KEY, json.dumps(result))
        self.assertNotIn(FAKE_KEY[6:-6], et.result_text(result))


def usage_row(key, runs=2, cost=0.02, failed=0, blocked=0):
    return {"k": key, "runs": runs, "api_calls": runs * 2, "input_tokens": 1000 * runs, "output_tokens": 200 * runs, "thinking_tokens": 0, "cost_usd": cost, "failed": failed, "blocked": blocked,
            "cache_read_input_tokens": 50, "cache_creation_input_tokens": 0, "rows_missing_cost": 0, "success": runs - failed - blocked}


def patched_stores(usage=None, killed=None, kill_error=None, health=None, immune=None, immune_error=None):
    """The store reads behind token_metrics and system_health, scripted. Returns the patchers and a calls list."""
    calls = []

    async def usage_summary(**kwargs):
        calls.append(("usage", kwargs))
        groups = usage if usage is not None else []
        totals = usage_row("all", runs=sum(g["runs"] for g in groups), cost=sum(g["cost_usd"] for g in groups), failed=sum(g["failed"] for g in groups), blocked=sum(g["blocked"] for g in groups))
        return totals, groups, None

    async def killed_agents(ids):
        if kill_error:
            raise kill_switch.KillSwitchUnavailable("boom")
        return killed or {}

    async def agent_health(ids, since):
        calls.append(("health", {"ids": ids, "since": since}))
        return {}, health or {}

    async def summarize(days=None, **kwargs):
        calls.append(("immune", {"days": days}))
        if immune_error:
            raise RuntimeError("db")
        return immune or {"total": 0, "window_days": days, "by_guardrail": {}}

    return [mock.patch.object(admin_store, "usage_summary", usage_summary), mock.patch.object(kill_switch, "killed_agents", killed_agents),
            mock.patch.object(admin_store, "agent_health", agent_health), mock.patch.object(immune_review, "summarize", summarize)], calls


def fetch_with_stores(data_type, *args, stores=None, fake=None, **kwargs):
    fake = fake or FakeDB([])
    patchers, calls = patched_stores(**(stores or {}))
    for p in [*fake.patchers(), *patchers]:
        p.start()
    try:
        return run(et.emergency_fetch(data_type, *args, now=NOW, **kwargs)), fake, calls
    finally:
        mock.patch.stopall()


class TokenMetricsTests(unittest.TestCase):
    def test_a_summary_of_recent_usage_by_agent(self):
        result, _, calls = fetch_with_stores("token_metrics", 24, stores={"usage": [usage_row("cao", 3, 0.03), usage_row("coo", 1, 0.005, failed=1)]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["runs"], 4)
        self.assertEqual(result["summary"]["input_tokens"], 4000)
        self.assertAlmostEqual(result["summary"]["cost_usd"], 0.035)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual([i["agent"] for i in result["items"]], ["cao", "coo"])
        self.assertIn("flat price per call", result["source"])  # cost is not token pricing, and the result says so
        kwargs = calls[0][1]
        self.assertEqual((kwargs["group_by"], kwargs["include_payouts"], kwargs["agent_id"]), ("agent", False, None))

    def test_the_agent_filter_is_passed_to_the_store(self):
        _, _, calls = fetch_with_stores("token_metrics", 2, {"agent": "cto"}, stores={"usage": []})
        self.assertEqual(calls[0][1]["agent_id"], "cto")

    def test_no_recorded_usage_says_so_instead_of_implying_nothing_ran(self):
        result, _, _ = fetch_with_stores("token_metrics", 2, stores={"usage": []})
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["runs"], 0)
        self.assertTrue(any("check agent_audit" in n for n in result["notes"]))


class SystemHealthTests(unittest.TestCase):
    def test_kill_switch_agent_activity_and_immune_blocks_in_one_view(self):
        health = {"coo": {"runs": 5, "failed": 2, "blocked": 0, "pending_authorizations": 1, "last_activity": NAIVE_NOW}, "cao": {"runs": 3, "failed": 0, "blocked": 0}}
        result, _, calls = fetch_with_stores("system_health", 2, stores={"killed": {"cmo": {"killed_at": "2026-12-13T11:00:00Z", "killed_by": "joe"}}, "health": health,
                                                                         "immune": {"total": 4, "window_days": 1, "by_guardrail": {"prompt_injection": 3, "agent_output": 1}}})
        self.assertTrue(result["ok"])
        summary = result["summary"]
        self.assertEqual(summary["kill_switch"]["killed"], ["cmo"])
        self.assertEqual(summary["immune_system"]["total_flags_last_days"], 4)
        self.assertEqual(summary["immune_system"]["by_guardrail"], {"prompt_injection": 3, "agent_output": 1})
        self.assertEqual((summary["total_runs"], summary["total_failed"]), (8, 2))
        self.assertEqual(set(summary["agents_needing_attention"]), {"cmo", "coo"})  # killed, and one with failures
        agents = {i["agent"]: i for i in result["items"]}
        self.assertEqual((agents["cmo"]["state"], agents["coo"]["state"], agents["coo"]["pending_authorizations"]), ("killed", "running", 1))
        self.assertEqual(set(agents), set(registry.AGENTS))  # every executive of the live registry (cos included), none invented, none left out

    def test_zero_runs_is_explained_so_it_is_not_read_as_idle(self):
        result, _, _ = fetch_with_stores("system_health", 24)
        self.assertEqual(result["summary"]["total_runs"], 0)
        self.assertTrue(any("ORCHESTRATED executions only" in n and "agent_audit" in n for n in result["notes"]))

    def test_an_unreadable_kill_switch_is_never_shown_as_running(self):
        result, _, _ = fetch_with_stores("system_health", 2, stores={"kill_error": True})
        self.assertTrue(result["ok"])
        self.assertFalse(result["summary"]["kill_switch"]["readable"])
        self.assertEqual({i["state"] for i in result["items"]}, {"unknown"})
        self.assertTrue(any("kill switch" in n for n in result["notes"]))

    def test_an_unreadable_immune_system_is_reported_not_hidden(self):
        result, _, _ = fetch_with_stores("system_health", 2, stores={"immune_error": True})
        self.assertTrue(result["ok"])
        self.assertFalse(result["summary"]["immune_system"]["readable"])
        self.assertTrue(any("immune" in n for n in result["notes"]))

    def test_the_immune_window_is_whole_days_rounded_up(self):
        for hours, days in ((1, 1), (24, 1), (25, 2), (168, 7)):
            _, _, calls = fetch_with_stores("system_health", hours)
            self.assertEqual(next(c[1]["days"] for c in calls if c[0] == "immune"), days)


class MaxResultsTests(unittest.TestCase):
    def test_the_item_list_is_truncated_but_the_summary_covers_the_whole_window(self):
        fake = FakeDB([audit_row(n, "coo") for n in range(1, 31)])
        result = fetch(fake, "agent_audit", 2, None, 5)
        self.assertEqual((result["returned"], len(result["items"]), result["total_matching"], result["truncated"]), (5, 5, 30, True))
        self.assertEqual(result["summary"]["total_entries"], 30)
        self.assertEqual(result["summary"]["by_agent"], {"coo": 30})
        self.assertEqual(fake.statements[1][1][-1], 5)  # the LIMIT is a parameter of the item query

    def test_under_the_limit_nothing_is_cut(self):
        result = fetch(FakeDB([audit_row(n) for n in range(1, 4)]), "agent_audit", 2, None, 50)
        self.assertEqual((result["returned"], result["truncated"]), (3, False))

    def test_exactly_at_the_limit_is_not_truncated(self):
        result = fetch(FakeDB([audit_row(n) for n in range(1, 6)]), "agent_audit", 2, None, 5)
        self.assertEqual((result["returned"], result["total_matching"], result["truncated"]), (5, 5, False))

    def test_a_limit_above_the_ceiling_is_clamped_and_said_so(self):
        fake = FakeDB([audit_row(1)])
        result = fetch(fake, "agent_audit", 2, None, 100000)
        self.assertEqual(result["max_results"], 200)
        self.assertEqual(fake.statements[1][1][-1], 200)
        self.assertTrue(any("max_results" in n for n in result["notes"]))

    def test_token_metrics_and_health_are_truncated_too(self):
        result, _, _ = fetch_with_stores("token_metrics", 2, None, 2, stores={"usage": [usage_row(a) for a in ("cao", "coo", "cto", "cmo")]})
        self.assertEqual((result["returned"], result["total_matching"], result["truncated"]), (2, 4, True))
        result, _, _ = fetch_with_stores("system_health", 2, None, 2)
        self.assertEqual((result["returned"], result["total_matching"], result["truncated"]), (2, len(registry.AGENTS), True))


class SafetyTests(unittest.TestCase):
    def test_it_never_raises_whatever_it_is_given(self):
        fake = FakeDB([audit_row(1)])
        for args in ((None,), (7,), ("agent_audit", "x"), ("agent_audit", 2, "coo"), ("agent_audit", 2, {"agent": {"a": 1}}), ("agent_audit", [1], None, {}), ("system_health", 2, {"agent": "coo"})):
            with self.subTest(args=args):
                result = fetch(fake, *args)
                self.assertIsInstance(result, dict)
                self.assertFalse(result["ok"])

    def test_an_unexpected_bug_inside_the_tool_is_an_answer_not_a_crash(self):
        with mock.patch.object(et, "validate", side_effect=ZeroDivisionError("SECRET detail")), self.assertLogs("app.agents.cto_emergency_tools", level="ERROR") as logs:
            result = run(et.emergency_fetch("agent_audit"))
        self.assertEqual((result["ok"], result["error"]), (False, "unavailable"))
        self.assertNotIn("SECRET", json.dumps(result) + "\n".join(logs.output))

    def test_the_result_text_redacts_anything_key_shaped_and_is_json(self):
        text = et.result_text({"ok": True, "items": [{"note": f"token {FAKE_KEY}"}]})
        self.assertNotIn(FAKE_KEY, text)
        self.assertIn('"ok": true', text)

    def test_a_refusal_never_echoes_a_pasted_secret(self):
        for bad in (FAKE_KEY, f"coo {FAKE_KEY}"):
            with self.assertRaises(et.RequestError) as caught:
                et.validate(bad)
            self.assertNotIn(FAKE_KEY, str(caught.exception))
        with self.assertRaises(et.RequestError) as caught:
            et.validate("agent_audit", 2, {"agent": FAKE_KEY})
        self.assertNotIn(FAKE_KEY, str(caught.exception))

    def test_the_tool_exposes_no_sql_or_file_capability(self):
        props = set(et.SPEC["input_schema"]["properties"])
        self.assertEqual(props, {"data_type", "time_range_hours", "filters", "max_results"})
        self.assertEqual(et.SPEC["input_schema"]["required"], ["data_type"])
        self.assertEqual(et.SPEC["input_schema"]["properties"]["data_type"]["enum"], list(et.DATA_TYPES))
        source = Path(et.__file__).read_text(encoding="utf-8")
        for forbidden in ("open(", "read_text", "subprocess", "os.system", "eval(", "exec(", "conn.execute"):
            self.assertNotIn(forbidden, source, forbidden)

    def test_fetch_args_keeps_only_the_four_known_keys(self):
        args = et.fetch_args({"data_type": "agent_audit", "sql": "DROP TABLE x", "path": "/etc/passwd", "filters": {"agent": "coo"}})
        self.assertEqual(set(args), {"data_type", "time_range_hours", "filters", "max_results"})
        self.assertIsNone(et.fetch_args(None)["data_type"])

    def test_the_spec_tells_the_cto_when_to_use_it_and_when_not_to(self):
        description = et.SPEC["description"]
        for phrase in ("ONLY during incident diagnosis", "bounded, curated system data", "Do NOT use it for routine code edits", "audit log"):
            self.assertIn(phrase, description)
        self.assertEqual(et.SPEC["name"], "emergency_fetch")


class TheAuditTrailTests(unittest.TestCase):
    def test_every_successful_call_writes_one_cto_emergency_fetch_row(self):
        fake = FakeDB([audit_row(1, "coo")])
        result = fetch(fake, "agent_audit", 24, {"agent": "coo"}, 7)
        self.assertEqual(len(fake.audit_rows), 1)
        row = fake.audit_rows[0]
        self.assertEqual((row["action"], row["actorId"], row["targetType"], row["targetId"]), ("cto_emergency_fetch", "ai_cto", "EmergencyFetch", "agent_audit"))
        details = row["details"]
        self.assertEqual((details["data_type"], details["filters"], details["time_range_hours"], details["max_results"], details["outcome"]), ("agent_audit", {"agent": "coo"}, 24, 7, "ok"))
        self.assertEqual(details["requested_at"], "2026-12-13T12:00:00+00:00")  # the timestamp of the request
        self.assertEqual((details["returned"], details["total_matching"]), (1, 1))
        self.assertEqual(result["audit_id"], row["id"])  # the result carries the id of its own audit row

    def test_every_data_type_is_audited(self):
        for data_type in et.DATA_TYPES:
            result, fake, _ = fetch_with_stores(data_type, 2)
            self.assertEqual([r["details"]["data_type"] for r in fake.audit_rows], [data_type], data_type)
            self.assertEqual(fake.audit_rows[0]["action"], "cto_emergency_fetch")
            self.assertEqual(result["audit_id"], fake.audit_rows[0]["id"])

    def test_a_refused_request_is_audited_too_with_what_was_asked(self):
        fake = FakeDB([])
        result = fetch(fake, "run_sql", 2, {"query": "SELECT 1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_request")
        self.assertEqual(len(fake.audit_rows), 1)
        details = fake.audit_rows[0]["details"]
        self.assertEqual((details["outcome"], details["data_type"], details["filters"]), ("refused", "run_sql", {"query": "SELECT 1"}))
        self.assertIn("data_type must be exactly one of", details["reason"])
        self.assertEqual(result["audit_id"], fake.audit_rows[0]["id"])
        self.assertEqual([s for s, _ in fake.statements if s.startswith("SELECT")], [])  # nothing was read

    def test_a_failed_fetch_is_audited_as_an_error_with_only_the_error_type(self):
        fake = FakeDB([audit_row(1)], fail_reads=RuntimeError("password=hunter2 host db.internal"))
        result = fetch(fake, "agent_audit", 2)
        self.assertEqual((result["ok"], result["error"]), (False, "unavailable"))
        self.assertEqual(fake.audit_rows[0]["details"]["outcome"], "error")
        self.assertEqual(fake.audit_rows[0]["details"]["error_code"], "RuntimeError")
        self.assertNotIn("hunter2", json.dumps(fake.audit_rows) + json.dumps(result))

    def test_NO_AUDIT_NO_DATA_when_the_row_cannot_be_written_the_data_is_withheld(self):
        fake = FakeDB([audit_row(1, "coo")], fail_audit=True)
        with self.assertLogs("app.agents.cto_emergency_tools", level="ERROR") as logs:
            result = fetch(fake, "agent_audit", 2)
        self.assertEqual((result["ok"], result["error"], result["audit_id"]), (False, "audit_unavailable", None))
        self.assertEqual((result["items"], result["summary"]), ([], {}))
        self.assertIn("withheld", result["message"])
        self.assertNotIn("audit table down", "\n".join(logs.output))  # only the error TYPE is logged

    def test_without_a_database_nothing_is_fetched_and_it_says_why(self):
        result = fetch(FakeDB([audit_row(1)], configured=False), "agent_audit", 2)
        self.assertEqual((result["ok"], result["error"], result["items"]), (False, "unavailable", []))
        self.assertIn("no audit, no data", result["message"])

    def test_a_hung_fetch_times_out_and_is_audited(self):
        async def hang(req, start, end):
            await asyncio.sleep(5)

        fake = FakeDB([])
        with mock.patch.object(et, "FETCH_TIMEOUT_SECONDS", 0.05), mock.patch.dict(et._READERS, {"token_metrics": hang}), self.assertLogs("app.agents.cto_emergency_tools", level="ERROR"):
            result, _, _ = fetch_with_stores("token_metrics", 2, fake=fake)
        self.assertEqual((result["ok"], result["error"]), (False, "unavailable"))
        self.assertEqual(fake.audit_rows[0]["details"]["error_code"], "TimeoutError")

    def test_clamped_numbers_are_recorded_in_the_audit_notes(self):
        fake = FakeDB([audit_row(1)])
        fetch(fake, "agent_audit", 5000, None, 5000)
        self.assertEqual(len(fake.audit_rows[0]["details"]["notes"]), 2)
        self.assertEqual((fake.audit_rows[0]["details"]["time_range_hours"], fake.audit_rows[0]["details"]["max_results"]), (168, 200))

    def test_the_audit_row_never_holds_a_question_an_answer_or_a_secret(self):
        fake = FakeDB([audit_row(1)])
        fetch(fake, "agent_audit", 2, {"agent": "coo"})
        fetch(fake, "agent_audit", 2, {"agent": FAKE_KEY})
        text = json.dumps(fake.audit_rows)
        self.assertNotIn(FAKE_KEY, text)  # a secret pasted as a filter value is masked, never stored whole
        self.assertNotIn(FAKE_KEY[8:-8], text)
        self.assertLessEqual(max(len(v) for r in fake.audit_rows for v in (r["details"]["filters"] or {}).values()), 40)

    def test_three_calls_make_three_rows(self):
        fake = FakeDB([audit_row(1)])
        for _ in range(3):
            fetch(fake, "agent_audit", 2)
        self.assertEqual(len(fake.audit_rows), 3)
        self.assertEqual(len({r["id"] for r in fake.audit_rows}), 3)


class InTheCtoLoopTests(unittest.TestCase):
    def call(self, **args):
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="tu_e", name="emergency_fetch", input=args)], stop_reason="tool_use")

    def ask(self, replies, fake=None):
        fake = fake or FakeDB([audit_row(1, "coo"), audit_row(2, "coo")])
        client = ScriptedClient([*replies, text_reply(answer({}))])
        patchers, _ = patched_stores()
        for p in [*fake.patchers(), *patchers]:
            p.start()
        try:
            with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
                run(cto_agent.get_cto_result("The COO answers look stuck: what is the system doing?", use_rag=False, audit=False))
        finally:
            mock.patch.stopall()
        return client, fake

    def results(self, client):
        out = []
        for call in client.calls[1:]:
            last = call["messages"][-1]["content"]
            if isinstance(last, list):
                out += [(b["is_error"], json.loads(b["content"])) for b in last if isinstance(b, dict) and str(b.get("tool_use_id", "")).startswith("tu_e")]
        return out

    def test_it_is_offered_after_the_research_tool_and_before_memory(self):
        names = [t["name"] for t in (cto_agent.tools.READ_TOOL_SPEC, cto_agent.diagnostics.TOOL_SPEC, cto_agent.cto_tools.SPEC, cto_agent.cto_tools.FEEDBACK_SPEC, cto_agent.cto_tools.RESEARCH_SPEC,
                                     cto_agent.cto_emergency_tools.SPEC, *cto_agent.memory_tools.SPECS)]
        self.assertEqual(names.index("emergency_fetch"), names.index("research_tech_literature") + 1)
        self.assertLess(names.index("emergency_fetch"), names.index("save_memory"))

    def test_the_model_calls_it_and_gets_the_structured_result_back(self):
        client, fake = self.ask([self.call(data_type="agent_audit", time_range_hours=24, filters={"agent": "coo"})])
        (is_error, result), = self.results(client)
        self.assertFalse(is_error)
        self.assertEqual((result["ok"], result["data_type"], result["returned"]), (True, "agent_audit", 2))
        self.assertEqual(len(fake.audit_rows), 1)

    def test_a_refused_call_comes_back_flagged_as_an_error_and_is_audited(self):
        client, fake = self.ask([self.call(data_type="run_sql")])
        (is_error, result), = self.results(client)
        self.assertTrue(is_error)
        self.assertEqual(result["error"], "invalid_request")
        self.assertEqual([r["details"]["outcome"] for r in fake.audit_rows], ["refused"])

    def test_a_call_with_no_arguments_is_answered_not_crashed(self):
        client, _ = self.ask([self.call()])
        (is_error, _), = self.results(client)
        self.assertTrue(is_error)

    def test_at_most_three_fetches_per_answer_and_the_rest_are_refused_but_audited(self):
        five = SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=f"tu_e{n}", name="emergency_fetch", input={"data_type": "agent_audit"}) for n in range(5)], stop_reason="tool_use")
        client, fake = self.ask([five])
        results = [r for _, r in self.results(client)]
        self.assertEqual([r.get("ok") for r in results], [True, True, True, False, False])
        self.assertEqual([r.get("error") for r in results[3:]], ["limit_reached", "limit_reached"])
        self.assertEqual([r["details"]["outcome"] for r in fake.audit_rows], ["ok", "ok", "ok", "refused", "refused"])  # every call is audited, the refused ones too
        self.assertEqual(len([s for s, _ in fake.statements if s.startswith("SELECT COUNT")]), 3)  # only three reached the data

    def test_the_registry_lists_it_for_the_cto_only_and_a_routine_edit_switches_it_off(self):
        from app.agents import exec_tools
        from app.orchestration import agent_registry as orchestration_registry
        from app.orchestration import chief_of_staff as cos

        self.assertIn("emergency_fetch", orchestration_registry.get_agent("cto").tools)
        for agent in ("cao", "coo", "cmo", "cso", "dr_aqua"):
            self.assertNotIn("emergency_fetch", orchestration_registry.get_agent(agent).tools, agent)
        for role in ("cao", "coo", "cmo", "ceo", ""):
            self.assertNotIn("emergency_fetch", exec_tools.tool_names(role), role)
        allowed, disabled = cos._tools_policy("routine_code", "cto")
        self.assertIn("emergency_fetch", disabled)
        self.assertNotIn("emergency_fetch", allowed)
        self.assertIn("emergency_fetch", cos._tools_policy("analytical", "cto")[0])


# ================================================================================================ STEP 3: create_emergency_pr and rollback_hotfix
# These run REAL git against a throw-away repository (and a throw-away bare "remote") in a temp directory: the commit, the worktree and the revert are the real thing, so a mock cannot hide a bug.
# Only the GitHub API is mocked (hotfix_git.open_pr). Skipped when git is not installed. Nothing here touches the real repository, its branches or the network.
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

from app.agents import coo_emergency_tools as coo  # noqa: E402
from app.agents import hotfix_git as hg  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.agents import memory_tools, operational_approval as oa  # noqa: E402
from tests.test_cto_hotfix_tools import GOOD_PATCH, TARGET, HotfixTestCase  # noqa: E402
from tests.test_cto_hotfix_tools import NOW as HOTFIX_NOW  # noqa: E402

GIT_OK = shutil.which("git") is not None


def sh(args, cwd):
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=False)
    return done.stdout.strip() + done.stderr.strip()


@unittest.skipUnless(GIT_OK, "git is not installed")
class GitCase(HotfixTestCase):
    """The mini repository from the Step 2 tests, made a real git repository on ``main`` with a real bare ``origin``; the COO and kill switches patched; GitHub's API mocked."""

    def setUp(self):
        super().setUp()
        repo = self.repo.repo
        self.remote = self.repo.tmp / "origin.git"
        sh(["init", "--bare", "-b", "main", str(self.remote)], self.repo.tmp)
        sh(["init", "-b", "main"], repo)
        for key, value in (("user.name", "Test"), ("user.email", "t@example.com"), ("core.autocrlf", "false"), ("commit.gpgsign", "false")):
            sh(["config", key, value], repo)
        (repo / ".gitignore").write_text("backend/emergency_fixes/\nbackend/.env\n", encoding="utf-8")
        sh(["add", "-A"], repo)
        sh(["commit", "-m", "initial"], repo)
        sh(["remote", "add", "origin", str(self.remote)], repo)
        sh(["push", "origin", "main"], repo)
        self.base = sh(["rev-parse", "HEAD"], repo)
        self.pr = mock.Mock(return_value={"pr_url": "https://github.com/o/r/pull/7", "pr_number": 7})
        for patcher in (mock.patch.object(oa, "enabled", return_value=True), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)),
                        mock.patch.object(hg, "open_pr", self.pr)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def approved(self, approve=True):
        self.assertTrue(self.propose()["ok"])
        self.assertTrue(self.sandbox()["passed_all"])
        result = run(coo.coo_approve_hotfix("22820", approve, "reviewed", now=HOTFIX_NOW))
        self.assertTrue(result["ok"], result)

    def ship(self, incident="22820"):
        return run(et.create_emergency_pr(incident, now=HOTFIX_NOW))

    def rollback(self, incident="22820"):
        return run(et.rollback_hotfix(incident, now=HOTFIX_NOW))

    def git(self, *args):
        return sh(list(args), self.repo.repo)

    def merge_fix(self):
        """What a person does with the pull request: merge the emergency branch into main."""
        self.git("merge", "--no-ff", "-m", "merge pr", "emergency/fix-22820")


class CreateEmergencyPrTests(GitCase):
    def test_an_approved_hotfix_gets_a_branch_a_commit_a_push_and_a_pull_request(self):
        self.approved()
        result = self.ship()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["incident_id"], result["branch"], result["pushed"], result["pr_url"]), ("22820", "emergency/fix-22820", True, "https://github.com/o/r/pull/7"))
        self.assertRegex(result["commit_hash"], r"^[0-9a-f]{40}$")
        self.assertEqual(self.git("rev-parse", "emergency/fix-22820"), result["commit_hash"])  # the branch exists locally and points at the commit
        self.assertEqual(self.git("log", "-1", "--format=%s", "emergency/fix-22820"), "[EMERGENCY] Incident #22820: Fix the greeting typo.")
        self.assertIn("22820", sh(["ls-remote", "--heads", str(self.remote)], self.repo.tmp))  # pushed to the remote
        self.assertIn('+    return "hello " + name', self.git("show", "emergency/fix-22820", "--", TARGET))
        self.assertEqual(hio.read_status("22820")["status"], "pr_created")

    def test_the_pr_title_and_body_are_the_incident_report(self):
        self.approved()
        self.ship()
        branch, title, body = self.pr.call_args.args
        self.assertEqual((branch, title), ("emergency/fix-22820", "[EMERGENCY] Fix for Incident #22820"))
        self.assertEqual(body, (self.repo.fixes / "22820_report.md").read_text(encoding="utf-8"))
        self.assertEqual(hs_missing(body), [])

    def test_the_real_working_tree_and_current_branch_are_never_touched(self):
        self.approved()
        (self.repo.repo / "backend" / "uncommitted.txt").write_text("my work in progress", encoding="utf-8")
        self.ship()
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)  # main did not move
        self.assertIn('"helo "', self.real_text())  # the real file still has the typo: the patch was applied in a throw-away worktree
        self.assertEqual((self.repo.repo / "backend" / "uncommitted.txt").read_text(encoding="utf-8"), "my work in progress")
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)  # the worktree is gone

    def test_one_audit_row_records_the_branch_commit_and_pr_url(self):
        self.approved()
        result = self.ship()
        rows = self.db.audits("cto_create_emergency_pr")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actorId"], rows[0]["targetType"], rows[0]["targetId"]), ("ai_cto", "HotfixPullRequest", "22820"))
        details = rows[0]["details"]
        self.assertEqual((details["outcome"], details["branch"], details["commit_hash"], details["pr_url"], details["pushed"]), ("ok", "emergency/fix-22820", result["commit_hash"], "https://github.com/o/r/pull/7", True))
        self.assertEqual(result["audit_id"], rows[0]["id"])

    def test_a_pending_a_rejected_and_a_missing_hotfix_are_refused_and_nothing_is_created(self):
        self.assertTrue(self.propose()["ok"])  # pending_review, not approved
        for label, setup in (("pending", lambda: None), ("rejected", lambda: run(coo.coo_approve_hotfix("22820", False, "no", now=HOTFIX_NOW)))):
            setup()
            with self.subTest(label):
                result = self.ship()
                self.assertEqual((result["ok"], result["status"], result["error"]), (False, "refused", "refused"))
                self.assertIn("needs it to be approved", result["message"])
                self.assertEqual(self.git("branch", "--list", "emergency/*"), "")
        missing = self.ship("99999")
        self.assertIn("no hotfix for incident 99999", missing["message"])
        for bad in ("abc", "", None, "../x"):
            self.assertFalse(self.ship(bad)["ok"], bad)
        self.assertEqual(self.pr.call_count, 0)
        self.assertEqual(self.git("branch", "--list", "emergency/*"), "")
        self.assertTrue(all(r["details"]["outcome"] == "refused" for r in self.db.audits("cto_create_emergency_pr")))
        self.assertEqual(len(self.db.audits("cto_create_emergency_pr")), 7)  # every refusal is audited

    def test_a_patch_edited_after_approval_is_refused(self):
        self.approved()
        patch = hio.patch_path("22820")
        patch.write_text(patch.read_text(encoding="utf-8").replace("hello", "hullo"), encoding="utf-8")
        result = self.ship()
        self.assertFalse(result["ok"])
        self.assertIn("not the patch the COO approved", result["message"])
        self.assertEqual(self.git("branch", "--list", "emergency/*"), "")

    def test_a_killed_cto_cannot_open_a_pull_request(self):
        self.approved()
        with mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value="Memory is unavailable: this agent is switched off (kill switch).")):
            result = self.ship()
        self.assertFalse(result["ok"])
        self.assertEqual(self.git("branch", "--list", "emergency/*"), "")


def hs_missing(report):
    from app.agents import hotfix_support as hs

    return hs.report_has_all_sections(report)


class GitFailureTests(GitCase):
    """A failed push or PR is logged and reported; the local commit is NOT reverted; the CTO can retry."""

    def break_remote(self):
        sh(["remote", "set-url", "origin", str(self.repo.tmp / "does-not-exist.git")], self.repo.repo)

    def test_a_failed_push_is_logged_and_the_local_commit_is_kept(self):
        self.approved()
        self.break_remote()
        result = self.ship()
        self.assertTrue(result["ok"], result)  # the commit part succeeded
        self.assertEqual((result["pushed"], result["pr_url"]), (False, None))
        self.assertTrue(result["push_error"])
        self.assertIn("not attempted", result["pr_error"])
        self.assertEqual(self.git("rev-parse", "emergency/fix-22820"), result["commit_hash"])  # NOT reverted
        self.assertEqual(self.git("log", "-1", "--format=%s", "emergency/fix-22820"), "[EMERGENCY] Incident #22820: Fix the greeting typo.")
        self.assertEqual(self.pr.call_count, 0)
        row = self.db.audits("cto_create_emergency_pr")[0]["details"]
        self.assertEqual((row["outcome"], row["pushed"], row["commit_hash"]), ("partial", False, result["commit_hash"]))
        self.assertTrue(row["push_error"])  # the error is on the audit record
        self.assertEqual(hio.read_status("22820")["status"], "committed")

    def test_a_retry_after_a_failed_push_reuses_the_commit_and_completes(self):
        self.approved()
        good_url = sh(["remote", "get-url", "origin"], self.repo.repo)
        self.break_remote()
        first = self.ship()
        sh(["remote", "set-url", "origin", good_url], self.repo.repo)
        second = self.ship()
        self.assertTrue(second["ok"], second)
        self.assertEqual((second["commit_hash"], second["pushed"], second["pr_url"]), (first["commit_hash"], True, "https://github.com/o/r/pull/7"))
        self.assertEqual(self.git("branch", "--list", "emergency/*").count("emergency/"), 1)  # still ONE branch and ONE commit
        self.assertEqual([r["details"]["outcome"] for r in self.db.audits("cto_create_emergency_pr")], ["partial", "ok"])
        self.assertTrue(self.db.audits("cto_create_emergency_pr")[1]["details"]["commit_reused"])

    def test_a_failed_pr_after_a_good_push_keeps_the_branch_and_the_commit(self):
        self.approved()
        self.pr.side_effect = hg.GitError("GITHUB_PAT is not set on this server, so no pull request was opened")
        result = self.ship()
        self.assertTrue(result["ok"])
        self.assertEqual((result["pushed"], result["pr_url"]), (True, None))
        self.assertIn("GITHUB_PAT is not set", result["pr_error"])
        self.assertEqual(self.git("rev-parse", "emergency/fix-22820"), result["commit_hash"])
        row = self.db.audits("cto_create_emergency_pr")[0]["details"]
        self.assertEqual((row["outcome"], row["pushed"], row["pr_url"]), ("partial", True, None))
        self.assertIn("GITHUB_PAT", row["pr_error"])
        self.assertEqual(hio.read_status("22820")["status"], "committed")

    def test_no_remote_at_all_still_commits_locally_and_says_so(self):
        self.approved()
        sh(["remote", "remove", "origin"], self.repo.repo)
        result = self.ship()
        self.assertTrue(result["ok"])
        self.assertFalse(result["pushed"])
        self.assertIn("no git remote", result["push_error"])
        self.assertTrue(self.git("rev-parse", "emergency/fix-22820"))

    def test_a_patch_that_no_longer_fits_the_code_is_refused_and_leaves_no_branch(self):
        self.approved()
        widget = self.repo.real(TARGET)
        widget.write_bytes(widget.read_bytes().replace(b"helo", b"hola"))
        self.git("commit", "-am", "someone fixed it differently")
        result = self.ship()
        self.assertEqual((result["ok"], result["error"]), (False, "git_failed"))
        self.assertIn("no longer fits", result["message"])
        self.assertEqual(self.git("branch", "--list", "emergency/*"), "")  # nothing left behind to block a retry
        self.assertEqual(self.db.audits("cto_create_emergency_pr")[0]["details"]["outcome"], "error")

    def test_the_second_call_for_the_same_incident_after_a_pr_does_not_open_a_second_one(self):
        self.approved()
        self.assertTrue(self.ship()["pr_url"])
        again = self.ship()
        self.assertFalse(again["ok"])
        self.assertIn("pr_created", again["message"])
        self.assertEqual(self.pr.call_count, 1)

    def test_only_an_emergency_branch_can_be_pushed_and_never_forced(self):
        for branch in ("main", "master", "emergency/fix-abc", "feature/x", "emergency/fix-1; rm", "--force"):
            with self.subTest(branch=branch):
                self.assertFalse(hg.push_branch(branch).ok)
        source = Path(hg.__file__).read_text(encoding="utf-8")
        self.assertNotIn("--force", source.replace('"--force"]', "").replace("worktree\", \"remove\", \"--force\"", ""))  # only the worktree removal is forced, never a push
        self.assertNotIn("push\", \"-f", source)
        self.assertNotIn("merge\"", source)


class RollbackHotfixTests(GitCase):
    def deployed(self):
        """An approved hotfix, its pull request opened, and a person merging it into main (that is the only thing that deploys)."""
        self.approved()
        self.assertTrue(self.ship()["ok"])
        self.merge_fix()
        self.git("push", "origin", "main")

    def test_a_deployed_hotfix_is_reverted_on_a_new_branch_and_the_push_is_attempted(self):
        self.deployed()
        merged = self.git("rev-parse", "HEAD")
        result = self.rollback()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["incident_id"], result["status"], result["branch"], result["pushed"]), ("22820", "rolled_back", "emergency/rollback-22820", True))
        self.assertRegex(result["revert_commit_hash"], r"^[0-9a-f]{40}$")
        self.assertEqual(self.git("rev-parse", "emergency/rollback-22820"), result["revert_commit_hash"])
        self.assertIn('-    return "hello " + name', self.git("show", "emergency/rollback-22820", "--", TARGET))  # the fix is undone on the branch
        self.assertIn("rollback-22820", sh(["ls-remote", "--heads", str(self.remote)], self.repo.tmp))  # the push happened
        self.assertEqual(self.git("rev-parse", "HEAD"), merged)  # main itself was not touched: the revert is a proposal a person merges
        self.assertEqual(hio.read_status("22820")["status"], "rolled_back")

    def test_two_audit_rows_are_written_request_first_then_the_confirmation(self):
        self.deployed()
        result = self.rollback()
        first, second = self.db.audits("cto_rollback_hotfix"), self.db.audits("cto_rollback_hotfix_confirmed")
        self.assertEqual((len(first), len(second)), (1, 1))
        self.assertLess(first[0]["id"], second[0]["id"])
        self.assertEqual((first[0]["actorId"], first[0]["details"]["outcome"]), ("ai_cto", "requested"))
        self.assertEqual((second[0]["details"]["outcome"], second[0]["details"]["revert_commit_hash"], second[0]["details"]["request_audit_id"], second[0]["details"]["intentional"]),
                         ("confirmed", result["revert_commit_hash"], first[0]["id"], True))
        self.assertEqual((result["audit_id"], result["confirmation_audit_id"]), (first[0]["id"], second[0]["id"]))

    def test_a_hotfix_that_was_never_merged_is_not_deployed_and_is_refused(self):
        self.approved()
        self.assertTrue(self.ship()["ok"])  # a commit and a pull request exist, but nobody merged it
        result = self.rollback()
        self.assertEqual((result["ok"], result["status"]), (False, "refused"))
        self.assertIn("not deployed", result["message"])
        self.assertEqual(self.git("branch", "--list", "emergency/rollback-*"), "")
        self.assertEqual(self.db.audits("cto_rollback_hotfix_confirmed"), [])
        self.assertEqual(self.db.audits("cto_rollback_hotfix")[0]["details"]["outcome"], "refused")

    def test_pending_rejected_missing_and_unknown_hotfixes_are_refused(self):
        self.assertTrue(self.propose()["ok"])
        self.assertIn("is pending_review", self.rollback()["message"])
        run(coo.coo_approve_hotfix("22820", False, "no", now=HOTFIX_NOW))
        self.assertFalse(self.rollback()["ok"])
        self.assertIn("no hotfix for incident 99999", self.rollback("99999")["message"])
        for bad in ("abc", "", None):
            self.assertFalse(self.rollback(bad)["ok"], bad)
        self.assertEqual(self.db.audits("cto_rollback_hotfix_confirmed"), [])
        self.assertEqual(self.git("branch", "--list", "emergency/rollback-*"), "")

    def test_a_commit_that_is_not_in_the_git_log_is_refused(self):
        self.deployed()
        hio.write_status("22820", {**hio.read_status("22820"), "commit_hash": "0" * 40})
        result = self.rollback()
        self.assertFalse(result["ok"])
        self.assertIn("not in this repository's git log", result["message"])

    def test_no_request_row_no_rollback(self):
        self.deployed()
        self.db.fail_insert = True
        result = self.rollback()
        self.assertEqual((result["ok"], result["error"]), (False, "audit_unavailable"))
        self.assertEqual(self.git("branch", "--list", "emergency/rollback-*"), "")
        self.assertEqual(hio.read_status("22820")["status"], "pr_created")

    def test_no_confirmation_row_means_the_revert_is_discarded_and_nothing_is_pushed(self):
        self.deployed()
        real_audit, calls = et._audit, []

        async def flaky(details, target_id, action=et.AUDIT_ACTION, target_type=et.AUDIT_TARGET, actor=et.AUDIT_ACTOR):
            calls.append(action)
            return None if action == "cto_rollback_hotfix_confirmed" else await real_audit(details, target_id, action, target_type, actor)

        with mock.patch.object(et, "_audit", flaky):
            result = self.rollback()
        self.assertEqual((result["ok"], result["error"]), (False, "audit_unavailable"))
        self.assertEqual(calls, ["cto_rollback_hotfix", "cto_rollback_hotfix_confirmed"])
        self.assertEqual(self.git("branch", "--list", "emergency/rollback-*"), "")
        self.assertNotIn("rollback", sh(["ls-remote", "--heads", str(self.remote)], self.repo.tmp))
        self.assertEqual(hio.read_status("22820")["status"], "pr_created")

    def test_a_failed_push_of_the_revert_is_reported_and_the_local_revert_is_kept(self):
        self.deployed()
        sh(["remote", "set-url", "origin", str(self.repo.tmp / "gone.git")], self.repo.repo)
        result = self.rollback()
        self.assertTrue(result["ok"])
        self.assertFalse(result["pushed"])
        self.assertTrue(result["push_error"])
        self.assertEqual(self.git("rev-parse", "emergency/rollback-22820"), result["revert_commit_hash"])
        self.assertEqual(len(self.db.audits("cto_rollback_hotfix_confirmed")), 1)

    def test_a_conflicting_revert_is_refused_cleanly(self):
        self.deployed()
        widget = self.repo.real(TARGET)
        widget.write_bytes(widget.read_bytes().replace(b"hello", b"howdy"))
        self.git("commit", "-am", "later change on the same line")
        self.git("push", "origin", "main")  # the revert is made from what is deployed (origin/main), so the later change has to be there
        result = self.rollback()
        self.assertEqual((result["ok"], result["error"]), (False, "git_failed"))
        self.assertIn("revert failed", result["message"])
        self.assertEqual(self.git("branch", "--list", "emergency/rollback-*"), "")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=no"), "")  # the repository is clean
        self.assertEqual(self.db.audits("cto_rollback_hotfix_confirmed"), [])

    def test_a_second_rollback_for_the_same_incident_is_refused(self):
        self.deployed()
        self.assertTrue(self.rollback()["ok"])
        again = self.rollback()
        self.assertFalse(again["ok"])
        self.assertIn("rolled_back", again["message"])


class StepThreeInTheCtoLoopTests(GitCase):
    """The CTO's tool loop with a scripted model: both new tools are offered, routed, limited, audited, and refused until the COO has approved."""

    def call(self, name, tool_id="tu_g", **args):
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=tool_id, name=name, input=args)], stop_reason="tool_use")

    def ask(self, replies):
        client = ScriptedClient([*replies, text_reply(answer({}))])
        with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            run(cto_agent.get_cto_result("The COO answers look stuck: ship the fix", use_rag=False, audit=False))
        return client

    def results(self, client):
        out = []
        for call in client.calls[1:]:
            last = call["messages"][-1]["content"]
            if isinstance(last, list):
                out += [(b["is_error"], json.loads(b["content"])) for b in last if isinstance(b, dict) and str(b.get("tool_use_id", "")).startswith("tu_g")]
        return out

    def test_the_tool_specs_are_documented_and_only_take_an_incident_id(self):
        self.assertEqual([et.PR_SPEC["name"], et.ROLLBACK_SPEC["name"]], ["create_emergency_pr", "rollback_hotfix"])
        for spec in (et.PR_SPEC, et.ROLLBACK_SPEC):
            self.assertEqual(spec["input_schema"]["required"], ["incident_id"])
            self.assertEqual(list(spec["input_schema"]["properties"]), ["incident_id"])
        self.assertIn("HIGH RISK", et.ROLLBACK_SPEC["description"])

    def test_the_cto_cannot_get_a_pr_for_an_unapproved_hotfix_through_the_loop(self):
        self.assertTrue(self.propose()["ok"])
        (is_error, result), = self.results(self.ask([self.call("create_emergency_pr", incident_id="22820")]))
        self.assertTrue(is_error)
        self.assertEqual(result["status"], "refused")
        self.assertEqual(self.git("branch", "--list", "emergency/*"), "")
        self.assertEqual(self.pr.call_count, 0)

    def test_an_approved_hotfix_goes_through_the_loop_and_a_second_call_is_limited(self):
        self.approved()
        two = SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=f"tu_g{n}", name="create_emergency_pr", input={"incident_id": "22820"}) for n in range(2)], stop_reason="tool_use")
        results = [r for _, r in self.results(self.ask([two]))]
        self.assertEqual([r.get("ok") for r in results], [True, False])
        self.assertEqual(results[1]["error"], "limit_reached")
        self.assertEqual([r["details"]["outcome"] for r in self.db.audits("cto_create_emergency_pr")], ["ok", "refused"])  # the limited call is audited too

    def test_a_call_with_no_arguments_is_answered_not_crashed(self):
        client = self.ask([self.call("create_emergency_pr"), self.call("rollback_hotfix", tool_id="tu_g2")])
        self.assertTrue(all(is_error for is_error, _ in self.results(client)))

    def test_routine_edits_do_not_get_the_new_tools_and_the_approval_is_never_an_orchestrated_side_effect(self):
        from app.orchestration import chief_of_staff as cos

        for name in ("create_emergency_pr", "rollback_hotfix"):
            self.assertIn(name, cos._DISABLED_FOR_ROUTINE)
        self.assertIn("coo_approve_hotfix", cos.WITHHELD_IN_ORCHESTRATED_RUNS)

if __name__ == "__main__":
    unittest.main()
