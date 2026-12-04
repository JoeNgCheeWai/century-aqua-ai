"""
The memory decision report (backend/scripts/memory_decision_report.py).

    cd backend; python -m unittest tests.test_memory_decision_report

No database is needed: the summarising and the text are pure functions, and the database read is replaced by rows shaped as the memory controller writes them.
The last group drives the controller's REAL save and search path and feeds the row it would write to the report, so the report cannot drift from what the
controller logs.
"""

import asyncio
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
for path in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import memory_decision_report as report  # noqa: E402
from app.agents import memory_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def row(n, decision, salience=None, mode="shadow", reasons=(), blocked=False, would=False, role="cao", op="write", store="executive_memory", as_text=False):
    d = {"mode": mode, "op": op, "store": store, "decision": decision, "reasons": list(reasons), "would_block": would, "enforced": blocked, "blocked": blocked}
    if salience is not None:
        d.update(salience=salience, band="x")
    return {"id": n, "actorId": f"ai_{role}", "targetType": "ExecutiveMemory", "targetId": "", "details": json.dumps(d) if as_text else d, "timestamp": NOW}


# Ten decisions whose report numbers are worked out by hand in the tests below. Scored: 1.0, 0.55, 0.45, 0.0, 0.25, 0.2, 0.85 (seven); ids 8, 9, 10 have no score.
SAMPLE = [row(1, "accept", 1.0), row(2, "accept", 0.55, role="coo"), row(3, "probation", 0.45, reasons=["moderate_salience"]),
          row(4, "reject", 0.0, reasons=["low_salience"], would=True), row(5, "reject", 0.25, reasons=["low_salience"], would=True),
          row(6, "reject", 0.2, mode="enforce", reasons=["low_salience"], blocked=True, would=True),
          row(7, "reject", 0.85, mode="enforce", reasons=["near_duplicate"], blocked=True, would=True),
          row(8, "block", reasons=["no_query_words"], would=True, op="read", store="approved_strategies"),
          row(9, "allow", op="read"), row(10, "block", reasons=["kill_switch"], would=True, blocked=True, role="cmo")]


def summary(rows=SAMPLE):
    return report.summarise([report.decode(r) for r in rows])


class SummaryTests(unittest.TestCase):
    def test_totals_and_the_breakdowns(self):
        s = summary()
        self.assertEqual(s["total"], 10)
        self.assertEqual(dict(s["by_mode"]), {"shadow": 8, "enforce": 2})
        self.assertEqual(dict(s["by_decision"]), {"accept": 2, "probation": 1, "reject": 4, "block": 2, "allow": 1})
        self.assertEqual(dict(s["by_verdict"]), {"allowed": 3, "probation": 1, "blocked": 6})

    def test_in_shadow_a_blocked_verdict_is_only_a_would_block(self):
        s = summary()
        self.assertEqual((s["enforced_blocks"], s["would_block_not_enforced"], s["blocked_without_score"]), (3, 3, 2))

    def test_the_salience_numbers(self):
        s = summary()["salience"]
        self.assertEqual((s["n"], s["min"], s["max"], s["median"]), (7, 0.0, 1.0, 0.45))
        self.assertAlmostEqual(s["mean"], 3.3 / 7)

    def test_the_five_bucket_histogram(self):
        self.assertEqual(summary()["histogram"], [1, 2, 2, 0, 2])  # [0,.2): 0.0 | [.2,.4): 0.2, 0.25 | [.4,.6): 0.45, 0.55 | [.6,.8): none | [.8,1]: 0.85, 1.0

    def test_bucket_edges_belong_to_the_upper_bucket_except_one_point_zero(self):
        self.assertEqual(report.histogram([0.0, 0.19, 0.2, 0.39, 0.4, 0.6, 0.8, 0.99, 1.0]), [2, 2, 1, 1, 3])
        self.assertEqual(report.histogram([]), [0, 0, 0, 0, 0])

    def test_the_lists_are_ordered_and_hold_only_scored_decisions(self):
        s = summary()
        self.assertEqual([x["id"] for x in s["lowest_allowed"]], [2, 1])  # 0.55 then 1.0; the unscored 'allow' read is left out
        self.assertEqual([x["id"] for x in s["highest_blocked"]], [7, 5, 6, 4])  # 0.85, 0.25, 0.2, 0.0; the unscored blocks are left out

    def test_each_list_stops_at_ten(self):
        rows = [row(i, "accept", i / 100) for i in range(1, 30)] + [row(100 + i, "reject", i / 100, would=True) for i in range(1, 30)]
        s = summary(rows)
        self.assertEqual((len(s["lowest_allowed"]), len(s["highest_blocked"])), (10, 10))
        self.assertEqual((s["lowest_allowed"][0]["salience"], s["highest_blocked"][0]["salience"]), (0.01, 0.29))

    def test_the_reasons_count_only_blocked_and_probation_verdicts(self):
        self.assertEqual(dict(summary()["by_reason"]), {"moderate_salience": 1, "low_salience": 3, "near_duplicate": 1, "no_query_words": 1, "kill_switch": 1})


