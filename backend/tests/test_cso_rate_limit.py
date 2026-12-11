"""
The CSO's rate limit (POST /api/cso, rate_limit.cso_limiter): the same standard as the Chief of Staff's.

    cd backend; python -m unittest tests.test_cso_rate_limit

No model, database or network. Proves: over 30 requests in 60 seconds the CSO answers 429 with a Retry-After header and the model is not called again; a request that is refused for any
other reason (wrong key, tier, bad body, killed agent) never uses a slot; a failed model call is given back (a 502 is not charged); the CSO and the CoS have separate budgets; the
response of a good request is unchanged; and the limit frees up again as the window moves.
"""

import os
import secrets
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.agents import cso_agent  # noqa: E402
from app.api import cos as cos_api  # noqa: E402
from app.api import cso as cso_api  # noqa: E402
from app.api import security  # noqa: E402
from app.governance import rate_limit  # noqa: E402
from app.governance.rate_limit import RollingWindowLimiter  # noqa: E402
from app.main import app  # noqa: E402

KEY = secrets.token_hex(32)
COS_KEY = secrets.token_hex(32)
HEADERS = {security.CSO_KEY_HEADER: KEY}
ANSWER = "**Required Human Review**\nRecommendation for human review: decide."
MAX = rate_limit.CSO_MAX_REQUESTS


class RateCase(unittest.TestCase):
    def setUp(self):
        self.agent = mock.AsyncMock(return_value=cso_agent.CSOResult(reply=ANSWER, constitutional_score=88, needs_review=False, audit_id=9, model="claude-sonnet-5-5"))
        self.killed = mock.AsyncMock(return_value=None)
        rate_limit.cso_limiter.reset()
        rate_limit.cos_limiter.reset()
        self.addCleanup(rate_limit.cso_limiter.reset)
        self.addCleanup(rate_limit.cos_limiter.reset)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CSO_KEY": KEY, "INTERNAL_COS_KEY": COS_KEY}), mock.patch("builtins.print"), mock.patch.object(cso_api, "get_cso_result", self.agent),
                        mock.patch.object(cso_api, "require_agent_active", self.killed)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, tier="enterprise", headers=HEADERS, **body):
        return self.client.post("/api/cso", json={"query": "What is TiLV?", "user_tier": tier, **body}, headers=headers)


class LimitTests(RateCase):
    def test_the_limit_is_30_per_60_seconds_like_the_chief_of_staffs(self):
        self.assertEqual((rate_limit.CSO_MAX_REQUESTS, rate_limit.CSO_WINDOW_SECONDS), (30, 60.0))
        self.assertEqual((rate_limit.CSO_MAX_REQUESTS, rate_limit.CSO_WINDOW_SECONDS), (rate_limit.COS_MAX_REQUESTS, rate_limit.COS_WINDOW_SECONDS))
        self.assertIsInstance(rate_limit.cso_limiter, RollingWindowLimiter)
        self.assertIsNot(rate_limit.cso_limiter, rate_limit.cos_limiter)

    def test_over_the_limit_is_429_with_retry_after_and_the_model_is_not_called_again(self):
        for _ in range(MAX):
            self.assertEqual(self.post().status_code, 200)
        response = self.post()
        self.assertEqual(response.status_code, 429)
        self.assertGreaterEqual(int(response.headers["retry-after"]), 1)
        self.assertLessEqual(int(response.headers["retry-after"]), 60)
        self.assertIn("Rate limit exceeded", response.json()["detail"])
        self.assertEqual(self.agent.await_count, MAX)

    def test_a_good_request_still_has_exactly_the_documented_response_shape(self):
        body = self.post().json()
        self.assertEqual(set(body), {"response", "reply", "constitutional_score", "needs_review", "audit_id", "sources", "format_findings", "redirected", "model", "user_tier"})

    def test_the_window_moves_on_so_a_slot_frees_up_after_60_seconds(self):
        now = [1000.0]
        clock_limiter = RollingWindowLimiter(MAX, 60.0, clock=lambda: now[0])
        with mock.patch.object(cso_api, "cso_limiter", clock_limiter):
            for _ in range(MAX):
                self.assertEqual(self.post().status_code, 200)
            self.assertEqual(self.post().status_code, 429)
            now[0] += 61.0
            self.assertEqual(self.post().status_code, 200)


class SlotAccountingTests(RateCase):
    def test_a_request_refused_for_any_other_reason_never_uses_a_slot(self):
        self.killed.side_effect = HTTPException(status_code=503, detail="AI_CSO is switched off (kill switch). No model call was made.")
        for _ in range(MAX + 5):
            self.post(headers={security.CSO_KEY_HEADER: "wrong"})  # 401
            self.post(tier="free")  # 403 (the tier gate comes first)
            self.client.post("/api/cso", json={"query": "", "user_tier": "internal"}, headers=HEADERS)  # 422
            self.post()  # 503, killed
        self.killed.side_effect = None
        self.assertEqual(rate_limit.cso_limiter.used(cso_api.RATE_LIMIT_BUCKET), 0)
        for _ in range(MAX):  # the whole budget is still there
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 429)

    def test_a_failed_model_call_is_a_502_and_is_given_back(self):
        self.agent.side_effect = RuntimeError("secret detail the caller must not see")
        for _ in range(MAX + 3):
            response = self.post()
            self.assertEqual(response.status_code, 502)
            self.assertNotIn("secret detail", response.text)
        self.assertEqual(rate_limit.cso_limiter.used(cso_api.RATE_LIMIT_BUCKET), 0)
        self.agent.side_effect = None
        self.assertEqual(self.post().status_code, 200)

    def test_the_two_agents_have_separate_budgets(self):
        for _ in range(MAX):
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 429)  # the CSO is used up ...
        self.assertEqual(rate_limit.cos_limiter.used(cos_api.RATE_LIMIT_BUCKET), 0)  # ... and the CoS has not lost a slot
        cos = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        with mock.patch.object(cos_api, "get_cos_result", cos), mock.patch.object(cos_api, "require_agent_active", mock.AsyncMock()):
            response = self.client.post("/api/cos", json={"query": "hello"}, headers={security.COS_KEY_HEADER: COS_KEY})
        self.assertEqual(response.status_code, 502)  # it got past its own limiter to its agent
        cos.assert_awaited_once()

    def test_a_429_does_not_charge_and_does_not_reach_the_audit_or_the_model(self):
        for _ in range(MAX):
            self.post()
        for _ in range(5):
            self.assertEqual(self.post().status_code, 429)
        self.assertEqual(self.agent.await_count, MAX)
        self.assertEqual(rate_limit.cso_limiter.used(cso_api.RATE_LIMIT_BUCKET), MAX)


if __name__ == "__main__":
    unittest.main()

