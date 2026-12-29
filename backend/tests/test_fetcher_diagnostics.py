"""
THE CEO'S FETCHER DIAGNOSTIC (GET /api/diagnostics/fetcher-stats, app/api/diagnostics.py).

    cd backend; python -m unittest tests.test_fetcher_diagnostics

No network and no real database: Postgres is a fake cursor that RECORDS every statement, Pinecone is a fake index that counts the calls made to it. PROVEN: only INTERNAL_CEO_KEY opens it (a missing,
wrong, admin, boardroom or agent key is a 401 and NOTHING is read; no key configured is a 503); it is strictly read-only (every statement is a SELECT after SET TRANSACTION READ ONLY, Pinecone is only
asked for its stats); the admin endpoints still refuse the CEO key (no privilege was widened); the answer carries counts and fixed labels, never an address, a key, a URL, a request's summary text or
an audit row's details; one section failing leaves the others; 503 only when nothing can be read. NOT PROVEN: the SQL against a real Postgres (a column or a type that differs would fail only there; the
endpoint then says that section is unavailable and still answers the others), or Pinecone's real answer.
"""

import contextlib
import json
import os
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import diagnostics as dg  # noqa: E402
from app.governance import db  # noqa: E402
from app.main import app  # noqa: E402
from app.rag import vector_db  # noqa: E402

URL = "/api/diagnostics/fetcher-stats"
CEO, ADMIN = "ceo-key-aaaaaaaa", "admin-key-aaaaaaaa"
HEADERS = {"X-Internal-CEO-Key": CEO}
SECRET_URL = "https://user:hunter2@evil.example.com/page?token=SECRETTOKEN"
SECRET_DETAIL = "postgres://admin:secretpw@db.example.com:5432/app"
DAY = datetime(2026, 12, 15, 14, 7, 47)


def keys(**extra):
    return mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO, "INTERNAL_ADMIN_KEY": ADMIN, "INTERNAL_BOARDROOM_KEY": "board-key-aaaaaaaa", "INTERNAL_CAO_KEY": "cao-key-aaaaaaaaa", **extra})


class FakeDb:
    """A cursor that records every statement and answers by table. ``fail`` is a set of table names whose reads raise (with a secret in the message, to prove it never comes out)."""

    def __init__(self, fail=()):
        self.statements, self.fail, self.cycle_rows = [], set(fail), None

    def respond(self, sql):
        for table in self.fail:
            if f'"{table}"' in sql:
                raise RuntimeError(f"boom {SECRET_DETAIL}")
        if 'FROM "IngestedSource"' in sql:
            if "COUNT(*) FILTER" in sql:
                return [{"documents": 82, "chunks": 156, "unfinished": 1, "last_ingested": DAY}]
            if "::date" in sql:
                return [{"day": DAY.date(), "documents": 51}]
            if "GROUP BY 1 ORDER BY 2" in sql:
                return [{"domain": "aqua_economics", "documents": 16, "chunks": 20}, {"domain": "untagged", "documents": 2, "chunks": 2}]
            return [{"createdAt": DAY, "title": "Fish prices hit record " + "x" * 300, "domain": "aqua_economics"}]
        if 'FROM "IngestionAudit"' in sql:
            return [{"domain": "fish_health", "papers": 40, "chunks": 41, "last_fetched": DAY}, {"domain": "rag", "papers": 12, "chunks": 12, "last_fetched": DAY},
                    {"domain": "fish_microbiology", "papers": 91, "chunks": 91, "last_fetched": DAY}]
        if 'FROM "FetchRequest"' in sql and "COUNT(*)" in sql:
            return [{"status": "DONE", "n": 8, "last_processed": DAY}, {"status": "FAILED", "n": 2, "last_processed": DAY}]
        if 'FROM "FetchRequest"' in sql:
            return [{"summaryText": f"The search (tavily) found no usable pages for 'q'. Nothing was ingested. {SECRET_URL}"},
                    {"summaryText": f"Searched: 3 result(s). Why: {SECRET_URL}: too little text to be useful; EmbeddingError raised."}]
        if 'FROM "AdminAuditLog"' in sql:
            return self.cycle_rows if self.cycle_rows is not None else [
                {"action": "fetch_cycle", "timestamp": DAY, "details": {"requests": [{"ingested": ["u1", "u2"], "duplicates": 3, "rejected": 1, "failed": 2, "off_source": 4, "low_reliability": 1, "summary": SECRET_URL}]}},
                {"action": "fetch_sweep", "timestamp": DAY, "details": json.dumps({"new_documents": 5, "duplicates": 2, "summary": SECRET_URL})}]
        return []

    def connection(self):
        fake = self

        class Cursor:
            description = None

            def execute(self, sql, params=()):
                fake.statements.append(sql)
                self.rows = fake.respond(sql) if not sql.startswith("SET ") else []
                self.description = [(k,) for k in (self.rows[0] if self.rows else {})]

            def fetchall(self):
                return [tuple(r.values()) for r in self.rows]

        return SimpleNamespace(cursor=lambda: Cursor(), commit=lambda: None, rollback=lambda: None, close=lambda: None)

    @contextlib.contextmanager
    def transaction(self, connection_factory=None):
        yield self.connection()


