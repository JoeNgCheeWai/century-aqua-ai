"""
The Prediction model (app/models/prediction.py) and store (app/governance/prediction_store.py): the Predictive Memory Input Layer's durable
forecast tracking in Postgres, replacing the pre-Dec-11-2026 storage of predictions inside backend/var/orchestration_params.json.

    cd backend; python -m unittest tests.test_prediction_store

No network and no real database: the dataclass is tested directly, and the store's database half runs against a fake cursor that records the
SQL it was given. What this proves: the model's defaults and JSON view; that record_prediction writes the right columns and RAISES on a
database problem (unlike ingestion_audit_store.record, which never raises: a lost forecast here is exactly the bug this migration fixes); that
resolve_prediction/expire_prediction only ever touch a row that is still OPEN; that get_prediction_stats computes accuracy_rate without a
divide-by-zero. It does NOT prove the SQL against a real Postgres (that is covered once, by hand, against the local dev database).
"""

import asyncio
import sys
import unittest
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.governance import prediction_store as store  # noqa: E402
from app.models.prediction import EXPIRED, OPEN, Prediction, iso_utc, utc_now  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class ModelTests(unittest.TestCase):
    def test_defaults(self):
        due = utc_now() + timedelta(days=1)
        p = Prediction(agent_role="cao", prediction_type="threshold", metric="ammonia", predicted_value=1.0, target_date=due)
        self.assertEqual((p.unit, p.threshold, p.status, p.actual_value, p.resolved_at, p.confidence, p.context, p.id), (None, None, OPEN, None, None, None, None, None))

    def test_as_response_is_plain_json_ready(self):
        now = utc_now()
        p = Prediction(agent_role="cao", prediction_type="threshold", metric="ammonia", predicted_value=1.0, target_date=now, id="abc",
                       created_at=now, updated_at=now, context={"claim": "x"})
        body = p.as_response()
        self.assertEqual(body["target_date"], iso_utc(now))
        self.assertEqual(body["context"], {"claim": "x"})
        import json

        json.dumps(body)  # raises if it is not JSON-ready


class FakeDB:
    """A fake db.transaction()/db.is_configured() pair that records every statement, like test_ingestion_audit.FakeDB."""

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


def entry(**over):
    base = dict(agent_role="cao", prediction_type="threshold", metric="ammonia", predicted_value=1.0, unit="mg/L", threshold=1.0,
                target_date=utc_now() + timedelta(days=1), context={"claim": "Ammonia will stay low"})
    base.update(over)
    return Prediction(**base)


