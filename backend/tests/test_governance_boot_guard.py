"""
D4 boot-guard: a process that is NOT on Render must never reach a governance database that is not on this machine.

WHY. A remote GOVERNANCE_DATABASE_URL left in a shell (it wins over backend/.env) once pointed a local live run at the production Neon database. The guard is in
app.governance.db.connect(), before any network access, so every caller is covered; the cleanup script has the one authorised override.

NOTHING HERE TOUCHES A NETWORK OR A REAL DATABASE: pg8000's connect is replaced by a fake, so a test that "connects" only proves the guard let the call through.
The URLs and passwords are made up. Run:  python -m unittest tests.test_governance_boot_guard   (from backend/)
"""

import contextlib
import io
import logging
import os
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(BACKEND_DIR / "scripts") not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR / "scripts"))

from app.governance import db  # noqa: E402
import cleanup_stray_cto_memory as script  # noqa: E402

PASSWORD = "s3cretpw-Zq91"
USER = "guard_user"
REMOTE_HOST = "ep-example.neon.tech"
REMOTE_URL = f"postgresql://{USER}:{PASSWORD}@{REMOTE_HOST}:5432/neondb?sslmode=require"
LOCAL_URLS = {
    "localhost": f"postgresql://{USER}:{PASSWORD}@localhost:51214/caip_local?sslmode=disable",
    "127.0.0.1": f"postgresql://{USER}:{PASSWORD}@127.0.0.1:51214/caip_local?sslmode=disable",
    "::1": f"postgresql://{USER}:{PASSWORD}@[::1]:51214/caip_local?sslmode=disable",
}
GUARD_ENV = ("RENDER", db.ALLOW_REMOTE_ENV, "GOVERNANCE_DATABASE_URL", "DATABASE_URL")
CONNECTED = object()


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@contextlib.contextmanager
def captured_logs():
    """Every log line from any logger (root handler, root level DEBUG), as plain messages."""
    root, handler = logging.getLogger(), Capture()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler.lines
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


