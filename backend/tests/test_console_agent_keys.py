"""
The keys behind the Founder Console's CSO and Chief of Staff chat (POST /api/cso, POST /api/cos), which are STRICT endpoints.

    cd backend; python -m unittest tests.test_console_agent_keys

No model, database or network: the agent functions are replaced by mocks that count their calls. What it proves:
  * a key UNSET, blank, a PLACEHOLDER ("your-64-char-hex-key-here", "changeme", ...), or anything but exactly 64 hex characters on the SERVER makes the endpoint answer 503 and never reach the
    agent, whatever the caller sends (even the very same placeholder string: a published placeholder cannot authenticate);
  * a valid 64-hex server key is accepted, upper or lower case, and only the exact value opens the gate (a missing or wrong key is 401);
  * one agent's key does not open the other's endpoint, and a refused request never reaches the agent;
  * backend/.env.example and frontend/.env.example carry these keys EMPTY, and render.yaml marks them as secrets.
It does not prove the deployed Render or Vercel values.
"""

import os
import re
import secrets
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import cos as cos_api  # noqa: E402
from app.api import cso as cso_api  # noqa: E402
from app.api import security  # noqa: E402
from app.main import app  # noqa: E402

KEY = secrets.token_hex(32)  # what the real keys are: 64 hex characters
OTHER_KEY = secrets.token_hex(32)
# name -> (url, env var, header, (module, function) that would call the model, a valid body)
ENDPOINTS = {
    "cso": ("/api/cso", "INTERNAL_CSO_KEY", "X-Internal-CSO-Key", (cso_api, "get_cso_result"), {"query": "What is TiLV?", "user_tier": "internal"}),
    "cos": ("/api/cos", "INTERNAL_COS_KEY", "X-Internal-Cos-Key", (cos_api, "get_cos_result"), {"query": "What should I focus on?"}),
}
# Server values that must be refused: every one is a plausible copy of an example file, a typo, or a key of the wrong shape.
BAD_SERVER_KEYS = (
    "your-64-char-hex-key-here", "your-key-here", "your_key_here", "YOUR-KEY-HERE", "placeholder", "my-placeholder-value", "changeme", "ChangeMe", "change-me-please",
    "replace-me", "test-internal-cos-key", "   ", "abc123",
    "a" * 63, "a" * 65, "g" * 64,  # one short, one long, 64 characters but not hex
    "your-" + "a" * 59, "a" * 32 + "placeholder" + "a" * 21,  # 64 characters, but a placeholder marker in them
    KEY + " ", " " + KEY, KEY + "\n", KEY[:32] + " " + KEY[32:],  # a stray space or newline is a malformed key, never quietly trimmed
    secrets.token_urlsafe(32),  # a real-looking secret of the OLD documented shape (43 characters): not accepted by the strict endpoints
)


class KeyCase(unittest.TestCase):
    def setUp(self):
        self.agents = {}
        for name, (_, _, _, (module, function), _) in ENDPOINTS.items():
            self.agents[name] = mock.AsyncMock()
            patcher = mock.patch.object(module, function, self.agents[name])
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (mock.patch("builtins.print"), mock.patch.object(cso_api, "require_agent_active", mock.AsyncMock()), mock.patch.object(cos_api, "require_agent_active", mock.AsyncMock())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, name, header_value, env_value):
        """POST the endpoint's valid body with ``header_value`` as the caller's key (None: no header) and ``env_value`` as the server's key (None: unset)."""
        url, env, header, _, body = ENDPOINTS[name]
        environ = {k: v for k, v in os.environ.items() if k != env}
        if env_value is not None:
            environ[env] = env_value
        with mock.patch.dict(os.environ, environ, clear=True):
            return self.client.post(url, json=body, headers={} if header_value is None else {header: header_value})


class UnsetKeyTests(KeyCase):
    def test_with_the_key_unset_or_blank_on_the_server_both_endpoints_answer_503_and_never_call_the_agent(self):
        for name in ENDPOINTS:
            for value in (None, ""):
                for sent in (None, KEY, ""):
                    self.assertEqual(self.post(name, sent, value).status_code, 503, (name, repr(value), bool(sent)))
            self.agents[name].assert_not_called()


class PlaceholderServerKeyTests(KeyCase):
    def test_a_placeholder_or_malformed_server_key_closes_the_endpoint_with_503_even_for_a_caller_that_sends_it(self):
        for name in ENDPOINTS:
            for bad in BAD_SERVER_KEYS:
                # the caller sends exactly what the server holds: a lax check would let it in, the strict one must not
                for sent in (bad, KEY, None):
                    response = self.post(name, sent, bad)
                    self.assertEqual(response.status_code, 503, (name, "server key of length", len(bad), "caller sent a key:", sent is not None))
                    if bad.strip():
                        self.assertNotIn(bad.strip(), response.text)  # the server's value is never echoed
            self.agents[name].assert_not_called()

    def test_the_published_example_placeholder_cannot_authenticate(self):
        for name in ENDPOINTS:
            self.assertEqual(self.post(name, "your-64-char-hex-key-here", "your-64-char-hex-key-here").status_code, 503, name)
            self.assertEqual(self.post(name, "your-64-char-hex-key-here", KEY).status_code, 401, name)  # and as a CALLER's key it is simply wrong
            self.agents[name].assert_not_called()


