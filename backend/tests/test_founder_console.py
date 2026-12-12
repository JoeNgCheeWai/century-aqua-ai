"""
Tests for the founder console feed (app/api/founder_console.py, app/governance/console_store.py):

    GET /api/agents/status    GET /api/system/pulse    GET /api/audit/recent   (INTERNAL_FOUNDER_KEY)
    GET /api/boardroom/pending                                                  (INTERNAL_CEO_KEY)

    cd backend; python -m unittest tests.test_founder_console

Three groups. (1) The HTTP API on the real app with the database reads replaced by an in-memory fake: keys, the 100-per-minute limit per key, every response shape, what must NOT appear in a
response, failures. (2) The SQL the store sends, captured with a fake connection: SELECT only, newest first, never the whole ``details`` column. (3) The REAL SQL against the LOCAL database
only (the `prisma dev` server; skipped otherwise, never Neon): every row it makes is tagged and removed.

What these tests cannot show: that the SQL runs on the production database (Neon), or that real traffic stays under the limit.
"""

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import council  # noqa: E402
from app.api import boardroom, founder_console as fc  # noqa: E402
from app.governance import console_store, db  # noqa: E402
from app.governance.rate_limit import console_limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402

FOUNDER_KEY, CEO_KEY = "founder-key-for-tests", "ceo-key-for-tests"
FOUNDER = {"X-Internal-Founder-Key": FOUNDER_KEY}
CEO = {"X-Internal-CEO-Key": CEO_KEY}
FOUNDER_URLS = ("/api/agents/status", "/api/system/pulse", "/api/audit/recent")
PENDING_URL = "/api/boardroom/pending"
OTHER_KEYS = {"INTERNAL_ADMIN_KEY": ("X-Internal-Admin-Key", "admin-key-aaaa"), "INTERNAL_COUNCIL_KEY": ("X-Internal-Council-Key", "council-key-aaaa"),
              "INTERNAL_BOARDROOM_KEY": ("X-Internal-Boardroom-Key", "board-key-aaaa"), "INTERNAL_CAO_KEY": ("X-Internal-CAO-Key", "cao-key-aaaa")}
FAKE_SECRET = "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0"  # shaped like a provider key: the masker must catch it


class FakeStore:
    """The store's three reads, in memory. ``calls`` records what the endpoints asked for."""

    def __init__(self):
        self.activity, self.running, self.pulse, self.events, self.calls, self.fail = {}, [], (0, 0, 0), [], [], None

    async def agent_snapshot(self, agent_ids, now):
        self.calls.append(("agent_snapshot", list(agent_ids)))
        if self.fail:
            raise self.fail
        return self.activity, self.running

    async def pulse_numbers(self, day_start, month_start):
        self.calls.append(("pulse_numbers", day_start, month_start))
        if self.fail:
            raise self.fail
        return self.pulse

    async def recent_events(self, limit):
        self.calls.append(("recent_events", limit))
        if self.fail:
            raise self.fail
        return self.events[:limit]


def job(n, *, status=boardroom.PENDING_APPROVAL, user="user-1", query="Assess viability of expanding to Vietnam", draft="Bottom line: expand in stages.", created=None, approved=None):
    created = created or f"2026-12-09T09:{n:02d}:00+00:00"
    return boardroom.Job(job_id=f"00000000-0000-4000-8000-{n:012d}", user_id=user, query=query, status=status, created_at=created, draft_report=draft,
                         final_report=draft if status == boardroom.APPROVED else None, approved_at=approved)


