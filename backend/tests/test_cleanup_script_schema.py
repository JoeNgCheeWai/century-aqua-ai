"""
The clean-up script (backend/scripts/cleanup_stray_cto_memory.py) against the Neon schema: no ExecutiveMemory.status column, camelCase names, and a pg8000 login that fails.

    cd backend; python -m unittest tests.test_cleanup_script_schema

No database and no network. A FakeConnection stands in for the driver and answers the script's SQL for either schema (with or without the status column), and records every
statement. WHAT THESE PROVE: the script detects the missing column and DELETEs instead of UPDATE-ing (and says so), keeps the soft delete when the column exists, changes nothing
in a dry run, writes the AdminAuditLog row either way, only ever names camelCase columns, and falls back to psycopg2 when pg8000 fails. WHAT THEY CANNOT PROVE: that Neon accepts
the psycopg2 login. That needs a real run against Neon (a dry run first).
"""

import asyncio
import contextlib
import io
import json
import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(BACKEND_DIR / "scripts") not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR / "scripts"))

import cleanup_stray_cto_memory as script  # noqa: E402

SCRIPT_PATH = BACKEND_DIR / "scripts" / "cleanup_stray_cto_memory.py"
URL = "postgresql://neon_user:s3cretpw@ep-example.neon.tech:5432/neondb?sslmode=require&schema=public"
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
STRAY = {"id": "mem-row-1", "vectorId": "mem-" + "a" * 32, "role": "CTO", "title": "Placeholder", "insight": "placeholder text", "context": "ctx",
         "createdAt": datetime(2026, 12, 5, 9, 0)}
SELECT_COLUMNS = ("id", "vectorId", "role", "title", "insight", "context", "createdAt")


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.description, self._rows, self.rowcount = conn, None, [], -1

    def execute(self, sql, params=()):
        self.conn.statements.append((sql, tuple(params)))
        self.rowcount, self.description, self._rows = 1, None, []
        if "information_schema.columns" in sql:
            self.description, self._rows = [("found",)], ([(1,)] if self.conn.has_status else [])
        elif sql.startswith("SELECT") and "FOR UPDATE" in sql:
            self.description, self._rows = [("id",), ("status",)], [(STRAY["id"], self.conn.row_status)]
        elif sql.startswith("SELECT"):
            names = SELECT_COLUMNS + (("status",) if self.conn.has_status else ())
            row = {**STRAY, "status": self.conn.row_status}
            self.description, self._rows = [(name,) for name in names], [tuple(row[name] for name in names)]

    def fetchall(self):
        return self._rows


class FakeConnection:
    """Postgres as the script sees it. ``has_status`` picks the schema. Records every statement, commit and rollback."""

    def __init__(self, has_status: bool, row_status: str = "active"):
        self.has_status, self.row_status, self.statements, self.commits, self.rollbacks = has_status, row_status, [], 0, 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def verbs(self):
        return [sql.split()[0] for sql, _ in self.statements]

    def writes(self, verb):
        return [(sql, params) for sql, params in self.statements if sql.startswith(verb)]


