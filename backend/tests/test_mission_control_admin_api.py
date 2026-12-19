"""
The four Mission Control ADMIN read endpoints (backend/docs/mission_control_apis_design.md):

    GET /api/admin/escalations   GET /api/admin/token-ledger   GET /api/admin/audit   GET /api/admin/agents/status

    cd backend; python -m unittest tests.test_mission_control_admin_api

Two groups. (1) The HTTP API with the store replaced by in-memory stand-ins: the gate, the response shapes, validation, the allowlist, fail-closed (503) and "no text leaves".
(2) The REAL SQL against the LOCAL database only (skipped unless it is reachable and has the tables; never Neon). Every row group 2 makes carries the TAG and is deleted afterwards.
What these tests cannot show: that the SQL runs on the production database, which was not touched.
"""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.api.admin import common  # noqa: E402
from app.governance import admin_store, db, kill_switch  # noqa: E402
from app.main import app  # noqa: E402

KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
URLS = ("/api/admin/escalations", "/api/admin/token-ledger", "/api/admin/audit", "/api/admin/agents/status")
WHEN = datetime(2026, 12, 3, 9, 30, 15)
BOOM = RuntimeError("password=hunter2 host=db.internal")


class FakeWorld:
    """What the store would answer, and a record of what was asked."""

    def __init__(self):
        self.calls, self.fail, self.killed, self.kill_error = [], None, {}, None
        self.audit = ([{"id": 9, "actorId": "mission-control", "action": "agent_kill", "targetType": "Agent", "targetId": "dr_aqua",
                        "details": {"killedAt": "2026-12-02T06:18:20", "secret_note": "CANARY-DETAIL"}, "ipAddress": "10.1.2.3", "timestamp": WHEN}], 1, None)
        self.usage = ({"runs": 3, "api_calls": 4, "input_tokens": Decimal(300), "output_tokens": Decimal(90), "thinking_tokens": Decimal(0), "cost_usd": Decimal("0.0350"),
                       "rows_missing_cost": 0, "success": 2, "failed": 1, "blocked": 0},
                      [{"k": "cao", "runs": 3, "api_calls": 4, "input_tokens": Decimal(300), "output_tokens": Decimal(90), "thinking_tokens": Decimal(0),
                        "cost_usd": Decimal("0.0350"), "rows_missing_cost": 0, "success": 2, "failed": 1, "blocked": 0}],
                      {"rows": 2, "total_amount": 150, "by_kind": {"negative_donation_immediate": 150}})
        self.health = ({"cao": {"agentId": "cao", "resetEpoch": 2, "lastReset": WHEN, "constitutionalViolations": 1}},
                       {"cao": {"agentId": "cao", "last_activity": WHEN, "runs": 5, "success": 4, "failed": 1, "blocked": 0, "pending_authorizations": 2}})
        self.escalations = {"rows": {}, "counts": dict.fromkeys(admin_store.ESCALATION_KINDS, 0), "listed": dict.fromkeys(admin_store.ESCALATION_KINDS, 0), "unread": 0}

    async def _run(self, name, answer, kwargs):
        self.calls.append((name, kwargs))
        if self.fail:
            raise self.fail
        return answer

    async def list_admin_audit(self, **kw):
        return await self._run("audit", self.audit, kw)

    async def usage_summary(self, **kw):
        return await self._run("usage", self.usage, kw)

    async def agent_health(self, ids, since):
        return await self._run("health", self.health, {"ids": ids, "since": since})

    async def list_escalations(self, **kw):
        return await self._run("escalations", self.escalations, kw)

    async def killed_agents(self, ids):
        self.calls.append(("kill_state", {"ids": ids}))
        if self.kill_error:
            raise self.kill_error
        return self.killed