class ConsoleCase(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.params = oe.ParamStore(Path(self.folder.name) / "params.json")
        self.engine = oe.OptimizationEngine(store=self.params, history=lambda: [], audit=lambda entry: None, claims=lambda: {})
        env = {"INTERNAL_FOUNDER_KEY": FOUNDER_KEY, "INTERNAL_CEO_KEY": CEO_KEY, **{k: v[1] for k, v in OTHER_KEYS.items()}, "ORCHESTRATION_OPTIMIZER": "on"}
        boardroom.boardroom_jobs.clear()
        console_limiter.reset()
        self.addCleanup(boardroom.boardroom_jobs.clear)
        self.addCleanup(console_limiter.reset)
        for patcher in (mock.patch.dict(os.environ, env), mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(oe, "get_engine", return_value=self.engine),
                        mock.patch.object(console_store, "agent_snapshot", self.store.agent_snapshot), mock.patch.object(console_store, "pulse_numbers", self.store.pulse_numbers),
                        mock.patch.object(console_store, "recent_events", self.store.recent_events), mock.patch.object(council, "_active_sessions", 0), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def get(self, url, headers=FOUNDER):
        return self.client.get(url, headers=headers)

    def add_jobs(self, *jobs):
        for item in jobs:
            boardroom.boardroom_jobs[item.job_id] = item


# ================================================================================================ 1a. KEYS
class KeyTests(ConsoleCase):
    def test_every_founder_endpoint_needs_the_founder_key(self):
        for url in FOUNDER_URLS:
            for headers in ({}, {"X-Internal-Founder-Key": "wrong"}, {"X-Internal-Founder-Key": ""}):
                self.assertEqual(self.get(url, headers).status_code, 401, (url, headers))
        self.assertEqual(self.store.calls, [])  # nothing was read for a caller without the key

    def test_pending_needs_the_ceo_key(self):
        for headers in ({}, {"X-Internal-CEO-Key": "wrong"}, {"X-Internal-CEO-Key": ""}):
            self.assertEqual(self.get(PENDING_URL, headers).status_code, 401, headers)

    def test_the_founder_key_does_not_open_pending_and_the_ceo_key_does_not_open_the_founder_endpoints(self):
        self.assertEqual(self.get(PENDING_URL, FOUNDER).status_code, 401)
        self.assertEqual(self.get(PENDING_URL, {"X-Internal-CEO-Key": FOUNDER_KEY}).status_code, 401)
        for url in FOUNDER_URLS:
            self.assertEqual(self.get(url, CEO).status_code, 401, url)
            self.assertEqual(self.get(url, {"X-Internal-Founder-Key": CEO_KEY}).status_code, 401, url)

    def test_no_other_internal_key_opens_any_of_the_four(self):
        for env_name, (header, value) in OTHER_KEYS.items():
            for url in (*FOUNDER_URLS, PENDING_URL):
                self.assertEqual(self.get(url, {header: value}).status_code, 401, (env_name, url))
        self.assertEqual(self.store.calls, [])

    def test_a_key_that_is_unset_on_the_server_fails_closed_with_503_even_for_a_caller_who_sends_one(self):
        with mock.patch.dict(os.environ, {"INTERNAL_FOUNDER_KEY": ""}):
            for url in FOUNDER_URLS:
                self.assertEqual(self.get(url).status_code, 503, url)
                self.assertEqual(self.get(url, {"X-Internal-Founder-Key": ""}).status_code, 503, url)
            self.assertEqual(self.get(PENDING_URL, CEO).status_code, 200)  # the CEO key is a separate switch
        with mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": ""}):
            self.assertEqual(self.get(PENDING_URL, CEO).status_code, 503)
            self.assertEqual(self.get(FOUNDER_URLS[0]).status_code, 200)
        self.assertEqual([c[0] for c in self.store.calls], ["agent_snapshot"])  # only the one good call read anything

    def test_a_bad_key_never_reaches_the_store_even_with_a_valid_limit(self):
        self.assertEqual(self.get("/api/audit/recent?limit=5", {"X-Internal-Founder-Key": "wrong"}).status_code, 401)
        self.assertEqual(self.store.calls, [])

    def test_only_get_is_allowed(self):
        for url in (*FOUNDER_URLS, PENDING_URL):
            for method in ("post", "put", "patch", "delete"):
                self.assertEqual(getattr(self.client, method)(url, headers={**FOUNDER, **CEO}).status_code, 405, (url, method))
        self.assertEqual(self.store.calls, [])

    def test_the_key_names_are_the_ones_security_declares(self):
        from app.api import security

        self.assertEqual((security.FOUNDER_KEY_ENV, security.FOUNDER_KEY_HEADER), ("INTERNAL_FOUNDER_KEY", "X-Internal-Founder-Key"))
        self.assertEqual((security.CEO_KEY_ENV, security.CEO_KEY_HEADER), ("INTERNAL_CEO_KEY", "X-Internal-CEO-Key"))
        self.assertNotEqual(security.FOUNDER_KEY_ENV, security.CEO_KEY_ENV)


# ================================================================================================ 1b. RATE LIMIT
class RateLimitTests(ConsoleCase):
    def test_the_limit_is_100_requests_per_minute(self):
        self.assertEqual((console_limiter.max_calls, console_limiter.window), (100, 60.0))

    def test_the_101st_request_in_a_minute_is_a_429_with_retry_after(self):
        for _ in range(100):
            self.assertEqual(self.get(PENDING_URL, CEO).status_code, 200)
        response = self.get(PENDING_URL, CEO)
        self.assertEqual(response.status_code, 429)
        self.assertTrue(1 <= int(response.headers["Retry-After"]) <= 60)
        self.assertIn("100 requests per minute", response.json()["detail"])

    def test_the_three_founder_endpoints_share_one_budget_and_the_ceo_key_has_its_own(self):
        for i in range(100):
            self.assertEqual(self.get(FOUNDER_URLS[i % 3]).status_code, 200, i)
        reads = len(self.store.calls)
        for url in FOUNDER_URLS:
            self.assertEqual(self.get(url).status_code, 429, url)
        self.assertEqual(len(self.store.calls), reads)  # a limited request reads nothing
        self.assertEqual(self.get(PENDING_URL, CEO).status_code, 200)  # the founder key being spent does not touch the CEO key's budget

    def test_requests_with_a_wrong_key_never_spend_the_real_keys_budget(self):
        for _ in range(150):
            self.assertEqual(self.get(FOUNDER_URLS[0], {"X-Internal-Founder-Key": "guess"}).status_code, 401)
        self.assertEqual(self.get(FOUNDER_URLS[0]).status_code, 200)

    def test_a_slot_frees_after_the_window(self):
        clock = {"now": 1000.0}
        with mock.patch.object(console_limiter, "_clock", lambda: clock["now"]):
            for _ in range(100):
                self.get(PENDING_URL, CEO)
            self.assertEqual(self.get(PENDING_URL, CEO).status_code, 429)
            clock["now"] += 61.0
            self.assertEqual(self.get(PENDING_URL, CEO).status_code, 200)

    def test_the_bucket_names_are_labels_and_never_the_secret(self):
        self.get(FOUNDER_URLS[0])
        self.assertEqual(set(console_limiter._calls), {fc.FOUNDER_LIMIT_KEY})
        self.assertNotIn(FOUNDER_KEY, repr(console_limiter._calls))



NOW_ = datetime(2026, 12, 9, 10, 30, 0)


# ================================================================================================ 1c. GET /api/agents/status
class AgentsStatusTests(ConsoleCase):
    def agents(self):
        response = self.get("/api/agents/status")
        self.assertEqual(response.status_code, 200, response.text)
        return {a["name"]: a for a in response.json()["agents"]}

    def test_the_roster_is_the_five_backend_agents_then_cso_and_chief_of_staff(self):
        body = self.get("/api/agents/status").json()
        self.assertEqual(list(body), ["agents"])
        self.assertEqual([a["name"] for a in body["agents"]], ["CAO", "COO", "CTO", "CMO", "Dr. Aqua", "CSO", "Chief of Staff"])

    def test_every_agent_has_exactly_the_documented_fields(self):
        for agent in self.get("/api/agents/status").json()["agents"]:
            self.assertEqual(set(agent), {"name", "role", "status", "current_query", "last_activity", "live"}, agent["name"])

    def test_every_agent_in_the_roster_is_live_including_the_cso_and_the_chief_of_staff(self):
        live = {name: a["live"] for name, a in self.agents().items()}
        self.assertEqual(live, {"CAO": True, "COO": True, "CTO": True, "CMO": True, "Dr. Aqua": True, "CSO": True, "Chief of Staff": True})

    def test_the_roles_come_from_the_registry(self):
        agents = self.agents()
        self.assertEqual((agents["CAO"]["role"], agents["COO"]["role"], agents["CTO"]["role"]), ("Chief Aquaculture Officer", "Chief Operating Officer", "Chief Technology Officer"))
        self.assertEqual(agents["CMO"]["role"], "Chief Marketing & Media Officer")
        self.assertEqual((agents["CSO"]["role"], agents["Dr. Aqua"]["role"]), ("Chief Science Officer", "Customer-facing aquaculture assistant"))
        self.assertEqual(agents["Chief of Staff"]["role"], "Chief of Staff & Strategic Advisor")

    def test_an_agent_with_no_activity_is_idle_with_no_query_and_no_last_activity(self):
        agent = self.agents()["CAO"]
        self.assertEqual((agent["status"], agent["current_query"], agent["last_activity"]), ("idle", None, None))

    def test_last_activity_is_the_newest_audit_row_as_utc_with_a_z(self):
        self.store.activity = {"cao": {"last_activity": datetime(2026, 12, 9, 10, 30, 0), "pending_authorizations": 0}}
        self.assertEqual(self.agents()["CAO"]["last_activity"], "2026-12-09T10:30:00Z")

    def test_an_agent_seated_in_a_running_council_session_is_processing_with_a_preview_of_the_question(self):
        self.store.running = [{"participatingAgents": ["cao", "coo"], "query": "Should we expand into marine tilapia?", "startedAt": NOW_}]
        agents = self.agents()
        for name in ("CAO", "COO"):
            self.assertEqual((agents[name]["status"], agents[name]["current_query"]), ("processing", "Should we expand into marine tilapia?"))
        self.assertEqual(agents["CTO"]["status"], "idle")

    def test_an_agent_with_an_undecided_authorization_is_waiting_approval(self):
        self.store.activity = {"cto": {"last_activity": NOW_, "pending_authorizations": 2}}
        agent = self.agents()["CTO"]
        self.assertEqual((agent["status"], agent["current_query"]), ("waiting_approval", None))

    def test_processing_wins_over_waiting_approval(self):
        self.store.activity = {"cao": {"last_activity": NOW_, "pending_authorizations": 1}}
        self.store.running = [{"participatingAgents": ["cao"], "query": "q", "startedAt": NOW_}]
        self.assertEqual(self.agents()["CAO"]["status"], "processing")

    def test_when_two_sessions_run_the_agent_shows_the_newest(self):
        self.store.running = [{"participatingAgents": ["cao"], "query": "newer question", "startedAt": NOW_},
                              {"participatingAgents": ["cao"], "query": "older question", "startedAt": NOW_ - timedelta(minutes=5)}]
        self.assertEqual(self.agents()["CAO"]["current_query"], "newer question")

    def test_agents_that_are_not_live_are_never_looked_up_and_never_busy(self):
        # Every real agent is live now, so a planned stand-in is added to the roster to keep this rule pinned.
        planned = fc.ROSTER + ({"name": "Planned Agent", "agent_id": "planned", "live": False},)
        self.store.running = [{"participatingAgents": ["planned", "cao"], "query": "q", "startedAt": NOW_}]
        self.store.activity = {"planned": {"last_activity": NOW_, "pending_authorizations": 5}}
        with mock.patch.object(fc, "ROSTER", planned):
            agents = self.agents()
        self.assertEqual((agents["Planned Agent"]["status"], agents["Planned Agent"]["current_query"], agents["Planned Agent"]["last_activity"]), ("idle", None, None))
        self.assertFalse(agents["Planned Agent"]["live"])
        self.assertEqual(self.store.calls[0], ("agent_snapshot", ["cao", "coo", "cto", "cmo", "dr_aqua", "cso", "cos"]))

    def test_the_question_preview_is_cut_and_masked(self):
        long_query = f"Contact jane.doe@example.com about {FAKE_SECRET} " + "x" * 400
        self.store.running = [{"participatingAgents": ["cao"], "query": long_query, "startedAt": NOW_}]
        shown = self.agents()["CAO"]["current_query"]
        self.assertLessEqual(len(shown), fc.QUERY_PREVIEW_CHARS)
        self.assertNotIn("jane.doe@example.com", shown)
        self.assertNotIn(FAKE_SECRET, shown)

    def test_a_cut_preview_ends_in_a_real_ellipsis_and_a_short_one_is_left_alone(self):
        cut = fc._preview("word " * 100, 50)
        self.assertEqual((len(cut), cut[-1]), (50, "\u2026"))  # a real ellipsis character, not a "?" from a lossy encoding
        self.assertEqual(fc._preview("  short \n text  ", 50), "short text")  # whitespace is collapsed, nothing is added
        self.assertNotIn(b"\xef\xbf\xbd", cut.encode("utf-8"))

    def test_a_database_problem_is_a_503_never_an_all_idle_board(self):
        self.store.fail = RuntimeError("boom postgres://admin:secretpw@db.example.com:5432/app password=hunter2")
        with self.assertLogs("app.api.admin.common", level="ERROR"):
            response = self.get("/api/agents/status")
        self.assertEqual(response.status_code, 503)
        for leak in ("secretpw", "hunter2", "postgres://"):
            self.assertNotIn(leak, response.text)

    def test_no_database_configured_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            response = self.get("/api/agents/status")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.store.calls, [])



# ================================================================================================ 1d. GET /api/system/pulse
EMPTY_PREDICTION_STATS = {"total": 0, "open": 0, "resolved_correct": 0, "resolved_incorrect": 0, "expired": 0, "accuracy_rate": None, "by_agent": {}}


class SystemPulseTests(ConsoleCase):
    def setUp(self):
        super().setUp()
        # Predictions moved out of the parameter file into Postgres on Dec 11, 2026 (app/governance/prediction_store.py): a zero baseline here,
        # so these tests never depend on what real rows happen to be in the shared database, like every other prediction-free pulse test.
        patcher = mock.patch("app.governance.prediction_store.get_prediction_stats", return_value=dict(EMPTY_PREDICTION_STATS))
        patcher.start()
        self.addCleanup(patcher.stop)

    def pulse(self):
        response = self.get("/api/system/pulse")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def write_params(self, **sections):
        self.params.update(lambda data: data.update(sections))

    def test_the_response_has_exactly_the_documented_shape(self):
        body = self.pulse()
        self.assertEqual(set(body), {"active_queries", "token_usage_today", "token_usage_month", "gaussian_optimizer", "memory_controller", "boardroom_sessions"})
        self.assertEqual(set(body["gaussian_optimizer"]), {"status", "last_tune", "parameters_adjusted"})
        self.assertEqual(set(body["memory_controller"]), {"episodic_count", "predictions_pending", "predictions_resolved"})
        self.assertEqual(set(body["boardroom_sessions"]), {"queued", "running", "pending_approval", "approved_today"})

    def test_a_fresh_system_reports_zeros_and_no_last_tune(self):
        body = self.pulse()
        self.assertEqual((body["active_queries"], body["token_usage_today"], body["token_usage_month"]), (0, 0, 0))
        self.assertEqual(body["gaussian_optimizer"], {"status": "active", "last_tune": None, "parameters_adjusted": 0})
        self.assertEqual(body["memory_controller"], {"episodic_count": 0, "predictions_pending": 0, "predictions_resolved": 0})
        self.assertEqual(body["boardroom_sessions"], {"queued": 0, "running": 0, "pending_approval": 0, "approved_today": 0})

    def test_token_and_memory_numbers_come_from_the_store(self):
        self.store.pulse = (125000, 2500000, 1250)
        body = self.pulse()
        self.assertEqual((body["token_usage_today"], body["token_usage_month"], body["memory_controller"]["episodic_count"]), (125000, 2500000, 1250))
        for value in (body["active_queries"], body["token_usage_today"], body["token_usage_month"], body["memory_controller"]["episodic_count"]):
            self.assertIs(type(value), int)

    def test_the_day_and_month_windows_start_at_midnight_utc_and_the_first_of_the_month(self):
        self.pulse()
        _, day_start, month_start = self.store.calls[0]
        self.assertEqual((day_start.hour, day_start.minute, day_start.second, day_start.microsecond), (0, 0, 0, 0))
        self.assertEqual((month_start.day, month_start.hour), (1, 0))
        self.assertEqual((month_start.year, month_start.month), (day_start.year, day_start.month))

    def test_active_queries_counts_queued_and_running_boardroom_jobs_and_running_council_sessions(self):
        self.add_jobs(job(1, status=boardroom.QUEUED), job(2, status=boardroom.RUNNING), job(3), job(4, status=boardroom.FAILED))
        with mock.patch.object(council, "_active_sessions", 2):
            self.assertEqual(self.pulse()["active_queries"], 4)  # 1 queued + 1 running + 2 council sessions; a pending or failed job is not active

    def test_boardroom_counts_by_status_and_approved_today_only(self):
        now = datetime.now(timezone.utc)
        today, long_ago = now.isoformat(timespec="seconds"), (now - timedelta(days=3)).isoformat(timespec="seconds")
        self.add_jobs(job(1, status=boardroom.QUEUED), job(2, status=boardroom.RUNNING), job(3), job(4), job(5, status=boardroom.APPROVED, approved=today),
                      job(6, status=boardroom.APPROVED, approved=long_ago), job(7, status=boardroom.FAILED))
        self.assertEqual(self.pulse()["boardroom_sessions"], {"queued": 1, "running": 1, "pending_approval": 2, "approved_today": 1})

    def test_the_gaussian_optimizer_reports_its_active_tunings_and_when_the_newest_was_adopted(self):
        def entry(status, stamp):
            return {"status": status, "adopted_at": stamp, "renewed_at": stamp, "params": {"top_k": 7}}

        self.write_params(rag_config={"pro": {"factual": entry("active", "2026-12-08T08:00:00+00:00"), "strategic": entry("active", "2026-12-09T08:00:00+00:00")},
                                      "enterprise": {"factual": entry("active", "2026-12-07T08:00:00+00:00"), "chitchat": entry("reverted", "2026-12-09T09:00:00+00:00")}})
        self.assertEqual(self.pulse()["gaussian_optimizer"], {"status": "active", "last_tune": "2026-12-09T08:00:00Z", "parameters_adjusted": 3})

    def test_the_optimizer_status_follows_its_mode(self):
        for mode, shown in (("on", "active"), ("shadow", "shadow"), ("off", "off")):
            with mock.patch.dict(os.environ, {"ORCHESTRATION_OPTIMIZER": mode}):
                self.assertEqual(self.pulse()["gaussian_optimizer"]["status"], shown, mode)

    def test_predictions_are_counted_by_status(self):
        # Dec 11, 2026: predictions moved out of the parameter file into Postgres (app/governance/prediction_store.py).
        stats = {"total": 5, "open": 2, "resolved_correct": 1, "resolved_incorrect": 0, "expired": 1, "accuracy_rate": 1.0, "by_agent": {"cao": 5}}
        with mock.patch("app.governance.prediction_store.get_prediction_stats", return_value=stats):
            memory = self.pulse()["memory_controller"]
        self.assertEqual((memory["predictions_pending"], memory["predictions_resolved"]), (2, 1))

    def test_an_unreadable_parameter_file_reads_as_nothing_learned_not_an_error(self):
        self.params.path.write_text("{not json", encoding="utf-8")
        body = self.pulse()
        self.assertEqual((body["gaussian_optimizer"]["parameters_adjusted"], body["memory_controller"]["predictions_pending"]), (0, 0))

    def test_a_prediction_database_problem_reads_as_zero_never_a_503(self):
        with mock.patch("app.governance.prediction_store.get_prediction_stats", side_effect=RuntimeError("boom")):
            memory = self.pulse()["memory_controller"]
        self.assertEqual((memory["predictions_pending"], memory["predictions_resolved"]), (0, 0))

    def test_a_database_problem_is_a_503_never_zero_tokens(self):
        self.store.fail = RuntimeError("boom password=hunter2")
        with self.assertLogs("app.api.admin.common", level="ERROR"):
            response = self.get("/api/system/pulse")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("hunter2", response.text)



# ================================================================================================ 1e. GET /api/audit/recent
def audit_row(n, *, actor="ai_boardroom", action="boardroom_session", target_type="BoardroomJob", target_id="abc", stamp=None, status="completed", tier="consultation",
              final=None, tin=None, tout=None):
    return {"id": n, "actorId": actor, "action": action, "targetType": target_type, "targetId": target_id, "timestamp": stamp or datetime(2026, 12, 9, 10, 30, 0) - timedelta(minutes=n),
            "d_status": status, "d_tier": tier, "d_final_tokens": final, "d_input_tokens": tin, "d_output_tokens": tout}


class AuditRecentTests(ConsoleCase):
    def events(self, url="/api/audit/recent"):
        response = self.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["events"]

    def test_an_event_has_exactly_the_documented_fields(self):
        self.store.events = [audit_row(4242, actor="ai_cao", stamp=datetime(2026, 12, 9, 10, 30, 0), final=8500)]
        body = self.get("/api/audit/recent").json()
        self.assertEqual(list(body), ["events"])
        self.assertEqual(body["events"], [{"id": 4242, "timestamp": "2026-12-09T10:30:00Z", "action": "boardroom_session", "agent": "CAO", "user_tier": "consultation",
                                           "tokens_used": 8500, "status": "completed"}])

    def test_the_default_limit_is_20_and_the_requested_limit_is_passed_to_the_store(self):
        self.events()
        self.events("/api/audit/recent?limit=5")
        self.assertEqual([c for c in self.store.calls if c[0] == "recent_events"], [("recent_events", 20), ("recent_events", 5)])

    def test_the_limit_is_bounded_between_1_and_100(self):
        for bad in ("0", "-1", "101", "abc", ""):
            self.assertEqual(self.get(f"/api/audit/recent?limit={bad}").status_code, 422, bad)
        for good in ("1", "100"):
            self.assertEqual(self.get(f"/api/audit/recent?limit={good}").status_code, 200, good)

    def test_the_order_is_the_stores_newest_first_and_is_not_reshuffled(self):
        self.store.events = [audit_row(n) for n in (1, 2, 3)]  # audit_row(n) is n minutes older than the last, so 1 is the newest
        events = self.events()
        self.assertEqual([e["id"] for e in events], [1, 2, 3])
        stamps = [e["timestamp"] for e in events]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_the_agent_is_an_ai_actor_never_a_person(self):
        self.store.events = [audit_row(1, actor="ai_coo"), audit_row(2, actor="chief_of_staff"), audit_row(3, actor="ceo-joe@example.com"),
                             audit_row(4, actor="user_2abcDEF", action="agent_kill", target_type="Agent", target_id="cto"), audit_row(5, actor="admin_9", target_type="Donation", target_id="x")]
        self.assertEqual([e["agent"] for e in self.events()], ["COO", "Chief of Staff", None, "CTO", None])
        text = self.get("/api/audit/recent").text
        for leak in ("joe@example.com", "admin_9", "user_2abcDEF"):
            self.assertNotIn(leak, text)

    def test_tokens_prefer_the_final_count_else_input_plus_output_else_null(self):
        self.store.events = [audit_row(1, final=8500, tin=1, tout=2), audit_row(2, final=None, tin=100, tout=30), audit_row(3, final=None, tin=None, tout=40), audit_row(4)]
        self.assertEqual([e["tokens_used"] for e in self.events()], [8500, 130, 40, None])

    def test_a_row_with_no_details_shows_nulls_not_guesses(self):
        self.store.events = [audit_row(1, actor="cli", action="agent_reset", status=None, tier=None)]
        event = self.events()[0]
        self.assertEqual((event["status"], event["user_tier"], event["tokens_used"]), (None, None, None))

    def test_only_the_documented_keys_leave_so_no_details_document_and_no_target_id(self):
        row = audit_row(1, target_id="SECRET-TARGET")
        row["details"], row["ipAddress"] = {"query": "A PRIVATE QUESTION"}, "203.0.113.9"
        self.store.events = [row]
        text = self.get("/api/audit/recent").text
        for leak in ("A PRIVATE QUESTION", "203.0.113.9", "SECRET-TARGET", "details", "targetId", "actorId"):
            self.assertNotIn(leak, text)

    def test_a_database_problem_is_a_503_never_an_empty_log(self):
        self.store.fail = RuntimeError("boom password=hunter2")
        with self.assertLogs("app.api.admin.common", level="ERROR"):
            response = self.get("/api/audit/recent")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("hunter2", response.text)



# ================================================================================================ 1f. GET /api/boardroom/pending
class PendingTests(ConsoleCase):
    def jobs(self):
        response = self.get(PENDING_URL, CEO)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["jobs"]

    def test_nothing_pending_is_an_empty_list_with_a_200(self):
        self.assertEqual(self.get(PENDING_URL, CEO).json(), {"jobs": []})

    def test_a_pending_job_has_exactly_the_documented_fields(self):
        self.add_jobs(job(1, user="user_456", created="2026-12-09T09:00:00+00:00"))
        self.assertEqual(self.jobs(), [{"job_id": "00000000-0000-4000-8000-000000000001", "query": "Assess viability of expanding to Vietnam", "user_id": fc.pseudonym("user_456"),
                                        "created_at": "2026-12-09T09:00:00Z", "status": "pending_approval", "final_report_preview": "Bottom line: expand in stages."}])

    def test_only_jobs_in_pending_approval_are_returned(self):
        self.add_jobs(job(1, status=boardroom.QUEUED), job(2, status=boardroom.RUNNING), job(3), job(4, status=boardroom.APPROVED), job(5, status=boardroom.FAILED))
        self.assertEqual([j["job_id"][-1] for j in self.jobs()], ["3"])
        self.assertTrue(all(j["status"] == "pending_approval" for j in self.jobs()))

    def test_the_job_that_has_waited_longest_comes_first(self):
        self.add_jobs(job(3, created="2026-12-09T11:00:00+00:00"), job(1, created="2026-12-09T09:00:00+00:00"), job(2, created="2026-12-09T10:00:00+00:00"))
        self.assertEqual([j["job_id"][-1] for j in self.jobs()], ["1", "2", "3"])

    def test_the_full_report_is_never_returned_only_a_capped_preview(self):
        report = "Bottom line: expand in stages. " + "FULL-REPORT-BODY " * 200
        self.add_jobs(job(1, draft=report))
        view = self.jobs()[0]
        self.assertLessEqual(len(view["final_report_preview"]), fc.REPORT_PREVIEW_CHARS)
        self.assertTrue(view["final_report_preview"].startswith("Bottom line: expand in stages."))
        self.assertLess(len(self.get(PENDING_URL, CEO).text), len(report))
        self.assertEqual(set(view), {"job_id", "query", "user_id", "created_at", "status", "final_report_preview"})  # no draft, gate, token count, plan or approver

    def test_the_user_id_is_a_stable_pseudonym_and_the_real_id_never_appears(self):
        self.add_jobs(job(1, user="jane.doe@example.com"), job(2, user="jane.doe@example.com"), job(3, user="user_other"))
        views = self.jobs()
        self.assertEqual(views[0]["user_id"], views[1]["user_id"])  # the same person is recognisable across jobs ...
        self.assertNotEqual(views[0]["user_id"], views[2]["user_id"])
        self.assertEqual(views[0]["user_id"], "user_" + hashlib.sha256(b"jane.doe@example.com").hexdigest()[:12])
        text = self.get(PENDING_URL, CEO).text
        for leak in ("jane.doe", "example.com", "user_other"):
            self.assertNotIn(leak, text)  # ... without being identified

    def test_an_email_or_a_secret_typed_into_a_question_or_a_report_is_masked(self):
        self.add_jobs(job(1, query=f"Email jane.doe@example.com and use {FAKE_SECRET}", draft="Reply to bob@corp.example.org with " + FAKE_SECRET))
        text = self.get(PENDING_URL, CEO).text
        for leak in ("jane.doe@example.com", "bob@corp.example.org", FAKE_SECRET):
            self.assertNotIn(leak, text)

    def test_a_long_question_is_cut_and_a_missing_draft_is_an_empty_preview(self):
        self.add_jobs(job(1, query="Q" * 1000, draft=None))
        view = self.jobs()[0]
        self.assertLessEqual(len(view["query"]), fc.JOB_QUERY_CHARS)
        self.assertEqual(view["final_report_preview"], "")

    def test_it_is_registered_before_the_job_lookup_so_pending_is_not_read_as_a_job_id(self):
        self.add_jobs(job(1))
        self.assertEqual(self.get(PENDING_URL, CEO).status_code, 200)
        self.assertEqual(self.get("/api/boardroom/not-a-job-id", CEO).status_code, 404)  # the existing lookup still answers for other ids
        paths = list(app.openapi()["paths"])
        self.assertLess(paths.index(PENDING_URL), paths.index("/api/boardroom/{job_id}"))

    def test_the_existing_boardroom_endpoints_are_unchanged(self):
        paths = app.openapi()["paths"]
        self.assertEqual(sorted(paths["/api/boardroom"]), ["post"])
        self.assertEqual(sorted(paths["/api/boardroom/{job_id}"]), ["get"])
        self.assertEqual(sorted(paths["/api/boardroom/{job_id}/approve"]), ["post"])
        self.assertEqual(self.get(f"/api/boardroom/{job(1).job_id}", CEO).status_code, 404)  # unknown id with the CEO key: the old path still runs



# ================================================================================================ 2. THE SQL THE STORE SENDS (captured, no database)
class CaptureCursor:
    """Records every statement and its parameters, and answers from canned rows."""

    def __init__(self, log, answers):
        self.log, self.answers, self.description, self._rows = log, list(answers), None, []

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params)))
        columns, rows = self.answers.pop(0) if self.answers else ([], [])
        self.description, self._rows = [(c,) for c in columns], rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