class GuardCase(unittest.TestCase):
    """A clean environment (none of the four variables set) and a fake pg8000 connect that records its calls."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in GUARD_ENV:
            os.environ.pop(key, None)
        fake = mock.patch("pg8000.dbapi.connect", return_value=CONNECTED)
        self.pg_connect = fake.start()
        self.addCleanup(fake.stop)

    def env(self, url=REMOTE_URL, render=None, allow=None, var="GOVERNANCE_DATABASE_URL"):
        os.environ[var] = url
        if render is not None:
            os.environ["RENDER"] = render
        if allow is not None:
            os.environ[db.ALLOW_REMOTE_ENV] = allow


class LocalEnvironmentRemoteHostIsBlockedTests(GuardCase):
    def test_a_remote_host_from_a_local_environment_raises_the_boot_guard_error(self):
        self.env()
        with self.assertRaises(db.BootGuardError):
            db.connect()
        self.pg_connect.assert_not_called()  # refused before any network access

    def test_it_is_a_governance_db_error_so_existing_handlers_still_catch_it(self):
        self.assertTrue(issubclass(db.BootGuardError, db.GovernanceDBError))
        self.env()
        with self.assertRaises(db.GovernanceDBError):
            db.connect()

    def test_the_message_names_the_redacted_host_and_says_how_to_override(self):
        self.env()
        with self.assertRaises(db.BootGuardError) as caught:
            db.connect()
        message = str(caught.exception)
        self.assertIn(f"Boot-guard: local environment refusing remote governance host ({REMOTE_HOST})", message)
        self.assertIn(f"{db.ALLOW_REMOTE_ENV}=1", message)
        for secret in (PASSWORD, USER, "neondb", "postgresql://"):
            self.assertNotIn(secret, message)

    def test_the_fallback_variable_database_url_is_guarded_too(self):
        self.env(var="DATABASE_URL")
        with self.assertRaises(db.BootGuardError):
            db.connect()

    def test_the_default_transaction_is_guarded_because_it_connects_through_connect(self):
        self.env()
        with self.assertRaises(db.BootGuardError):
            with db.transaction():
                self.fail("the block must not run")
        self.pg_connect.assert_not_called()

    def test_anything_that_is_not_exactly_render_true_counts_as_local(self):
        for value in ("1", "True", "TRUE", "yes", "false", ""):
            with self.subTest(RENDER=value):
                self.env(render=value)
                self.assertFalse(db.running_on_render())
                with self.assertRaises(db.BootGuardError):
                    db.connect()

    def test_parsing_stays_pure_a_remote_url_still_parses(self):
        self.assertEqual(db.parse_url(REMOTE_URL)["host"], REMOTE_HOST)  # the guard is in connect(), not parse_url()


class LocalEnvironmentLocalHostConnectsTests(GuardCase):
    def test_every_local_address_connects_normally(self):
        for host, url in LOCAL_URLS.items():
            with self.subTest(host=host):
                self.pg_connect.reset_mock()
                self.env(url)
                self.assertIs(db.connect(), CONNECTED)
                self.assertEqual(self.pg_connect.call_args.kwargs["host"], host)

    def test_a_local_host_logs_nothing(self):
        self.env(LOCAL_URLS["localhost"])
        with captured_logs() as lines:
            db.connect()
        self.assertEqual(lines, [])

    def test_a_host_that_only_looks_local_is_not_let_through(self):
        for host in ("localhost.example.com", "127.0.0.1.nip.io", "0.0.0.0"):
            with self.subTest(host=host):
                self.env(f"postgresql://u:p@{host}:5432/x")
                with self.assertRaises(db.BootGuardError):
                    db.connect()


class ProductionEnvironmentRemoteHostConnectsTests(GuardCase):
    def test_on_render_a_remote_host_connects_normally(self):
        self.env(render="true")
        self.assertTrue(db.running_on_render())
        self.assertIs(db.connect(), CONNECTED)
        self.assertEqual(self.pg_connect.call_args.kwargs["host"], REMOTE_HOST)

    def test_on_render_nothing_is_logged_by_the_guard(self):
        self.env(render="true")
        with captured_logs() as lines:
            db.connect()
        self.assertEqual(lines, [])



class OverrideTests(GuardCase):
    def test_the_override_lets_a_local_environment_reach_a_remote_host(self):
        self.env(allow="1")
        self.assertIs(db.connect(), CONNECTED)
        self.assertEqual(self.pg_connect.call_args.kwargs["host"], REMOTE_HOST)

    def test_only_the_exact_value_1_is_an_override(self):
        for value in ("0", "true", "yes", "on", "", " 1"):
            with self.subTest(value=value):
                self.env(allow=value)
                with self.assertRaises(db.BootGuardError):
                    db.connect()

    def test_an_override_warns_with_the_redacted_target_only(self):
        self.env(allow="1")
        with captured_logs() as lines:
            db.connect()
        self.assertEqual(len(lines), 1)
        self.assertIn(f"{REMOTE_HOST}:5432/neondb", lines[0])
        self.assertIn(db.ALLOW_REMOTE_ENV, lines[0])

    def test_the_cleanup_script_wires_allow_remote_to_the_override_for_its_own_process_only(self):
        self.env()
        seen = []

        async def fake_cleanup(*args, **kwargs):
            seen.append(os.environ.get(db.ALLOW_REMOTE_ENV))
            seen.append(db.connect())  # through the REAL guard: it must let this call through
            return []

        with mock.patch.object(script, "cleanup", fake_cleanup), contextlib.redirect_stdout(io.StringIO()):
            code = script.main(["--allow-remote"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, ["1", CONNECTED])
        self.assertNotIn(db.ALLOW_REMOTE_ENV, os.environ)  # put back when the script ends

    def test_the_script_restores_an_override_that_was_already_set(self):
        os.environ[db.ALLOW_REMOTE_ENV] = "0"
        with script.remote_allowed(True):
            self.assertEqual(os.environ[db.ALLOW_REMOTE_ENV], "1")
        self.assertEqual(os.environ[db.ALLOW_REMOTE_ENV], "0")

    def test_the_script_restores_the_variable_even_when_the_run_fails(self):
        with self.assertRaises(RuntimeError):
            with script.remote_allowed(True):
                raise RuntimeError("boom")
        self.assertNotIn(db.ALLOW_REMOTE_ENV, os.environ)

    def test_without_allow_remote_the_script_sets_nothing(self):
        with script.remote_allowed(False):
            self.assertNotIn(db.ALLOW_REMOTE_ENV, os.environ)


class CleanupScriptRefusalTests(GuardCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(script, "cleanup", side_effect=AssertionError("must not run")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_dry_run_on_a_remote_database_now_needs_allow_remote(self):
        self.env()
        code, out, err = self.run_main([])
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", err)
        self.assertIn("look at it or change it", err)
        self.assertIn(f"{REMOTE_HOST}:5432/neondb", out)  # the first line still says WHICH database
        self.assertNotIn(PASSWORD, out + err)

    def test_an_apply_on_a_remote_database_still_needs_allow_remote(self):
        self.env()
        code, _, err = self.run_main(["--apply"])
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", err)

    def test_a_local_database_needs_no_flag(self):
        self.env(LOCAL_URLS["localhost"])
        with mock.patch.object(script, "cleanup", mock.AsyncMock(return_value=[])), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(script.main([]), 0)

    def test_a_guard_refusal_inside_the_run_is_an_error_line_not_a_traceback(self):
        self.env(LOCAL_URLS["localhost"])  # passes the script's own check, then the guard refuses inside the run

        async def refused(*args, **kwargs):
            raise db.BootGuardError(f"Boot-guard: local environment refusing remote governance host ({REMOTE_HOST}).")

        err = io.StringIO()
        with mock.patch.object(script, "cleanup", refused), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(script.main([]), 1)
        self.assertIn("Boot-guard", err.getvalue())



class TheGuardIsNotRetriedWithAnotherDriverTests(GuardCase):
    def setUp(self):
        super().setUp()
        script._DRIVER["pg8000_error"] = None
        self.addCleanup(script._DRIVER.update, pg8000_error=None)
        module, extras = ModuleType("psycopg2"), ModuleType("psycopg2.extras")
        extras.RealDictCursor = object()
        module.extras = extras
        module.connect = mock.Mock(return_value=CONNECTED)
        patcher = mock.patch.dict(sys.modules, {"psycopg2": module, "psycopg2.extras": extras})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.psycopg2_connect = module.connect

    def test_a_guard_refusal_is_raised_and_psycopg2_is_never_tried(self):
        self.env()
        with self.assertRaises(db.BootGuardError):
            script.open_connection()
        self.psycopg2_connect.assert_not_called()
        self.assertIsNone(script._DRIVER["pg8000_error"])  # a refusal is not recorded as a failed pg8000 connection

    def test_a_guard_refusal_does_not_log_the_pg8000_fallback_warning(self):
        self.env()
        with captured_logs() as lines, self.assertRaises(db.BootGuardError):
            script.open_connection()
        self.assertEqual([line for line in lines if "psycopg2" in line], [])

    def test_a_genuine_connection_error_still_falls_back_to_psycopg2(self):
        self.env(allow="1")  # the guard lets it through, then pg8000 itself fails
        self.pg_connect.side_effect = RuntimeError("ScramException: server signature mismatch")
        with captured_logs():
            self.assertIs(script.open_connection(), CONNECTED)
        self.psycopg2_connect.assert_called_once()
        self.assertIn(REMOTE_HOST, self.psycopg2_connect.call_args.args[0])


class LogsNeverCarryTheUrlOrThePasswordTests(GuardCase):
    def assert_clean(self, text):
        for secret in (PASSWORD, USER, REMOTE_URL, "postgresql://"):
            self.assertNotIn(secret, text)

    def test_the_override_warning_has_no_password_user_or_url(self):
        self.env(allow="1")
        with captured_logs() as lines:
            db.connect()
        self.assertTrue(lines)
        self.assert_clean("\n".join(lines))

    def test_the_refusal_message_and_every_log_line_have_no_password(self):
        self.env()
        with captured_logs() as lines, self.assertRaises(db.BootGuardError) as caught:
            db.connect()
        self.assert_clean("\n".join(lines) + str(caught.exception))

    def test_a_failed_connection_whose_driver_error_repeats_the_password_does_not_leak_it(self):
        self.env(render="true")
        self.pg_connect.side_effect = RuntimeError(f"login failed for {USER} with password {PASSWORD} at {REMOTE_URL}")
        with captured_logs() as lines, self.assertRaises(db.GovernanceDBError) as caught:
            db.connect()
        self.assertNotIsInstance(caught.exception, db.BootGuardError)
        self.assert_clean("\n".join(lines) + str(caught.exception))

    def test_a_script_run_with_the_override_prints_and_logs_no_password(self):
        self.env()
        out, err = io.StringIO(), io.StringIO()

        async def connect_once(*args, **kwargs):
            db.connect()
            return []

        with captured_logs() as lines, mock.patch.object(script, "cleanup", connect_once), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(script.main(["--allow-remote"]), 0)
        self.assertIn(f"{REMOTE_HOST}:5432/neondb", out.getvalue())
        self.assert_clean("\n".join(lines) + out.getvalue() + err.getvalue())


if __name__ == "__main__":
    unittest.main()