class AdminCase(unittest.TestCase):
    def setUp(self):
        self.world = FakeWorld()
        env = {"INTERNAL_ADMIN_KEY": KEY, "INTERNAL_CAO_KEY": "cao-secret-value-1", "INTERNAL_COO_KEY": ""}
        for patcher in (mock.patch.dict(os.environ, env), mock.patch.object(db, "is_configured", return_value=True), mock.patch("builtins.print"),
                        mock.patch.object(admin_store, "list_admin_audit", self.world.list_admin_audit), mock.patch.object(admin_store, "usage_summary", self.world.usage_summary),
                        mock.patch.object(admin_store, "agent_health", self.world.agent_health), mock.patch.object(admin_store, "list_escalations", self.world.list_escalations),
                        mock.patch.object(kill_switch, "killed_agents", self.world.killed_agents)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def get(self, url, headers=HEADERS, **params):
        return self.client.get(url, headers=headers, params=params)



# ================================================================================================ 1a. THE GATE (all four)
class GateTests(AdminCase):
    def test_without_the_admin_key_every_endpoint_is_a_401_and_the_store_is_not_touched(self):
        for url in URLS:
            for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
                self.assertEqual(self.get(url, headers).status_code, 401, (url, headers))
        self.assertEqual(self.world.calls, [])

    def test_no_other_internal_key_opens_any_of_them(self):
        env = {"INTERNAL_COUNCIL_KEY": "council-key-aaaa", "INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_ORCHESTRATION_KEY": "orc-key-aaaa"}
        with mock.patch.dict(os.environ, env):
            for url in URLS:
                for header, value in (("X-Internal-Council-Key", "council-key-aaaa"), ("X-Internal-COO-Key", "coo-key-aaaa"), ("X-Internal-CAO-Key", "cao-secret-value-1"),
                                      ("X-Internal-Admin-Key", "council-key-aaaa"), ("X-Internal-Admin-Key", "cao-secret-value-1")):
                    self.assertEqual(self.get(url, {header: value}).status_code, 401, (url, header))
        self.assertEqual(self.world.calls, [])

    def test_no_key_configured_on_the_server_is_a_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            for url in URLS:
                self.assertEqual(self.get(url).status_code, 503, url)
        self.assertEqual(self.world.calls, [])

    def test_the_key_is_checked_before_the_handler_looks_at_any_value(self):
        # FastAPI's own type and range check (an int that is not a number, a limit out of range) runs before any handler, here as on /api/audit-logs.
        # Everything the handlers validate themselves (kind, group_by, risk_level, agent_id, dates) must wait for the key.
        for url in URLS:
            bad = {"kind": "zzz", "group_by": "zzz", "risk_level": "zzz", "agent_id": "ZZZ;", "start_date": "yesterday", "action": "a b"}
            self.assertEqual(self.get(url, {}, **bad).status_code, 401, url)
            self.assertEqual(self.get(url, {"X-Internal-Admin-Key": "wrong"}, **bad).status_code, 401, url)
        self.assertEqual(self.world.calls, [])

    def test_they_only_read_and_need_no_admin_id(self):
        for url in URLS:
            self.assertEqual(self.get(url).status_code, 200, url)
            for method in ("post", "put", "patch", "delete"):
                self.assertEqual(getattr(self.client, method)(url, headers=HEADERS).status_code, 405, (url, method))

    def test_a_database_that_is_not_configured_is_a_503_not_an_empty_answer(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            for url in URLS:
                self.assertEqual(self.get(url).status_code, 503, url)
        self.assertEqual(self.world.calls, [])

    def test_a_store_failure_is_a_503_that_never_carries_the_driver_text(self):
        self.world.fail = BOOM
        for url in URLS:
            response = self.get(url)
            self.assertEqual(response.status_code, 503, url)
            self.assertNotIn("hunter2", response.text)
            self.assertNotIn("db.internal", response.text)

    def test_a_missing_table_or_column_says_a_migration_is_missing_and_not_that_nothing_is_there(self):
        self.world.fail = Exception({"C": "42703", "M": 'column "executionMeta" does not exist'})
        body = self.get("/api/admin/token-ledger").json()["detail"]
        self.assertIn("migration", body)
        self.assertIn("does not mean there is nothing to report", body)
        self.assertNotIn("executionMeta", body)


# ================================================================================================ 1b. GET /api/admin/audit
class AuditTests(AdminCase):
    URL = "/api/admin/audit"

    def test_the_shape_and_the_details_allowlist(self):
        self.world.audit = ([
            {"id": 9, "actorId": "mission-control", "action": "agent_kill", "targetType": "Agent", "targetId": "dr_aqua",
             "details": {"killedAt": "2026-12-02T06:18:20", "secret_note": "CANARY-DETAIL"}, "ipAddress": "10.1.2.3", "timestamp": WHEN},
            {"id": 8, "actorId": "ai_coo", "action": "coo_task_decision", "targetType": "AgentAuditLog", "targetId": "5",
             "details": json.dumps({"reasoning": "CANARY-FREE-TEXT"}), "ipAddress": None, "timestamp": WHEN},
            {"id": 7, "actorId": "ai_coo", "action": "executive_queue", "targetType": "FetchRequest", "targetId": "3",
             "details": {"action": "add", "request_id": 3, "ok": True, "note": "CANARY-NOTE"}, "ipAddress": None, "timestamp": WHEN},
        ], 3, None)
        body = self.get(self.URL).json()
        self.assertEqual(set(body), {"items", "total", "limit", "offset", "period", "summary"})
        self.assertEqual((body["total"], body["limit"], body["offset"]), (3, 50, 0))
        first, second, third = body["items"]
        self.assertEqual(set(first), {"id", "actor_id", "action", "target_type", "target_id", "details", "details_redacted", "ip_address", "timestamp"})
        self.assertEqual((first["details"], first["details_redacted"], first["timestamp"]), ({"killedAt": "2026-12-02T06:18:20"}, False, "2026-12-03T09:30:15Z"))
        self.assertEqual((second["details"], second["details_redacted"]), (None, True))  # an action that is not on the list is withheld whole
        self.assertEqual(third["details"], {"action": "add", "request_id": 3, "ok": True})  # only the allowed keys of an allowed action
        for canary in ("CANARY-DETAIL", "CANARY-FREE-TEXT", "CANARY-NOTE"):
            self.assertNotIn(canary, json.dumps(body))

    def test_without_a_start_date_the_window_is_the_last_30_days_and_says_so(self):
        body = self.get(self.URL).json()
        self.assertTrue(body["period"]["defaulted"])
        start = self.world.calls[0][1]["start"]
        self.assertAlmostEqual((common.now_utc() - start).total_seconds(), 30 * 86400, delta=60)
        body = self.get(self.URL, start_date="2026-11-01", end_date="2026-11-10").json()
        self.assertEqual(body["period"], {"start": "2026-11-01T00:00:00Z", "end": "2026-11-11T00:00:00Z", "defaulted": False})

    def test_the_filters_and_the_paging_reach_the_store(self):
        self.get(self.URL, actor_id="mission-control", action="agent_kill", target_type="Agent", target_id="dr_aqua", limit=5, offset=10, summary="true")
        kw = self.world.calls[0][1]
        self.assertEqual((kw["actor_id"], kw["action"], kw["target_type"], kw["target_id"], kw["limit"], kw["offset"], kw["summary"]),
                         ("mission-control", "agent_kill", "Agent", "dr_aqua", 5, 10, True))

    def test_the_summary_is_passed_through(self):
        self.world.audit = ([], 0, {"by_action": {"agent_kill": 3}, "by_actor": {"mission-control": 3}})
        self.assertEqual(self.get(self.URL, summary="true").json()["summary"], {"by_action": {"agent_kill": 3}, "by_actor": {"mission-control": 3}})

    def test_bad_parameters_are_a_422_and_the_store_is_not_touched(self):
        for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"action": "drop table;"}, {"target_type": "a b"}, {"actor_id": "x y"}, {"target_id": "a/b"},
                       {"start_date": "yesterday"}, {"end_date": "2026-13-40"}, {"start_date": "2026-11-10", "end_date": "2026-11-01"}):
            self.assertEqual(self.get(self.URL, **params).status_code, 422, params)
        self.assertEqual(self.world.calls, [])


