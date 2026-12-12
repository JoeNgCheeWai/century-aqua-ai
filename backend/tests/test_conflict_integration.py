"""
Cross-agent CONFLICT DETECTION wired through the Chief of Staff, the synthesizer, the audit log and the admin endpoint.

    cd backend; python -m unittest tests.test_conflict_integration

No network and no real model: the router, the decomposer, the specialists, the conflict detector's Haiku and the synthesizer's Sonnet are all scripted fakes. The audit write is replaced by an
in-memory recorder, so no database is needed (the real SQL is covered by the local-database class at the end, which skips when no local database is reachable and never touches Neon).

What is proven, end to end, on the "Assess the viability of expanding marine tilapia biofloc systems to Vietnam" query:
  * a query whose CAO and CMO answers clash produces a ConflictReport, which reaches the synthesizer and is in the plan;
  * the synthesis carries a "## Conflict Analysis" section, written by code from the report (agents, claims, severity), and the model was told about the conflicts as DATA;
  * the conflict is FLAGGED, never blocks (the synthesis is still delivered and the plan is the same shape) and is never resolved;
  * one AdminAuditLog row (action epistemic_conflict_detected) is written, with the summary, severity and agent roles, and not the CEO's question;
  * it is OFF by default: with the switch off no detector call is made and the output is exactly what it was;
  * a failing detector or audit write never costs the user the answer;
  * GET /api/admin/conflicts is gated by the admin key and returns the rows.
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

from app.api.admin import conflicts as conflicts_api  # noqa: E402
from app.governance import conflict_audit, db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.conflict import Claim, Conflict, ConflictReport  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import conflict_detector as cd  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as synth_module  # noqa: E402
from tests.test_chief_of_staff import FakeRouter, decomposer  # noqa: E402

VIETNAM_QUERY = "Assess the viability of expanding marine tilapia biofloc systems to Vietnam"
PLAN = {"simple": False, "sub_tasks": [
    {"key": "bio", "agent": "cao", "description": "Assess the biological viability of marine tilapia biofloc systems in Vietnam.", "max_output_tokens": 1500},
    {"key": "mkt", "agent": "cmo", "description": "Assess the market viability of marine tilapia in Vietnam.", "max_output_tokens": 1500},
]}
CAO_ANSWER = "Marine tilapia thrive in biofloc at 15-25 ppt, and Vietnamese brackish sites suit them. Expansion is biologically viable. Confidence: 85%. Source: [1]."
CMO_ANSWER = "Vietnam's tilapia market is saturated with falling prices. We recommend NOT entering Vietnam this year. Confidence: 80%."
CAO_CLAIMS = json.dumps({"claims": [{"type": "fact", "content": "Expansion of marine tilapia biofloc to Vietnam is biologically viable.", "confidence": 0.85, "evidence": "[1]"},
                                    {"type": "recommendation", "content": "Expand marine tilapia biofloc systems to Vietnam.", "confidence": 0.8, "evidence": "none"}]})
CMO_CLAIMS = json.dumps({"claims": [{"type": "fact", "content": "Vietnam's tilapia market is saturated and prices are falling.", "confidence": 0.8, "evidence": "market"},
                                    {"type": "recommendation", "content": "Do not enter Vietnam this year.", "confidence": 0.8, "evidence": "none"}]})
COMPARISON = json.dumps({"conflicts": [{"a": 2, "b": 2, "explanation": "Expanding into Vietnam and not entering Vietnam are opposite decisions."}]})
SYNTH_REPLY = "Bottom line: biology allows it, the market does not yet.\n\n## Confidence & Evidence\nMixed.\n\nRecommendation for human review: decide whether to pilot."


class DetectorHaiku:
    """The conflict detector's Haiku: answers an extraction by role and a comparison by script."""

    def __init__(self, comparison=COMPARISON, fail=False):
        self.calls, self.comparison, self.fail = [], comparison, fail
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("SECRET detector outage")
        if kwargs["system"] == cd._EXTRACT_SYSTEM:
            text = CAO_CLAIMS if "role: CAO" in kwargs["messages"][0]["content"] else CMO_CLAIMS
        else:
            text = self.comparison
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")