class FakeIndex:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def describe_index_stats(self):
        self.calls.append("describe_index_stats")
        if self.fail:
            raise RuntimeError(f"pinecone down {SECRET_DETAIL}")
        return SimpleNamespace(total_vector_count=399, dimension=1536, namespaces={"knowledge_base": SimpleNamespace(vector_count=230), "": SimpleNamespace(vector_count=156),
                                                                                      "executive_memory": SimpleNamespace(vector_count=7)})

    def __getattr__(self, name):  # any other call (upsert, delete, update, fetch, query, list) is a break of the read-only promise
        raise AssertionError(f"the diagnostic called Pinecone {name}")


class Base(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.fake, self.index = FakeDb(), FakeIndex()
        for patcher in (keys(), mock.patch("builtins.print"), mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "transaction", self.fake.transaction),
                        mock.patch.object(vector_db, "is_configured", return_value=True), mock.patch.object(vector_db, "init_pinecone", return_value=self.index)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, headers=HEADERS, query=""):
        return self.client.get(URL + query, headers=headers)


class AuthorizationTests(Base):
    def test_a_missing_empty_or_wrong_key_is_401_and_nothing_is_read(self):
        for headers in ({}, {"X-Internal-CEO-Key": ""}, {"X-Internal-CEO-Key": "wrong"}, {"X-Internal-CEO-Key": CEO + "x"}):
            self.assertEqual(self.get(headers).status_code, 401, headers)
        self.assertEqual((self.fake.statements, self.index.calls), ([], []))

    def test_the_admin_key_and_every_other_executive_key_is_refused(self):
        for header, value in (("X-Internal-Admin-Key", ADMIN), ("X-Internal-Boardroom-Key", "board-key-aaaaaaaa"), ("X-Internal-CAO-Key", "cao-key-aaaaaaaaa"),
                              ("X-Internal-CEO-Key", ADMIN), ("X-Internal-CEO-Key", "board-key-aaaaaaaa")):
            self.assertEqual(self.get({header: value}).status_code, 401, (header, value))
        self.assertEqual((self.fake.statements, self.index.calls), ([], []))

    def test_no_ceo_key_configured_on_the_server_is_503_even_for_a_caller_who_sends_one(self):
        with mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": ""}):
            self.assertEqual(self.get().status_code, 503)
            self.assertEqual(self.get({"X-Internal-Admin-Key": ADMIN}).status_code, 503)
        self.assertEqual((self.fake.statements, self.index.calls), ([], []))

    def test_with_a_valid_window_the_key_is_checked_before_anything_is_read(self):
        self.assertEqual(self.get({}, "?days=7").status_code, 401)
        self.assertEqual(self.get({"X-Internal-CEO-Key": "wrong"}, "?days=7").status_code, 401)
        self.assertEqual((self.fake.statements, self.index.calls), ([], []))

    def test_the_ceo_key_still_does_not_open_the_admin_endpoints(self):
        for path in ("/api/fetch-orchestration/coverage", "/api/admin/ingestion-stats"):
            self.assertEqual(self.client.get(path, headers=HEADERS).status_code, 401, path)
        self.assertEqual(self.client.post("/api/fetch-orchestration/run", headers=HEADERS).status_code, 401)

    def test_the_admin_key_does_not_open_the_diagnostic(self):
        self.assertEqual(self.client.get("/api/fetch-orchestration/coverage", headers={"X-Internal-Admin-Key": ADMIN}).status_code in (200, 503), True)
        self.assertEqual(self.get({"X-Internal-Admin-Key": ADMIN}).status_code, 401)

    def test_only_get_is_allowed(self):
        for method in ("post", "put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(URL, headers=HEADERS).status_code, 405, method)
        self.assertEqual((self.fake.statements, self.index.calls), ([], []))


class StrictlyReadOnlyTests(Base):
    def test_every_statement_is_a_select_after_a_read_only_transaction_is_set(self):
        self.assertEqual(self.get().status_code, 200)
        self.assertTrue(self.fake.statements)
        for sql in self.fake.statements:
            self.assertTrue(sql.startswith(("SELECT", "SET TRANSACTION READ ONLY")), sql[:80])
            self.assertIsNone(re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT)\b", sql.upper()), sql[:80])  # whole words: a column called createdAt is not a CREATE
        self.assertEqual(self.fake.statements.count(dg.READ_ONLY), sum(1 for s in self.fake.statements if s.startswith("SELECT")))  # one READ ONLY set before every SELECT

    def test_pinecone_is_only_asked_for_its_stats(self):
        self.get()
        self.assertEqual(self.index.calls, ["describe_index_stats"])  # any other call raises in FakeIndex and would show as an unavailable section

    def test_the_module_has_no_write_statement_and_no_write_call(self):
        source = (BACKEND_DIR / "app" / "api" / "diagnostics.py").read_text(encoding="utf-8")
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("#", '"', "'")))
        for needle in ("INSERT INTO", "DELETE FROM", "upsert", "index.delete(", "index.update(", "log_event"):
            self.assertNotIn(needle, code, needle)