# ================================================================================================ 1c. GET /api/admin/token-ledger
class TokenLedgerTests(AdminCase):
    URL = "/api/admin/token-ledger"

    def test_the_shape_the_numbers_and_the_cost_basis(self):
        body = self.get(self.URL).json()
        self.assertEqual(set(body), {"period", "cost_basis", "totals", "group_by", "groups", "payouts"})
        self.assertEqual(set(body["period"]), {"start", "end", "days"})
        self.assertEqual(body["period"]["days"], 30.0)
        self.assertIn("not token pricing", body["cost_basis"])
        self.assertEqual(body["totals"], {"runs": 3, "api_calls": 4, "input_tokens": 300, "output_tokens": 90, "thinking_tokens": 0, "cost_usd": 0.035,
                                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "cache_hit_rate": 0.0,
                                          "rows_missing_cost": 0, "by_status": {"success": 2, "failed": 1, "blocked_by_kill_switch": 0}})
        self.assertEqual(body["group_by"], "agent")
        self.assertEqual(body["groups"], [{"key": "cao", "runs": 3, "api_calls": 4, "input_tokens": 300, "output_tokens": 90, "thinking_tokens": 0, "cost_usd": 0.035,
                                           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "cache_hit_rate": 0.0,
                                           "failed": 1, "blocked": 0}])

    def test_the_donation_payouts_are_their_own_object_and_never_part_of_the_cost(self):
        body = self.get(self.URL).json()
        self.assertEqual(set(body["payouts"]), {"note", "rows", "total_amount", "by_kind"})
        self.assertIn("different thing from LLM cost", body["payouts"]["note"])
        self.assertEqual(body["totals"]["cost_usd"], 0.035)  # the 150 payout tokens are nowhere in it
        self.assertNotIn("contributor", json.dumps(body).lower())
        self.assertNotIn("payouts", self.get(self.URL, include_payouts="false").json())
        self.assertFalse(self.world.calls[-1][1]["include_payouts"])

    def test_the_period_defaults_to_30_days_and_days_or_dates_set_it(self):
        self.get(self.URL, days=7)
        kw = self.world.calls[-1][1]
        self.assertAlmostEqual((kw["end"] - kw["start"]).total_seconds(), 7 * 86400, delta=1)
        body = self.get(self.URL, start_date="2026-11-01", end_date="2026-11-10", group_by="day", agent_id="cao").json()
        kw = self.world.calls[-1][1]
        self.assertEqual((kw["start"], kw["end"], kw["group_by"], kw["agent_id"]), (datetime(2026, 11, 1), datetime(2026, 11, 11), "day", "cao"))
        self.assertEqual(body["period"], {"start": "2026-11-01T00:00:00Z", "end": "2026-11-11T00:00:00Z", "days": 10.0})

    def test_bad_parameters_are_a_422_and_the_store_is_not_touched(self):
        for params in ({"days": 0}, {"days": 91}, {"group_by": "stage"}, {"agent_id": "CAO; drop"}, {"start_date": "yesterday"}, {"days": 5, "start_date": "2026-11-01"},
                       {"start_date": "2026-11-10", "end_date": "2026-11-01"}, {"start_date": "2025-01-01", "end_date": "2026-11-01"}):
            self.assertEqual(self.get(self.URL, **params).status_code, 422, params)
        self.assertEqual(self.world.calls, [])

    def test_every_group_by_the_design_names_is_accepted(self):
        for group in ("agent", "day", "model", "tier"):
            self.assertEqual(self.get(self.URL, group_by=group).status_code, 200, group)
        self.assertEqual(tuple(admin_store.USAGE_GROUPS), ("agent", "day", "model", "tier"))