class Specialists:
    def __init__(self):
        self.calls = []

    def answer_for(self, agent):
        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.calls.append(agent)
            return CAO_ANSWER if agent == "cao" else CMO_ANSWER
        return answer

    async def kill_state(self, agent_ids):
        return {}


class AuditRecorder:
    """Replaces the database write: remembers every row conflict_audit would have inserted."""

    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def write(self, details, target_id, now):
        if self.fail:
            raise RuntimeError("SECRET db outage")
        self.rows.append({"details": details, "target_id": target_id})
        return str(len(self.rows))


def run_plan(switch="true", detector=None, audit=None, synth_reply=SYNTH_REPLY, tier="consultation", db_configured=True):
    """orchestrate_request end to end with every model scripted. Returns (plan, detector_fake, synth_fake, specialists, audit_recorder)."""
    detector = detector or DetectorHaiku()
    audit = audit or AuditRecorder()
    agents = Specialists()
    synth = FakeRouter(synth_reply)
    env = {cd.ENABLE_ENV: switch, "ANTHROPIC_API_KEY": "test-key"}
    with mock.patch.dict(os.environ, env), mock.patch.object(cos, "_client", FakeRouter("strategic")), mock.patch.object(cos, "_decomposer_client", decomposer(PLAN)), \
            mock.patch.object(synth_module, "_client", synth), mock.patch.object(cd, "_client", detector), mock.patch.object(pe, "_answer_function", agents.answer_for), \
            mock.patch.object(pe, "_killed_agents", agents.kill_state), mock.patch.object(db, "is_configured", return_value=db_configured), \
            mock.patch.object(conflict_audit, "_write_sync", audit.write):
        return cos.orchestrate_request(VIETNAM_QUERY, tier, user_id="alice"), detector, synth, agents, audit


class AQueryWhoseSpecialistsClashTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.detector, self.synth, self.agents, self.audit = run_plan()

    def test_the_cao_and_the_cmo_both_ran_and_a_conflict_report_was_generated(self):
        self.assertEqual(sorted(self.agents.calls), ["cao", "cmo"])
        report = self.plan["parallel_execution"]["conflict_report"]
        self.assertTrue(report["has_conflicts"])
        self.assertEqual((report["status"], report["agent_roles"]), ("checked", ["cao", "cmo"]))
        (conflict,) = report["conflicts"]
        self.assertEqual((conflict["conflict_type"], conflict["severity"]), ("incompatible_recommendation", "high"))
        self.assertEqual(conflict["agents"], ["cao", "cmo"])
        json.dumps(self.plan)  # the whole plan, report included, is JSON-safe

    def test_the_synthesizer_was_told_about_the_conflict_as_data(self):
        body = self.synth.calls[0]["messages"][0]["content"]
        self.assertIn("DETECTED CONFLICTS", body)
        self.assertIn("<<<CONFLICTS", body)
        self.assertIn("Do not enter Vietnam this year.", body)
        self.assertIn("Conflict Analysis", self.synth.calls[0]["system"])

    def test_the_synthesis_has_a_conflict_analysis_section_written_by_code_from_the_report(self):
        text = self.plan["synthesis"]["text"]
        self.assertIn("## Conflict Analysis", text)
        section = text.split("## Conflict Analysis")[1]
        for fragment in ("**HIGH**", "incompatible recommendation", "CAO", "CMO", "Expand marine tilapia biofloc systems to Vietnam.", "Do not enter Vietnam this year.",
                         "stated confidence 80%", "opposite decisions", "does not judge which side is right"):
            self.assertIn(fragment, section)
        self.assertEqual(self.plan["final_response"], text)
        self.assertTrue(text.strip().splitlines()[-1].startswith("Recommendation for human review:"))  # the closing line is still LAST
        self.assertLess(text.index("## Confidence & Evidence"), text.index("## Conflict Analysis"))

    def test_the_synthesis_result_carries_the_report_too(self):
        self.assertTrue(self.plan["synthesis"]["conflicts"]["has_conflicts"])
        self.assertEqual(self.plan["synthesis"]["status"], "synthesized")

    def test_the_conflict_is_flagged_not_blocking_and_not_resolved(self):
        self.assertEqual((self.plan["execution_mode"], self.plan["status"], self.plan["parallel_execution"]["status"]), ("parallel", "ready", "completed"))
        self.assertEqual(self.plan["parallel_execution"]["completed_count"], 2)  # both answers survived untouched
        sections = {s["agent"]: s["content"] for s in self.plan["parallel_execution"]["synthesis_payload"]["sections"]}
        self.assertEqual((sections["cao"], sections["cmo"]), (CAO_ANSWER, CMO_ANSWER))
        self.assertNotIn("the CMO is right", self.plan["synthesis"]["text"])

    def test_one_audit_row_was_written_with_the_summary_severity_and_agent_roles(self):
        (row,) = self.audit.rows
        details = row["details"]
        self.assertEqual((details["severity"], details["conflict_count"], details["agent_roles"], details["status"]), ("high", 1, ["cao", "cmo"], "checked"))
        self.assertIn("1 conflict(s) found", details["summary"])
        self.assertEqual(details["conflicts"][0]["conflict_type"], "incompatible_recommendation")
        self.assertEqual(self.plan["parallel_execution"]["conflict_report"]["audit_id"], "1")  # the row's id is on the report
        self.assertEqual(self.plan["synthesis"]["conflicts"]["audit_id"], "1")

    def test_the_audit_row_holds_the_claims_but_not_the_question(self):
        (row,) = self.audit.rows
        blob = json.dumps(row)
        self.assertNotIn("biofloc systems to Vietnam", blob.replace("Expand marine tilapia biofloc systems to Vietnam.", ""))  # the CEO's question text is not stored
        self.assertEqual(row["details"]["query_chars"], len(VIETNAM_QUERY))
        self.assertEqual(len(row["details"]["query_hash"]), 16)
        self.assertEqual(row["target_id"], row["details"]["query_hash"])
        self.assertIn("Do not enter Vietnam this year.", blob)

    def test_the_detector_used_the_haiku_tier(self):
        from app.agents.model_tiers import tier_model

        self.assertEqual({c["model"] for c in self.detector.calls}, {tier_model("haiku")})
        self.assertEqual(len(self.detector.calls), 3)  # one extraction per agent plus one comparison



