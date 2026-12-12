"""
PREDICTIVE SCENARIO MODELING wired through the Chief of Staff, the synthesizer, the audit log, the admin endpoint and the CAO/COO tool loop.

    cd backend; python -m unittest tests.test_scenario_integration

No network and no real model: the router, the decomposer, the specialists, the scenario modeler's Haiku and Sonnet and the synthesizer's Sonnet are all scripted fakes. The audit write is replaced
by an in-memory recorder, so no database is needed (the real SQL is covered by the local-database class at the end, which skips when no local database is reachable and never touches Neon).

What is proven, end to end, on "What if ammonia spikes to 2.0 mg/L in the nursery?":
  * a what-if on Enterprise or Consultation is modelled ALONGSIDE the specialists; the report reaches the synthesizer and the plan, and the synthesis carries a "## Scenario Analysis" section;
  * the numbers in that section are the ones code computed (not the synthesizing model's words), and the specialists still ran and are unchanged;
  * it is OFF by default; a request that is not a what-if, or a tier below Enterprise, makes no scenario call;
  * a failing modeler or audit write never costs the user the answer;
  * one AdminAuditLog row (action scenario_model_run) is written, without the CEO's question;
  * GET /api/admin/scenarios is gated by the admin key and returns the rows;
  * the CAO and COO are offered the model_scenarios tool only when the switch is on and the tier allows, and the tool works through the real tool loop.
"""

import asyncio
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

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import exec_tools  # noqa: E402
from app.api.admin import scenarios as scenarios_api  # noqa: E402
from app.governance import db, scenario_audit  # noqa: E402
from app.main import app  # noqa: E402
from app.models.scenario import ScenarioReport  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import scenario_modeler as sm  # noqa: E402
from app.orchestration import synthesizer as synth_module  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402
from tests.test_scenario_modeler import QUESTION, SPEC, WEIGHTED, FakeModel, one_report  # noqa: E402

PLAN = {"simple": False, "sub_tasks": [
    {"key": "bio", "agent": "cao", "description": "Assess what an ammonia spike to 2.0 mg/L does to the fish in the nursery.", "max_output_tokens": 1500},
    {"key": "ops", "agent": "coo", "description": "Assess the operational response to an ammonia spike to 2.0 mg/L: water exchange and feed.", "max_output_tokens": 1500},
]}
CAO_ANSWER = "Ammonia at 2.0 mg/L is acutely toxic to tilapia fry; expect gill damage. Confidence: 80%."
COO_ANSWER = "Stop feeding and exchange 30% of the water within the hour. Confidence: 75%."
SYNTH_REPLY = "Bottom line: act within the hour.\n\n## Confidence & Evidence\nMixed.\n\nRecommendation for human review: decide on the response."
SWITCH = sm.ENABLE_ENV


class Specialists:
    def __init__(self):
        self.calls = []

    def answer_for(self, agent):
        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.calls.append(agent)
            return CAO_ANSWER if agent == "cao" else COO_ANSWER
        return answer

    async def kill_state(self, agent_ids):
        return {}


class AuditRecorder:
    """Replaces the database write: remembers every row scenario_audit would have inserted."""

    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def write(self, details, target_id, now):
        if self.fail:
            raise RuntimeError("SECRET db outage")
        self.rows.append({"details": details, "target_id": target_id})
        return str(len(self.rows))


def run_plan(switch="true", query=QUESTION, tier="consultation", model=None, audit=None, synth_reply=SYNTH_REPLY, db_configured=True, modeler=None):
    """orchestrate_request end to end with every model scripted. Returns (plan, scenario_model_fake, synth_fake, specialists, audit_recorder)."""
    model = model or FakeModel()
    audit = audit or AuditRecorder()
    agents = Specialists()
    synth = FakeRouter(synth_reply)
    env = {SWITCH: switch, "ANTHROPIC_API_KEY": "test-key"}
    patches = [mock.patch.dict(os.environ, env), mock.patch.object(cos, "_client", FakeRouter("strategic")), mock.patch.object(cos, "_decomposer_client", decomposer(PLAN)),
               mock.patch.object(synth_module, "_client", synth), mock.patch.object(sm, "_client", model), mock.patch.object(pe, "_answer_function", agents.answer_for),
               mock.patch.object(pe, "_killed_agents", agents.kill_state), mock.patch.object(db, "is_configured", return_value=db_configured),
               mock.patch.object(scenario_audit, "_write_sync", audit.write)]
    if modeler is not None:
        patches.append(mock.patch.object(sm, "run_scenarios", modeler))
    for patcher in patches:
        patcher.start()
    try:
        return cos.orchestrate_request(query, tier, user_id="alice"), model, synth, agents, audit
    finally:
        for patcher in reversed(patches):
            patcher.stop()