# ================================================================================================ 1d. GET /api/admin/agents/status
class StatusTests(AdminCase):
    URL = "/api/admin/agents/status"

    def agents(self, **params):
        return {a["agent_id"]: a for a in self.get(self.URL, **params).json()["agents"]}

    def test_the_shape_of_the_answer_and_of_each_agent(self):
        body = self.get(self.URL).json()
        self.assertEqual(set(body), {"generated_at", "window_hours", "kill_switch", "agents"})
        self.assertEqual((body["window_hours"], body["kill_switch"]), (24, {"readable": True, "killed_count": 0}))
        fields = {"agent_id", "title", "public", "available", "min_tier", "model_tier", "cost_per_query_usd", "max_output_tokens", "key_configured", "state", "killed_at",
                  "killed_by", "reset_epoch", "last_reset", "constitutional_violations", "last_activity_at", "window"}
        for agent in body["agents"]:
            self.assertEqual(set(agent), fields)
            self.assertEqual(set(agent["window"]), {"runs", "success", "failed", "blocked", "pending_authorizations"})
        self.assertEqual([a["agent_id"] for a in body["agents"]], ["cao", "coo", "cto", "cmo", "cso", "cos", "dr_aqua"])

    def test_registry_facts_state_health_and_an_agent_that_was_never_used(self):
        agents = self.agents()
        cao, cto = agents["cao"], agents["cto"]
        self.assertEqual((cao["title"], cao["min_tier"], cao["model_tier"], cao["max_output_tokens"], cao["public"], cao["available"]),
                         ("Chief Aquaculture Officer", "enterprise", "sonnet", 4000, False, True))
        self.assertEqual((cao["state"], cao["reset_epoch"], cao["constitutional_violations"], cao["last_reset"], cao["last_activity_at"]),
                         ("running", 2, 1, "2026-12-03T09:30:15Z", "2026-12-03T09:30:15Z"))
        self.assertEqual(cao["window"], {"runs": 5, "success": 4, "failed": 1, "blocked": 0, "pending_authorizations": 2})
        self.assertEqual((cto["state"], cto["reset_epoch"], cto["last_reset"], cto["last_activity_at"], cto["window"]["runs"]), ("running", 0, None, None, 0))
        self.assertEqual((agents["dr_aqua"]["public"], agents["dr_aqua"]["available"]), (True, False))

    def test_a_killed_agent_shows_who_and_when_and_is_counted(self):
        self.world.killed = {"cmo": {"killed_at": "2026-12-02T06:18:20Z", "killed_by": "mission-control"}}
        body = self.get(self.URL).json()
        cmo = {a["agent_id"]: a for a in body["agents"]}["cmo"]
        self.assertEqual((cmo["state"], cmo["killed_at"], cmo["killed_by"]), ("killed", "2026-12-02T06:18:20Z", "mission-control"))
        self.assertEqual(body["kill_switch"], {"readable": True, "killed_count": 1})

    def test_an_unreadable_kill_state_is_a_503_and_no_agent_is_reported_running(self):
        self.world.kill_error = kill_switch.KillSwitchUnavailable("OperationalError")
        response = self.get(self.URL)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("running\"", response.text)
        self.assertNotIn("OperationalError", response.text)
        self.assertEqual([c[0] for c in self.world.calls], ["kill_state"])  # nothing else was read once the switch could not be

    def test_the_keys_are_reported_as_booleans_and_never_shown(self):
        agents = self.agents()
        self.assertTrue(agents["cao"]["key_configured"])
        self.assertFalse(agents["coo"]["key_configured"])
        self.assertNotIn("cao-secret-value-1", self.get(self.URL).text)

    def test_include_public_and_window_hours(self):
        self.assertNotIn("dr_aqua", self.agents(include_public="false"))
        self.get(self.URL, window_hours=48)
        since = [c for c in self.world.calls if c[0] == "health"][-1][1]["since"]
        self.assertAlmostEqual((common.now_utc() - since).total_seconds(), 48 * 3600, delta=5)
        for params in ({"window_hours": 0}, {"window_hours": 169}):
            self.assertEqual(self.get(self.URL, **params).status_code, 422, params)

    def test_the_status_route_is_a_get_and_does_not_clash_with_the_kill_switch_routes(self):
        paths = app.openapi()["paths"]
        self.assertEqual(sorted(paths["/api/admin/agents/status"]), ["get"])
        self.assertEqual(sorted(paths["/api/admin/agents/{agent_name}/kill"]), ["post"])


# ================================================================================================ 1e. GET /api/admin/escalations
SIG = "sig-" + "a" * 20


def escalation_world(world):
    world.escalations = {
        "rows": {
            "notification": [{"id": 12, "auditId": 345, "agentId": "cto", "title": "Deploy the  login patch  sk-ant-api03-" + "x" * 40, "riskLevel": "critical",
                              "status": "unread", "createdAt": WHEN}],
            "authorization": [{"id": 346, "agentId": "cmo", "timestamp": WHEN - timedelta(hours=1), "title": "Publish the launch post", "risk_level": "high"}],
            "council": [{"id": "5b1c0b3e-0000-4000-8000-000000000001", "status": "ESCALATED_TO_CEO", "created": WHEN - timedelta(hours=2)}],
            "donation": [{"signature": SIG, "riskLevel": "medium", "status": "pending_escalation", "createdAt": WHEN - timedelta(hours=3)}],
        },
        "counts": {"notification": 1, "authorization": 2, "council": 1, "donation": 1},
        "listed": {"notification": 1, "authorization": 1, "council": 1, "donation": 1},
        "unread": 1,
    }


