"""
The governance cleanup, part 1: the Chief of Staff is in the live agent registry, so the kill switch reaches it.

    cd backend; python -m unittest tests.test_registry_governance

No model, database or network. Proves: ``cos`` is registered with its key, title, tier and caps and ``cso`` still is; ``cos`` has NO answer function, so it can never be run as a
specialist (cross-check, parallel executor, planner) and the router's own table does not list it; the admin kill endpoint knows both; and a killed agent answers 503 on its own
endpoint with the model never called (the rate limit is in tests/test_cso_rate_limit.py).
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

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import registry  # noqa: E402
from app.api import cos as cos_api  # noqa: E402
from app.api import cso as cso_api  # noqa: E402
from app.api import security  # noqa: E402
from app.governance import kill_switch, rate_limit  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import agent_registry, parallel_executor  # noqa: E402

CSO_KEY, COS_KEY = secrets.token_hex(32), secrets.token_hex(32)
CSO_HEADERS, COS_HEADERS = {security.CSO_KEY_HEADER: CSO_KEY}, {security.COS_KEY_HEADER: COS_KEY}
CSO_BODY = {"query": "What is TiLV?", "user_tier": "internal"}
COS_BODY = {"query": "What should I focus on?"}
ENDPOINTS = (("cso", cso_api, "get_cso_result", "/api/cso", CSO_HEADERS, CSO_BODY), ("cos", cos_api, "get_cos_result", "/api/cos", COS_HEADERS, COS_BODY))


class RegistryTests(unittest.TestCase):
    def test_the_chief_of_staff_is_registered_with_its_own_key_and_the_cso_still_is(self):
        spec = registry.spec("cos")
        self.assertEqual((spec.agent_id, spec.title, spec.key_env), ("cos", "Chief of Staff", "INTERNAL_COS_KEY"))
        self.assertEqual((spec.min_tier, spec.model_tier, spec.max_output_tokens, spec.cost_per_query_usd), ("internal", "sonnet", 4000, 0.01))
        self.assertEqual(spec.key_env, security.COS_KEY_ENV)  # the registry and the gate name the same variable
        self.assertIn("cos", registry.AGENTS)
        self.assertNotIn("cos", registry.PUBLIC_AGENTS)
        self.assertTrue(registry.is_known("cos"))
        self.assertEqual(registry.spec("cso").key_env, security.CSO_KEY_ENV)
        self.assertIn("cso", registry.AGENTS)
        self.assertEqual(set(registry.AGENTS), {"cao", "coo", "cto", "cmo", "cso", "cos"})
        self.assertEqual(len({s.key_env for s in registry.AGENTS.values()}), len(registry.AGENTS))  # one key each

    def test_the_chief_of_staff_can_never_be_run_as_a_specialist(self):
        self.assertIsNone(registry.spec("cos").answer_path)
        self.assertFalse(registry.spec("cos").available)
        self.assertIsNone(registry.load_answer_function("cos"))
        self.assertFalse(parallel_executor._is_executable("cos"))
        self.assertFalse(parallel_executor.can_execute("cos", "internal"))
        self.assertFalse(agent_registry.is_registered("cos"))  # the router's own table does not list the router
        self.assertTrue(parallel_executor.can_execute("cso", "enterprise"))  # and the CSO is unaffected

    def test_the_admin_kill_switch_knows_both_and_nothing_that_only_looks_like_them(self):
        with mock.patch("app.governance.db.is_configured", return_value=True):
            for agent in ("cso", "cos"):
                self.assertEqual(kill_switch._check_agent(agent), agent)
            for odd in ("COS", "cos ", "chief_of_staff", ""):
                with self.assertRaises(kill_switch.UnknownAgentError):
                    kill_switch._check_agent(odd)


class KillSwitchTests(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CSO_KEY": CSO_KEY, "INTERNAL_COS_KEY": COS_KEY}), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        rate_limit.cso_limiter.reset()
        rate_limit.cos_limiter.reset()
        self.client = TestClient(app)

    @staticmethod
    def killed(*agents):
        return mock.AsyncMock(return_value={a: {"killed_at": "2026-12-10T00:00:00Z", "killed_by": "test"} for a in agents})

    def test_a_killed_agent_answers_503_through_the_real_kill_check_and_the_model_is_never_called(self):
        for agent, module, function, url, headers, body in ENDPOINTS:
            model = mock.AsyncMock()
            with mock.patch.object(module, function, model), mock.patch.object(kill_switch, "killed_agents", self.killed(agent)) as read:
                response = self.client.post(url, json=body, headers=headers)
            self.assertEqual(response.status_code, 503, agent)
            self.assertIn("kill", response.json()["detail"].lower())
            read.assert_awaited_once_with([agent])
            model.assert_not_called()

    def test_killing_one_does_not_stop_the_other_and_an_unreadable_state_fails_closed(self):
        stop = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        with mock.patch.object(cso_api, "get_cso_result", stop), mock.patch.object(kill_switch, "killed_agents", self.killed("cos")):
            self.assertEqual(self.client.post("/api/cso", json=CSO_BODY, headers=CSO_HEADERS).status_code, 502)  # reached the agent
        unreadable = mock.AsyncMock(side_effect=kill_switch.KillSwitchUnavailable("OperationalError"))
        for _, module, function, url, headers, body in ENDPOINTS:
            model = mock.AsyncMock()
            with mock.patch.object(module, function, model), mock.patch.object(kill_switch, "killed_agents", unreadable):
                self.assertEqual(self.client.post(url, json=body, headers=headers).status_code, 503)
            model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
