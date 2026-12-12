"""
GET /api/admin/prediction-stats (app/api/admin/predictions.py).

    cd backend; python -m unittest tests.test_admin_predictions

No network and no real database: prediction_store.get_prediction_stats_async is replaced directly. What this proves: the endpoint is gated by
INTERNAL_ADMIN_KEY exactly like every other GET /api/admin/* read (503 unset, 401 wrong/missing, checked before any database read); it is a
genuine 503 without a database or on a database problem, never an empty report; a healthy read returns the store's stats unchanged.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.governance import db, prediction_store  # noqa: E402
from app.main import app  # noqa: E402

KEY = "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-Admin-Key": KEY}
URL = "/api/admin/prediction-stats"
STATS = {"total": 10, "open": 3, "resolved_correct": 5, "resolved_incorrect": 2, "expired": 0, "accuracy_rate": 0.7143, "by_agent": {"cao": 10}}


def env(**extra):
    return mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": KEY, **extra})


class KeyGateTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_missing_or_wrong_key_is_401(self):
        for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
            self.assertEqual(self.client.get(URL, headers=headers).status_code, 401, headers)

    def test_no_other_agents_key_opens_it(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": "cao-key"}):
            self.assertEqual(self.client.get(URL, headers={"X-Internal-CAO-Key": "cao-key"}).status_code, 401)

    def test_with_no_key_configured_on_the_server_it_answers_503(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ADMIN_KEY": ""}):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)

    def test_the_key_is_checked_before_the_database(self):
        reader = mock.AsyncMock(return_value=STATS)
        with mock.patch.object(prediction_store, "get_prediction_stats_async", reader):
            self.assertEqual(self.client.get(URL).status_code, 401)
        reader.assert_not_called()


class StatsEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, stats=STATS):
        with mock.patch.object(prediction_store, "get_prediction_stats_async", mock.AsyncMock(return_value=stats)):
            return self.client.get(URL, headers=HEADERS)

    def test_a_healthy_read_returns_the_stats_unchanged(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), STATS)

    def test_nothing_resolved_yet_is_a_null_accuracy_rate_not_an_error(self):
        empty = {"total": 0, "open": 0, "resolved_correct": 0, "resolved_incorrect": 0, "expired": 0, "accuracy_rate": None, "by_agent": {}}
        response = self.get(empty)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["accuracy_rate"])

    def test_without_a_database_it_is_a_503(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 503)

    def test_a_database_error_is_a_503_never_an_empty_report(self):
        with mock.patch.object(prediction_store, "get_prediction_stats_async", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