class EscalationTests(AdminCase):
    URL = "/api/admin/escalations"

    def setUp(self):
        super().setUp()
        escalation_world(self.world)

    def test_the_merged_feed_has_every_kind_newest_first_with_the_documented_shape(self):
        body = self.get(self.URL).json()
        self.assertEqual(set(body), {"items", "total", "counts_by_kind", "unread_notifications", "limit", "offset"})
        self.assertEqual((body["total"], body["limit"], body["offset"], body["unread_notifications"]), (4, 20, 0, 1))
        self.assertEqual(body["counts_by_kind"], {"notification": 1, "authorization": 2, "council": 1, "donation": 1})  # 2: one is already under a notification
        self.assertEqual([i["kind"] for i in body["items"]], ["notification", "authorization", "council", "donation"])
        for item in body["items"]:
            self.assertEqual(set(item), {"kind", "id", "ref", "agent_id", "title", "risk_level", "status", "created_at", "decide_via"})
        note, auth, council, donation = body["items"]
        self.assertEqual((note["id"], note["ref"], note["agent_id"], note["risk_level"], note["status"], note["decide_via"]),
                         ("ceo_notification:12", {"notification_id": 12, "audit_id": 345}, "cto", "critical", "unread", "POST /api/authorization/345/approve"))
        self.assertEqual((auth["id"], auth["ref"], auth["status"], auth["decide_via"]), ("audit:346", {"audit_id": 346}, "Pending", "POST /api/authorization/346/approve"))
        self.assertEqual((council["id"], council["status"], council["decide_via"], council["title"]), ("council:5b1c0b3e-0000-4000-8000-000000000001", "ESCALATED_TO_CEO", None, None))
        self.assertEqual((donation["ref"], donation["decide_via"], donation["agent_id"]), ({"signature": SIG}, f"PATCH /api/donations/negative/{SIG}/approve", None))

    def test_titles_are_tidied_capped_and_have_secrets_masked(self):
        self.world.escalations["rows"]["notification"][0]["title"] = "Deploy  the\n patch " + "sk-ant-api03-" + "x" * 40 + " " + "w" * 400
        title = self.get(self.URL).json()["items"][0]["title"]
        self.assertLessEqual(len(title), 200)
        self.assertNotIn("sk-ant-api03", title)
        self.assertTrue(title.startswith("Deploy the patch "))

    def test_paging_slices_the_merged_feed_and_total_counts_every_listed_item(self):
        body = self.get(self.URL, limit=2, offset=1).json()
        self.assertEqual([i["kind"] for i in body["items"]], ["authorization", "council"])
        self.assertEqual((body["total"], body["limit"], body["offset"]), (4, 2, 1))
        self.assertEqual(self.world.calls[-1][1]["cap"], 3)  # each source is read only as far as the page needs

    def test_kind_and_the_filters_reach_the_store(self):
        self.get(self.URL, kind="council", risk_level="high", agent_id="cto")
        kw = self.world.calls[-1][1]
        self.assertEqual((kw["kinds"], kw["risk_level"], kw["agent_id"]), (["council"], "high", "cto"))
        self.get(self.URL)
        self.assertEqual(self.world.calls[-1][1]["kinds"], ["notification", "authorization", "council", "donation"])

    def test_nothing_pending_is_an_empty_list_with_zero_counts_and_not_an_error(self):
        self.world.escalations = FakeWorld().escalations
        response = self.get(self.URL)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["items"], body["total"], body["unread_notifications"]), ([], 0, 0))

    def test_no_question_answer_memo_or_donor_text_is_in_the_feed(self):
        self.world.escalations["rows"]["council"][0]["query"] = "CANARY-QUERY"
        self.world.escalations["rows"]["donation"][0]["contributorId"] = "CANARY-DONOR"
        self.world.escalations["rows"]["donation"][0]["donationData"] = {"x": "CANARY-DATA"}
        self.world.escalations["rows"]["authorization"][0]["response"] = "CANARY-RESPONSE"
        text = self.get(self.URL).text
        for canary in ("CANARY-QUERY", "CANARY-DONOR", "CANARY-DATA", "CANARY-RESPONSE"):
            self.assertNotIn(canary, text)

    def test_bad_parameters_are_a_422_and_the_store_is_not_touched(self):
        for params in ({"kind": "memory"}, {"risk_level": "urgent"}, {"agent_id": "CTO; drop"}, {"limit": 0}, {"limit": 101}, {"offset": -1}):
            self.assertEqual(self.get(self.URL, **params).status_code, 422, params)
        self.assertEqual(self.world.calls, [])


# ================================================================================================ 2. THE REAL SQL (local database only)
from tests.test_mission_control_api import LOCAL_URL, _sql  # noqa: E402

TAG = "mcadmin"


def _ready():
    if not LOCAL_URL:
        return False
    with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
        try:
            for table in ("AgentAuditLog", "AdminAuditLog", "AgentState", "CeoNotification", "CouncilSessionLog", "NegativeDonationStaging", "TokenLedger"):
                _sql(f'SELECT 1 FROM "{table}" LIMIT 1')
            _sql('SELECT "executionMeta","humanActionAt" FROM "AgentAuditLog" LIMIT 1')
            _sql('SELECT "killedAt" FROM "AgentState" LIMIT 1')
            return True
        except Exception:
            return False


