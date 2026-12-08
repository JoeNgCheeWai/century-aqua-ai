"""
Phase 5: the daily trigger (POST /api/fetch-orchestration/run), the coverage read (GET /api/fetch-orchestration/coverage), the cron workflow, and the two small additions the
orchestration made to existing modules (web_search ``include_domains``; fetch_queue ``list_tagged`` and ``query_counts``).

    cd backend; python -m unittest tests.test_fetch_orchestration_api

No network and no real database: the orchestrator's cycle and the coverage count are faked, the search request is faked (with a tripwire on the real network), and the queue
helpers run against a fake cursor that records their SQL. It does NOT prove that SQL against a real Postgres, or that GitHub fires the cron.
"""

import asyncio
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api import fetch_orchestration as api  # noqa: E402
from app.governance import db, fetch_queue  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import coverage_tracker as cov  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402
from app.orchestration import fetch_orchestrator as orch  # noqa: E402
from app.rag import web_search  # noqa: E402

KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
RUN, COVERAGE = "/api/fetch-orchestration/run", "/api/fetch-orchestration/coverage"


def env(**extra):
    return mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY, "KNOWLEDGE_INGEST": "on", "TAVILY_API_KEY": "k", **extra})


class GateTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.cycle = mock.AsyncMock(return_value={"started": True})
        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(orch, "run_fetch_cycle", self.cycle)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_both_endpoints_refuse_a_missing_or_wrong_key_and_start_nothing(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
            self.assertEqual(self.client.post(RUN, headers=headers).status_code, 401, headers)
            self.assertEqual(self.client.get(COVERAGE, headers=headers).status_code, 401, headers)
        self.cycle.assert_not_called()

    def test_no_other_executives_key_opens_them(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": "cao", "INTERNAL_COO_KEY": "coo", "INTERNAL_COUNCIL_KEY": "council"}):
            for key_header in ("X-Internal-CAO-Key", "X-Internal-COO-Key", "X-Internal-Council-Key"):
                self.assertEqual(self.client.post(RUN, headers={key_header: "cao"}).status_code, 401, key_header)

    def test_with_no_key_configured_on_the_server_both_answer_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.post(RUN, headers=HEADERS).status_code, 503)
            self.assertEqual(self.client.get(COVERAGE, headers=HEADERS).status_code, 503)
        self.cycle.assert_not_called()


class RunEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (mock.patch("builtins.print"),):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_it_starts_a_cycle_in_the_background_and_answers_202_at_once(self):
        cycle = mock.AsyncMock(return_value={"started": True})
        with env(), mock.patch.object(orch, "run_fetch_cycle", cycle):
            response = self.client.post(RUN, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()["started"]), (202, True))
        cycle.assert_awaited_once()

    def test_with_the_switch_off_it_starts_nothing_and_says_why_with_a_200(self):
        cycle = mock.AsyncMock()
        for switch in ("", "off"):
            with env(KNOWLEDGE_INGEST=switch), mock.patch.object(orch, "run_fetch_cycle", cycle):
                response = self.client.post(RUN, headers=HEADERS)
            self.assertEqual((response.status_code, response.json()["started"]), (200, False), switch)
            self.assertIn("switched OFF", response.json()["reason"])
        cycle.assert_not_called()

    def test_without_a_tavily_key_it_starts_nothing_and_says_why(self):
        cycle = mock.AsyncMock()
        with env(TAVILY_API_KEY=""), mock.patch.object(orch, "run_fetch_cycle", cycle):
            response = self.client.post(RUN, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()["started"]), (200, False))
        self.assertIn("TAVILY_API_KEY", response.json()["reason"])
        cycle.assert_not_called()

    def test_while_a_cycle_is_running_a_second_is_not_started(self):
        cycle = mock.AsyncMock()
        with env(), mock.patch.object(orch, "run_fetch_cycle", cycle), mock.patch.object(orch, "is_running", return_value=True):
            response = self.client.post(RUN, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()["started"]), (200, False))
        self.assertIn("already running", response.json()["reason"])
        cycle.assert_not_called()

    def test_a_cycle_that_crashes_in_the_background_is_contained(self):
        with env(), mock.patch.object(orch, "run_fetch_cycle", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            self.assertEqual(self.client.post(RUN, headers=HEADERS).status_code, 202)  # the caller is answered; the task logs the failure and ends


class CoverageEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, counts):
        with mock.patch.object(cov, "count_documents_by_domain", return_value=counts):
            return self.client.get(COVERAGE, headers=HEADERS)

    def test_it_reports_every_domain_with_its_count_target_priority_and_the_under_served_ones(self):
        response = self.get({"fish_health": 10, "scholar_academic": 150, cov.UNTAGGED: 25})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([d["domain"] for d in body["domains"]], list(reg.domain_keys()))
        by = {d["domain"]: d for d in body["domains"]}
        self.assertEqual((by["fish_health"]["documents"], by["fish_health"]["priority"]), (10, "HIGH"))
        self.assertEqual(by["scholar_academic"]["priority"], "LOW")  # 150 of 200 is exactly 0.75, and LOW starts at 0.75
        self.assertEqual(body["untagged"], 25)
        self.assertEqual(set(body["under_served"]), {"aquaculture_general", "fish_health", "aquaculture_technology", *reg.STRATEGIC_DOMAINS})  # the strategic three hold nothing here

    def test_a_covered_domain_has_no_priority_and_is_not_under_served(self):
        target = reg.REGISTRY["fish_health"].target_documents
        body = self.get({"fish_health": target}).json()
        by = {d["domain"]: d for d in body["domains"]}
        self.assertIsNone(by["fish_health"]["priority"])
        self.assertNotIn("fish_health", body["under_served"])

    def test_an_unreadable_count_is_a_503_never_a_report_of_zeros(self):
        response = self.get((None, "the add_ingested_source_epistemic_fields migration is not applied, so documents cannot be counted by domain"))
        self.assertEqual(response.status_code, 503)
        self.assertIn("migration", response.json()["detail"])
        self.assertNotIn("domains", response.json())

    def test_without_a_database_it_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(COVERAGE, headers=HEADERS).status_code, 503)

    def test_the_key_is_checked_before_the_database_is_touched(self):
        counter = mock.Mock(return_value={})
        with mock.patch.object(cov, "count_documents_by_domain", counter):
            self.assertEqual(self.client.get(COVERAGE).status_code, 401)
        counter.assert_not_called()