class AWhatIfIsModelledAlongsideTheSpecialistsTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.model, self.synth, self.agents, self.audit = run_plan()

    def test_the_specialists_ran_and_a_scenario_report_was_generated(self):
        self.assertEqual(sorted(self.agents.calls), ["cao", "coo"])
        report = self.plan["parallel_execution"]["scenario_report"]
        self.assertEqual((report["status"], report["source"], report["samples"]), ("modeled", "chief_of_staff", sm.DEFAULT_SAMPLES))
        self.assertEqual(len(report["scenarios"]), 3)
        self.assertEqual({e["label"]: e["probability"] for e in report["weighted_outcomes"]}.keys(), WEIGHTED.keys())
        for e in report["weighted_outcomes"]:
            self.assertAlmostEqual(e["probability"], WEIGHTED[e["label"]], delta=0.03)
        json.dumps(self.plan)  # the whole plan, report included, is JSON-safe

    def test_the_synthesis_carries_a_scenario_analysis_section_written_by_code(self):
        text = self.plan["final_response"]
        self.assertIn("## Scenario Analysis", text)
        gill = next(e for e in self.plan["synthesis"]["scenarios"]["weighted_outcomes"] if e["label"] == "Gill damage")
        self.assertIn(f"Gill damage: {gill['probability'] * 100:.1f}%", text)
        self.assertIn("not a forecast", text)
        self.assertIn("Interpretation: The spike to 2.0 mg/L is the main driver", text)
        self.assertTrue(text.rstrip().endswith("decide on the response."))  # the review line stays LAST

    def test_the_numbers_in_the_section_are_the_computed_ones_not_the_synthesizing_models_words(self):
        for e in self.plan["synthesis"]["scenarios"]["weighted_outcomes"]:
            self.assertIn(f"{e['label']}: {e['probability'] * 100:.1f}%", self.plan["final_response"])
        shown_to_synth = self.synth.calls[0]["messages"][0]["content"]
        self.assertNotIn("Scenario Analysis", shown_to_synth)  # the synthesizing model never sees, and so cannot rewrite, the section

    def test_the_model_calls_are_one_haiku_and_one_sonnet_for_the_what_if(self):
        self.assertEqual(self.model.kinds(), ["propose", "analyze"])

    def test_one_audit_row_is_written_without_the_question(self):
        (row,) = self.audit.rows
        details = row["details"]
        self.assertEqual((details["status"], details["source"], details["scenario_count"]), ("modeled", "chief_of_staff", 3))
        self.assertEqual(details["top_event"]["label"], "Gill damage")
        self.assertEqual((details["query_chars"], len(details["query_hash"])), (len(QUESTION), 16))
        self.assertNotIn("ammonia spikes", json.dumps(details).lower())
        self.assertEqual(self.plan["parallel_execution"]["scenario_report"]["audit_id"], "1")

    def test_the_specialists_answers_are_not_changed_by_the_what_if(self):
        outputs = {r["assigned_agent"]: r["output"] for r in self.plan["parallel_execution"]["results"]}
        self.assertEqual(outputs, {"cao": CAO_ANSWER, "coo": COO_ANSWER})

    def test_it_is_flagged_and_never_blocks_the_synthesis_is_still_delivered(self):
        self.assertEqual((self.plan["status"], self.plan["synthesis"]["status"]), ("ready", "synthesized"))
        self.assertIn("Bottom line: act within the hour.", self.plan["final_response"])