class OddInputTests(unittest.TestCase):
    def test_details_stored_as_text_are_read_too(self):
        self.assertEqual(report.decode(row(1, "accept", 0.7, as_text=True))["salience"], 0.7)

    def test_a_row_with_missing_or_broken_details_still_counts_as_unknown(self):
        for details in (None, "", "not json", "[1,2]", 5):
            d = report.decode({"id": 1, "actorId": "ai_cao", "targetType": "ExecutiveMemory", "targetId": "", "details": details, "timestamp": NOW})
            self.assertEqual((d["decision"], d["mode"], d["salience"]), ("unknown", "unknown", None))
        self.assertEqual(summary([{"id": 1, "actorId": "x", "details": None}])["by_verdict"]["other"], 1)

    def test_a_salience_that_is_not_a_number_is_ignored(self):
        for bad in ("0.9", True, None, [1]):
            r = row(1, "accept")
            r["details"]["salience"] = bad
            self.assertIsNone(report.decode(r)["salience"])

    def test_the_role_is_the_actor_without_its_prefix(self):
        self.assertEqual(report.decode(row(1, "accept", role="cto"))["role"], "cto")


class TextTests(unittest.TestCase):
    def text(self, rows, days=None, lifecycle=None):
        return report.render(summary(rows), source="127.0.0.1:1/x", days=days, generated=NOW, lifecycle=lifecycle)

    def test_the_empty_case_is_a_plain_explanation_not_a_crash_or_a_table_of_zeros(self):
        text = self.text([])
        self.assertIn("No memory decisions found in this window.", text)
        self.assertNotIn("TOTAL DECISIONS", text)
        self.assertNotIn("Traceback", text)

    def test_the_text_names_the_database_the_window_and_the_totals(self):
        text = self.text(SAMPLE, days=7)
        for needle in ("Database  : 127.0.0.1:1/x", "Window    : the last 7 day(s)", "TOTAL DECISIONS: 10", "median 0.45", "3 actually blocked (enforced), 3 would have been"):
            self.assertIn(needle, text)
        self.assertIn("Window    : all time", self.text(SAMPLE))

    def test_the_histogram_has_five_labelled_buckets_with_bars_scaled_to_the_largest(self):
        lines = [x for x in self.text(SAMPLE).splitlines() if re.match(r"^  \d\.\d - \d\.\d[)\]]", x)]
        self.assertEqual(len(lines), 5)
        self.assertEqual([x.count("#") for x in lines], [15, 30, 30, 0, 30])  # counts 1, 2, 2, 0, 2: the biggest gets the full 30

    def test_it_is_plain_ascii_so_any_console_prints_it(self):
        self.assertTrue(self.text(SAMPLE).isascii())
        self.assertTrue(self.text([]).isascii())

    def test_a_report_with_no_scored_writes_says_so(self):
        text = self.text([row(1, "allow", op="read"), row(2, "block", reasons=["tier"], would=True, op="read")])
        self.assertIn("No scored writes in this window.", text)
        self.assertIn("(no scored allowed writes)", text)

    def test_lifecycle_changes_are_shown_only_when_there_are_some(self):
        self.assertIn("LIFECYCLE CHANGES", self.text(SAMPLE, lifecycle=report.Counter({"archived": 2, "active": 1})))
        self.assertNotIn("LIFECYCLE CHANGES", self.text(SAMPLE))

    def test_the_top_lists_show_the_audit_id_role_score_and_reason(self):
        text = self.text(SAMPLE)
        self.assertRegex(text, r"\n\s+7\s+2026-12-03 12:00\s+cao\s+0\.85\s+x\s+enforce\s+yes\s+near_duplicate")
        self.assertRegex(text, r"\n\s+2\s+2026-12-03 12:00\s+coo\s+0\.55")