class SearchDomainsTests(unittest.TestCase):
    """web_search gained an optional ``include_domains``. Without it the request must be byte-for-byte what it always was."""

    def setUp(self):
        self.calls = []
        for patcher in (mock.patch("requests.sessions.Session.request", side_effect=AssertionError("a test reached the real network")),
                        mock.patch.dict(os.environ, {"TAVILY_API_KEY": "k"}), mock.patch.object(requests, "post", self.fake)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake(self, *args, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(status_code=200, json=lambda: {"results": []})

    def test_without_domains_the_request_has_no_include_domains_key(self):
        web_search.web_search("nitrite in ponds")
        self.assertNotIn("include_domains", self.calls[0]["json"])
        self.assertEqual(set(self.calls[0]["json"]), {"query", "max_results", "search_depth", "include_answer", "include_raw_content"})

    def test_with_domains_they_are_sent_to_tavily(self):
        web_search.web_search("nitrite in ponds", ["woah.org", "int-res.com"])
        self.assertEqual(self.calls[0]["json"]["include_domains"], ["woah.org", "int-res.com"])

    def test_bad_or_too_many_domains_are_dropped_and_the_list_is_cut(self):
        web_search.web_search("nitrite in ponds", ["woah.org", "bad host!", "https://x.org/path", "", None, 5, "UPPER.org"] + [f"h{i}.org" for i in range(10)])
        sent = self.calls[0]["json"]["include_domains"]
        self.assertEqual(sent[:2], ["woah.org", "upper.org"])
        self.assertLessEqual(len(sent), web_search.MAX_DOMAINS)
        self.assertTrue(all("/" not in d and " " not in d for d in sent))

    def test_only_bad_domains_means_an_unrestricted_search_not_an_empty_one(self):
        web_search.web_search("nitrite in ponds", ["bad host!", "", None])
        self.assertNotIn("include_domains", self.calls[0]["json"])

    def test_the_keyless_fallback_ignores_the_domains(self):
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": ""}), mock.patch.object(requests, "get", self.fake):
            result = web_search.web_search("biofloc technology", ["woah.org"])
        self.assertEqual(result.backend, "wikipedia-fallback")
        self.assertNotIn("include_domains", self.calls[0].get("params", {}))



class FakeCursorDb:
    """A fake database for the two fetch_queue helpers: records the SQL, returns the given rows."""

    def __init__(self, rows=(), names=("id",)):
        self.rows, self.names, self.sql = list(rows), names, []

    @contextmanager
    def transaction(self, *args, **kwargs):
        fake = self

        class Cursor:
            description = [(n,) for n in fake.names]

            def execute(self, sql, params=()):
                fake.sql.append((sql, tuple(params)))

            def fetchall(self):
                return fake.rows

        yield SimpleNamespace(cursor=lambda: Cursor())


class QueueHelperTests(unittest.TestCase):
    def patched(self, fake):
        for patcher in (mock.patch.object(db, "transaction", fake.transaction), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_list_tagged_filters_by_a_literal_prefix_and_keeps_the_queues_order(self):
        fake = FakeCursorDb([(1,)])
        self.patched(fake)
        fetch_queue.list_tagged("[orch:fish_health] ", "PENDING", 10)
        sql, params = fake.sql[0]
        self.assertIn('LEFT("query", %s) = %s', sql)  # a literal compare: a prefix with % or _ in it is not a LIKE pattern
        self.assertNotIn("LIKE", sql)
        self.assertEqual(params[:3], ("PENDING", len("[orch:fish_health] "), "[orch:fish_health] "))
        self.assertIn('"priority" WHEN', sql)  # HIGH, then MED, then LOW, like list_requests
        self.assertIn('"createdAt", "id"', sql)

    def test_list_tagged_can_see_every_pending_request_not_only_the_first_25(self):
        fake = FakeCursorDb()
        self.patched(fake)
        fetch_queue.list_tagged("[orch:", "PENDING", 10_000)
        self.assertEqual(fake.sql[0][1][-1], fetch_queue.MAX_PENDING)
        self.assertGreater(fetch_queue.MAX_PENDING, fetch_queue.MAX_LIST)

    def test_list_tagged_refuses_a_bad_status_or_prefix_and_an_unavailable_database_is_none(self):
        fake = FakeCursorDb()
        self.patched(fake)
        for status, prefix in (("NOPE", "[orch:"), ("PENDING", ""), ("PENDING", None), ("PENDING", 5)):
            self.assertIsNone(fetch_queue.list_tagged(prefix, status), (status, prefix))
        self.assertEqual(fake.sql, [])
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertIsNone(fetch_queue.list_tagged("[orch:"))
        with mock.patch.object(db, "transaction", side_effect=RuntimeError("boom")):
            self.assertIsNone(fetch_queue.list_tagged("[orch:"))

    def test_query_counts_groups_the_prefixed_queries_of_every_status(self):
        fake = FakeCursorDb([("[orch:fish_health] a topic", 3), ("[orch:fish_health] b topic", 1)], names=("query", "n"))
        self.patched(fake)
        self.assertEqual(fetch_queue.query_counts("[orch:fish_health] "), {"[orch:fish_health] a topic": 3, "[orch:fish_health] b topic": 1})
        sql, params = fake.sql[0]
        self.assertIn("GROUP BY", sql)
        self.assertNotIn('"status"', sql)  # every status counts, so a finished topic is remembered
        self.assertEqual(params, (len("[orch:fish_health] "), "[orch:fish_health] "))

    def test_query_counts_is_none_when_it_cannot_count(self):
        for bad in ("", None, 5):
            self.assertIsNone(fetch_queue.query_counts(bad))
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertIsNone(fetch_queue.query_counts("[orch:"))
        self.patched(FakeCursorDb())
        with mock.patch.object(db, "transaction", side_effect=RuntimeError("boom")):
            self.assertIsNone(fetch_queue.query_counts("[orch:"))



class WorkflowTests(unittest.TestCase):
    PATH = REPO_DIR / ".github" / "workflows" / "daily-fetch.yml"

    @classmethod
    def setUpClass(cls):
        try:
            import yaml
        except ImportError:
            raise unittest.SkipTest("PyYAML is not installed")
        cls.text = cls.PATH.read_text(encoding="utf-8")
        cls.doc = yaml.safe_load(cls.text)

    def test_it_runs_daily_and_can_be_started_by_hand(self):
        triggers = self.doc[True]  # PyYAML reads the bare key `on` as the boolean True
        self.assertEqual(len(triggers["schedule"]), 1)
        minute, hour, dom, month, dow = triggers["schedule"][0]["cron"].split()
        self.assertTrue(minute.isdigit() and hour.isdigit() and (dom, month, dow) == ("*", "*", "*"))  # once a day
        self.assertIn("workflow_dispatch", triggers)

    def test_it_only_calls_the_backends_run_endpoint_with_the_admin_key_header(self):
        self.assertIn("/api/fetch-orchestration/run", self.text)
        self.assertIn("X-Internal-Admin-Key", self.text)
        self.assertIn("secrets.BACKEND_URL", self.text)
        self.assertIn("secrets.INTERNAL_ADMIN_KEY", self.text)

    def test_it_holds_no_secret_value_and_has_read_only_permissions(self):
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        for line in self.text.splitlines():
            if "INTERNAL_ADMIN_KEY" in line and ":" in line and not line.lstrip().startswith("#") and "--header" not in line:
                self.assertIn("secrets.", line, line)
        self.assertNotIn("echo $INTERNAL_ADMIN_KEY", self.text)
        self.assertNotIn('echo "$INTERNAL_ADMIN_KEY"', self.text)

    def test_a_refusal_fails_the_job_and_a_nothing_to_do_answer_does_not(self):
        step = self.doc["jobs"]["fetch"]["steps"][0]
        self.assertIn("200|202) exit 0", step["run"])  # started, or "not started and here is why": both are fine
        self.assertIn("401|503)", step["run"])  # a wrong or missing key is a real problem
        self.assertEqual(step["env"], {"BACKEND_URL": "${{ secrets.BACKEND_URL }}", "INTERNAL_ADMIN_KEY": "${{ secrets.INTERNAL_ADMIN_KEY }}"})

    def test_two_runs_cannot_overlap(self):
        self.assertEqual(self.doc["concurrency"]["group"], "daily-fetch")
        self.assertFalse(self.doc["concurrency"]["cancel-in-progress"])


class MigrationAgreesWithSchemaTests(unittest.TestCase):
    """The Prisma schema and the SQL migration must name the same three columns the backend writes."""

    def test_the_schema_and_the_migration_agree_with_the_backend(self):
        schema = (REPO_DIR / "frontend" / "prisma" / "schema.prisma").read_text(encoding="utf-8")
        block = schema.split("model IngestedSource {")[1].split("\n}")[0]
        folder = next((REPO_DIR / "frontend" / "prisma" / "migrations").glob("*_add_ingested_source_epistemic_fields"))
        sql = (folder / "migration.sql").read_text(encoding="utf-8")
        for column, prisma_type, sql_type in (("domain", "String", "TEXT"), ("sourceType", "String", "TEXT"), ("reliability", "Float", "DOUBLE PRECISION")):
            self.assertRegex(block, rf"\b{column}\s+{prisma_type}\?")
            self.assertIn(f'ADD COLUMN IF NOT EXISTS "{column}" {sql_type}', sql)
        self.assertIn('CREATE INDEX IF NOT EXISTS "IngestedSource_domain_idx"', sql)
        self.assertIn("@@index([domain])", block)
        self.assertNotIn("NOT NULL", sql)  # additive and nullable: existing rows and the old insert both keep working
        self.assertNotIn("DROP", sql.upper())


if __name__ == "__main__":
    unittest.main()

