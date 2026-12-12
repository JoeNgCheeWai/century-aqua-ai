"""
IMMUNE SYSTEM OVERSIGHT: the COO's review_immune_flags and recommend_immune_tuning tools (app/agents/coo_tools.py), the reader behind them (app/governance/immune_review.py) and
GET /api/admin/immune-stats (app/api/admin/immune.py).

    cd backend; python -m unittest tests.test_immune_oversight

Two layers, and what each can and cannot prove:
  * UNIT (always runs; no database, no model): the filter rules, the severity ordering, the tools' text, gating, limits and failure handling, and the endpoint's auth and error handling. The reader is
    replaced by canned data here, so these do NOT prove the SQL.
  * REAL SQL (the last class): SEEDED rows are written to the LOCAL prisma dev database, read back through the real queries, the real COO tool and the real endpoint, and removed. It skips when no local
    database is reachable and never touches Neon. The local table may already hold other immune rows, so every assertion is a before/after DELTA or is limited to the seeded rows (tagged in details).
Proven: the filters (days, guardrail, agent, min severity) select the right rows; counts by guardrail, severity and agent are exact; recent items are newest first and never carry the question;
recommend_immune_tuning writes ONE pending row and changes nothing; both tools are the COO's alone, bounded per answer, withheld from orchestrated runs, never raise and never claim a write that did
not happen; the endpoint is key-gated and a database problem is a 503, never an all-zero body.
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import coo_tools, exec_tools  # noqa: E402
from app.api.admin import immune as immune_api  # noqa: E402
from app.governance import db, immune_guardrails, immune_review  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.prompts import coo_prompt, exec_tools_prompt  # noqa: E402

TAG = "immuneoversighttest"  # in every seeded row's details and targetId, so cleanup and assertions are exact
NOW = datetime.now(timezone.utc).replace(tzinfo=None)
LONG_REASON = "a CAO answer should show a cited source or document, and this shows none"


def run(coro):
    return asyncio.run(coro)


def seed_rows():
    """(guardrail, agent, days_ago, reason, extra): 8 triggers (one outside a 7-day window) the real SQL class writes. The 9th row below is another action and must never be counted."""
    return [("prompt_injection", None, 0, "rule:ignore_instructions", {}), ("prompt_injection", None, 2, "rule:reveal_prompt", {}), ("prompt_injection", None, 20, "model_flagged", {}),
            ("agent_output", "cao", 0, LONG_REASON, {"checked_by": "rules"}), ("agent_output", "cao", 1, LONG_REASON, {"checked_by": "rules"}),
            ("agent_output", "cmo", 3, "off-topic for the role: writes a poem", {"checked_by": "model"}), ("cost_anomaly", None, 4, "specialist spend 400000 tokens passed 3x the expected 120000", {"tier": "enterprise"}),
            ("agent_output", "coo", 5, "the output is empty or too short to be an answer", {"checked_by": "rules"})]


def canned(total=3, by_guardrail=None, recent=None, filters=None, by_agent=None):
    """What immune_review.summarize returns, for the unit tests that replace the reader."""
    by_guardrail = {"agent_output": 2, "prompt_injection": 1} if by_guardrail is None else by_guardrail
    return {"window_days": 7, "filters": filters or {"guardrail_type": None, "agent_role": None, "min_severity": None}, "total": total, "by_guardrail": by_guardrail, "by_agent": {"cao": 2} if by_agent is None else by_agent,
            "recent": recent if recent is not None else [{"id": "5", "timestamp": "2026-12-12T09:00:00Z", "guardrail": "agent_output", "outcome": "flagged", "severity": "low", "agent": "cao", "checked_by": "rules",
                                                         "tier": None, "reason": LONG_REASON, "query_chars": 9, "query_hash": "abcdef0123456789"}],
            "by_severity": {"high": 1, "medium": 0, "low": 2}, "severity_note": immune_review.SEVERITY_NOTE, "agent_note": "x"}


class TheFiltersAndSeverityTests(unittest.TestCase):
    def test_defaults_clamps_and_normalisation(self):
        self.assertEqual(immune_review.check_filters(), (7, None, None, None))
        self.assertEqual(immune_review.check_filters(days=0)[0], 1)
        self.assertEqual(immune_review.check_filters(days=10**6)[0], immune_review.MAX_DAYS)
        for odd in ("7", 7.5, True, [3], None):
            self.assertEqual(immune_review.check_filters(days=odd)[0], 7, repr(odd))
        self.assertEqual(immune_review.check_filters(30, " Agent_Output ", "CAO", "HIGH"), (30, "agent_output", "cao", "high"))
        self.assertEqual(immune_review.check_filters(guardrail="", agent="  ", severity=None), (7, None, None, None))

    def test_a_bad_filter_is_refused_with_a_plain_message(self):
        for kwargs in ({"guardrail": "nonsense"}, {"agent": "a b"}, {"agent": "cao;drop"}, {"agent": "x" * 40}, {"severity": "extreme"}):
            with self.assertRaises(immune_review.FilterError, msg=kwargs):
                immune_review.check_filters(**kwargs)

    def test_severity_is_assigned_by_code_from_the_guardrail_and_says_so(self):
        self.assertEqual(immune_review.SEVERITY_OF, {"agent_output": "low", "cost_anomaly": "medium", "prompt_injection": "high"})
        self.assertEqual(set(immune_review.SEVERITY_OF), set(immune_review.GUARDRAILS))
        self.assertIn("not a measurement", immune_review.SEVERITY_NOTE)

    def test_min_severity_selects_the_guardrails_at_or_above_it(self):
        self.assertEqual(immune_review.kinds_for(None, None), ["prompt_injection", "agent_output", "cost_anomaly"])
        self.assertEqual(immune_review.kinds_for(None, "low"), ["prompt_injection", "agent_output", "cost_anomaly"])
        self.assertEqual(immune_review.kinds_for(None, "medium"), ["prompt_injection", "cost_anomaly"])
        self.assertEqual(immune_review.kinds_for(None, "high"), ["prompt_injection"])
        self.assertEqual(immune_review.kinds_for("agent_output", "medium"), [])  # a named guardrail below the floor: nothing can match
        self.assertEqual(immune_review.kinds_for("cost_anomaly", "medium"), ["cost_anomaly"])

    def test_the_where_clause_is_parameterised_and_adds_only_what_was_asked(self):
        where, params = immune_review._where(immune_review.TRIGGER_ACTION, 7)
        self.assertEqual((where.count("%s"), len(params), params[0]), (2, 2, "immune_system_triggered"))
        where, params = immune_review._where(immune_review.TRIGGER_ACTION, 7, "agent_output", "cao", None)
        self.assertEqual((where.count("%s"), len(params)), (4, 4))
        self.assertIn("cao", params)
        where, _ = immune_review._where(immune_review.TRIGGER_ACTION, 7, "agent_output", None, "high")
        self.assertIn("FALSE", where)
        hostile = "x' OR '1'='1"
        self.assertNotIn(hostile, immune_review._where(immune_review.TRIGGER_ACTION, 7, None, hostile, None)[0])  # a value is a parameter, never text in the SQL

    def test_the_recommendation_query_ignores_the_trigger_filters(self):
        where, params = immune_review._where(immune_review.RECOMMEND_ACTION, 30, "agent_output", "cao", "high")
        self.assertEqual((where.count("%s"), params[0]), (2, "immune_tuning_recommended"))

    def test_an_item_never_carries_the_question_and_tolerates_odd_rows(self):
        details = {"guardrail": "agent_output", "outcome": "flagged", "agent": "cao", "reason": "x " * 400, "query_chars": 9, "query_hash": "h", "query": "SECRET q"}
        item = immune_review.present({"id": 5, "timestamp": NOW, "details": details})
        self.assertNotIn("SECRET", json.dumps(item))
        self.assertEqual((item["severity"], item["agent"], len(item["reason"]) <= immune_review.MAX_REASON_CHARS), ("low", "cao", True))
        for odd_details in ("not json", None, json.dumps({"guardrail": "cost_anomaly"}), json.dumps([1])):
            self.assertEqual(immune_review.present({"id": 1, "timestamp": None, "details": odd_details})["id"], "1")


class ReviewImmuneFlagsToolTests(unittest.TestCase):
    def call(self, summary=None, configured=True, **args):
        reader = mock.AsyncMock(return_value=summary or canned())
        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(immune_review, "summarize", reader):
            return run(coo_tools.review_immune_flags(**args)), reader

    def test_it_returns_counts_by_guardrail_severity_and_agent_and_the_newest_items(self):
        (text, ok, target, rows), _ = self.call()
        self.assertEqual((ok, target, rows), (True, "immune_flags", 3))
        for fragment in ("3 event(s)", "By guardrail: agent_output 2, prompt_injection 1", "By severity: high 1, low 2", "By agent (output flags only): cao 2", "[5]", "agent_output (low) flagged | cao via rules", LONG_REASON):
            self.assertIn(fragment, text)
        self.assertIn("not a measurement", text)
        self.assertNotIn("abcdef0123456789", text)  # the question's hash is not shown to the model either

    def test_the_arguments_are_passed_to_the_reader_under_the_tools_names(self):
        _, reader = self.call(days_back=30, guardrail_type="cost_anomaly", agent_role="cao", min_severity="medium")
        reader.assert_awaited_once_with(30, "cost_anomaly", "cao", "medium")

    def test_nothing_matched_says_that_it_does_not_prove_the_guardrails_work(self):
        (text, ok, _, rows), _ = self.call(summary=canned(total=0, by_guardrail={}, recent=[], by_agent={}))
        self.assertEqual((ok, rows), (True, 0))
        self.assertIn("not that the guardrails are working", text)

    def test_a_bad_filter_is_an_error_the_model_can_fix(self):
        with mock.patch.object(db, "is_configured", return_value=True):  # the REAL reader: it validates before it touches the database
            for args in ({"guardrail_type": "nonsense"}, {"min_severity": "extreme"}, {"agent_role": "a;b"}):
                text, ok, _, _ = run(coo_tools.review_immune_flags(**args))
                self.assertFalse(ok, args)
                self.assertTrue(text.startswith("ERROR:"), text)

    def test_no_database_is_said_plainly_and_never_as_zero_flags(self):
        (text, ok, _, rows), _ = self.call(configured=False)
        self.assertEqual((ok, rows), (False, None))
        self.assertIn("Do not say there were none", text)

    def test_a_read_failure_is_an_error_that_leaks_nothing(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(immune_review, "summarize", side_effect=RuntimeError("SECRET dsn")), \
                self.assertLogs("app.agents.coo_tools", level="ERROR") as logs:
            text, ok, _, _ = run(coo_tools.review_immune_flags())
        self.assertFalse(ok)
        self.assertNotIn("SECRET", text + "\n".join(logs.output))
        self.assertIn("Do not say there were none", text)


class RecommendImmuneTuningToolTests(unittest.TestCase):
    GOOD = "The CAO citation rule flagged 2 answers that were only footers. Recommend skipping footer-only outputs. I could not confirm any other false positive."

    def call(self, analysis=GOOD, configured=True, writer=None):
        writes = []

        def fake(details):
            writes.append(details)
            return "77"

        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(coo_tools, "_tuning_sync", writer or fake):
            return run(coo_tools.recommend_immune_tuning(analysis)), writes

    def test_it_logs_one_pending_row_and_says_nothing_was_changed(self):
        (text, ok, target, rows), writes = self.call()
        self.assertEqual((ok, target, rows, len(writes)), (True, "immune_tuning", 1, 1))
        self.assertEqual(writes[0], {"analysis": self.GOOD, "status": "pending_ceo_approval", "recommended_by": "coo", "changes_applied": False})
        for fragment in ("#77", "immune_tuning_recommended", "pending_ceo_approval", "Nothing was changed", "never that it was applied"):
            self.assertIn(fragment, text)

    def test_the_row_uses_the_agreed_action_actor_and_status(self):
        self.assertEqual((immune_review.RECOMMEND_ACTION, coo_tools.TUNING_ACTOR, coo_tools.TUNING_STATUS), ("immune_tuning_recommended", "ai_coo", "pending_ceo_approval"))

    def test_it_is_cleaned_secrets_masked_and_spaces_collapsed(self):
        (_, ok, _, _), writes = self.call("The  cost   threshold looks low; sk-ant-api03-" + "A" * 40 + " was seen in a log, so recommend raising it and re-checking after a week of traffic.")
        self.assertTrue(ok)
        self.assertNotIn("sk-ant", writes[0]["analysis"])
        self.assertNotIn("  ", writes[0]["analysis"])

    def test_too_short_too_long_or_not_text_is_refused_and_nothing_is_written(self):
        for bad in ("", "   ", "ok", "x" * (coo_tools.MIN_TUNING_CHARS - 1), "y" * (coo_tools.MAX_TUNING_CHARS + 1), None, 5, ["a"], {"a": 1}):
            (text, ok, _, _), writes = self.call(bad)
            self.assertFalse(ok, repr(bad)[:30])
            self.assertEqual(writes, [])
            self.assertIn("Nothing was recorded", text)

    def test_with_no_database_it_says_it_was_not_recorded(self):
        (text, ok, _, _), writes = self.call(configured=False)
        self.assertEqual((ok, writes), (False, []))
        self.assertIn("Do not say it was recorded", text)

    def test_a_failing_write_is_not_reported_as_recorded_and_leaks_nothing(self):
        def boom(details):
            raise RuntimeError("SECRET db outage")

        with self.assertLogs("app.agents.coo_tools", level="ERROR") as logs:
            (text, ok, _, _), _ = self.call(writer=boom)
        self.assertEqual((ok, "Do not say it was recorded" in text), (False, True))
        self.assertNotIn("SECRET", text + "\n".join(logs.output))

    def test_a_slow_write_is_given_up_on(self):
        import time

        with mock.patch.object(coo_tools, "TUNING_TIMEOUT_SECONDS", 0.05), self.assertLogs("app.agents.coo_tools", level="ERROR"):
            (_, ok, _, _), _ = self.call(writer=lambda details: time.sleep(1))
        self.assertFalse(ok)

    def test_it_changes_no_rule_threshold_or_switch(self):
        def state():
            return (immune_guardrails.COST_MULTIPLIER, dict(immune_guardrails.EXPECTED_TOKENS), immune_guardrails.MIN_OUTPUT_CHARS, dict(immune_guardrails._STRONG), os.environ.get(immune_guardrails.ENABLE_ENV))

        before = state()
        self.call()
        self.assertEqual(before, state())


class TheToolsAreTheCoosAloneAndBoundedTests(unittest.TestCase):
    NAMES = (coo_tools.IMMUNE_REVIEW_TOOL, coo_tools.IMMUNE_TUNING_TOOL)

    def test_the_tool_names_are_the_ones_asked_for(self):
        self.assertEqual(self.NAMES, ("review_immune_flags", "recommend_immune_tuning"))
        self.assertTrue(all(n in coo_tools.TOOL_NAMES for n in self.NAMES))
        self.assertEqual({s["name"] for s in coo_tools.SPECS}, set(coo_tools.TOOL_NAMES))

    def test_they_are_in_the_coos_list_and_in_nobody_elses(self):
        for name in self.NAMES:
            self.assertIn(name, exec_tools.tool_names("coo"))
            for role in ("cao", "cmo", "cto", "cso", "ceo", "dr_aqua", ""):
                self.assertNotIn(name, exec_tools.tool_names(role), role)
                self.assertFalse(run(coo_tools.handle(role, name, {}, exec_tools.ExecOutcome(role or "x")))[1], (role, name))

    def test_the_input_schemas_match_the_requested_parameters(self):
        review = next(s for s in coo_tools.SPECS if s["name"] == "review_immune_flags")["input_schema"]
        self.assertEqual(set(review["properties"]), {"days_back", "guardrail_type", "agent_role", "min_severity"})
        self.assertEqual(review["required"], [])
        self.assertEqual(review["properties"]["guardrail_type"]["enum"], ["prompt_injection", "agent_output", "cost_anomaly"])
        tuning = next(s for s in coo_tools.SPECS if s["name"] == "recommend_immune_tuning")["input_schema"]
        self.assertEqual((set(tuning["properties"]), tuning["required"]), ({"analysis"}, ["analysis"]))

    def test_the_tools_are_withheld_from_orchestrated_runs_so_they_never_touch_a_live_query(self):
        for name in self.NAMES:
            self.assertIn(name, cos.WITHHELD_IN_ORCHESTRATED_RUNS)
        for query_type in cos.QUERY_TYPES:
            c = cos.generate_execution_constraints(query_type, ["coo"])
            for name in self.NAMES:
                self.assertNotIn(name, c["allowed_tools"], (query_type, name))
                self.assertIn(name, c["disabled_tools"], (query_type, name))

    def test_the_registry_and_exec_tools_agree_on_the_coos_tools(self):
        from app.orchestration import agent_registry as reg

        self.assertEqual(list(reg.get_agent("coo").tools), exec_tools.tool_names("coo"))

    def test_the_review_is_bounded_by_the_audit_read_allowance_and_the_tuning_is_once_per_answer(self):
        outcome = exec_tools.ExecOutcome("coo")
        with mock.patch.object(coo_tools, "review_immune_flags", mock.AsyncMock(return_value=("t", True, "immune_flags", 0))):
            results = [run(coo_tools.handle("coo", "review_immune_flags", {}, outcome))[1] for _ in range(coo_tools.MAX_AUDIT_QUERIES_PER_TURN + 2)]
        self.assertEqual(results, [True] * coo_tools.MAX_AUDIT_QUERIES_PER_TURN + [False, False])
        outcome = exec_tools.ExecOutcome("coo")
        with mock.patch.object(coo_tools, "recommend_immune_tuning", mock.AsyncMock(return_value=("t", True, "immune_tuning", 1))) as write:
            first = run(coo_tools.handle("coo", "recommend_immune_tuning", {"analysis": "x" * 50}, outcome))
            second = run(coo_tools.handle("coo", "recommend_immune_tuning", {"analysis": "x" * 50}, outcome))
        self.assertEqual((first[1], second[1], write.await_count), (True, False, 1))

    def test_the_handler_passes_the_models_arguments_through_and_never_raises(self):
        reader = mock.AsyncMock(return_value=("t", True, "immune_flags", 0))
        with mock.patch.object(coo_tools, "review_immune_flags", reader):
            run(coo_tools.handle("coo", "review_immune_flags", {"days_back": 3, "guardrail_type": "agent_output", "agent_role": "cao", "min_severity": "low"}, exec_tools.ExecOutcome("coo")))
        reader.assert_awaited_once_with(3, "agent_output", "cao", "low")
        with mock.patch.object(coo_tools, "review_immune_flags", side_effect=RuntimeError("SECRET")), self.assertLogs("app.agents.coo_tools", level="ERROR"):
            text, ok, _, _ = run(coo_tools.handle("coo", "review_immune_flags", {}, exec_tools.ExecOutcome("coo")))
        self.assertFalse(ok)
        self.assertNotIn("SECRET", text)


class TheToolLoopAndPromptTests(unittest.TestCase):
    def test_through_the_real_tool_loop_the_coo_can_call_both_and_the_review_is_logged_like_a_read(self):
        class Client:
            def __init__(self):
                self.messages = type("M", (), {"create": self.create})()
                self.replies = [self.tool_use("review_immune_flags", {"days_back": 3}), self.tool_use("recommend_immune_tuning", {"analysis": "x" * 60}), self.text()]
                self.offered = []

            @staticmethod
            def tool_use(name, args):
                block = type("B", (), {"type": "tool_use", "id": "t_" + name, "name": name, "input": args})()
                return type("R", (), {"content": [block], "stop_reason": "tool_use", "usage": None})()

            @staticmethod
            def text():
                return type("R", (), {"content": [type("T", (), {"type": "text", "text": "done"})()], "stop_reason": "end_turn", "usage": None})()

            async def create(self, **kwargs):
                self.offered.append([t["name"] for t in kwargs.get("tools", [])])
                return self.replies.pop(0)

        client = Client()
        reader, writer = mock.AsyncMock(return_value=("summary", True, "immune_flags", 3)), mock.AsyncMock(return_value=("recorded", True, "immune_tuning", 1))
        with mock.patch.object(coo_tools, "review_immune_flags", reader), mock.patch.object(coo_tools, "recommend_immune_tuning", writer), mock.patch("builtins.print"):
            _, outcome = run(exec_tools.tool_loop(client, "coo", model="m", max_tokens=10, system="s", messages=[{"role": "user", "content": "q"}]))
        self.assertEqual((reader.await_count, writer.await_count, outcome.immune_tunings), (1, 1, 1))
        self.assertIn("review_immune_flags", client.offered[0])
        self.assertIn("recommend_immune_tuning", client.offered[0])

    def test_the_requested_wording_is_in_the_coos_system_prompt(self):
        for sentence in ("You oversee the immune system. Use review_immune_flags to check for patterns in security/quality flags.",
                         "When you identify tuning opportunities, use recommend_immune_tuning to log your recommendations for CEO approval.",
                         "Focus on: false positive patterns, guardrail effectiveness, cost anomaly thresholds."):
            self.assertIn(sentence, coo_prompt.COO_SYSTEM_PROMPT)

    def test_it_says_the_tuning_changes_nothing_and_an_empty_result_proves_nothing(self):
        self.assertIn("changes no rule, threshold or switch", coo_prompt.COO_SYSTEM_PROMPT)
        self.assertIn("An empty result means nothing was logged, not that the guardrails work", coo_prompt.COO_SYSTEM_PROMPT)

    def test_only_the_coos_prompts_name_the_tools(self):
        for name in (coo_tools.IMMUNE_REVIEW_TOOL, coo_tools.IMMUNE_TUNING_TOOL):
            self.assertIn(name, exec_tools_prompt.COO_TOOLS_PROMPT)
            for text in (exec_tools_prompt.CAO_TOOLS_PROMPT, exec_tools_prompt.CMO_TOOLS_PROMPT):
                self.assertNotIn(name, text)

    def test_the_prompt_stays_inside_the_existing_budget_and_clear_of_refused_wording(self):
        from app.agents.plan_checks import REFUSED_WORDING

        both = coo_prompt.COO_SYSTEM_PROMPT + exec_tools_prompt.COO_TOOLS_PROMPT
        self.assertLess(len(both) // 4, 16_500)
        for wording in REFUSED_WORDING:
            self.assertNotIn(wording, both.lower(), wording)


KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
URL = "/api/admin/immune-stats"


class TheAdminEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY}), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, params="", summary=None, recs=None):
        recs = recs or {"window_days": 7, "total": 1, "recent": [{"id": "9", "timestamp": "2026-12-12T09:00:00Z", "status": "pending_ceo_approval", "analysis": "Raise the threshold."}]}
        with mock.patch.object(immune_review, "summarize", mock.AsyncMock(return_value=summary or canned())) as summarize, mock.patch.object(immune_review, "recommendations", mock.AsyncMock(return_value=recs)):
            return self.client.get(URL + params, headers=HEADERS), summarize

    def test_a_missing_or_wrong_key_is_401_and_no_other_agents_key_opens_it(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}, {"X-Internal-CAO-Key": "cao"}, {"X-Internal-COO-Key": "coo"}):
            self.assertEqual(self.client.get(URL, headers=headers).status_code, 401, headers)

    def test_with_no_key_configured_it_answers_503_and_the_key_is_checked_before_anything_else(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)
        with mock.patch.object(immune_review, "summarize") as reader:
            self.assertEqual(self.client.get(URL + "?guardrail=nonsense").status_code, 401)  # a bad filter does not reveal anything to an unauthenticated caller
        reader.assert_not_called()

    def test_it_returns_total_breakdowns_recent_items_and_the_coos_recommendations(self):
        response, _ = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["total"], body["by_guardrail"], body["by_agent"], body["by_severity"]), (3, {"agent_output": 2, "prompt_injection": 1}, {"cao": 2}, {"high": 1, "medium": 0, "low": 2}))
        self.assertEqual((body["recent"][0]["id"], body["recent"][0]["guardrail"], body["recent"][0]["agent"]), ("5", "agent_output", "cao"))
        self.assertEqual((body["recommendations"]["total"], body["recommendations"]["recent"][0]["status"]), (1, "pending_ceo_approval"))
        self.assertEqual((body["window_days"], body["severity_note"]), (7, immune_review.SEVERITY_NOTE))
        self.assertIn("agent_note", body)

    def test_the_filters_are_passed_to_the_reader(self):
        _, summarize = self.get("?days=30&guardrail=agent_output&agent=cao&min_severity=low")
        summarize.assert_awaited_once_with(30, "agent_output", "cao", "low")

    def test_bad_parameters_are_422_before_the_database_is_touched(self):
        for params in ("?guardrail=nonsense", "?min_severity=extreme", "?agent=a%20b", "?agent=%3Bdrop", "?days=0", "?days=366", "?days=abc"):
            response, summarize = self.get(params)
            self.assertEqual(response.status_code, 422, params)
            summarize.assert_not_awaited()

    def test_a_database_problem_is_a_503_never_an_all_zero_body(self):
        with mock.patch.object(immune_review, "summarize", side_effect=RuntimeError("SECRET dsn")):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.text)
        self.assertNotIn("total", response.json())
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)

    def test_the_question_is_not_in_the_response(self):
        self.assertNotIn("SECRET", json.dumps(self.get()[0].json()))

    def test_it_is_read_only_and_the_module_issues_no_write_statement(self):
        import inspect

        for module in (immune_review, immune_api):
            source = inspect.getsource(module).upper()
            for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "ALTER ", "TRUNCATE "):
                self.assertNotIn(word, source.split('"""', 2)[-1], (module.__name__, word))


