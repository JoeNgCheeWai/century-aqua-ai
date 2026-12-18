"""
The one-time import of the JSON file's distilled rules and source weights into Postgres (backend/scripts/migrate_json_learned_state.py).

    cd backend; python -m unittest tests.test_migrate_json_learned_state

On an in-memory stand-in for Postgres and a temporary parameters file: a dry run changes nothing, --apply imports what is not there yet, an entry already in Postgres is never
overwritten, nothing is removed from the file, a malformed entry is reported without stopping the rest, and the refusals (no database, a remote one without --allow-remote).
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(BACKEND_DIR / "scripts") not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR / "scripts"))

from app.governance import db  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
import migrate_json_learned_state as script  # noqa: E402
from tests.test_learned_state_store import FakeState, rule, source  # noqa: E402


class ScriptCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "params.json"
        self.state = FakeState()
        self.said = []

    def write_file(self, rules=None, sources=None):
        self.path.write_text(json.dumps({**oe._empty_params(), "rules": rules or {}, "sources": sources or {}}), encoding="utf-8")

    def run_migrate(self, apply):
        return script.migrate(apply, say=self.said.append, path=self.path, state=self.state)

    @staticmethod
    def statuses(results):
        return {(r["kind"], r["id"]): r["status"] for r in results}


class MigrateTests(ScriptCase):
    def test_a_dry_run_lists_what_it_would_import_and_changes_nothing(self):
        self.write_file({"rule-aaa": rule()}, {"Doc A": source()})
        results = self.run_migrate(False)
        self.assertEqual(self.statuses(results), {("rule", "rule-aaa"): "would_migrate", ("source", "Doc A"): "would_migrate"})
        self.assertEqual((self.state.saves, self.state.rules, self.state.sources), ([], {}, {}))

    def test_apply_writes_every_new_entry_in_one_transaction(self):
        self.write_file({"rule-aaa": rule(), "rule-bbb": rule("rule-bbb")}, {"Doc A": source()})
        results = self.run_migrate(True)
        self.assertEqual({r["status"] for r in results}, {"migrated"})
        self.assertEqual((len(self.state.saves), sorted(self.state.rules), sorted(self.state.sources)), (1, ["rule-aaa", "rule-bbb"], ["Doc A"]))

    def test_an_entry_already_in_postgres_is_skipped_and_never_overwritten(self):
        newer = source(factor=0.7, prediction=0.7)
        self.state.sources = {"Doc A": newer}
        self.write_file({}, {"Doc A": source(factor=0.99, prediction=0.99), "Doc B": source()})
        results = self.run_migrate(True)
        self.assertEqual(self.statuses(results), {("source", "Doc A"): "skipped", ("source", "Doc B"): "migrated"})
        self.assertEqual(self.state.sources["Doc A"], newer)

    def test_running_it_twice_is_safe(self):
        self.write_file({"rule-aaa": rule()}, {"Doc A": source()})
        self.run_migrate(True)
        again = self.run_migrate(True)
        self.assertEqual({r["status"] for r in again}, {"skipped"})
        self.assertEqual(len(self.state.saves), 1)

    def test_nothing_is_ever_removed_from_the_file(self):
        self.write_file({"rule-aaa": rule()}, {"Doc A": source()})
        before = self.path.read_bytes()
        self.run_migrate(True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_malformed_entry_is_reported_and_does_not_stop_the_rest(self):
        self.write_file({"rule-aaa": rule(), "rule-bad": "not a dict"}, {"Doc A": source()})
        results = self.run_migrate(True)
        self.assertEqual(self.statuses(results), {("rule", "rule-aaa"): "migrated", ("rule", "rule-bad"): "failed", ("source", "Doc A"): "migrated"})
        self.assertTrue(any("rule-bad" in line for line in self.said))
        self.assertEqual(list(self.state.rules), ["rule-aaa"])

    def test_an_empty_or_missing_or_corrupt_file_has_nothing_to_import(self):
        self.assertEqual(self.run_migrate(True), [])
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("app.orchestration.optimization_engine", level="WARNING"):
            self.assertEqual(self.run_migrate(True), [])
        self.assertEqual(self.state.saves, [])

    def test_the_file_is_read_as_a_file_never_through_postgres(self):
        self.state.rules = {"rule-from-pg": rule("rule-from-pg")}
        self.write_file({"rule-aaa": rule()}, {})
        self.assertEqual(sorted(script.read_file_sections(self.path)[0]), ["rule-aaa"])

    def test_a_database_that_cannot_be_read_stops_the_run_before_anything_is_written(self):
        self.write_file({"rule-aaa": rule()}, {})
        self.state.fail = RuntimeError({"C": "57P01"})
        with self.assertRaises(RuntimeError):
            self.run_migrate(True)
        self.assertEqual(self.state.saves, [])


class MainTests(unittest.TestCase):
    def call(self, argv, configured=True, local=True):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "is_configured", return_value=configured), mock.patch.object(script, "is_local_database", return_value=local), \
                mock.patch.object(script, "describe_database", return_value="127.0.0.1:1/x"), mock.patch.object(script, "migrate", return_value=[]) as migrate, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(argv)
        return code, out.getvalue(), err.getvalue(), migrate

    def test_no_database_is_exit_2(self):
        with mock.patch("dotenv.load_dotenv"):
            code, _, err, migrate = self.call([], configured=False)
        self.assertEqual(code, 2)
        self.assertIn("no governance database", err)
        migrate.assert_not_called()

    def test_a_remote_database_without_allow_remote_is_refused_even_for_a_dry_run(self):
        code, out, err, migrate = self.call([], local=False)
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", err)
        self.assertIn("127.0.0.1:1/x", out)  # the target is shown, never the password
        migrate.assert_not_called()

    def test_a_local_dry_run_is_exit_0_and_says_nothing_changes(self):
        code, out, _, migrate = self.call([])
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", out)
        self.assertFalse(migrate.call_args.args[0])

    def test_apply_is_passed_through(self):
        _, out, _, migrate = self.call(["--apply"])
        self.assertIn("APPLY", out)
        self.assertTrue(migrate.call_args.args[0])

    def test_a_missing_table_is_exit_1_and_names_the_migration(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(script, "is_local_database", return_value=True), \
                mock.patch.object(script, "migrate", side_effect=RuntimeError({"C": "42P01"})), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([])
        self.assertEqual(code, 1)
        self.assertIn("add_memory_rule_and_source_reliability", err.getvalue())

    def test_a_database_error_is_exit_1_and_never_prints_its_text(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(script, "is_local_database", return_value=True), \
                mock.patch.object(script, "migrate", side_effect=RuntimeError("postgres://admin:secretpw@h/d")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([])
        self.assertEqual(code, 1)
        self.assertNotIn("secretpw", err.getvalue() + out.getvalue())


if __name__ == "__main__":
    unittest.main()