class WhatItReportsTests(Base):
    def setUp(self):
        super().setUp()
        self.body = self.get().json()

    def test_the_vector_counts_are_per_namespace_biggest_first_with_the_default_named(self):
        vectors = self.body["vectors"]
        self.assertEqual((vectors["total_chunks"], vectors["dimension"]), (399, 1536))
        self.assertEqual(vectors["namespaces"], [{"namespace": "knowledge_base", "chunks": 230}, {"namespace": "__default__", "chunks": 156}, {"namespace": "executive_memory", "chunks": 7}])

    def test_the_document_section_has_totals_domains_days_and_the_newest_titles(self):
        documents = self.body["documents"]
        self.assertEqual((documents["documents"], documents["chunks"], documents["unfinished_rows"]), (82, 156, 1))
        self.assertEqual(documents["last_ingested"], "2026-12-15T14:07:47Z")
        self.assertEqual(documents["by_domain"][0], {"domain": "aqua_economics", "documents": 16, "chunks": 20})
        self.assertEqual(documents["by_day"], [{"day": "2026-12-15", "documents": 51}])
        self.assertEqual(documents["newest"][0]["domain"], "aqua_economics")
        self.assertLessEqual(len(documents["newest"][0]["title"]), dg.TITLE_CHARS)

    def test_the_request_section_gives_the_failure_rate_and_what_the_failures_were(self):
        requests = self.body["requests"]
        self.assertEqual((requests["by_status"], requests["failure_rate"], requests["failed_analysed"]), ({"DONE": 8, "FAILED": 2}, 0.2, 2))
        self.assertEqual(requests["failures"]["by_kind"], {"no_usable_pages": 1, "every_page_rejected_or_failed": 1})
        self.assertEqual(requests["failures"]["rejection_reasons"], {"too_little_text": 1})
        self.assertEqual(requests["failures"]["error_types"], {"EmbeddingError": 1})

    def test_the_cycle_section_adds_up_cycles_and_sweeps(self):
        cycles = self.body["cycles"]
        self.assertEqual(cycles["by_action"], {"fetch_cycle": 1, "fetch_sweep": 1})
        self.assertEqual(cycles["totals"], {"ingested": 7, "duplicates": 5, "rejected": 1, "failed": 2, "off_source": 4, "low_reliability": 1})
        self.assertEqual(cycles["last_run"], "2026-12-15T14:07:47Z")

    def test_the_audited_section_labels_each_domain_by_its_vocabulary_and_counts_the_unknown_ones(self):
        audited = self.body["audited"]
        self.assertEqual((audited["papers"], audited["chunks"], audited["unknown_domain_papers"]), (143, 144, 91))
        self.assertEqual([(r["domain"], r["vocabulary"]) for r in audited["by_domain"]], [("fish_health", "registry"), ("rag", "tech_literature"), ("fish_microbiology", "unknown")])

    def test_it_says_it_is_read_only_and_how_wide_the_window_is(self):
        self.assertTrue(self.body["read_only"])
        self.assertEqual(self.body["window_days"], dg.DEFAULT_DAYS)
        self.assertEqual(self.get(query="?days=30").json()["window_days"], 30)
        for bad in ("0", "91", "abc"):
            self.assertEqual(self.get(query=f"?days={bad}").status_code, 422, bad)


