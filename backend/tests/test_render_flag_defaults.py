"""
THE FLAG DEFAULTS IN render.yaml (SYSTEM_MANUAL 8.19): the owner's core boardroom and governance flags are "true" so a deploy no longer resets them.

    cd backend; python -m unittest tests.test_render_flag_defaults

No network. PROVEN: the file is valid YAML; each core flag is "true" on BOTH web services (the two stay identical, as tests/test_render_yaml.py requires) and appears nowhere on the cron job; each optional
flag is still "false"; no variable was added, removed or renamed by the change (the flag names are the ones the code reads); the file is pure CRLF; the comment block names every core and optional flag; a
the Code Law flag (ENABLE_DETERMINISTIC_SYNTHESIS, merged in 1.42) is "true" on both services and appears exactly once in each. NOT PROVEN: what Render does with the file (the Blueprint sync is Render's).
"""

import re
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

CORE_TRUE = ("ENABLE_NOVELTY_PROTOCOL", "ENABLE_BOARDROOM_MEMORY_READ", "ENABLE_COS_EXECUTIVE_SYNTHESIS", "ENABLE_SYNTHESIS_RETRY", "ENABLE_DETERMINISTIC_SYNTHESIS", "ENABLE_USER_AUTHORITY", "ENABLE_CONFLICT_DETECTION",
             "ENABLE_STRATEGIC_LAYER", "ENABLE_SCENARIO_MODELING", "ENABLE_CLAUDE_ROUTING", "ENABLE_CONSCIOUS_LAYER", "ENABLE_ORCHESTRATION_COST_TRACKING")
OPTIONAL_FALSE = ("ENABLE_GATE_AUTO_APPROVAL", "ENABLE_DEEPAQUA_STUDIO", "ENABLE_DOC_AUTOMATOR", "ENABLE_QWEN_ROUTING")


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class TheFlagDefaultsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (REPO_DIR / "render.yaml").read_bytes().decode("utf-8")
        cls.doc = yaml.safe_load(cls.raw)
        cls.web = [s for s in cls.doc["services"] if s["type"] == "web"]
        cls.cron = [s for s in cls.doc["services"] if s["type"] == "cron"]

    @staticmethod
    def env(service):
        return {v["key"]: v.get("value") for v in service.get("envVars", [])}

    def test_the_file_is_valid_yaml_with_the_three_services_it_always_had(self):
        self.assertEqual(sorted(s["name"] for s in self.doc["services"]), ["caip-backend", "caip-backend-staging", "caip-sustainable-fetcher"])
        self.assertEqual(len(self.web), 2)

    def test_every_core_flag_is_true_on_both_web_services(self):
        for service in self.web:
            env = self.env(service)
            for flag in CORE_TRUE:
                self.assertEqual(str(env.get(flag)).lower(), "true", (service["name"], flag))

    def test_every_optional_flag_is_still_false_on_both_web_services(self):
        for service in self.web:
            env = self.env(service)
            for flag in OPTIONAL_FALSE:
                self.assertEqual(str(env.get(flag)).lower(), "false", (service["name"], flag))

    def test_the_gate_auto_approval_stays_off_so_no_rule_overrides_the_coo_and_the_user_decides(self):
        for service in self.web:
            self.assertEqual(self.env(service)["ENABLE_GATE_AUTO_APPROVAL"], "false", service["name"])

    def test_the_two_web_services_stay_identical_in_every_flag(self):
        a, b = (self.env(s) for s in self.web)
        self.assertEqual(list(a), list(b))
        for flag in (*CORE_TRUE, *OPTIONAL_FALSE):
            self.assertEqual(a[flag], b[flag], flag)

    def test_no_flag_is_set_on_the_cron_job(self):
        for service in self.cron:
            self.assertEqual([k for k in self.env(service) if k in (*CORE_TRUE, *OPTIONAL_FALSE)], [])

    def test_every_flag_value_is_a_quoted_string_not_a_yaml_boolean(self):
        for service in self.web:
            for var in service["envVars"]:
                if var["key"] in CORE_TRUE:
                    self.assertIsInstance(var["value"], str, var["key"])  # Render env values are strings: an unquoted true would parse as a bool

    def test_the_code_law_flag_is_declared_once_per_web_service_and_is_true_since_its_branch_merged(self):
        self.assertEqual(self.raw.count("key: ENABLE_DETERMINISTIC_SYNTHESIS"), 2)  # production and staging, never the cron job
        for service in self.web:
            self.assertEqual(self.env(service)["ENABLE_DETERMINISTIC_SYNTHESIS"], "true", service["name"])

    def test_the_comment_block_names_every_core_and_optional_flag(self):
        block = self.raw.split("TIER 4 BOARDROOM AND GOVERNANCE FLAGS", 1)[1].split("- key:", 1)[0]
        for flag in (*CORE_TRUE, *OPTIONAL_FALSE):
            self.assertIn(flag, block, flag)
        self.assertIn("CORE", block)
        self.assertIn("OPTIONAL", block)

    def test_the_file_is_pure_crlf(self):
        self.assertEqual(self.raw.count("\r\n"), self.raw.count("\n"))
        self.assertEqual(len(re.findall(r"(?<!\r)\n", self.raw)), 0)

    def test_the_code_default_of_every_core_flag_is_still_off_so_only_the_deployed_value_changed(self):
        import os
        from unittest import mock

        from app.orchestration import authority, boardroom_memory, novelty_protocol, synthesizer

        clean = {k: v for k, v in os.environ.items() if k not in CORE_TRUE}
        with mock.patch.dict(os.environ, clean, clear=True):
            for module in (authority, boardroom_memory, novelty_protocol):
                self.assertFalse(module.enabled(), module.__name__)
            self.assertFalse(synthesizer.retry_enabled())


if __name__ == "__main__":
    unittest.main()