REAL_DB = _ready()
ADMIN_REQUEST = {"action_summary": TAG + " publish the post", "risk_level": "high", "status": "pending_human_approval", "executed": False}


def _clean():
    _sql('DELETE FROM "AdminAuditLog" WHERE "actorId" = %s', (TAG,))
    _sql('DELETE FROM "AgentAuditLog" WHERE "userId" = %s', (TAG,))
    _sql('DELETE FROM "CeoNotification" WHERE "title" LIKE %s', (TAG + "%",))
    _sql('DELETE FROM "CouncilSessionLog" WHERE "query" LIKE %s', (TAG + "%",))
    _sql('DELETE FROM "NegativeDonationStaging" WHERE "signature" LIKE %s', (TAG + "%",))
    _sql('DELETE FROM "TokenLedger" WHERE "contributorId" = %s', (TAG,))


def _audit_row(agent, meta=None, request=None, human="Pending", ts="2026-01-15 10:00:00"):
    return _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","sourcesCited","reasoningChain","executionMeta",'
                '"authorizationRequest","humanAction","timestamp") VALUES (%s,%s,%s,%s,90,CAST(\'{}\' AS text[]),CAST(\'{}\' AS text[]),CAST(%s AS jsonb),CAST(%s AS jsonb),'
                'CAST(%s AS "HumanAction"),%s) RETURNING "id"',
                (agent, TAG, TAG + " q", "resp", None if meta is None else json.dumps(meta), None if request is None else json.dumps(request), human, ts))[0]["id"]


def _meta(cost, status="success", attempts=1, tin=100, tout=30, model="m1", tier="internal"):
    return {"status": status, "cost_usd": cost, "attempts": attempts, "input_tokens": tin, "output_tokens": tout, "thinking_tokens": 0, "model": model, "user_tier": tier}