class OffByDefaultAndGatedTests(unittest.TestCase):
    def test_with_the_switch_off_no_scenario_call_is_made_and_the_output_is_exactly_what_it_was(self):
        for switch in ("false", "", "no", "2"):
            plan, model, _, agents, audit = run_plan(switch=switch)
            self.assertEqual((model.calls, audit.rows), ([], []), switch)
            self.assertNotIn("scenario_report", plan["parallel_execution"])
            self.assertNotIn("Scenario Analysis", plan["final_response"])
            self.assertIsNone(plan["synthesis"]["scenarios"])
            self.assertEqual(sorted(agents.calls), ["cao", "coo"])

    def test_a_request_that_is_not_a_what_if_makes_no_scenario_call(self):
        plan, model, _, _, audit = run_plan(query="Assess the operational impact of an ammonia problem in the nursery on feed planning")
        self.assertEqual((model.calls, audit.rows), ([], []))
        self.assertNotIn("scenario_report", plan["parallel_execution"])

    def test_a_tier_below_enterprise_makes_no_scenario_call(self):
        for tier in ("free", "pro"):
            _, model, _, _, audit = run_plan(tier=tier)
            self.assertEqual((model.calls, audit.rows), ([], []), tier)

    def test_enterprise_and_consultation_both_model_it(self):
        for tier in ("enterprise", "consultation"):
            plan, model, _, _, _ = run_plan(tier=tier)
            self.assertEqual(plan["parallel_execution"]["scenario_report"]["status"], "modeled", tier)

    def test_the_gate_itself_is_switch_and_tier_and_what_if(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            self.assertEqual([cos._scenarios_wanted(QUESTION, t) for t in ("free", "pro", "enterprise", "consultation", "internal", "platinum", None)],
                             [False, False, True, True, False, False, False])
            self.assertFalse(cos._scenarios_wanted("Assess the viability of Vietnam", "consultation"))
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            self.assertFalse(cos._scenarios_wanted(QUESTION, "consultation"))

    def test_the_wanted_gate_never_raises(self):
        with mock.patch.dict(os.environ, {SWITCH: "true"}):
            for query, tier in ((None, "enterprise"), (7, None), ("what if", ["x"]), ("what if", "enterprise")):
                self.assertIsInstance(cos._scenarios_wanted(query, tier), bool)


class AFailureNeverCostsTheAnswerTests(unittest.TestCase):
    def assert_answered(self, plan):
        self.assertEqual((plan["status"], plan["synthesis"]["status"]), ("ready", "synthesized"))
        self.assertIn("Bottom line: act within the hour.", plan["final_response"])
        self.assertNotIn("Scenario Analysis", plan["final_response"])
        self.assertNotIn("scenario_report", plan["parallel_execution"])
        self.assertIsNone(plan["synthesis"]["scenarios"])

    def test_a_model_outage_in_the_modeler_still_gives_the_full_answer(self):
        with self.assertLogs("app.orchestration.scenario_modeler", level="ERROR"):
            plan, _, _, agents, audit = run_plan(model=FakeModel(proposal=RuntimeError("SECRET outage")))
        self.assert_answered(plan)
        self.assertEqual((sorted(agents.calls), audit.rows), (["cao", "coo"], []))  # a run that did not happen leaves no row

    def test_a_modeler_that_raises_outright_still_gives_the_full_answer_and_logs_only_the_type(self):
        def boom(*a, **k):
            raise RuntimeError("SECRET bug")

        with self.assertLogs("app.orchestration.chief_of_staff", level="ERROR") as logs:
            plan, *_ = run_plan(modeler=boom)
        self.assert_answered(plan)
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_a_question_the_model_finds_nothing_measurable_in_adds_no_section_and_no_row(self):
        plan, _, _, _, audit = run_plan(model=FakeModel(proposal={"applicable": False, "reason": "Nothing measurable."}))
        self.assert_answered(plan)
        self.assertEqual(audit.rows, [])

    def test_a_failed_audit_write_keeps_the_report_and_the_answer(self):
        with self.assertLogs("app.governance.scenario_audit", level="ERROR") as logs:
            plan, *_ = run_plan(audit=AuditRecorder(fail=True))
        self.assertIn("## Scenario Analysis", plan["final_response"])
        self.assertIsNone(plan["parallel_execution"]["scenario_report"]["audit_id"])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_with_no_database_there_is_no_row_but_the_section_is_still_delivered(self):
        plan, _, _, _, audit = run_plan(db_configured=False)
        self.assertEqual(audit.rows, [])
        self.assertIn("## Scenario Analysis", plan["final_response"])

    def test_a_partial_report_still_shows_its_numbers(self):
        plan, *_ = run_plan(model=FakeModel(analysis=RuntimeError("down")))
        self.assertEqual(plan["parallel_execution"]["scenario_report"]["status"], "partial")
        self.assertIn("## Scenario Analysis", plan["final_response"])
        self.assertNotIn("Interpretation:", plan["final_response"])

    def test_a_failure_of_the_specialists_cancels_the_background_model_run(self):
        events = []

        async def slow_model(query):
            events.append("started")
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                events.append("cancelled")
                raise

        async def failing(*a, **k):
            await asyncio.sleep(0)  # let the background run start, as it does while real specialists are working
            raise RuntimeError("executor bug")

        with mock.patch.object(cos, "_model_and_log_scenarios", slow_model), mock.patch.object(cos, "execute_plan", failing), mock.patch.dict(os.environ, {SWITCH: "true"}):
            with self.assertRaises(RuntimeError):
                asyncio.run(cos._execute_and_synthesize([], "consultation", QUESTION, "alice"))
        self.assertEqual(events, ["started", "cancelled"])  # it was running, and it was cancelled rather than left to hold the loop for 30 seconds


class TheAuditModuleTests(unittest.TestCase):
    def test_a_run_with_results_is_written_and_its_id_is_set_on_the_report(self):
        audit, report = AuditRecorder(), one_report()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(scenario_audit, "_write_sync", audit.write):
            row_id = asyncio.run(scenario_audit.log_scenarios(report, QUESTION))
        self.assertEqual((row_id, report.audit_id, len(audit.rows)), ("1", "1", 1))

    def test_a_run_that_did_not_happen_writes_nothing(self):
        audit = AuditRecorder()
        for report in (ScenarioReport(status="unavailable", summary="s"), ScenarioReport(status="skipped", summary="s"), one_report(results=[]), None, "x"):
            with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(scenario_audit, "_write_sync", audit.write):
                self.assertIsNone(asyncio.run(scenario_audit.log_scenarios(report, QUESTION)))
        self.assertEqual(audit.rows, [])

    def test_a_partial_run_is_written_because_its_numbers_are_real(self):
        audit = AuditRecorder()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(scenario_audit, "_write_sync", audit.write):
            self.assertEqual(asyncio.run(scenario_audit.log_scenarios(one_report(status="partial", reason="analysis_unavailable"), QUESTION)), "1")

    def test_with_no_database_it_is_a_no_op(self):
        audit = AuditRecorder()
        with mock.patch.object(db, "is_configured", return_value=False), mock.patch.object(scenario_audit, "_write_sync", audit.write):
            self.assertIsNone(asyncio.run(scenario_audit.log_scenarios(one_report(), QUESTION)))
        self.assertEqual(audit.rows, [])

    def test_a_database_error_returns_none_and_logs_only_the_type(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(scenario_audit, "_write_sync", AuditRecorder(fail=True).write), \
                self.assertLogs("app.governance.scenario_audit", level="ERROR") as logs:
            self.assertIsNone(asyncio.run(scenario_audit.log_scenarios(one_report(), QUESTION)))
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_a_slow_database_is_given_up_on_after_the_bound(self):
        import time

        def slow(*a):
            time.sleep(1)
            return "9"

        with mock.patch.object(scenario_audit, "AUDIT_TIMEOUT_SECONDS", 0.05), mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(scenario_audit, "_write_sync", slow), \
                self.assertLogs("app.governance.scenario_audit", level="ERROR"):
            self.assertIsNone(asyncio.run(scenario_audit.log_scenarios(one_report(), QUESTION)))

    def test_the_question_is_never_stored_only_its_length_and_a_short_hash(self):
        text = "What if the secret pond 7 password is hunter2 and ammonia hits 2?"
        details = scenario_audit.build_details(one_report(), text)
        self.assertNotIn("hunter2", json.dumps(details))
        self.assertEqual((details["query_chars"], len(details["query_hash"])), (len(text), 16))
        self.assertIsNone(scenario_audit.build_details(one_report(), "")["query_hash"])

    def test_the_tracked_predictions_are_stored_as_ids_not_as_their_claim_text(self):
        report = one_report(related_predictions=[{"id": "p1", "metric": "ammonia", "agent_role": "cao", "claim": "SECRET claim text"}])
        self.assertEqual(scenario_audit.build_details(report, "q")["related_predictions"], [{"id": "p1", "metric": "ammonia", "agent_role": "cao"}])

    def test_the_details_hold_what_is_needed_to_reproduce_the_run(self):
        details = scenario_audit.build_details(one_report(), QUESTION)
        for key in ("seed", "samples", "scenarios", "weighted_outcomes", "assumptions", "variables", "top_event"):
            self.assertIn(key, details)
        self.assertEqual(details["seed"], 11)
        json.dumps(details)


KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
URL = "/api/admin/scenarios"


def stored_row(row_id=7, status="modeled", source="chief_of_staff"):
    details = scenario_audit.build_details(one_report(analysis="Interpretation text."), QUESTION)
    details.update(status=status, source=source)
    return {"id": row_id, "timestamp": __import__("datetime").datetime(2026, 12, 12, 9, 0, 0), "details": details}


class TheAdminEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY}), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, rows=None, params=""):
        rows = [stored_row()] if rows is None else rows
        with mock.patch.object(scenarios_api, "_read_sync", return_value=(rows, len(rows))) as reader:
            return self.client.get(URL + params, headers=HEADERS), reader

    def test_a_missing_or_wrong_key_is_401_and_no_other_agents_key_opens_it(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}, {"X-Internal-CAO-Key": "cao"}):
            self.assertEqual(self.client.get(URL, headers=headers).status_code, 401, headers)

    def test_with_no_key_configured_it_answers_503_and_the_key_is_checked_before_the_database(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)
        with mock.patch.object(scenarios_api, "_read_sync") as reader:
            self.assertEqual(self.client.get(URL).status_code, 401)
        reader.assert_not_called()

    def test_it_returns_the_runs_with_their_probability_weighted_outcomes(self):
        response, _ = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["total"], body["limit"], body["offset"]), (1, 20, 0))
        item = body["items"][0]
        self.assertEqual((item["id"], item["status"], item["source"], item["timestamp"], item["seed"], item["samples"]), ("7", "modeled", "chief_of_staff", "2026-12-12T09:00:00Z", 11, 1000))
        self.assertEqual(len(item["scenarios"]), 3)
        self.assertEqual({e["label"] for e in item["weighted_outcomes"]}, set(WEIGHTED))
        self.assertTrue(all(0.0 <= e["probability"] <= 1.0 for e in item["weighted_outcomes"]))
        self.assertEqual((item["top_event"]["label"], item["analysis"]), ("Gill damage", "Interpretation text."))
        self.assertGreaterEqual(len(item["assumptions"]), 1)

    def test_the_question_is_not_in_the_response(self):
        self.assertNotIn("ammonia spikes to", json.dumps(self.get()[0].json()).lower())

    def test_every_response_carries_the_assumptions_note_even_an_empty_one(self):
        for rows in ([stored_row()], []):
            self.assertEqual(self.get(rows=rows)[0].json()["assumptions_note"], scenarios_api.ASSUMPTIONS_NOTE)
        self.assertEqual(self.get(rows=[])[0].json()["items"], [])
        self.assertIn("not forecasts", scenarios_api.ASSUMPTIONS_NOTE)

    def test_the_filters_and_paging_are_passed_to_the_read(self):
        _, reader = self.get(params="?status=PARTIAL&source=Chief_Of_Staff&days=7&limit=5&offset=10")
        reader.assert_called_once_with("partial", "chief_of_staff", 7, 5, 10)

    def test_bad_parameters_are_422(self):
        for params in ("?status=great", "?source=%3Bdrop", "?source=nobody", "?limit=0", "?limit=101", "?offset=-1", "?days=0"):
            self.assertEqual(self.get(params=params)[0].status_code, 422, params)

    def test_a_database_problem_is_a_503_never_an_empty_list(self):
        with mock.patch.object(scenarios_api, "_read_sync", side_effect=RuntimeError("SECRET dsn")):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.text)
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)

    def test_an_odd_stored_row_is_shown_with_what_it_has(self):
        rows = [{"id": 1, "timestamp": None, "details": "not json"}, {"id": 2, "timestamp": None, "details": json.dumps({"status": "partial", "scenarios": "x"})}]
        items = self.get(rows=rows)[0].json()["items"]
        self.assertEqual((items[0]["scenarios"], items[0]["weighted_outcomes"], items[1]["status"], items[1]["scenarios"]), ([], [], "partial", []))

    def test_the_where_clause_filters_on_the_action_the_audit_module_writes(self):
        where, params = scenarios_api._where("modeled", "agent_tool", 7)
        self.assertEqual((params[0], len(params), where.count("%s")), (scenario_audit.AUDIT_ACTION, 4, 4))
        self.assertEqual(scenarios_api._where(None, None, None)[1], [scenario_audit.AUDIT_ACTION])

    def test_the_vocabulary_of_the_filters_is_the_models(self):
        from app.models.scenario import REPORT_STATUSES, SOURCES

        self.assertTrue(all(scenarios_api.STATUS.match(s) for s in REPORT_STATUSES))
        self.assertTrue(all(scenarios_api.SOURCE.match(s) for s in SOURCES))


