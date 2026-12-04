"""
The kill switch on the direct agent endpoints: POST /api/cao, /api/coo, /api/cto and /api/cmo.

A killed agent must not answer through its own endpoint (the Council and the Orchestrator already refuse it). No test here touches a
database or a model: kill_switch.killed_agents is mocked, and the agent function behind each endpoint is mocked so a call can be detected.
"""

import contextlib
import io
import logging
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.governance import kill_switch  # noqa: E402

KEY = "test-kill-switch-key"
# agent -> (path, key env var, key header, the agent function the endpoint calls)
ENDPOINTS = {
    "cao": ("/api/cao", "INTERNAL_CAO_KEY", "X-Internal-CAO-Key", "app.api.cao.get_cao_result"),
    "coo": ("/api/coo", "INTERNAL_COO_KEY", "X-Internal-COO-Key", "app.api.coo.get_coo_result"),
    "cto": ("/api/cto", "INTERNAL_CTO_KEY", "X-Internal-CTO-Key", "app.api.cto.get_cto_result"),
    "cmo": ("/api/cmo", "INTERNAL_CMO_KEY", "X-Internal-CMO-Key", "app.api.cmo.get_cmo_result"),
}


def killed(*agents):
    return mock.AsyncMock(return_value={a: {"killed_at": "2026-12-04T00:00:00Z", "killed_by": "test"} for a in agents})


class KillSwitchEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.main import app

        cls.client = TestClient(app)

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {env: KEY for _, env, _, _ in ENDPOINTS.values()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, agent, *, killed_agents, headers=None):
        """POST to the agent's endpoint with a valid key. Returns (response, the mock standing in for the agent function)."""
        path, _, header, target = ENDPOINTS[agent]
        with mock.patch.object(kill_switch, "killed_agents", killed_agents), mock.patch(target, mock.AsyncMock()) as agent_call:
            response = self.client.post(path, json={"message": "hello"}, headers=headers or {header: KEY})
        return response, agent_call

    def assert_refused(self, agent, response, agent_call):
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("kill", response.json()["detail"].lower())
        agent_call.assert_not_called()  # no model call, no audit row

    def test_a_killed_cao_is_refused_on_api_cao(self):
        response, agent_call = self.post("cao", killed_agents=killed("cao"))
        self.assert_refused("cao", response, agent_call)
        self.assertIn("AI_CAO", response.json()["detail"])

    def test_a_killed_coo_is_refused_on_api_coo(self):
        response, agent_call = self.post("coo", killed_agents=killed("coo"))
        self.assert_refused("coo", response, agent_call)
        self.assertIn("AI_COO", response.json()["detail"])

    def test_a_killed_cto_is_refused_on_api_cto(self):
        response, agent_call = self.post("cto", killed_agents=killed("cto"))
        self.assert_refused("cto", response, agent_call)
        self.assertIn("AI_CTO", response.json()["detail"])

    def test_a_killed_cmo_is_refused_on_api_cmo(self):
        response, agent_call = self.post("cmo", killed_agents=killed("cmo"))
        self.assert_refused("cmo", response, agent_call)
        self.assertIn("AI_CMO", response.json()["detail"])

    def test_an_unreadable_kill_state_fails_closed_on_every_endpoint(self):
        for agent in ENDPOINTS:
            with self.subTest(agent=agent):
                unreadable = mock.AsyncMock(side_effect=kill_switch.KillSwitchUnavailable("OperationalError"))
                response, agent_call = self.post(agent, killed_agents=unreadable)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertIn("fail closed", response.json()["detail"])
                agent_call.assert_not_called()

    def test_a_bad_key_is_refused_with_401_before_the_kill_state_is_read(self):
        """An unauthenticated caller must learn nothing about the kill state."""
        for agent, (_, _, header, _) in ENDPOINTS.items():
            with self.subTest(agent=agent):
                reader = killed(agent)
                response, agent_call = self.post(agent, killed_agents=reader, headers={header: "wrong"})
                self.assertEqual(response.status_code, 401, response.text)
                reader.assert_not_called()
                agent_call.assert_not_called()

    def test_an_agent_that_is_not_killed_still_reaches_the_agent_function(self):
        """With only the CAO killed, the other endpoints get past the kill check (the agent function is then called)."""
        for agent in ("coo", "cto", "cmo"):
            with self.subTest(agent=agent):
                path, _, header, target = ENDPOINTS[agent]
                # The stub agent fails on purpose, so the test needs no response model; the endpoint's own 502 is expected and its log is silenced.
                stub = mock.AsyncMock(side_effect=RuntimeError("stub agent"))
                logging.disable(logging.CRITICAL)
                self.addCleanup(logging.disable, logging.NOTSET)
                with mock.patch.object(kill_switch, "killed_agents", killed("cao")), mock.patch(target, stub), \
                        contextlib.redirect_stdout(io.StringIO()):
                    response = self.client.post(path, json={"message": "hello"}, headers={header: KEY})
                stub.assert_called_once()
                self.assertEqual(response.status_code, 502, response.text)  # reached the agent; NOT the kill switch's 503


if __name__ == "__main__":
    unittest.main()
