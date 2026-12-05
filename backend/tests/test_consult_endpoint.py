"""
POST /api/orchestrate/consult: the key gate and the free-tier decline.

    cd backend; python -m unittest tests.test_consult_endpoint

No test calls a real model or a database. Test 3 runs the REAL pipeline (run_consultation is not replaced): a free-tier question is declined by the planner before any model is
reached, and council.call_model is replaced by a function that fails the test if it is ever called, so "zero model calls" is checked, not assumed.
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

from app.agents import council  # noqa: E402
from app.api import consult as consult_api  # noqa: E402
from app.main import app  # noqa: E402

KEY = "test-internal-consult-key"
URL = "/api/orchestrate/consult"
STRATEGIC = "Evaluate 5-year market expansion viability for marine tilapia"


class ConsultEndpointTests(unittest.TestCase):
    def setUp(self):
        self.model = mock.AsyncMock(side_effect=AssertionError("a model was called"))
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CONSULT_KEY": KEY}), mock.patch("builtins.print"), mock.patch.object(council, "call_model", self.model)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, headers=None, tier="free"):
        return self.client.post(URL, json={"query": STRATEGIC, "user_tier": tier}, headers=headers or {})

    def test_1_a_request_without_the_key_header_is_a_401(self):
        with mock.patch.object(consult_api, "run_consultation", mock.AsyncMock()) as pipeline:
            response = self.post()
        self.assertEqual(response.status_code, 401)
        pipeline.assert_not_called()  # the key is checked before the pipeline is touched

    def test_2_a_request_with_an_invalid_key_is_a_401(self):
        with mock.patch.object(consult_api, "run_consultation", mock.AsyncMock()) as pipeline:
            response = self.post({consult_api.CONSULT_KEY_HEADER: "wrong-key"})
        self.assertEqual(response.status_code, 401)
        pipeline.assert_not_called()

    def test_3_a_valid_key_with_the_free_tier_and_a_strategic_query_is_declined_with_no_model_call(self):
        response = self.post({consult_api.CONSULT_KEY_HEADER: KEY}, tier="free")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "declined")
        self.assertEqual(body["model_calls"], 0)
        self.assertEqual(body["tier"], "free")
        self.model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