class SwitchedOffAndFailingTests(unittest.TestCase):
    def test_it_is_off_by_default_no_detector_call_no_section_no_audit_row(self):
        plan, detector, synth, _, audit = run_plan(switch="")
        self.assertEqual((detector.calls, audit.rows), ([], []))
        self.assertNotIn("conflict_report", plan["parallel_execution"])
        self.assertNotIn("Conflict Analysis", plan["synthesis"]["text"])
        self.assertNotIn("DETECTED CONFLICTS", synth.calls[0]["messages"][0]["content"])
        self.assertIsNone(plan["synthesis"]["conflicts"])

    def test_the_output_with_it_off_is_what_it_was_before_the_feature_existed(self):
        off, *_ = run_plan(switch="false")
        before = synth_module.assemble(SYNTH_REPLY, *synth_module.contributions(asyncio.run(self._board())))
        self.assertEqual(off["synthesis"]["text"], before)

    @staticmethod
    async def _board():
        from app.orchestration.shared_context import SharedContext, epistemic_tags

        ctx = SharedContext("alice", "run-x")
        for agent, sid, answer in (("cao", "st-1", CAO_ANSWER), ("cmo", "st-2", CMO_ANSWER)):
            await ctx.view_for(agent).write(f"finding.{sid}", {"sub_task_id": sid, "agent": agent, "description": PLAN["sub_tasks"][0 if agent == "cao" else 1]["description"],
                                                               "answer": answer, "epistemic": epistemic_tags(answer), "truncated": False})
        return await ctx.get_all_findings()

    def test_agreeing_specialists_leave_no_conflict_section_and_no_audit_row(self):
        plan, _, _, _, audit = run_plan(detector=DetectorHaiku(comparison=json.dumps({"conflicts": []})))
        self.assertFalse(plan["parallel_execution"]["conflict_report"]["has_conflicts"])
        self.assertEqual(audit.rows, [])
        self.assertNotIn("## Conflict Analysis", plan["synthesis"]["text"])

    def test_a_detector_outage_never_costs_the_answer_and_is_not_reported_as_agreement(self):
        with self.assertLogs("app.orchestration.conflict_detector", level="WARNING") as logs:
            plan, _, _, _, audit = run_plan(detector=DetectorHaiku(fail=True))
        self.assertEqual((plan["synthesis"]["status"], plan["parallel_execution"]["status"]), ("synthesized", "completed"))
        report = plan["parallel_execution"]["conflict_report"]
        self.assertEqual((report["status"], report["has_conflicts"]), ("unavailable", False))
        self.assertIn("NOT a finding of agreement", report["summary"])
        self.assertEqual(audit.rows, [])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_a_bug_in_the_detection_step_never_costs_the_answer(self):
        with mock.patch.object(cd, "detect_conflicts", side_effect=RuntimeError("SECRET boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR") as logs:
            plan, *_ = run_plan()
        self.assertEqual(plan["synthesis"]["status"], "synthesized")
        self.assertNotIn("conflict_report", plan["parallel_execution"])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_an_audit_write_failure_never_costs_the_answer_but_the_conflict_is_still_flagged(self):
        with self.assertLogs("app.governance.conflict_audit", level="ERROR") as logs:
            plan, _, _, _, audit = run_plan(audit=AuditRecorder(fail=True))
        self.assertIn("## Conflict Analysis", plan["synthesis"]["text"])  # still shown to the reader
        self.assertIsNone(plan["synthesis"]["conflicts"]["audit_id"])  # but honestly not claimed as logged
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_with_no_database_configured_the_conflict_is_flagged_and_nothing_is_written(self):
        plan, _, _, _, audit = run_plan(db_configured=False)
        self.assertEqual(audit.rows, [])
        self.assertIn("## Conflict Analysis", plan["synthesis"]["text"])

    def test_a_tier_that_is_not_synthesized_still_reports_the_conflict_on_the_plan(self):
        with mock.patch.object(cos, "SYNTHESIS_TIERS", frozenset({"internal"})):
            plan, _, synth, _, audit = run_plan()
        self.assertIsNone(plan["synthesis"])
        self.assertTrue(plan["parallel_execution"]["conflict_report"]["has_conflicts"])
        self.assertEqual((len(synth.calls), len(audit.rows)), (0, 1))

    def test_a_model_that_writes_its_own_conflict_analysis_heading_does_not_duplicate_the_section(self):
        plan, *_ = run_plan(synth_reply=SYNTH_REPLY.replace("## Confidence", "## Conflict Analysis\nMine.\n\n## Confidence"))
        self.assertEqual(plan["synthesis"]["text"].count("## Conflict Analysis"), 1)
        self.assertIn("## How the conflicts bear on the answer", plan["synthesis"]["text"])

    def test_a_synthesis_that_falls_back_to_the_labelled_join_still_carries_the_conflict_section(self):
        failing = FakeRouter(error=RuntimeError("down"))
        with mock.patch.object(synth_module, "_client", failing):
            plan, *_ = run_plan()
        # run_plan installs its own synthesizer fake last, so exercise the fallback directly as well
        report = ConflictReport(conflicts=[Conflict(Claim("cao", "fact", "A.", 0.9, "x"), Claim("cmo", "fact", "B.", 0.9, "y"), "direct_contradiction", "high", "They differ.")],
                                summary="s", has_conflicts=True)
        text = synth_module.labelled_join([{"agent": "cao", "description": "d", "answer": "a", "epistemic": {}, "truncated": False}], [], report)
        self.assertIn("## Conflict Analysis", text)
        self.assertTrue(text.endswith(synth_module.DEFAULT_REVIEW_LINE))



def sample_report(severity_pair=("high", "low")):
    high = Conflict(Claim("cao", "recommendation", "Expand to Vietnam.", 0.8, "none"), Claim("cmo", "recommendation", "Do not enter Vietnam.", 0.8, "none"),
                    "incompatible_recommendation", severity_pair[0], "Opposite decisions.")
    low = Conflict(Claim("cao", "prediction", "Yields will reach 8 kg/m3.", 0.3, "none"), Claim("cmo", "prediction", "Yields will stay near 5 kg/m3.", 0.3, "none"),
                   "divergent_prediction", severity_pair[1], "Different forecasts.")
    return ConflictReport(conflicts=[low, high], summary="2 conflict(s) found (1 high, 1 low) between CAO vs CMO.", has_conflicts=True, agent_roles=["cao", "cmo"])


class TheAuditModuleTests(unittest.TestCase):
    def log(self, report, query=VIETNAM_QUERY, roles=("cao", "cmo"), recorder=None, configured=True):
        recorder = recorder or AuditRecorder()
        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(conflict_audit, "_write_sync", recorder.write):
            return asyncio.run(conflict_audit.log_conflict(report, query, list(roles))), recorder

    def test_a_report_with_conflicts_writes_one_row_and_sets_the_audit_id(self):
        report = sample_report()
        row_id, recorder = self.log(report)
        self.assertEqual((row_id, report.audit_id, len(recorder.rows)), ("1", "1", 1))

    def test_the_row_holds_the_summary_the_top_severity_the_roles_and_each_conflict(self):
        _, recorder = self.log(sample_report())
        details = recorder.rows[0]["details"]
        self.assertEqual((details["severity"], details["conflict_count"], details["agent_roles"]), ("high", 2, ["cao", "cmo"]))
        self.assertEqual({c["severity"] for c in details["conflicts"]}, {"high", "low"})
        self.assertIn("2 conflict(s) found", details["summary"])
        self.assertEqual(conflict_audit.AUDIT_ACTION, "epistemic_conflict_detected")
        json.dumps(details)

    def test_the_top_severity_is_the_highest_not_the_first(self):
        for pair, expected in ((("low", "medium"), "medium"), (("high", "low"), "high"), (("low", "low"), "low")):
            self.assertEqual(conflict_audit.top_severity(sample_report(pair)), expected)
        self.assertIsNone(conflict_audit.top_severity(ConflictReport([], "s", False)))

    def test_no_conflicts_no_database_or_a_wrong_type_writes_nothing_and_returns_none(self):
        for report, configured in ((ConflictReport([], "none", False), True), (sample_report(), False), ("not a report", True), (None, True)):
            row_id, recorder = self.log(report, configured=configured)
            self.assertEqual((row_id, recorder.rows), (None, []))

    def test_a_write_failure_returns_none_and_never_raises_and_logs_only_the_type(self):
        with self.assertLogs("app.governance.conflict_audit", level="ERROR") as logs:
            row_id, _ = self.log(sample_report(), recorder=AuditRecorder(fail=True))
        self.assertIsNone(row_id)
        self.assertNotIn("SECRET", "\n".join(logs.output))
        self.assertIn("RuntimeError", "\n".join(logs.output))

    def test_a_slow_database_is_given_up_on(self):
        def slow(details, target_id, now):
            import time

            time.sleep(0.5)
            return "9"

        with mock.patch.object(conflict_audit, "AUDIT_TIMEOUT_SECONDS", 0.05), mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(conflict_audit, "_write_sync", slow), self.assertLogs("app.governance.conflict_audit", level="ERROR"):
            self.assertIsNone(asyncio.run(conflict_audit.log_conflict(sample_report(), "q", ["cao", "cmo"])))

    def test_the_question_is_never_stored_only_its_length_and_a_short_hash(self):
        secret = "my private question about SECRET-FARM-7"
        _, recorder = self.log(sample_report(), query=secret)
        self.assertNotIn("SECRET-FARM-7", json.dumps(recorder.rows))
        self.assertEqual(recorder.rows[0]["details"]["query_chars"], len(secret))

    def test_the_conflicts_logged_are_capped(self):
        many = ConflictReport([sample_report().conflicts[0]] * 50, "s", True, agent_roles=["cao", "cmo"])
        details = conflict_audit.build_details(many, "q", ["cao", "cmo"])
        self.assertEqual((len(details["conflicts"]), details["conflicts_omitted"]), (conflict_audit.MAX_LOGGED_CONFLICTS, 30))



KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
URL = "/api/admin/conflicts"


def stored_row(row_id=7, severity="high"):
    details = conflict_audit.build_details(sample_report(), VIETNAM_QUERY, ["cao", "cmo"])
    details["severity"] = severity
    return {"id": row_id, "timestamp": __import__("datetime").datetime(2026, 12, 12, 9, 0, 0), "details": details}


class TheAdminEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY}), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, rows=None, params=""):
        rows = [stored_row()] if rows is None else rows
        with mock.patch.object(conflicts_api, "_read_sync", return_value=(rows, len(rows))) as reader:
            return self.client.get(URL + params, headers=HEADERS), reader

    def test_a_missing_or_wrong_key_is_401_and_no_other_agents_key_opens_it(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}, {"X-Internal-CAO-Key": "cao"}):
            self.assertEqual(self.client.get(URL, headers=headers).status_code, 401, headers)

    def test_with_no_key_configured_it_answers_503_and_the_key_is_checked_before_the_database(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)
        with mock.patch.object(conflicts_api, "_read_sync") as reader:
            self.assertEqual(self.client.get(URL).status_code, 401)
        reader.assert_not_called()

    def test_it_returns_the_recent_conflicts_with_their_details(self):
        response, _ = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["total"], body["limit"], body["offset"]), (1, 20, 0))
        item = body["items"][0]
        self.assertEqual((item["id"], item["severity"], item["agent_roles"], item["timestamp"]), ("7", "high", ["cao", "cmo"], "2026-12-12T09:00:00Z"))
        self.assertIn("conflict(s) found", item["summary"])
        self.assertEqual(len(item["conflicts"]), 2)
        self.assertEqual({c["claim_a"]["content"] for c in item["conflicts"]}, {"Expand to Vietnam.", "Yields will reach 8 kg/m3."})
        self.assertNotIn("SECRET", json.dumps(body))

    def test_an_empty_log_is_an_empty_list_with_a_total_of_zero(self):
        response, _ = self.get(rows=[])
        self.assertEqual((response.status_code, response.json()["items"], response.json()["total"]), (200, [], 0))

    def test_every_response_says_that_severity_is_approximate(self):
        # Measured on the live model: the same contradiction was rated high in 3 of 5 repeats and medium in 2, because the extracted confidence varies. The response says so.
        expected = "Severity is approximate, based on LLM extraction confidence."
        for rows in ([stored_row()], []):  # with rows and with none: the caveat does not depend on there being something to caveat
            body = self.get(rows=rows)[0].json()
            self.assertEqual(body["severity_note"], expected)
        self.assertEqual(conflicts_api.SEVERITY_NOTE, expected)

    def test_the_filters_and_paging_are_passed_to_the_read(self):
        _, reader = self.get(params="?severity=HIGH&agent=CMO&days=7&limit=5&offset=10")
        reader.assert_called_once_with("high", "cmo", 7, 5, 10)

    def test_bad_parameters_are_422(self):
        for params in ("?severity=extreme", "?agent=a%20b", "?agent=%3Bdrop", "?limit=0", "?limit=101", "?offset=-1", "?days=0"):
            response, _ = self.get(params=params)
            self.assertEqual(response.status_code, 422, params)

    def test_a_database_problem_is_a_503_never_an_empty_list(self):
        with mock.patch.object(conflicts_api, "_read_sync", side_effect=RuntimeError("SECRET dsn")):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.text)
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)

    def test_an_odd_stored_row_is_shown_with_what_it_has(self):
        response, _ = self.get(rows=[{"id": 1, "timestamp": None, "details": "not json"}, {"id": 2, "timestamp": None, "details": json.dumps({"severity": "low"})}])
        items = response.json()["items"]
        self.assertEqual((items[0]["conflicts"], items[0]["agent_roles"], items[1]["severity"]), ([], [], "low"))

    def test_the_where_clause_filters_on_the_action_the_audit_module_writes(self):
        where, params = conflicts_api._where("high", "cmo", 7)
        self.assertEqual(params[0], conflict_audit.AUDIT_ACTION)
        self.assertEqual((len(params), where.count("%s")), (4, 4))
        self.assertEqual(conflicts_api._where(None, None, None)[1], [conflict_audit.AUDIT_ACTION])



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
TAG_QUERY = "conflicttest-question-7f3a"  # its hash is the targetId of every row this class creates, so cleanup is exact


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
        target = conflict_audit.build_details(sample_report(), TAG_QUERY, [])["query_hash"]
        with db.transaction() as conn:
            conn.cursor().execute('DELETE FROM "AdminAuditLog" WHERE "action" = %s AND "targetId" = %s', (conflict_audit.AUDIT_ACTION, target))

    def test_a_real_row_is_written_read_back_and_filtered(self):
        before = self.client.get(URL, headers=HEADERS).json()["total"]
        report = sample_report()
        row_id = asyncio.run(conflict_audit.log_conflict(report, TAG_QUERY, ["cao", "cmo"]))
        self.assertIsNotNone(row_id)
        self.assertEqual(report.audit_id, row_id)
        body = self.client.get(URL, headers=HEADERS).json()
        self.assertEqual(body["total"], before + 1)
        mine = next(i for i in body["items"] if i["id"] == row_id)
        self.assertEqual((mine["severity"], mine["agent_roles"], mine["conflict_count"]), ("high", ["cao", "cmo"], 2))
        self.assertEqual({c["claim_a"]["content"] for c in mine["conflicts"]}, {"Expand to Vietnam.", "Yields will reach 8 kg/m3."})
        self.assertTrue(mine["timestamp"].endswith("Z"))
        # the real jsonb filters
        ids = lambda params: {i["id"] for i in self.client.get(URL + params, headers=HEADERS).json()["items"]}  # noqa: E731
        self.assertIn(row_id, ids("?severity=high"))
        self.assertNotIn(row_id, ids("?severity=low"))
        self.assertIn(row_id, ids("?agent=cmo"))
        self.assertIn(row_id, ids("?agent=cao&days=1"))
        self.assertNotIn(row_id, ids("?agent=cso"))
        self.assertNotIn(row_id, ids("?agent=cmo&severity=medium"))

    def test_only_this_action_is_listed(self):
        with db.transaction() as conn:
            conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),NOW())',
                                  ("conflicttest", "some_other_action", "X", "conflicttest-other", json.dumps({"severity": "high", "agent_roles": ["cmo"]})))
        try:
            ids = {i["id"] for i in self.client.get(URL + "?limit=100", headers=HEADERS).json()["items"]}
            with db.transaction() as conn:
                cur = conn.cursor()
                cur.execute('SELECT "id" FROM "AdminAuditLog" WHERE "targetId" = %s', ("conflicttest-other",))
                other = str(db.fetch_all(cur)[0]["id"])
            self.assertNotIn(other, ids)
        finally:
            with db.transaction() as conn:
                conn.cursor().execute('DELETE FROM "AdminAuditLog" WHERE "targetId" = %s', ("conflicttest-other",))


if __name__ == "__main__":
    unittest.main()

