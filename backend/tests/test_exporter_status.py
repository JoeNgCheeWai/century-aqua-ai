"""
GET /api/internal/exporter_status and the boot line "Trajectory Exporter: ENABLED/DISABLED" (app/api/exporter_status.py, app/orchestration/trajectory_capture.py status() / startup_line(), app/main.py).

    cd backend; python -m unittest tests.test_exporter_status

No network, no database, no model. PROVEN: the route is gated by INTERNAL_ADMIN_KEY like every other operator read (401 wrong or missing, no agent key opens it, 503 unset, checked first);
it reports the switch, the raw setting (so a typo is visible), the sink, the threshold and the counters; it never holds a secret or text; asking never builds the exporter; the startup hook prints
exactly one line, and a failure in it cannot stop the app. NOT PROVEN: what Render's log shows (it is stdout, like the other startup lines), or the live environment of a deployed service.
"""

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402  (it loads .env first; every test below then builds the environment it needs)
from app.orchestration import trajectory_capture as cap  # noqa: E402
from engine.governance import trajectory_exporter as tx  # noqa: E402

KEY = "admin-key-aaaaaaaa"
URL = "/api/internal/exporter_status"
HEADERS = {"X-Internal-Admin-Key": KEY}
CLEAR = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "ENABLE_TRAJECTORY_EXPORT", "TRAJECTORY_SINK", "TRAJECTORY_MIN_CONFIDENCE", "TRAJECTORY_THINKING_EFFORT", "S3_TRAJECTORY_BUCKET", "ENABLE_IMMUNE_SYSTEM",
         "INTERNAL_ADMIN_KEY")


def env(**extra):
    base = {k: v for k, v in os.environ.items() if k not in CLEAR}
    return mock.patch.dict(os.environ, {**base, "INTERNAL_ADMIN_KEY": KEY, **extra}, clear=True)


class Case(unittest.TestCase):
    def setUp(self):
        cap.set_exporter(None)
        self.addCleanup(cap.set_exporter, None)
        self.client = TestClient(app)

    def status(self, **extra):
        with env(**extra):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class KeyGateTests(Case):
    def test_a_missing_or_wrong_key_is_401(self):
        with env():
            for headers in ({}, {"X-Internal-Admin-Key": "wrong"}, {"X-Internal-Admin-Key": ""}):
                self.assertEqual(self.client.get(URL, headers=headers).status_code, 401, headers)

    def test_no_other_agents_key_opens_it(self):
        with env(INTERNAL_CAO_KEY="cao-key", INTERNAL_COO_KEY="coo-key"):
            for header, key in (("X-Internal-CAO-Key", "cao-key"), ("X-Internal-COO-Key", "coo-key")):
                self.assertEqual(self.client.get(URL, headers={header: key}).status_code, 401, header)

    def test_with_no_admin_key_on_the_server_it_answers_503_and_never_leaks_the_state(self):
        with env(INTERNAL_ADMIN_KEY=""):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("enabled", response.text)

    def test_the_key_is_checked_before_the_state_is_read(self):
        with env(), mock.patch.object(cap, "status", side_effect=AssertionError("read before the key check")) as read:
            self.assertEqual(self.client.get(URL).status_code, 401)
        read.assert_not_called()

    def test_it_is_read_only(self):
        with env():
            for method in ("post", "put", "patch", "delete"):
                self.assertEqual(getattr(self.client, method)(URL, headers=HEADERS).status_code, 405, method)


class ReportsTheLiveStateTests(Case):
    def test_nothing_set_it_is_off_with_the_defaults(self):
        state = self.status()
        self.assertEqual((state["enabled"], state["enabled_setting"], state["sink"], state["min_confidence"], state["thinking_effort"]), (False, "", "file", 0.8, "medium"))
        self.assertIsNone(state["stats"])

    def test_every_accepted_spelling_turns_it_on_and_a_near_miss_does_not_and_is_visible(self):
        for value in ("true", "TRUE", " on ", "1", "yes"):
            self.assertTrue(self.status(ENABLE_TRAJECTORY_EXPORT=value)["enabled"], value)
        typo = self.status(ENABLE_TRAJECTORY_EXPORT="enabled")
        self.assertEqual((typo["enabled"], typo["enabled_setting"]), (False, "enabled"))  # the exact trap: it LOOKS on, it is off, and the raw value says why

    def test_it_agrees_with_the_code_that_decides(self):
        for value in ("true", "enabled", "false", ""):
            with env(ENABLE_TRAJECTORY_EXPORT=value):
                self.assertEqual(self.client.get(URL, headers=HEADERS).json()["enabled"], tx.enabled(), value)

    def test_the_sink_the_threshold_and_the_thinking_effort_are_reported(self):
        state = self.status(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="Postgres", TRAJECTORY_MIN_CONFIDENCE="0.9", TRAJECTORY_THINKING_EFFORT="high", DATABASE_URL="postgresql://u:pw@h/db")
        self.assertEqual((state["sink"], state["min_confidence"], state["thinking_effort"], state["sink_configured"]), ("postgres", 0.9, "high", True))
        self.assertEqual(self.status(TRAJECTORY_THINKING_EFFORT="off")["thinking_effort"], "off")

    def test_an_unknown_sink_shows_what_it_fell_back_to_and_the_raw_setting(self):
        state = self.status(TRAJECTORY_SINK="kafka")
        self.assertEqual((state["sink"], state["sink_setting"]), ("file", "kafka"))

    def test_an_unusable_threshold_reports_the_default_that_is_really_used(self):
        self.assertEqual(self.status(TRAJECTORY_MIN_CONFIDENCE="80")["min_confidence"], 0.8)

    def test_a_sink_that_cannot_work_is_flagged_not_configured(self):
        self.assertFalse(self.status(TRAJECTORY_SINK="postgres")["sink_configured"])
        self.assertFalse(self.status(TRAJECTORY_SINK="s3")["sink_configured"])
        self.assertTrue(self.status(TRAJECTORY_SINK="s3", S3_TRAJECTORY_BUCKET="b")["sink_configured"])

    def test_the_immune_switch_single_agent_capture_needs_is_reported(self):
        self.assertFalse(self.status()["immune_system_on"])
        self.assertTrue(self.status(ENABLE_IMMUNE_SYSTEM="true")["immune_system_on"])