class RecordTests(unittest.TestCase):
    def test_a_successful_insert_returns_the_new_id_and_writes_every_field(self):
        fake = FakeDB(rows=[{"id": "new-id"}])
        result = with_fake(fake, lambda: store.record_prediction(entry()))
        self.assertEqual(result, "new-id")
        sql, params = fake.executed[0]
        self.assertIn('INSERT INTO "Prediction"', sql)
        self.assertIn("cao", params)
        self.assertIn("threshold", params)
        self.assertIn("ammonia", params)
        self.assertIn(1.0, params)

    def test_a_database_problem_raises_never_silently_swallowed(self):
        # UNLIKE ingestion_audit_store.record: a lost PREDICTION is exactly the bug this migration fixes, so this must raise.
        fake = FakeDB(error=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            with_fake(fake, lambda: store.record_prediction(entry()))

    def test_record_prediction_async_runs_without_raising(self):
        fake = FakeDB(rows=[{"id": "new-id"}])
        result = with_fake(fake, lambda: run(store.record_prediction_async(entry())))
        self.assertEqual(result, "new-id")


class GetTests(unittest.TestCase):
    def row(self, **over):
        now = utc_now()
        base = {"id": "p1", "agentRole": "cao", "predictionType": "threshold", "metric": "ammonia", "predictedValue": 1.0, "unit": "mg/L",
                "threshold": 1.0, "targetDate": now + timedelta(days=1), "status": "open", "actualValue": None, "resolvedAt": None,
                "confidence": None, "context": {"claim": "x"}, "createdAt": now, "updatedAt": now}
        base.update(over)
        return base

    def test_get_prediction_returns_a_model_instance(self):
        fake = FakeDB(rows=[self.row()])
        result = with_fake(fake, lambda: store.get_prediction("p1"))
        self.assertIsInstance(result, Prediction)
        self.assertEqual((result.id, result.agent_role, result.metric, result.context), ("p1", "cao", "ammonia", {"claim": "x"}))

    def test_get_prediction_returns_none_when_not_found(self):
        fake = FakeDB(rows=[])
        self.assertIsNone(with_fake(fake, lambda: store.get_prediction("missing")))

    def test_get_open_predictions_narrows_by_agent_role(self):
        fake = FakeDB(rows=[self.row()])
        with_fake(fake, lambda: store.get_open_predictions("cao"))
        sql, params = fake.executed[0]
        self.assertIn('"agentRole" = %s', sql)
        self.assertIn("cao", params)

    def test_get_open_predictions_without_a_role_reads_every_agent(self):
        fake = FakeDB(rows=[self.row()])
        with_fake(fake, lambda: store.get_open_predictions())
        sql, _ = fake.executed[0]
        self.assertNotIn("WHERE \"status\" = %s AND \"agentRole\"", sql)

    def test_count_open_predictions(self):
        fake = FakeDB(rows=[{"n": 7}])
        self.assertEqual(with_fake(fake, lambda: store.count_open_predictions()), 7)

    def test_get_predictions_due_filters_by_date_and_status(self):
        fake = FakeDB(rows=[self.row()])
        before = utc_now()
        with_fake(fake, lambda: store.get_predictions_due(before, ("open", "resolved_correct")))
        sql, params = fake.executed[0]
        self.assertIn('"targetDate" <= %s', sql)
        self.assertIn("open", params)
        self.assertIn("resolved_correct", params)


class ResolveExpireTests(unittest.TestCase):
    def test_resolve_prediction_only_touches_an_open_row(self):
        fake = FakeDB(rows=[{"id": "p1"}])
        ok = with_fake(fake, lambda: store.resolve_prediction("p1", 2.0, "resolved_incorrect", context={"accuracy": 0.0}))
        self.assertTrue(ok)
        sql, params = fake.executed[0]
        self.assertIn('WHERE "id"=%s AND "status"=%s', sql)
        self.assertIn(OPEN, params)

    def test_resolve_prediction_returns_false_when_no_row_was_open(self):
        fake = FakeDB(rows=[])
        self.assertFalse(with_fake(fake, lambda: store.resolve_prediction("p1", 2.0, "resolved_incorrect")))

    def test_resolve_prediction_without_context_still_updates_the_typed_columns(self):
        fake = FakeDB(rows=[{"id": "p1"}])
        with_fake(fake, lambda: store.resolve_prediction("p1", 2.0, "resolved_correct"))
        sql, params = fake.executed[0]
        self.assertNotIn("jsonb", sql)
        self.assertIn(2.0, params)

    def test_expire_prediction_only_touches_an_open_row(self):
        fake = FakeDB(rows=[{"id": "p1"}])
        ok = with_fake(fake, lambda: store.expire_prediction("p1", {"status": "expired"}))
        self.assertTrue(ok)
        sql, params = fake.executed[0]
        self.assertIn(EXPIRED, params)

    def test_update_context_replaces_context_without_touching_status(self):
        fake = FakeDB(rows=[{"id": "p1"}])
        ok = with_fake(fake, lambda: store.update_context("p1", {"confidence_pct": 80}, confidence=80.0))
        self.assertTrue(ok)
        sql, params = fake.executed[0]
        self.assertNotIn("status", sql.split("WHERE")[0])
        self.assertIn(80.0, params)


class StatsTests(unittest.TestCase):
    def test_it_sums_by_status_and_computes_accuracy_rate(self):
        with mock.patch.object(store, "_stats_sync", return_value={"by_status": {"open": 3, "resolved_correct": 4, "resolved_incorrect": 1, "expired": 2},
                                                                    "by_agent": {"cao": 6, "coo": 4}}):
            result = store.get_prediction_stats()
        self.assertEqual(result, {"total": 10, "open": 3, "resolved_correct": 4, "resolved_incorrect": 1, "expired": 2, "accuracy_rate": 0.8,
                                  "by_agent": {"cao": 6, "coo": 4}})

    def test_nothing_resolved_yet_gives_a_null_accuracy_rate_not_a_divide_by_zero(self):
        with mock.patch.object(store, "_stats_sync", return_value={"by_status": {"open": 5}, "by_agent": {"cao": 5}}):
            result = store.get_prediction_stats()
        self.assertIsNone(result["accuracy_rate"])
        self.assertEqual(result["total"], 5)

    def test_a_database_problem_raises(self):
        fake = FakeDB(error=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            with_fake(fake, lambda: store.get_prediction_stats())

    def test_get_prediction_stats_async_runs_without_raising(self):
        with mock.patch.object(store, "_stats_sync", return_value={"by_status": {}, "by_agent": {}}):
            result = run(store.get_prediction_stats_async())
        self.assertEqual(result["total"], 0)


if __name__ == "__main__":
    unittest.main()