@unittest.skipUnless(REAL_DB, "needs the LOCAL prisma dev database with every table the admin reports read. It never runs against Neon.")
class RealSqlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL})
        patcher.start()
        self.addCleanup(patcher.stop)
        _clean()
        self.addCleanup(_clean)
        self.start, self.end = datetime(2026, 1, 1), datetime(2026, 2, 1)

    async def test_token_ledger_sums_only_execution_meta_and_keeps_payouts_apart(self):
        _audit_row("cao", _meta(0.01, attempts=2, tin=100, tout=30))
        _audit_row("cao", _meta(0.02, status="failed", attempts=1, tin=50, tout=0))
        _audit_row("coo", _meta(0.005, model="m2", tier="pro"))
        _audit_row("coo", None)  # an ordinary answer: no executionMeta, so no cost row
        _audit_row("cto", _meta(0.0, status="blocked_by_kill_switch", attempts=0, tin=0, tout=0))
        _sql('INSERT INTO "TokenLedger" ("id","contributorId","donationSignature","amount","kind","createdAt") VALUES (gen_random_uuid()::text,%s,%s,40,%s,%s)',
             (TAG, TAG + "-s1", "negative_donation_immediate", "2026-01-10 00:00:00"))
        totals, groups, payouts = await admin_store.usage_summary(start=self.start, end=self.end, agent_id=None, group_by="agent", include_payouts=True)
        mine = {g["k"]: g for g in groups if g["k"] in ("cao", "coo", "cto")}
        self.assertEqual((int(mine["cao"]["runs"]), int(mine["cao"]["api_calls"]), float(mine["cao"]["cost_usd"]), int(mine["cao"]["failed"])), (2, 3, 0.03, 1))
        self.assertEqual((int(mine["coo"]["runs"]), float(mine["coo"]["cost_usd"])), (1, 0.005))  # the row without executionMeta is not counted
        self.assertEqual((int(mine["cto"]["blocked"]), float(mine["cto"]["cost_usd"])), (1, 0.0))
        self.assertGreaterEqual(int(totals["runs"]), 4)
        self.assertGreaterEqual(payouts["total_amount"], 40)  # the payout is read, but only from TokenLedger
        self.assertGreaterEqual(payouts["by_kind"]["negative_donation_immediate"], 40)
        _, _, no_payouts = await admin_store.usage_summary(start=self.start, end=self.end, agent_id="cao", group_by="model", include_payouts=False)
        self.assertIsNone(no_payouts)
        _, by_model, _ = await admin_store.usage_summary(start=self.start, end=self.end, agent_id="coo", group_by="model", include_payouts=False)
        self.assertEqual([g["k"] for g in by_model], ["m2"])
        _, by_day, _ = await admin_store.usage_summary(start=self.start, end=self.end, agent_id="cao", group_by="day", include_payouts=False)
        self.assertEqual([g["k"] for g in by_day], ["2026-01-15"])
        _, outside, _ = await admin_store.usage_summary(start=datetime(2026, 3, 1), end=datetime(2026, 4, 1), agent_id="cao", group_by="agent", include_payouts=False)
        self.assertEqual(outside, [])

    async def test_admin_audit_filters_pages_and_summarises(self):
        for n, action in enumerate(("agent_kill", "agent_restore", "agent_kill")):
            _sql('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s)',
                 (TAG, action, "Agent", "cao", json.dumps({"killedAt": "x"}), f"2026-01-1{n} 08:00:00"))
        kw = dict(actor_id=TAG, action=None, target_type=None, target_id=None, start=None, end=None, limit=50, offset=0, summary=True)
        rows, total, grouped = await admin_store.list_admin_audit(**kw)
        self.assertEqual((total, [r["action"] for r in rows]), (3, ["agent_kill", "agent_restore", "agent_kill"]))  # newest first
        self.assertEqual((grouped["by_action"], grouped["by_actor"]), ({"agent_kill": 2, "agent_restore": 1}, {TAG: 3}))
        rows, total, grouped = await admin_store.list_admin_audit(**{**kw, "action": "agent_kill", "limit": 1, "offset": 1, "summary": False})
        self.assertEqual((total, len(rows), grouped), (2, 1, None))
        rows, total, _ = await admin_store.list_admin_audit(**{**kw, "start": datetime(2026, 1, 11), "end": datetime(2026, 1, 12)})
        self.assertEqual((total, [r["action"] for r in rows]), (1, ["agent_restore"]))  # start inclusive, end exclusive

    async def test_escalations_read_the_four_sources_and_do_not_list_a_notified_authorization_twice(self):
        notified = _audit_row("cto", request={**ADMIN_REQUEST, "risk_level": "critical"})
        plain = _audit_row("cmo", request=ADMIN_REQUEST)
        _audit_row("cmo", request=ADMIN_REQUEST, human="Approved")  # decided: not pending
        _sql('INSERT INTO "CeoNotification" ("auditId","agentId","title","explanation","riskLevel","status") VALUES (%s,%s,%s,%s,%s,%s)',
             (notified, "cto", TAG + " critical", "why", "critical", "unread"))
        _sql('INSERT INTO "CeoNotification" ("agentId","title","explanation","riskLevel","status") VALUES (%s,%s,%s,%s,%s)', ("cto", TAG + " done", "why", "low", "resolved"))
        _sql('INSERT INTO "CouncilSessionLog" ("id","query","participatingAgents","selectionRationale","status") VALUES (gen_random_uuid()::text,%s,CAST(\'{}\' AS text[]),\'r\','
             'CAST(\'ESCALATED_TO_CEO\' AS "CouncilStatus"))', (TAG + " council",))
        _sql('INSERT INTO "NegativeDonationStaging" ("signature","donationData","status","riskLevel","tokenPayoutImmediate","tokenPayoutDelayed","challengeWindowEnd") '
             'VALUES (%s,CAST(\'{}\' AS jsonb),CAST(%s AS "NegativeDonationStatus"),%s,0,0,%s)', (TAG + "-sig", "pending_escalation", "medium", "2026-02-01 00:00:00"))
        found = await admin_store.list_escalations(kinds=list(admin_store.ESCALATION_KINDS), risk_level=None, agent_id=None, cap=200)
        ids = {k: [r.get("id") or r.get("signature") for r in rows] for k, rows in found["rows"].items()}
        self.assertIn(plain, ids["authorization"])
        self.assertNotIn(notified, ids["authorization"])  # already shown through its notification
        self.assertGreaterEqual(found["counts"]["authorization"] - found["listed"]["authorization"], 1)  # but still counted
        self.assertEqual([r["title"] for r in found["rows"]["notification"] if r["title"].startswith(TAG)], [TAG + " critical"])  # the resolved one is not open
        self.assertIn(TAG + "-sig", ids["donation"])
        self.assertTrue(any(r["status"] == "ESCALATED_TO_CEO" for r in found["rows"]["council"]))
        only = await admin_store.list_escalations(kinds=["donation"], risk_level="medium", agent_id=None, cap=200)
        self.assertEqual(list(only["rows"]), ["donation"])
        mine = await admin_store.list_escalations(kinds=list(admin_store.ESCALATION_KINDS), risk_level=None, agent_id="cmo", cap=200)
        self.assertEqual((mine["counts"]["council"], mine["counts"]["donation"]), (0, 0))  # a session or a donation has no agent

    async def test_agent_health_counts_the_window_and_pending_authorizations(self):
        # The window has no upper bound, so rows already in the local database count too: measure the CHANGE the rows below make.
        since = datetime(2026, 1, 15)
        _, base = await admin_store.agent_health(["cao"], since)
        base = base.get("cao") or {}
        count = lambda row, key: int(row.get(key) or 0)  # noqa: E731
        _audit_row("cao", _meta(0.01), ts="2026-01-15 10:00:00")
        _audit_row("cao", _meta(0.01, status="failed"), ts="2026-01-15 11:00:00")
        _audit_row("cao", _meta(0.01), ts="2025-12-01 10:00:00")  # outside the window
        _audit_row("cao", request=ADMIN_REQUEST, ts="2025-11-01 10:00:00")  # pending, whenever it was raised
        _, activity = await admin_store.agent_health(["cao"], since)
        row = activity["cao"]
        self.assertEqual([count(row, k) - count(base, k) for k in ("runs", "success", "failed", "blocked")], [2, 1, 1, 0])
        self.assertEqual(count(row, "pending_authorizations") - count(base, "pending_authorizations"), 1)  # the old pending one counts: not limited to the window
        self.assertGreaterEqual(row["last_activity"], datetime(2026, 1, 15, 11))

    async def test_the_four_endpoints_answer_200_against_the_real_database_and_never_write(self):
        _audit_row("cao", _meta(0.01))
        tables = ("AdminAuditLog", "AgentAuditLog", "AgentState")
        before = [_sql(f'SELECT COUNT(*) AS n FROM "{t}"')[0]["n"] for t in tables]
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY}), mock.patch("builtins.print"):
            client = TestClient(app)
            for url in URLS:
                response = client.get(url, headers=HEADERS)
                self.assertEqual(response.status_code, 200, (url, response.text[:200]))
        self.assertEqual(before, [_sql(f'SELECT COUNT(*) AS n FROM "{t}"')[0]["n"] for t in tables])  # a read leaves no row behind