class ScriptTestCase(unittest.TestCase):
    def setUp(self):
        script._DRIVER["pg8000_error"] = None
        self.addCleanup(script._DRIVER.update, pg8000_error=None)

    def use(self, conn):
        """Point the script's pg8000 path (db.connect) at ``conn``, with a database URL set."""
        for patcher in (mock.patch.object(script.db, "connect", return_value=conn), mock.patch.object(script.db, "database_url", return_value=URL),
                        mock.patch.object(script.db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return conn

    def run_cleanup(self, apply):
        said = []
        found = asyncio.run(script.cleanup(24, apply=apply, now=NOW, say=said.append))
        return found, said


class MissingStatusColumnFallsBackToDeleteTests(ScriptTestCase):
    def test_without_a_status_column_apply_deletes_the_row_and_does_not_update_status(self):
        conn = self.use(FakeConnection(has_status=False))
        found, _ = self.run_cleanup(apply=True)
        self.assertEqual([(r["id"], r["archived"], r["mode"]) for r in found], [(STRAY["id"], True, script.MODE_DELETE)])
        deletes = conn.writes("DELETE")
        self.assertEqual(len(deletes), 1)
        self.assertIn('DELETE FROM "ExecutiveMemory"', deletes[0][0])
        self.assertEqual(deletes[0][1], (STRAY["id"], "CTO"))
        self.assertEqual(conn.writes("UPDATE"), [])
        self.assertFalse(any('"status"' in sql for sql, _ in conn.statements if "information_schema" not in sql), "no statement may name the missing column")

    def test_the_decision_is_logged_in_the_output(self):
        self.use(FakeConnection(has_status=False))
        _, said = self.run_cleanup(apply=True)
        self.assertEqual(len(said), 1)
        self.assertIn("NO status column", said[0])
        self.assertIn("DELETE FROM", said[0])

    def test_the_removal_still_goes_in_the_admin_audit_log_with_what_was_deleted(self):
        conn = self.use(FakeConnection(has_status=False))
        self.run_cleanup(apply=True)
        inserts = conn.writes("INSERT")
        self.assertEqual(len(inserts), 1)  # no memory_status_change row: nothing changed status
        sql, params = inserts[0]
        self.assertIn('"AdminAuditLog"', sql)
        self.assertEqual(params[:4], (script.ACTOR, script.ACTION, "ExecutiveMemory", STRAY["vectorId"]))
        details = json.loads(params[4])
        self.assertEqual((details["removed"], details["vector_id"], details["soft_delete"], details["now_status"]), (STRAY["id"], STRAY["vectorId"], False, "deleted"))
        self.assertEqual((details["insight"], details["reason"], details["mode"]), (STRAY["insight"], script.WHY_PLACEHOLDER, script.MODE_DELETE))

    def test_the_delete_and_its_audit_row_are_one_transaction(self):
        conn = self.use(FakeConnection(has_status=False))
        self.run_cleanup(apply=True)
        verbs = conn.verbs()
        self.assertEqual(verbs[verbs.index("DELETE"):], ["DELETE", "INSERT"])
        self.assertEqual(conn.rollbacks, 0)

    def test_a_failed_audit_row_rolls_the_delete_back(self):
        conn = self.use(FakeConnection(has_status=False))
        real_execute = FakeCursor.execute

        def failing(cursor, sql, params=()):
            if sql.startswith("INSERT"):
                raise RuntimeError("audit write failed")
            return real_execute(cursor, sql, params)

        with mock.patch.object(FakeCursor, "execute", failing):
            found, _ = self.run_cleanup(apply=True)
        self.assertEqual([r["archived"] for r in found], [False])  # reported as failed, not as deleted
        self.assertGreaterEqual(conn.rollbacks, 1)

    def test_a_dry_run_deletes_nothing_and_says_so(self):
        conn = self.use(FakeConnection(has_status=False))
        found, said = self.run_cleanup(apply=False)
        self.assertEqual([(r["archived"], r["mode"]) for r in found], [(None, script.MODE_DELETE)])
        self.assertEqual(set(conn.verbs()), {"SELECT"})
        self.assertIn("nothing is deleted", said[0])

    def test_main_without_apply_is_a_dry_run_by_default_and_prints_the_decision(self):
        conn = self.use(FakeConnection(has_status=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = script.main(["--allow-remote"])  # URL is a remote (neon.tech) host: since D4 even a dry run needs --allow-remote
        self.assertEqual(code, 0)
        self.assertEqual(set(conn.verbs()), {"SELECT"})
        self.assertIn("DRY RUN", out.getvalue())
        self.assertIn("NO status column", out.getvalue())
        self.assertIn("would DELETE", out.getvalue())

    def test_main_apply_prints_deleted(self):
        self.use(FakeConnection(has_status=False))
        out = io.StringIO()
        with mock.patch.object(script, "is_local_database", return_value=True), contextlib.redirect_stdout(out):
            code = script.main(["--apply"])
        self.assertEqual(code, 0)
        self.assertIn("- DELETED:", out.getvalue())


class TheSchemaWithAStatusColumnStillArchivesTests(ScriptTestCase):
    def test_with_a_status_column_apply_archives_and_never_deletes(self):
        conn = self.use(FakeConnection(has_status=True))
        found, said = self.run_cleanup(apply=True)
        self.assertEqual([(r["id"], r["archived"], r["mode"], r["status"]) for r in found], [(STRAY["id"], True, script.MODE_ARCHIVE, "active")])
        self.assertEqual(conn.writes("DELETE"), [])
        self.assertEqual([params for _, params in conn.writes("UPDATE")], [("archived", STRAY["id"])])
        self.assertIn("has a status column", said[0])

    def test_both_audit_rows_are_written_and_the_cleanup_row_says_it_was_a_soft_delete(self):
        conn = self.use(FakeConnection(has_status=True))
        self.run_cleanup(apply=True)
        inserts = conn.writes("INSERT")
        self.assertEqual([params[1] for _, params in inserts], [script.STATUS_ACTION, script.ACTION])
        details = json.loads(inserts[1][1][4])
        self.assertEqual((details["previous_status"], details["now_status"], details["soft_delete"]), ("active", "archived", True))

    def test_the_search_excludes_archived_rows_when_the_column_exists(self):
        conn = self.use(FakeConnection(has_status=True))
        self.run_cleanup(apply=False)
        self.assertTrue(any('"status" <>' in sql for sql, _ in conn.statements))

    def test_a_row_archived_meanwhile_is_not_touched_again(self):
        conn = self.use(FakeConnection(has_status=True))
        found, _ = self.run_cleanup(apply=False)
        conn.row_status = "archived"  # someone archived it between the look and the apply
        self.assertFalse(script._apply_sync(found[0], script.MODE_ARCHIVE, "x"))
        self.assertEqual(conn.writes("UPDATE"), [])
        self.assertEqual(conn.writes("INSERT"), [])

    def test_a_dry_run_changes_nothing(self):
        conn = self.use(FakeConnection(has_status=True))
        self.run_cleanup(apply=False)
        self.assertEqual(set(conn.verbs()), {"SELECT"})


class TheScriptUsesTheRealCamelCaseColumnNamesTests(ScriptTestCase):
    SNAKE = re.compile(r"created_at|vector_id|source_chat_id", re.IGNORECASE)

    def test_every_statement_it_sends_names_createdAt_and_vectorId_and_no_snake_case(self):
        for has_status in (True, False):
            with self.subTest(has_status=has_status):
                conn = FakeConnection(has_status=has_status)
                with mock.patch.object(script.db, "connect", return_value=conn), mock.patch.object(script.db, "is_configured", return_value=True):
                    asyncio.run(script.cleanup(24, apply=True, now=NOW, say=lambda _: None))
                sent = [sql for sql, _ in conn.statements]
                self.assertTrue(sent)
                self.assertFalse([sql for sql in sent if self.SNAKE.search(sql)], sent)
                search = next(sql for sql in sent if sql.startswith("SELECT") and '"ExecutiveMemory"' in sql and "information_schema" not in sql)
                self.assertIn('"createdAt"', search)
                self.assertIn('"vectorId"', search)

    def test_the_source_file_has_no_snake_case_column_name_outside_python_identifiers(self):
        text = SCRIPT_PATH.read_text(encoding="utf-8")
        sql_lines = [line for line in text.splitlines() if re.search(r"""['"](?:SELECT|INSERT INTO|UPDATE|DELETE FROM)\b""", line)]
        self.assertTrue(sql_lines)
        self.assertFalse([line for line in sql_lines if self.SNAKE.search(line)], sql_lines)
        self.assertIn('"createdAt"', text)

    def test_the_rows_it_returns_are_keyed_createdAt_and_vectorId(self):
        self.use(FakeConnection(has_status=True))
        found, _ = self.run_cleanup(apply=False)
        self.assertIn("createdAt", found[0])
        self.assertIn("vectorId", found[0])
        self.assertNotIn("created_at", found[0])


class Pg8000FailureFallsBackToPsycopg2Tests(ScriptTestCase):
    SCRAM = RuntimeError("ScramException: server signature mismatch")

    def fake_psycopg2(self, conn=None, error=None):
        """A stand-in psycopg2 (it is not installed in the venv): records the connect call and hands out ``conn``."""
        module, extras = ModuleType("psycopg2"), ModuleType("psycopg2.extras")
        extras.RealDictCursor = object()
        module.extras = extras
        module.connect = mock.Mock(side_effect=error) if error else mock.Mock(return_value=conn)
        patcher = mock.patch.dict(sys.modules, {"psycopg2": module, "psycopg2.extras": extras})
        patcher.start()
        self.addCleanup(patcher.stop)
        return module, extras

    def configure(self):
        """pg8000 fails with a SCRAM error on every connect."""
        for patcher in (mock.patch.object(script.db, "connect", side_effect=self.SCRAM), mock.patch.object(script.db, "database_url", return_value=URL),
                        mock.patch.object(script.db, "is_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_when_pg8000_fails_it_warns_and_connects_with_psycopg2(self):
        self.configure()
        conn = FakeConnection(has_status=False)
        module, extras = self.fake_psycopg2(conn)
        with self.assertLogs("cleanup_stray_cto_memory", level="WARNING") as logs:
            self.assertIs(script.open_connection(), conn)
        self.assertIn("pg8000 connection failed", logs.output[0])
        self.assertIn("psycopg2", logs.output[0])
        args, kwargs = module.connect.call_args
        self.assertEqual(kwargs["cursor_factory"], extras.RealDictCursor)
        self.assertIn("ep-example.neon.tech", args[0])
        self.assertNotIn("schema=public", args[0])  # a Prisma-only parameter, which libpq rejects
        self.assertIn("sslmode=require", args[0])

    def test_the_whole_cleanup_runs_over_psycopg2_and_pg8000_is_tried_only_once(self):
        self.configure()
        self.fake_psycopg2(FakeConnection(has_status=False))
        with self.assertLogs("cleanup_stray_cto_memory", level="WARNING") as logs:
            found, _ = self.run_cleanup(apply=True)
        self.assertEqual([r["archived"] for r in found], [True])
        self.assertEqual(len([line for line in logs.output if "pg8000 connection failed" in line]), 1)
        self.assertEqual(script.db.connect.call_count, 1)

    def test_psycopg2_dict_rows_work_like_pg8000_tuple_rows(self):
        class DictCursor:
            description = [("id",), ("vectorId",)]

            def fetchall(self):
                return [{"id": "1", "vectorId": "v"}]

        self.assertEqual(script._rows(DictCursor()), [{"id": "1", "vectorId": "v"}])

    def test_when_both_drivers_fail_the_error_carries_both_messages_and_no_password(self):
        self.configure()
        self.fake_psycopg2(error=RuntimeError("could not connect, password s3cretpw rejected"))
        with self.assertLogs("cleanup_stray_cto_memory", level="WARNING"), self.assertRaises(script.DriverError) as ctx:
            script.open_connection()
        message = str(ctx.exception)
        self.assertIn("Both pg8000 and psycopg2 failed", message)
        self.assertIn("ScramException", message)
        self.assertIn("could not connect", message)
        self.assertNotIn("s3cretpw", message)

    def test_psycopg2_not_installed_says_how_to_install_it(self):
        self.configure()
        with mock.patch.dict(sys.modules, {"psycopg2": None}), self.assertLogs("cleanup_stray_cto_memory", level="WARNING"), self.assertRaises(script.DriverError) as ctx:
            script.open_connection()
        self.assertIn("pip install psycopg2-binary", str(ctx.exception))

    def test_main_reports_a_driver_failure_as_an_error_not_a_traceback(self):
        self.configure()
        self.fake_psycopg2(error=RuntimeError("nope"))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), self.assertLogs("cleanup_stray_cto_memory", level="WARNING"):
            code = script.main(["--allow-remote"])  # remote URL: --allow-remote gets it past the D4 boot-guard so the driver failure is what is tested
        self.assertEqual(code, 1)
        self.assertIn("Both pg8000 and psycopg2 failed", err.getvalue())

    def test_a_working_pg8000_never_touches_psycopg2(self):
        conn = FakeConnection(has_status=True)
        module, _ = self.fake_psycopg2(FakeConnection(has_status=True))
        with mock.patch.object(script.db, "connect", return_value=conn), mock.patch.object(script.db, "is_configured", return_value=True):
            self.assertIs(script.open_connection(), conn)
        module.connect.assert_not_called()

    def test_an_unset_database_url_is_not_retried_with_psycopg2(self):
        module, _ = self.fake_psycopg2(FakeConnection(has_status=True))
        with mock.patch.object(script.db, "connect", side_effect=script.db.GovernanceDBError("not configured")), \
                mock.patch.object(script.db, "is_configured", return_value=False), self.assertRaises(script.db.GovernanceDBError):
            script.open_connection()
        module.connect.assert_not_called()

    def test_the_dsn_keeps_an_explicit_sslmode_and_leaves_a_local_database_without_forced_tls(self):
        self.assertIn("sslmode=disable", script.psycopg2_dsn("postgresql://u:p@localhost:5432/d?sslmode=disable&schema=public"))
        self.assertNotIn("sslmode", script.psycopg2_dsn("postgresql://u:p@localhost:5432/d?schema=public"))
        self.assertIn("sslmode=require", script.psycopg2_dsn("postgresql://u:p@db.example.com/d"))
        self.assertEqual(script.psycopg2_dsn("postgresql://u:p@db.example.com/d?sslmode=verify-full").count("sslmode"), 1)


if __name__ == "__main__":
    unittest.main()