# ---------------------------------------------------------------------------------------------- the REAL SQL (LOCAL database only)
def _local_url():
    from dotenv import dotenv_values

    url = os.getenv("GOVERNANCE_DATABASE_URL") or dotenv_values(BACKEND_DIR / ".env").get("GOVERNANCE_DATABASE_URL") or ""
    try:
        host = db.parse_url(url)["host"] if url else ""
    except db.GovernanceDBError:
        return None
    return url if host in db.LOCAL_HOSTS else None


LOCAL_URL = _local_url()


def _db_ready():
    if not LOCAL_URL:
        return False
    with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
        try:
            with db.transaction() as conn:
                conn.cursor().execute('SELECT "id","actorId","action","targetType","targetId","details","timestamp" FROM "AdminAuditLog" LIMIT 1')
            return True
        except Exception:
            return False


DB_READY = _db_ready()


@unittest.skipUnless(DB_READY, "needs the LOCAL prisma dev database (cd frontend; npx prisma dev start caip-local) with the AdminAuditLog table. It never runs against Neon.")
class RealSqlTests(unittest.TestCase):
    """The local table may already hold other immune rows (live runs), so every number below is a before/after DELTA, or is limited to the role cmo that only the seeded rows use."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL, "INTERNAL_ADMIN_KEY": KEY})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.cleanup)
        self.cleanup()
        self.client = TestClient(app)

    @staticmethod
    def cleanup():
        with db.transaction() as conn:
            conn.cursor().execute('DELETE FROM "AdminAuditLog" WHERE "targetId" = %s OR "details"::text LIKE %s', (TAG, f"%{TAG}%"))

    @staticmethod
    def insert(action, guardrail, agent, days_ago, reason, extra):
        details = {"guardrail": guardrail, "outcome": "flagged", "reason": reason, "query_chars": 12, "query_hash": "0123456789abcdef", "tag": TAG, **({"agent": agent} if agent else {}), **extra}
        with db.transaction() as conn:
            conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s)',
                                  ("immune_system", action, "ImmuneEvent", TAG, db.json_param(details), NOW - timedelta(days=days_ago, minutes=1)))

    def seed(self):
        for guardrail, agent, days_ago, reason, extra in seed_rows():
            self.insert(immune_review.TRIGGER_ACTION, guardrail, agent, days_ago, reason, extra)
        self.insert("some_other_action", "prompt_injection", None, 0, "must never be counted", {})  # another action: never counted

    @staticmethod
    def read(**filters):
        return run(immune_review.summarize(**filters))

    def test_the_counts_filters_and_window_are_exact_over_seeded_rows(self):
        before, before_cmo = self.read(days=7), self.read(days=7, agent="cmo")
        self.seed()
        after = self.read(days=7)
        self.assertEqual(after["total"] - before["total"], 7)  # 8 seeded triggers, one of them 20 days old; the other action is not counted
        delta = {k: after["by_guardrail"].get(k, 0) - before["by_guardrail"].get(k, 0) for k in immune_review.GUARDRAILS}
        self.assertEqual(delta, {"prompt_injection": 2, "agent_output": 4, "cost_anomaly": 1})
        self.assertEqual({k: after["by_agent"].get(k, 0) - before["by_agent"].get(k, 0) for k in ("cao", "cmo", "coo")}, {"cao": 2, "cmo": 1, "coo": 1})
        self.assertEqual(after["by_severity"]["high"] - before["by_severity"]["high"], 2)
        wide_before = {k: v for k, v in self.read(days=30)["by_guardrail"].items()}
        self.assertEqual(wide_before.get("prompt_injection", 0) - after["by_guardrail"].get("prompt_injection", 0), 1)  # the 20-day-old injection row joins in a 30-day window (and only that one)

    def test_the_filters_select_the_right_rows(self):
        base = {g: self.read(days=7, guardrail=g)["total"] for g in immune_review.GUARDRAILS}
        base_cmo, base_med = self.read(days=7, agent="cmo")["total"], self.read(days=7, severity="medium")["total"]
        self.seed()
        self.assertEqual(self.read(days=7, guardrail="agent_output")["total"] - base["agent_output"], 4)
        self.assertEqual(self.read(days=7, guardrail="prompt_injection")["total"] - base["prompt_injection"], 2)
        self.assertEqual(self.read(days=7, agent="cmo")["total"] - base_cmo, 1)
        self.assertEqual(self.read(days=7, severity="medium")["total"] - base_med, 3)  # medium and above: cost_anomaly 1 + prompt_injection 2
        self.assertEqual(self.read(days=7, guardrail="agent_output", severity="medium")["total"], 0)  # a named guardrail below the floor matches nothing
        self.assertEqual(self.read(days=7, guardrail="cost_anomaly", agent="cao")["total"], 0)  # a cost event has no agent

    def test_recent_items_are_newest_first_capped_and_carry_no_question(self):
        self.seed()
        data = self.read(days=30)
        stamps = [i["timestamp"] for i in data["recent"]]
        self.assertEqual((len(data["recent"]) <= immune_review.TOP_N, stamps == sorted(stamps, reverse=True)), (True, True))
        mine = [i for i in self.read(days=7, agent="cmo")["recent"] if "writes a poem" in i["reason"]]
        self.assertEqual((len(mine), mine[0]["guardrail"], mine[0]["severity"], mine[0]["checked_by"]), (1, "agent_output", "low", "model"))
        self.assertNotIn("must never be counted", json.dumps(data))
        self.assertNotIn("0123456789abcdef", run(coo_tools.review_immune_flags(agent_role="cmo"))[0])


    def test_the_real_coo_tool_reads_the_real_table(self):
        self.seed()
        text, ok, target, rows = run(coo_tools.review_immune_flags(days_back=7, agent_role="cmo"))
        self.assertEqual((ok, target, rows >= 1), (True, "immune_flags", True))
        for fragment in ("By agent (output flags only): cmo", "agent_output (low) flagged | cmo via model", "off-topic for the role: writes a poem"):
            self.assertIn(fragment, text)
        self.assertEqual(run(coo_tools.review_immune_flags(days_back=7, guardrail_type="cost_anomaly", agent_role="cao"))[3], 0)

    def test_the_real_tuning_tool_writes_one_pending_row_that_the_reader_and_endpoint_then_show(self):
        before = run(immune_review.recommendations(days=7))["total"]
        analysis = f"{TAG}: the CAO citation rule flagged footer-only answers. Recommend skipping them. I could not confirm any other false positive."
        text, ok, _, rows = run(coo_tools.recommend_immune_tuning(analysis))
        self.assertEqual((ok, rows), (True, 1))
        self.assertIn("pending_ceo_approval", text)
        after = run(immune_review.recommendations(days=7))
        self.assertEqual(after["total"] - before, 1)
        mine = [r for r in after["recent"] if TAG in r["analysis"]]
        self.assertEqual((len(mine), mine[0]["status"]), (1, "pending_ceo_approval"))
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute('SELECT "actorId","action","targetType","details" FROM "AdminAuditLog" WHERE "details"::text LIKE %s', (f"%{TAG}%",))
            (written,) = db.fetch_all(cur)
        self.assertEqual((written["actorId"], written["action"], written["targetType"]), ("ai_coo", "immune_tuning_recommended", "ImmuneSystem"))
        from app.governance import admin_store

        stored = admin_store.parse_json(written["details"])
        self.assertEqual({k: v for k, v in stored.items() if k != "analysis"}, {"status": "pending_ceo_approval", "recommended_by": "coo", "changes_applied": False})
        body = self.client.get(URL + "?days=7", headers=HEADERS).json()
        self.assertTrue(any(TAG in r["analysis"] for r in body["recommendations"]["recent"]))

    def test_the_real_endpoint_returns_the_stats_and_filters(self):
        before = self.client.get(URL + "?days=7&agent=cmo", headers=HEADERS).json()["total"]
        self.seed()
        response = self.client.get(URL + "?days=7&agent=cmo", headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["total"] - before, body["by_guardrail"].get("agent_output", 0) >= 1, body["filters"]["agent_role"]), (1, True, "cmo"))
        self.assertEqual(self.client.get(URL + "?days=7&guardrail=agent_output&min_severity=high", headers=HEADERS).json()["total"], 0)
        self.assertEqual(self.client.get(URL, headers=HEADERS).json()["window_days"], 7)


if __name__ == "__main__":
    unittest.main()