class NothingSensitiveIsReturnedTests(Base):
    def test_no_url_key_address_or_summary_text_is_in_the_answer(self):
        text = self.get().text
        for secret in ("hunter2", "SECRETTOKEN", "evil.example.com", "secretpw", "db.example.com", CEO, ADMIN, "board-key", "cao-key", "postgres://", "127.0.0.1", "found no usable pages for", "Nothing was ingested"):
            self.assertNotIn(secret, text, secret)

    def test_a_failing_database_and_a_failing_pinecone_never_leak_their_error_text(self):
        self.fake.fail = {"IngestedSource", "FetchRequest", "AdminAuditLog", "IngestionAudit"}
        self.index.fail = True
        response = self.get()
        self.assertEqual(response.status_code, 503)
        for secret in ("secretpw", "db.example.com", "pinecone down", "postgres://"):
            self.assertNotIn(secret, response.text, secret)


class SectionsFailIndependentlyTests(Base):
    def test_one_failing_table_leaves_the_other_sections_and_names_only_the_error_type(self):
        self.fake.fail = {"FetchRequest"}
        body = self.get().json()
        self.assertEqual(body["requests"], {"available": False, "reason": "could not be read (RuntimeError)"})
        self.assertTrue(body["documents"]["available"] and body["cycles"]["available"] and body["vectors"]["available"])
        self.assertNotIn("secretpw", json.dumps(body))

    def test_a_failing_pinecone_leaves_the_database_sections(self):
        self.index.fail = True
        body = self.get().json()
        self.assertFalse(body["vectors"]["available"])
        self.assertTrue(body["documents"]["available"])

    def test_without_a_governance_database_the_vector_counts_still_answer(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["vectors"]["available"])
        for name in ("documents", "requests", "cycles", "audited"):
            self.assertFalse(response.json()[name]["available"], name)
        self.assertEqual(self.fake.statements, [])

    def test_with_nothing_readable_it_is_a_503_that_says_so(self):
        with mock.patch.object(db, "is_configured", return_value=False), mock.patch.object(vector_db, "is_configured", return_value=False):
            response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertIn("unavailable", response.json()["detail"])

    def test_a_missing_domain_column_keeps_the_totals(self):
        real = self.fake.respond

        def respond(sql):
            if '"domain"' in sql:
                raise RuntimeError('column "domain" does not exist')
            return real(sql)
        self.fake.respond = respond
        documents = self.get().json()["documents"]
        self.assertTrue(documents["available"])
        self.assertIsNone(documents["by_domain"])
        self.assertEqual(documents["documents"], 82)


class PureSummariesTests(unittest.TestCase):
    def test_classify_failures_counts_kinds_reasons_and_error_types_only(self):
        result = dg.classify_failures(["The search failed (tavily): HTTP 500. Nothing was ingested.", "Why: u: no usable text after cleaning; VectorDBError.", None, "something odd"])
        self.assertEqual(result["by_kind"], {"search_failed": 1, "every_page_rejected_or_failed": 1, "other": 2})
        self.assertEqual((result["rejection_reasons"], result["error_types"]), ({"no_usable_text": 1}, {"VectorDBError": 1}))

    def test_sum_cycles_ignores_garbage_and_never_raises(self):
        rows = [{"action": "fetch_cycle", "timestamp": None, "details": "not json"}, {"action": "fetch_cycle", "details": {"requests": ["x", {"ingested": 3, "failed": "9"}]}},
                {"action": "fetch_sweep", "details": None}]
        result = dg.sum_cycles(rows)
        self.assertEqual((result["rows_read"], result["totals"]["ingested"], result["totals"]["failed"]), (3, 3, 0))

    def test_namespaces_from_stats_takes_an_object_or_a_mapping(self):
        as_map = {"total_vector_count": 3, "namespaces": {"b": {"vector_count": 1}, "a": {"vector_count": 2}}}
        self.assertEqual([n["namespace"] for n in dg.namespaces_from_stats(as_map)["namespaces"]], ["a", "b"])
        self.assertEqual(dg.namespaces_from_stats(SimpleNamespace())["namespaces"], [])


if __name__ == "__main__":
    unittest.main()