class SqlTests(unittest.TestCase):
    def run_store(self, call, answers):
        log = []

        @contextlib.contextmanager
        def fake_transaction():
            class Conn:
                def cursor(self_inner):
                    return CaptureCursor(log, answers)

            yield Conn()

        with mock.patch.object(db, "transaction", fake_transaction):
            return call(), log

    def test_the_status_read_is_select_only_and_scopes_the_running_sessions_to_the_orphan_window(self):
        (activity, running), log = self.run_store(lambda: console_store._agent_snapshot_sync(["cao", "coo"], NOW_),
                                                  [(["agentId", "last_activity", "pending_authorizations"], [("cao", NOW_, 1)]), (["participatingAgents", "query", "startedAt"], [(["cao"], "q", NOW_)])])
        self.assertEqual((activity, [r["query"] for r in running]), ({"cao": {"agentId": "cao", "last_activity": NOW_, "pending_authorizations": 1}}, ["q"]))
        self.assertEqual(len(log), 2)
        for sql, _ in log:
            self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)
        self.assertEqual(log[0][1], ("cao", "coo"))
        self.assertEqual(log[1][1][0], "RUNNING")
        self.assertEqual(log[1][1][1], NOW_ - timedelta(seconds=console_store.RUNNING_WINDOW_SECONDS))  # a RUNNING row older than the orphan rule is not "processing"
        self.assertIn('"status" = CAST(%s AS "CouncilStatus")', log[1][0])

    def test_the_pulse_read_sums_input_plus_output_tokens_once_and_counts_only_active_memories(self):
        (today, month, episodic), log = self.run_store(lambda: console_store._pulse_numbers_sync(datetime(2026, 12, 9), datetime(2026, 12, 1)),
                                                       [(["today", "month"], [(125000, 2500000)]), (["count"], [(1250,)])])
        self.assertEqual((today, month, episodic), (125000, 2500000, 1250))
        sql = log[0][0]
        self.assertIn("input_tokens", sql)
        self.assertIn("output_tokens", sql)
        self.assertNotIn("thinking_tokens", sql)  # thinking tokens are already inside output_tokens: adding them would count them twice
        self.assertEqual(log[0][1], (datetime(2026, 12, 9), datetime(2026, 12, 1)))
        self.assertEqual(log[1][1], ("active",))
        for statement, _ in log:
            self.assertTrue(statement.lstrip().upper().startswith("SELECT"), statement)

    def test_the_audit_read_queries_adminauditlog_newest_first_with_the_limit_bound_and_never_selects_details_whole(self):
        rows, log = self.run_store(lambda: console_store._recent_events_sync(20), [(["id"], [(1,)])])
        sql, params = log[0]
        self.assertEqual(rows, [{"id": 1}])
        self.assertIn('FROM "AdminAuditLog"', sql)
        self.assertIn('ORDER BY "timestamp" DESC, "id" DESC', sql)
        self.assertEqual(params, (20,))
        self.assertTrue(sql.lstrip().upper().startswith("SELECT"))
        extractions = re.findall(r"\"details\"->>'(\w+)'", sql)
        self.assertEqual(sorted(extractions), ["final_token_count", "input_tokens", "output_tokens", "status", "tier"])  # exactly the five keys the console shows
        self.assertNotIn('"details"', re.sub(r"\"details\"->>'\w+'", "", sql))  # and the document itself is never selected whole
        self.assertNotIn('"ipAddress"', sql)

    def test_nothing_in_the_store_writes(self):
        import inspect

        source = inspect.getsource(console_store).upper()
        for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "TRUNCATE ", "ALTER "):
            self.assertNotIn(word, source.replace("# ", ""), word)