class NoSecretsAndNoSideEffectsTests(Case):
    def test_no_bucket_name_url_password_or_path_is_in_the_answer(self):
        with env(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="s3", S3_TRAJECTORY_BUCKET="secret-bucket-name", AWS_SECRET_ACCESS_KEY="SECRETAWSKEY", DATABASE_URL="postgresql://u:SECRETPW@db.internal/x",
                 TRAJECTORY_EXPORT_PATH="C:/private/path.jsonl"):
            text = self.client.get(URL, headers=HEADERS).text
        for secret in ("secret-bucket-name", "SECRETAWSKEY", "SECRETPW", "db.internal", "private"):
            self.assertNotIn(secret, text, secret)

    def test_asking_never_builds_the_exporter_or_starts_its_thread(self):
        self.status(ENABLE_TRAJECTORY_EXPORT="true")
        self.assertIsNone(cap.peek_exporter())

    def test_once_built_it_reports_the_sink_in_use_the_counters_and_a_restart_is_flagged(self):
        with env(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="file"):
            exporter = cap.get_exporter()
        self.addCleanup(exporter.close)
        state = self.status(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="file")
        self.assertEqual((state["sink_in_use"], state["restart_needed"], state["stats"]), ("file", False, {}))
        changed = self.status(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="postgres", DATABASE_URL="postgresql://u:p@h/d")
        self.assertEqual((changed["sink"], changed["sink_in_use"], changed["restart_needed"]), ("postgres", "file", True))

    def test_a_failure_reading_the_state_is_reported_by_type_and_never_raises(self):
        with env(), mock.patch.object(cap, "min_confidence", side_effect=ValueError("SECRET detail")):
            response = self.client.get(URL, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()), (200, {"error": "ValueError"}))
        self.assertNotIn("SECRET", response.text)


class StartupLineTests(Case):
    def line(self, **extra):
        with env(**extra):
            return cap.startup_line()

    def test_off_says_disabled_and_why(self):
        self.assertTrue(self.line().startswith("Trajectory Exporter: DISABLED"))
        self.assertIn("is not set", self.line())
        self.assertIn("'enabled'", self.line(ENABLE_TRAJECTORY_EXPORT="enabled"))

    def test_on_says_enabled_with_the_sink_and_the_threshold(self):
        line = self.line(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="postgres", TRAJECTORY_MIN_CONFIDENCE="0.85", DATABASE_URL="postgresql://u:p@h/d", ENABLE_IMMUNE_SYSTEM="true")
        self.assertEqual(line, "Trajectory Exporter: ENABLED (sink=postgres, min_confidence=0.85, thinking_effort=medium)")

    def test_on_with_a_sink_that_cannot_work_or_no_immune_screen_warns(self):
        line = self.line(ENABLE_TRAJECTORY_EXPORT="true", TRAJECTORY_SINK="postgres")
        self.assertIn("ENABLED (sink=postgres", line)
        self.assertIn("the sink is not configured", line)
        self.assertIn("ENABLE_IMMUNE_SYSTEM is off", line)

    def test_the_startup_hook_prints_exactly_one_line_through_the_real_app(self):
        buffer = io.StringIO()
        with env(ENABLE_TRAJECTORY_EXPORT="true", ENABLE_CHIEF_OF_STAFF="false", ORCHESTRATION_OPTIMIZER_SCHEDULE="false", ENABLE_SCHEDULED_FETCH="false"):
            with contextlib.redirect_stdout(buffer), TestClient(app):
                pass
        lines = [line for line in buffer.getvalue().splitlines() if line.startswith("Trajectory Exporter:")]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("ENABLED", lines[0])

    def test_a_failure_in_the_startup_hook_is_printed_and_the_app_still_starts(self):
        buffer = io.StringIO()
        with env(ENABLE_CHIEF_OF_STAFF="false", ORCHESTRATION_OPTIMIZER_SCHEDULE="false", ENABLE_SCHEDULED_FETCH="false"), mock.patch.object(cap, "startup_line", side_effect=RuntimeError("boom")):
            with contextlib.redirect_stdout(buffer), TestClient(app) as client:
                self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertIn("Trajectory Exporter: UNKNOWN (could not report its state: RuntimeError)", buffer.getvalue())

    def test_the_hook_uses_print_because_the_app_configures_no_logger(self):
        source = (BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8")
        self.assertIn("print(trajectory_capture.startup_line(), flush=True)", source)


if __name__ == "__main__":
    unittest.main()
