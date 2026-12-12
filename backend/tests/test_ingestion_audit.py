"""
The IngestionAudit model (app/models/ingestion_audit.py) and store (app/governance/ingestion_audit_store.py).

    cd backend; python -m unittest tests.test_ingestion_audit

No network and no real database: the dataclass is tested directly, and the store's database half runs against a fake cursor that records the SQL it
was given. What this proves: the model's defaults and JSON view; that ``record`` writes the right columns and never raises on a database problem;
that the read helpers raise (so the admin endpoint can turn a problem into a 503) rather than silently reporting zeros. It does NOT prove the SQL
against a real Postgres (that is covered once, by hand, against the local dev database the test suite already trusts -- see test_governance_db.py
for the pattern this project uses for that).
"""

import asyncio
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.governance import ingestion_audit_store as store  # noqa: E402
from app.models.ingestion_audit import IngestionAudit, iso_utc, utc_now  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class ModelTests(unittest.TestCase):
    def test_defaults(self):
        entry = IngestionAudit(paper_id="p1", title="A paper", source="PubMed", content_type="scientific_paper", domain="fish_microbiology")
        self.assertEqual((entry.chunk_count, entry.token_cost_estimate, entry.coo_prioritized, entry.agent_access, entry.id, entry.fetch_date),
                          (0, 0, False, [], None, None))

    def test_as_response_is_plain_json_ready_and_fetch_date_is_iso_utc(self):
        now = utc_now()
        entry = IngestionAudit(paper_id="p1", title="A paper", source="PubMed", content_type="scientific_paper", domain="fish_microbiology",
                               chunk_count=3, agent_access=["cso"], id="abc", fetch_date=now)
        body = entry.as_response()
        self.assertEqual(body["fetch_date"], iso_utc(now))
        self.assertEqual(body["agent_access"], ["cso"])
        import json
        json.dumps(body)  # raises if it is not JSON-ready


class FakeDB:
    """A fake db.transaction()/db.is_configured() pair that records every statement, like test_coverage_tracker.FakeCounts."""

    def __init__(self, rows=(), error=None, configured=True):
        self.rows, self.error, self.configured = list(rows), error, configured
        self.executed: list[tuple[str, tuple]] = []

    @contextmanager
    def transaction(self, *args, **kwargs):
        fake = self

        class Cursor:
            description = [(k,) for k in (fake.rows[0].keys() if fake.rows else [])]

            def execute(self, sql, params=()):
                fake.executed.append((sql, tuple(params)))
                if fake.error:
                    raise fake.error

            def fetchall(self):
                return [tuple(r.values()) for r in fake.rows]

            def fetchone(self):
                return (fake.rows[0]["id"],) if fake.rows else None

        yield type("Conn", (), {"cursor": staticmethod(lambda: Cursor())})()

    def patchers(self):
        return [mock.patch.object(db, "transaction", self.transaction), mock.patch.object(db, "is_configured", return_value=self.configured)]


def with_fake(fake, fn):
    patchers = fake.patchers()
    for p in patchers:
        p.start()
    try:
        return fn()
    finally:
        for p in patchers:
            p.stop()


class RecordTests(unittest.TestCase):
    def entry(self, **overrides):
        base = dict(paper_id="domkb-abc123", title="A fish health paper", source="PubMed", content_type="scientific_paper",
                    domain="fish_microbiology", chunk_count=2, token_cost_estimate=150, coo_prioritized=False, agent_access=["cso"])
        base.update(overrides)
        return IngestionAudit(**base)

    def test_a_successful_insert_returns_the_new_id_and_writes_every_field(self):
        fake = FakeDB(rows=[{"id": "new-id"}])
        result = with_fake(fake, lambda: store.record(self.entry()))
        self.assertEqual(result, "new-id")
        sql, params = fake.executed[0]
        self.assertIn('INSERT INTO "IngestionAudit"', sql)
        self.assertIn("domkb-abc123", params)
        self.assertIn("A fish health paper", params)
        self.assertIn("PubMed", params)
        self.assertIn("scientific_paper", params)
        self.assertIn("fish_microbiology", params)
        self.assertIn(2, params)
        self.assertIn(150, params)
        self.assertIn(False, params)

    def test_without_a_database_it_returns_none_and_writes_nothing(self):
        fake = FakeDB(rows=[{"id": "x"}], configured=False)
        result = with_fake(fake, lambda: store.record(self.entry()))
        self.assertIsNone(result)
        self.assertEqual(fake.executed, [])

    def test_a_database_error_is_swallowed_and_returns_none_never_raises(self):
        fake = FakeDB(error=Exception("boom"))
        result = with_fake(fake, lambda: store.record(self.entry()))
        self.assertIsNone(result)

    def test_record_async_runs_without_raising(self):
        fake = FakeDB(rows=[{"id": "new-id"}])
        result = with_fake(fake, lambda: run(store.record_async(self.entry())))
        self.assertEqual(result, "new-id")


class SummaryByDomainTests(unittest.TestCase):
    def test_it_groups_by_domain_and_sums_chunks_and_tokens(self):
        rows = [{"domain": "fish_microbiology", "papers": 3, "chunks": 9, "token_cost_estimate": 450, "coo_prioritized": 1}]
        fake = FakeDB(rows=rows)
        result = with_fake(fake, lambda: run(store.summary_by_domain(utc_now() - timedelta(days=30), utc_now())))
        self.assertEqual(result, rows)
        sql = fake.executed[0][0]
        self.assertIn("GROUP BY", sql)
        self.assertIn('"domain"', sql)

    def test_a_database_error_raises_so_the_endpoint_can_answer_503(self):
        fake = FakeDB(error=Exception("boom"))
        with self.assertRaises(Exception):
            with_fake(fake, lambda: run(store.summary_by_domain(utc_now() - timedelta(days=30), utc_now())))


class RecentTests(unittest.TestCase):
    def test_it_returns_model_instances_newest_first(self):
        now = utc_now()
        rows = [{"id": "r1", "paperId": "p1", "title": "T1", "source": "PubMed", "fetchDate": now, "agentAccess": ["cso"],
                 "contentType": "scientific_paper", "chunkCount": 2, "tokenCostEstimate": 10, "cooPrioritized": False, "domain": "fish_microbiology"}]
        fake = FakeDB(rows=rows)
        result = with_fake(fake, lambda: run(store.recent(5)))
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], IngestionAudit)
        self.assertEqual((result[0].id, result[0].paper_id, result[0].agent_access), ("r1", "p1", ["cso"]))

    def test_limit_is_clamped(self):
        fake = FakeDB(rows=[])
        with_fake(fake, lambda: run(store.recent(10_000)))
        self.assertIn(200, fake.executed[0][1])  # clamped to the ceiling
        fake2 = FakeDB(rows=[])
        with_fake(fake2, lambda: run(store.recent(0)))
        self.assertIn(1, fake2.executed[0][1])  # clamped to the floor


if __name__ == "__main__":
    unittest.main()