class ScriptedAgentClient:
    """Stands in for AsyncAnthropic inside tool_loop: plays back replies in order and records every call (with the tool list it was offered)."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def text_reply(text="Done."):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def tool_use_reply(**args):
    block = SimpleNamespace(type="tool_use", id="tu_sc", name=sm.TOOL_NAME, input=args)
    return SimpleNamespace(content=[block], stop_reason="tool_use", usage=SimpleNamespace(input_tokens=1, output_tokens=1))


class TheToolLoopTests(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.dict(os.environ, {SWITCH: "true", "ANTHROPIC_API_KEY": "test-key"}), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=False),
                        mock.patch.object(sm, "_client", FakeModel())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def loop(self, role="cao", tier="enterprise", replies=None, **extra):
        client = ScriptedAgentClient(replies or [text_reply()])
        _, outcome = asyncio.run(exec_tools.tool_loop(client, role, model="m", max_tokens=100, system="s", messages=[{"role": "user", "content": "q"}], user_tier=tier, user_id="u1", **extra))
        return client, outcome

    def names(self, client):
        return [t["name"] for t in client.calls[0].get("tools", [])]

    def test_the_cao_and_coo_on_enterprise_and_consultation_are_offered_the_tool(self):
        for role in ("cao", "coo"):
            for tier in ("enterprise", "consultation"):
                self.assertIn(sm.TOOL_NAME, self.names(self.loop(role, tier)[0]), (role, tier))

    def test_nobody_else_is_offered_it(self):
        for role, tier in (("cao", "pro"), ("cao", "free"), ("cao", None), ("coo", "pro"), ("cmo", "enterprise"), ("cmo", "consultation")):
            self.assertNotIn(sm.TOOL_NAME, self.names(self.loop(role, tier)[0]), (role, tier))

    def test_with_the_switch_off_the_tool_list_is_exactly_what_it_was(self):
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            client, _ = self.loop("cao", "enterprise")
        self.assertNotIn(sm.TOOL_NAME, self.names(client))
        self.assertEqual(self.names(client), [t for t in exec_tools.tool_names("cao")] + ["record_prediction"])

    def test_the_plan_can_switch_it_off_like_any_other_tool(self):
        plan = {"status": "ready", "selected_agents": ["cao"], "constraints": {"disabled_tools": [sm.TOOL_NAME]}}
        client, _ = self.loop("cao", "enterprise", execution_plan=plan)
        self.assertNotIn(sm.TOOL_NAME, self.names(client))

    def test_a_call_runs_the_model_and_the_agent_is_handed_the_numbers(self):
        client, outcome = self.loop(replies=[tool_use_reply(question=QUESTION), text_reply("Estimated 75% gill-damage risk.")])
        self.assertEqual(outcome.scenario_runs, 1)
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((result["tool_use_id"], result.get("is_error")), ("tu_sc", False))
        for fragment in ("Gill damage", "Probability-weighted", "not measured"):
            self.assertIn(fragment, result["content"])

    def test_a_second_call_in_the_same_answer_is_refused_by_code(self):
        client, outcome = self.loop(replies=[tool_use_reply(question=QUESTION), tool_use_reply(question=QUESTION), text_reply()])
        self.assertEqual(outcome.scenario_runs, 1)
        second = client.calls[2]["messages"][-1]["content"][0]
        self.assertTrue(second["is_error"])
        self.assertIn("already ran", second["content"])

    def test_a_pro_users_model_that_calls_it_anyway_is_refused(self):
        client, outcome = self.loop("cao", "pro", replies=[tool_use_reply(question=QUESTION), text_reply()])
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((outcome.scenario_runs, result["is_error"]), (0, True))
        self.assertEqual(result["content"], sm.TOOL_UNAVAILABLE)

    def test_the_cmo_calling_it_is_told_it_is_not_its_tool(self):
        client, _ = self.loop("cmo", "enterprise", replies=[tool_use_reply(question=QUESTION), text_reply()])
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("not one of your tools", result["content"])

    def test_it_does_not_spend_the_read_budget(self):
        replies = [tool_use_reply(question=QUESTION)] + [text_reply()]
        _, outcome = self.loop(replies=replies)
        self.assertEqual(outcome.reads, [])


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
TAG_QUERY = "scenariotest-question-5c1e"  # its hash is the targetId of every row this class creates, so cleanup is exact


@unittest.skipUnless(DB_READY, "needs the LOCAL prisma dev database (cd frontend; npx prisma dev start caip-local) with the AdminAuditLog table. It never runs against Neon.")
class RealSqlTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL, "INTERNAL_ADMIN_KEY": KEY})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.cleanup)
        self.cleanup()
        self.client = TestClient(app)

    @staticmethod
    def cleanup():
        target = scenario_audit.build_details(one_report(), TAG_QUERY)["query_hash"]
        with db.transaction() as conn:
            conn.cursor().execute('DELETE FROM "AdminAuditLog" WHERE "action" = %s AND "targetId" = %s', (scenario_audit.AUDIT_ACTION, target))

    def test_a_real_row_is_written_read_back_and_filtered(self):
        before = self.client.get(URL, headers=HEADERS).json()["total"]
        report = one_report(source="agent_tool", analysis="Real row.")
        row_id = asyncio.run(scenario_audit.log_scenarios(report, TAG_QUERY))
        self.assertIsNotNone(row_id)
        self.assertEqual(report.audit_id, row_id)
        body = self.client.get(URL, headers=HEADERS).json()
        self.assertEqual(body["total"], before + 1)
        mine = next(i for i in body["items"] if i["id"] == row_id)
        self.assertEqual((mine["status"], mine["source"], mine["scenario_count"], mine["analysis"]), ("modeled", "agent_tool", 3, "Real row."))
        self.assertEqual({e["label"] for e in mine["weighted_outcomes"]}, set(WEIGHTED))
        self.assertTrue(mine["timestamp"].endswith("Z"))
        ids = lambda params: {i["id"] for i in self.client.get(URL + params, headers=HEADERS).json()["items"]}  # noqa: E731
        self.assertIn(row_id, ids("?status=modeled"))
        self.assertNotIn(row_id, ids("?status=partial"))
        self.assertIn(row_id, ids("?source=agent_tool&days=1"))
        self.assertNotIn(row_id, ids("?source=chief_of_staff"))

    def test_only_this_action_is_listed_and_a_conflict_row_is_not(self):
        with db.transaction() as conn:
            conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),NOW())',
                                  ("scenariotest", "epistemic_conflict_detected", "X", "scenariotest-other", json.dumps({"status": "modeled", "source": "chief_of_staff"})))
        try:
            ids = {i["id"] for i in self.client.get(URL + "?limit=100", headers=HEADERS).json()["items"]}
            with db.transaction() as conn:
                cur = conn.cursor()
                cur.execute('SELECT "id" FROM "AdminAuditLog" WHERE "targetId" = %s', ("scenariotest-other",))
                other = str(db.fetch_all(cur)[0]["id"])
            self.assertNotIn(other, ids)
        finally:
            with db.transaction() as conn:
                conn.cursor().execute('DELETE FROM "AdminAuditLog" WHERE "targetId" = %s', ("scenariotest-other",))


if __name__ == "__main__":
    unittest.main()
