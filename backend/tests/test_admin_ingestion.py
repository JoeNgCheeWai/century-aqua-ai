"""
POST /api/admin/trigger-sustainable-fetch and GET /api/admin/ingestion-stats (app/api/admin/ingestion.py).

    cd backend; python -m unittest tests.test_admin_ingestion

No network and no real database: sustainable_fetcher.run_once is replaced with a fake coroutine, and
ingestion_audit_store.summary_by_domain is replaced directly. What this proves: both endpoints are gated by
INTERNAL_ADMIN_KEY exactly like every other GET /api/admin/* read (503 unset, 401 wrong/missing, checked before
any parameter); the trigger starts a run in the background and reports either its summary (fast run, inside the
wait) or that it is still running (slow run); a second trigger while one is in flight starts nothing; the stats
endpoint sums per-domain rows into totals and is a genuine 503 without a database.
"""

import asyncio
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from fastapi.testclient import TestClient  # noqa: E402

import sustainable_fetcher  # noqa: E402
from app.api.admin import ingestion as api  # noqa: E402
from app.governance import db, ingestion_audit_store  # noqa: E402
from app.main import app  # noqa: E402
from _fetch_common import DomainRunResult  # noqa: E402

KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
TRIGGER, STATS = "/api/admin/trigger-sustainable-fetch", "/api/admin/ingestion-stats"


def env(**extra):
    return mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY, **extra})


class TriggerGateTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        api._task = None
        for patcher in (env(), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_both_endpoints_refuse_a_missing_or_wrong_key(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
            self.assertEqual(self.client.post(TRIGGER, headers=headers).status_code, 401, headers)
            self.assertEqual(self.client.get(STATS, headers=headers).status_code, 401, headers)

    def test_no_other_executives_key_opens_either(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": "cao", "INTERNAL_COUNCIL_KEY": "council"}):
            for key_header in ("X-Internal-CAO-Key", "X-Internal-Council-Key"):
                self.assertEqual(self.client.post(TRIGGER, headers={key_header: "cao"}).status_code, 401, key_header)

    def test_with_no_key_configured_on_the_server_both_answer_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.post(TRIGGER, headers=HEADERS).status_code, 503)
            self.assertEqual(self.client.get(STATS, headers=HEADERS).status_code, 503)


def fake_results():
    return [DomainRunResult(domain="microbiology", papers_found=5, papers_new=2, papers_ingested=2, chunks_upserted=4)]


class TriggerEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        api._task = None
        api._last_summary = None
        for patcher in (env(), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_fast_run_answers_finished_true_with_its_summary(self):
        run_once = mock.AsyncMock(return_value=fake_results())
        with mock.patch.object(sustainable_fetcher, "run_once", run_once):
            response = self.client.post(TRIGGER, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["started"], body["finished"]), (True, True))
        self.assertEqual(body["summary"]["totals"]["papers_ingested"], 2)
        run_once.assert_awaited_once()

    def test_a_slow_run_answers_finished_false_and_does_not_block(self):
        async def slow(hours, log, **kwargs):
            await asyncio.sleep(api.WAIT_SECONDS + 5)
            return fake_results()

        with mock.patch.object(sustainable_fetcher, "run_once", slow):
            response = self.client.post(TRIGGER, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["started"], body["finished"]), (True, False))
        self.assertIn("still running", body["note"])
        if api._task:
            api._task.cancel()

    def test_a_second_trigger_while_one_is_in_flight_starts_nothing(self):
        # A plain fake standing in for "a Task that has not finished yet" (done() == False), like
        # test_fetch_orchestration_api.py's own while-running test fakes orch.is_running() directly.
        api._task = mock.Mock(done=mock.Mock(return_value=False))
        response = self.client.post(TRIGGER, headers=HEADERS)
        self.assertEqual(response.json(), {"started": False, "reason": "a sustainable-fetch run is already in progress in this process"})

    def test_a_crash_in_the_background_is_contained_and_reported_in_the_summary(self):
        run_once = mock.AsyncMock(side_effect=RuntimeError("boom"))
        with mock.patch.object(sustainable_fetcher, "run_once", run_once):
            response = self.client.post(TRIGGER, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertIn("error", response.json()["summary"])

    def test_the_key_is_checked_before_anything_is_started(self):
        run_once = mock.AsyncMock(return_value=fake_results())
        with mock.patch.object(sustainable_fetcher, "run_once", run_once):
            self.assertEqual(self.client.post(TRIGGER).status_code, 401)
        run_once.assert_not_called()


class IngestionStatsTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, rows, **query):
        with mock.patch.object(ingestion_audit_store, "summary_by_domain", mock.AsyncMock(return_value=rows)):
            return self.client.get(STATS, headers=HEADERS, params=query)

    def test_it_sums_rows_into_totals_and_reports_each_domain(self):
        rows = [
            {"domain": "fish_microbiology", "papers": 3, "chunks": 9, "token_cost_estimate": 450, "coo_prioritized": 1},
            {"domain": "aquaculture_operations", "papers": 2, "chunks": 4, "token_cost_estimate": 200, "coo_prioritized": 0},
        ]
        response = self.get(rows)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["totals"], {"papers": 5, "chunks": 13, "token_cost_estimate": 650, "coo_prioritized": 1})
        self.assertEqual({d["domain"] for d in body["domains"]}, {"fish_microbiology", "aquaculture_operations"})
        self.assertEqual(body["period"]["days"], 30)

    def test_an_empty_window_is_zero_totals_not_an_error(self):
        response = self.get([])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["totals"], {"papers": 0, "chunks": 0, "token_cost_estimate": 0, "coo_prioritized": 0})

    def test_days_is_bounded(self):
        self.assertEqual(self.get([], days=0).status_code, 422)
        self.assertEqual(self.get([], days=91).status_code, 422)
        self.assertEqual(self.get([], days=90).status_code, 200)

    def test_without_a_database_it_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(STATS, headers=HEADERS).status_code, 503)

    def test_a_database_error_is_a_503_never_an_empty_report(self):
        with mock.patch.object(ingestion_audit_store, "summary_by_domain", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            response = self.client.get(STATS, headers=HEADERS)
        self.assertEqual(response.status_code, 503)

    def test_the_key_is_checked_before_the_database_is_touched(self):
        reader = mock.AsyncMock(return_value=[])
        with mock.patch.object(ingestion_audit_store, "summary_by_domain", reader):
            self.assertEqual(self.client.get(STATS).status_code, 401)
        reader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