class CommandLineTests(unittest.TestCase):
    def run_main(self, argv, rows=()):
        out, err = io.StringIO(), io.StringIO()
        fetch = mock.Mock(side_effect=lambda action, since=None: list(rows) if action == report.DECISION_ACTION else [])
        with mock.patch.object(report, "fetch_rows", fetch), mock.patch.object(db, "is_configured", return_value=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main(argv)
        return code, out.getvalue(), err.getvalue(), fetch

    def test_no_arguments_reports_all_time_to_the_screen(self):
        code, out, _, fetch = self.run_main([], SAMPLE)
        self.assertEqual(code, 0)
        self.assertIn("TOTAL DECISIONS: 10", out)
        self.assertIsNone(fetch.call_args_list[0].args[1])

    def test_days_becomes_a_utc_cutoff_that_many_days_back(self):
        _, _, _, fetch = self.run_main(["--days", "7"], SAMPLE)
        since = fetch.call_args_list[0].args[1]
        self.assertEqual(since.tzinfo, timezone.utc)
        self.assertAlmostEqual((datetime.now(timezone.utc) - since).total_seconds(), 7 * 86400, delta=5)

    def test_days_must_be_one_or_more(self):
        for bad in ("0", "-3"):
            code, out, err, fetch = self.run_main(["--days", bad])
            self.assertEqual((code, out), (2, ""))
            self.assertIn("--days must be 1 or more", err)
            fetch.assert_not_called()

    def test_output_writes_a_file_and_prints_only_where_it_went(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.txt"
            code, out, _, _ = self.run_main(["--output", str(target)], SAMPLE)
            self.assertEqual(code, 0)
            self.assertIn("TOTAL DECISIONS: 10", target.read_text(encoding="utf-8"))
            self.assertEqual(out.strip(), f"Report written to {target}")

    def test_an_unwritable_output_path_is_a_clean_error(self):
        code, _, err, _ = self.run_main(["--output", str(BACKEND_DIR / "no_such_folder" / "x.txt")], SAMPLE)
        self.assertEqual(code, 1)
        self.assertIn("could not write", err)

    def test_an_unconfigured_database_is_a_clean_error_without_a_traceback(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "is_configured", return_value=False), mock.patch("dotenv.load_dotenv", lambda *a, **k: False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main([])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("is not configured", err.getvalue())

    def test_a_database_failure_is_a_clean_error_that_never_repeats_the_url(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(report, "fetch_rows", side_effect=RuntimeError("boom postgres://u:secretpw@h/db")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main([])
        self.assertEqual(code, 1)
        self.assertNotIn("secretpw", err.getvalue() + out.getvalue())
        self.assertIn("RuntimeError", err.getvalue())

    def test_a_failing_lifecycle_read_never_loses_the_main_report(self):
        def fetch(action, since=None):
            if action == report.STATUS_ACTION:
                raise RuntimeError("down")
            return list(SAMPLE)

        with mock.patch.object(report, "fetch_rows", fetch):
            self.assertIn("TOTAL DECISIONS: 10", report.build_report(None, NOW))

    def test_the_database_description_has_no_credentials(self):
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": "postgresql://someuser:secretpw@127.0.0.1:5999/mydb"}):
            self.assertEqual(report.describe_database(), "127.0.0.1:5999/mydb")

    def test_it_only_ever_reads(self):
        source = (BACKEND_DIR / "scripts" / "memory_decision_report.py").read_text(encoding="utf-8").upper()
        for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "TRUNCATE ", "ALTER "):
            self.assertNotIn(word, source, word)


class ShapeMatchesTheControllerTests(unittest.TestCase):
    """The REAL controller path (its gates and its log call), with only the tool underneath and the database write stubbed. The captured row is read by the report."""

    def capture(self, calls):
        written = []
        outcome = SimpleNamespace(memory_saves=0, memory_searches=0)
        ctl._reset_log_breaker()
        self.addCleanup(ctl._reset_log_breaker)
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "shadow"}), mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(ctl, "_recent_sync", return_value=[]), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)), \
                mock.patch.object(memory_tools, "handle", mock.AsyncMock(return_value=("ok", True, "memory:save", 1))), \
                mock.patch.object(ctl, "_log_sync", lambda actor, kind, target, entry: written.append((actor, kind, target, json.loads(db.json_param(entry))))):
            for role, name, args in calls:
                asyncio.run(ctl.handle(role, name, args, outcome))
        return [report.decode({"id": i, "actorId": a, "targetType": k, "targetId": t, "details": d, "timestamp": NOW}) for i, (a, k, t, d) in enumerate(written, 1)]

    def test_what_the_controller_logs_is_what_the_report_reads(self):
        good = {"title": "DO below 4.0 means no feed increase", "insight": "When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration: fish cannot use it.", "context": ""}
        routine = {"title": "Fixed a typo", "insight": "Fixed a typo in a comment.", "context": ""}
        decoded = self.capture([("cao", "save_memory", good), ("cto", "save_memory", routine), ("coo", "search_memory", {"query": "hi"})])
        self.assertEqual([(d["role"], d["op"], d["decision"], d["mode"]) for d in decoded], [("cao", "write", "accept", "shadow"), ("cto", "write", "reject", "shadow"),
                                                                                         ("coo", "read", "block", "shadow")])
        self.assertEqual([report.verdict(d["decision"]) for d in decoded], ["allowed", "blocked", "blocked"])
        self.assertGreaterEqual(decoded[0]["salience"], 0.8)
        self.assertEqual((decoded[1]["salience"], decoded[1]["would_block"], decoded[1]["blocked"]), (0.0, True, False))
        self.assertIsNone(decoded[2]["salience"])  # a read has no salience
        s = report.summarise(decoded)
        self.assertEqual((s["total"], dict(s["by_verdict"]), s["would_block_not_enforced"]), (3, {"allowed": 1, "blocked": 2}, 2))

    def test_every_decision_word_the_controller_can_write_has_a_verdict_group(self):
        source = (BACKEND_DIR / "app" / "memory" / "controller.py").read_text(encoding="utf-8")
        for word in ("accept", "probation", "reject", "allow", "block"):
            self.assertIn(f'"{word}"', source, word)
            self.assertNotEqual(report.verdict(word), "other", word)

    def test_the_report_reads_the_action_name_the_controller_writes(self):
        self.assertEqual(report.DECISION_ACTION, ctl.LOG_ACTION)


if __name__ == "__main__":
    unittest.main()