# ================================================================================================ 2b. WIRING AND CONFIGURATION
class WiringTests(unittest.TestCase):
    def test_all_four_routes_are_registered_get_only(self):
        paths = app.openapi()["paths"]
        for url in (*FOUNDER_URLS, PENDING_URL):
            self.assertEqual(sorted(paths[url]), ["get"], url)

    def test_the_new_key_is_a_secret_on_both_render_services_and_documented_in_the_env_example(self):
        repo = BACKEND_DIR.parent
        render = (repo / "render.yaml").read_text(encoding="utf-8")
        self.assertEqual(render.count("key: INTERNAL_FOUNDER_KEY"), 2)  # production and staging
        for line in render.splitlines():
            if "key: INTERNAL_FOUNDER_KEY" in line:
                self.assertTrue(render.splitlines()[render.splitlines().index(line) + 1].strip().startswith("sync: false"))
        self.assertIn("INTERNAL_FOUNDER_KEY=", (BACKEND_DIR / ".env.example").read_text(encoding="utf-8"))
        self.assertNotIn("INTERNAL_FOUNDER_KEY=", render)  # no literal value anywhere in the blueprint

    def test_the_boardroom_router_still_follows_the_console_router_in_main(self):
        source = (BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8")
        self.assertLess(source.index("app.include_router(founder_console_router)"), source.index("app.include_router(boardroom_router)"))



# ================================================================================================ 3. THE REAL SQL ON THE LOCAL DATABASE (never Neon)
from tests.test_mission_control_api import DB_READY, LOCAL_URL, _sql  # noqa: E402

TAG = "fctest"  # every row these tests make carries it, and every row carrying it is removed
NEEDS_DB = "needs the LOCAL prisma dev database (never Neon) with the Phase 6 columns, ExecutiveMemory.status and AgentAuditLog.executionMeta."


@unittest.skipUnless(DB_READY, NEEDS_DB)
class RealDatabaseTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL, "INTERNAL_FOUNDER_KEY": FOUNDER_KEY, "INTERNAL_CEO_KEY": CEO_KEY})
        patcher.start()
        self.addCleanup(patcher.stop)
        console_limiter.reset()
        self.addCleanup(console_limiter.reset)
        self._clean()
        self.addCleanup(self._clean)
        self.client = TestClient(app)

    @staticmethod
    def _clean():
        _sql('DELETE FROM "AdminAuditLog" WHERE "actorId" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "AgentAuditLog" WHERE "userId" = %s', (TAG,))
        _sql('DELETE FROM "CouncilSessionLog" WHERE "query" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))

    def admin_row(self, actor, action, details, when):
        return _sql('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","timestamp") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb),%s) RETURNING "id"',
                    (actor, action, "BoardroomJob", "job-1", db.json_param(details), when))[0]["id"]

    def council_row(self, query, agents, started):
        _sql('INSERT INTO "CouncilSessionLog" ("id","query","participatingAgents","selectionRationale","status","startedAt") VALUES (gen_random_uuid()::text,%s,CAST(%s AS text[]),%s,CAST(%s AS "CouncilStatus"),%s)',
             (query, db.text_array_param(agents), "test", "RUNNING", started))

    def test_audit_recent_returns_real_rows_newest_first_with_only_the_five_keys(self):
        base = datetime(2099, 1, 1, 12, 0, 0)  # far in the future, so these are the newest rows whatever else the local database holds
        old = self.admin_row(f"{TAG}_ai_old", "boardroom_session", {"status": "completed", "tier": "consultation", "final_token_count": 8500, "query": "PRIVATE-QUESTION"}, base)
        new = self.admin_row(f"{TAG}_ai_new", "boardroom_approval", {"status": "approved", "input_tokens": 100, "output_tokens": 30}, base + timedelta(minutes=5))
        response = self.client.get("/api/audit/recent?limit=2", headers=FOUNDER)
        self.assertEqual(response.status_code, 200, response.text)
        events = response.json()["events"]
        self.assertEqual([e["id"] for e in events], [new, old])
        self.assertEqual((events[0]["action"], events[0]["status"], events[0]["tokens_used"], events[0]["user_tier"], events[0]["timestamp"]), ("boardroom_approval", "approved", 130, None, "2099-01-01T12:05:00Z"))
        self.assertEqual((events[1]["status"], events[1]["tokens_used"], events[1]["user_tier"]), ("completed", 8500, "consultation"))
        self.assertNotIn("PRIVATE-QUESTION", response.text)  # the details document never left the database

    def test_audit_recent_honours_the_limit_against_the_real_table(self):
        base = datetime(2099, 2, 1, 12, 0, 0)
        ids = [self.admin_row(f"{TAG}_ai_{n}", "boardroom_session", {"status": "completed"}, base + timedelta(minutes=n)) for n in range(3)]
        events = self.client.get("/api/audit/recent?limit=2", headers=FOUNDER).json()["events"]
        self.assertEqual([e["id"] for e in events], [ids[2], ids[1]])

    def test_agent_status_sees_a_pending_authorization_and_a_running_council_session(self):
        _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","authorizationRequest","humanAction","timestamp") '
             "VALUES (%s,%s,%s,%s,90,CAST(%s AS jsonb),'Pending',%s)", ("cto", TAG, "q", "r", db.json_param({"action_summary": "x", "status": "pending_human_approval"}), datetime(2099, 3, 1, 8, 0, 0)))
        self.council_row(f"{TAG} should we expand?", ["cmo"], datetime.now(timezone.utc).replace(tzinfo=None))
        response = self.client.get("/api/agents/status", headers=FOUNDER)
        self.assertEqual(response.status_code, 200, response.text)
        agents = {a["name"]: a for a in response.json()["agents"]}
        self.assertEqual((agents["CTO"]["status"], agents["CTO"]["last_activity"]), ("waiting_approval", "2099-03-01T08:00:00Z"))
        self.assertEqual((agents["CMO"]["status"], agents["CMO"]["current_query"]), ("processing", f"{TAG} should we expand?"))

    def test_a_council_row_older_than_the_orphan_window_is_not_processing(self):
        stale = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=console_store.RUNNING_WINDOW_SECONDS + 120)
        self.council_row(f"{TAG} stale", ["coo"], stale)
        agents = {a["name"]: a for a in self.client.get("/api/agents/status", headers=FOUNDER).json()["agents"]}
        self.assertNotEqual(agents["COO"]["current_query"], f"{TAG} stale")


    def test_pulse_counts_tokens_from_execution_meta_and_active_memories(self):
        before = self.client.get("/api/system/pulse", headers=FOUNDER).json()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for tokens in ({"input_tokens": 1000, "output_tokens": 250}, {"input_tokens": 10, "output_tokens": 5}):
            _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","executionMeta","humanAction","timestamp") '
                 "VALUES (%s,%s,%s,%s,90,CAST(%s AS jsonb),'Pending',%s)", ("cao", TAG, "q", "r", db.json_param({"status": "success", **tokens}), now))
        for n, status in ((1, "active"), (2, "probation")):
            _sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight","status") VALUES (gen_random_uuid()::text,%s,%s,%s,%s,%s)', (f"mem-{TAG}{n}", "CAO", f"{TAG} {status}", "i", status))
        after = self.client.get("/api/system/pulse", headers=FOUNDER)
        self.assertEqual(after.status_code, 200, after.text)
        after = after.json()
        self.assertEqual(after["token_usage_today"] - before["token_usage_today"], 1265)
        self.assertEqual(after["token_usage_month"] - before["token_usage_month"], 1265)
        self.assertEqual(after["memory_controller"]["episodic_count"] - before["memory_controller"]["episodic_count"], 1)  # the probation memory is not counted

    def test_the_real_reads_change_nothing(self):
        self.admin_row(f"{TAG}_ai_x", "boardroom_session", {"status": "completed"}, datetime(2099, 4, 1))

        def counts():
            return [_sql(f'SELECT COUNT(*) AS n FROM "{table}"')[0]["n"] for table in ("AdminAuditLog", "AgentAuditLog", "CouncilSessionLog", "ExecutiveMemory")]

        before = counts()
        for url in FOUNDER_URLS:
            self.assertEqual(self.client.get(url, headers=FOUNDER).status_code, 200, url)
        self.assertEqual(counts(), before)


if __name__ == "__main__":
    unittest.main()