class ValidKeyTests(KeyCase):
    def test_a_valid_64_hex_server_key_opens_the_gate_in_lower_or_upper_case(self):
        # The mock then fails on purpose: a 502 (the agent was reached and failed) proves the gate opened, which neither a 401 nor a 503 would.
        for name in ENDPOINTS:
            self.agents[name].side_effect = RuntimeError("stop here")
            for value in (KEY, KEY.upper(), secrets.token_hex(32)):
                self.assertEqual(self.post(name, value, value).status_code, 502, name)
            self.assertEqual(self.agents[name].await_count, 3, name)

    def test_only_the_exact_key_opens_it_and_a_missing_or_wrong_key_is_401(self):
        swapped_case = KEY.upper() if KEY != KEY.upper() else KEY.lower()
        for name in ENDPOINTS:
            for sent in (None, "", "wrong", KEY + "x", KEY[:-1], swapped_case, OTHER_KEY):
                self.assertEqual(self.post(name, sent, KEY).status_code, 401, (name, "sent", "nothing" if sent is None else f"{len(sent)} chars"))
            self.agents[name].assert_not_called()

    def test_the_other_agents_key_does_not_open_either_endpoint(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CSO_KEY": KEY, "INTERNAL_COS_KEY": OTHER_KEY}):
            for name, (url, _, header, _, body) in ENDPOINTS.items():
                swapped = OTHER_KEY if name == "cso" else KEY
                self.assertEqual(self.client.post(url, json=body, headers={header: swapped}).status_code, 401, name)
        for name in ENDPOINTS:
            self.agents[name].assert_not_called()


class ServerKeyProblemTests(unittest.TestCase):
    """The pure check behind it, and the guarantee that the older endpoints did not change."""

    def test_the_pure_check_accepts_exactly_64_hex_and_says_why_otherwise_without_quoting_the_value(self):
        for good in (KEY, KEY.upper(), "0" * 64, "aB" * 32):
            self.assertIsNone(security.server_key_problem(good), good)
        reasons = {None: "empty", "": "empty", "  ": "empty", "your-64-char-hex-key-here": "placeholder", "changeme" + "0" * 56: "placeholder", "g" * 64: "64 hexadecimal", "a" * 63: "64 hexadecimal"}
        for value, word in reasons.items():
            problem = security.server_key_problem(value)
            self.assertIsNotNone(problem, value)
            self.assertIn(word, problem)
            if value and value.strip():
                self.assertNotIn(value, problem)

    def test_the_older_endpoints_still_accept_the_keys_they_always_accepted(self):
        # require_internal_key without strict is what the CAO, COO, CTO and CMO use: a 43-character urlsafe key (the CAO's documented shape) must still open them.
        legacy = secrets.token_urlsafe(32)
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": legacy, "INTERNAL_COO_KEY": "short-but-set"}):
            security.require_internal_key(legacy)
            security.require_coo_key("short-but-set")
        with mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": legacy}), mock.patch("builtins.print"):
            with self.assertRaises(security.HTTPException) as caught:
                security.require_internal_key("wrong")
            self.assertEqual(caught.exception.status_code, 401)

    def test_only_the_cso_and_the_chief_of_staff_are_strict(self):
        import inspect

        for name in ("require_cso_key", "require_cos_key"):
            self.assertIn("strict=True", inspect.getsource(getattr(security, name)), name)
        for name in ("require_coo_key", "require_cto_key", "require_cmo_key", "require_council_key", "require_admin_key", "require_founder_key", "require_ceo_key"):
            self.assertNotIn("strict", inspect.getsource(getattr(security, name)), name)


class ExampleFilesTests(unittest.TestCase):
    @staticmethod
    def values(path: Path, name: str) -> list[str]:
        return re.findall(rf"(?m)^{name}=(.*?)\r?$", path.read_text(encoding="utf-8"))

    def test_both_example_files_carry_both_keys_exactly_once_and_empty(self):
        for path in (BACKEND_DIR / ".env.example", REPO_DIR / "frontend" / ".env.example"):
            for name in ("INTERNAL_CSO_KEY", "INTERNAL_COS_KEY"):
                self.assertEqual(self.values(path, name), [""], (path.parent.name, name))

    def test_no_internal_key_in_the_backend_example_holds_a_value(self):
        text = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for name, value in re.findall(r"(?m)^(INTERNAL_[A-Z_]*KEY)=(.*?)\r?$", text):
            self.assertEqual(value, "", name)

    def test_the_two_keys_are_secrets_on_both_render_services(self):
        render = (REPO_DIR / "render.yaml").read_text(encoding="utf-8")
        lines = render.splitlines()
        for name in ("INTERNAL_CSO_KEY", "INTERNAL_COS_KEY"):
            positions = [i for i, line in enumerate(lines) if line.strip() == f"- key: {name}"]
            self.assertEqual(len(positions), 2, name)  # production and staging
            for i in positions:
                self.assertTrue(lines[i + 1].strip().startswith("sync: false"), name)
            self.assertNotIn(f"{name}=", render)


if __name__ == "__main__":
    unittest.main()