# ================================================================================================ 3. THE ALLOWLIST AND THE WRITERS
FREE_TEXT_EXEMPTIONS = {("cto_draft_doc_update", "reasoning"), ("coo_approve_doc_update", "reasoning"), ("coo_reject_doc_update", "reasoning")}  # B-073 Parts 1 and 2, by the owner's decision


class AllowlistTests(unittest.TestCase):
    def test_an_unlisted_action_is_withheld_whole_and_a_listed_one_keeps_only_its_keys(self):
        self.assertEqual(admin_store.present_details("coo_task_decision", {"a": 1}), (None, True))
        self.assertEqual(admin_store.present_details(None, {"a": 1}), (None, True))
        self.assertEqual(admin_store.present_details("agent_kill", {"killedAt": "t", "x": "y"}), ({"killedAt": "t"}, False))
        self.assertEqual(admin_store.present_details("agent_kill", None), (None, False))
        self.assertEqual(admin_store.present_details("memory_status_change", json.dumps({"from": "a", "to": "b", "reason": "free text"})), ({"from": "a", "to": "b"}, False))

    def test_long_text_in_an_allowed_key_is_cut(self):
        shown, _ = admin_store.present_details("agent_kill", {"killedAt": "z" * 1000})
        self.assertEqual(len(shown["killedAt"]), admin_store.MAX_DETAIL_TEXT)

    def test_no_allowed_key_is_one_known_to_carry_free_text(self):
        free_text = ("note", "reason", "reasoning", "query", "response", "text", "insight", "context", "memo", "title", "explanation")
        # THREE deliberate, owner-approved exemptions (B-073): the ``reasoning`` of the documentation automator's own decisions is shown on exactly these actions: the CTO's draft (Part 1) and the COO's
        # approve and reject (Part 2). It is the executives' own words about documentation (never a user's question or answer), the writers refuse reasoning that holds a real key
        # (doc_automator.parse_draft, doc_review_tools.review_documentation_draft), it is cut to MAX_DETAIL_TEXT here, and the rows hold no diff and no draft body. Any OTHER action or key with
        # free text still fails this test, and the test below pins that the exemption is exactly these three pairs.
        exempt = FREE_TEXT_EXEMPTIONS
        for action, keys in admin_store.DETAIL_KEYS.items():
            for key in keys:
                if (action, key) not in exempt:
                    self.assertNotIn(key, free_text, (action, key))

    def test_the_free_text_exemption_is_exactly_these_three_pairs_and_no_other_key_is_exempt(self):
        free_text = ("note", "reason", "reasoning", "query", "response", "text", "insight", "context", "memo", "title", "explanation")
        found = {(action, key) for action, keys in admin_store.DETAIL_KEYS.items() for key in keys if key in free_text}
        self.assertEqual(found, FREE_TEXT_EXEMPTIONS)
        self.assertEqual({key for _, key in found}, {"reasoning"})  # only ``reasoning``: no other free-text key is allowed anywhere

    def test_every_action_a_writer_uses_is_either_listed_or_deliberately_withheld(self):
        withheld = {"coo_task_decision", "coo_memory_promotion"}  # their details carry the COO's own words
        for action in ("agent_reset", "agent_kill", "agent_restore", "memory_status_change", "memory_decision", "council_governance", "executive_queue", "executive_read",
                       "executive_memory", "task_event", "coo_oversight"):
            self.assertIn(action, admin_store.DETAIL_KEYS, action)
        for action in withheld:
            self.assertNotIn(action, admin_store.DETAIL_KEYS, action)
        for path, action in (("agents/coo_tools.py", "coo_task_decision"), ("agents/coo_tools.py", "coo_memory_promotion"), ("agents/knowledge_queue.py", "executive_queue"),
                             ("agents/exec_tools.py", "executive_read"), ("agents/memory_tools.py", "executive_memory"), ("governance/task_events.py", "coo_oversight"),
                             ("memory/controller.py", "memory_status_change"), ("agents/council_governance.py", "council_governance")):
            self.assertIn(action, (BACKEND_DIR / "app" / path).read_text(encoding="utf-8"), (path, action))  # the name a writer really uses

    def test_the_admin_store_reports_issue_no_write_statement(self):
        import inspect

        text = inspect.getsource(admin_store).split("Mission Control ADMIN REPORTS (read-only)", 1)[1].upper()
        for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "ALTER ", "TRUNCATE "):
            self.assertNotIn(word, text, word)


if __name__ == "__main__":
    unittest.main()









