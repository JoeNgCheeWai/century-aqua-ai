"""
The one-time predictions migration (backend/scripts/migrate_json_predictions.py): moves predictions left in the JSON parameters file's
"predictions" section into Postgres (table Prediction), then clears them from the file.

    cd backend; python -m unittest tests.test_migrate_json_predictions

No real database: app.governance.prediction_store.get_prediction and record_prediction are replaced with a simple in-memory dict. What this
proves: a fresh entry is migrated and its typed columns reflect the JSON's own status (open/resolved/expired); an entry already migrated is
skipped, not duplicated; the JSON file's "predictions" section is cleared ONLY for entries that were really written; one malformed entry never
stops the others and is left in the file.
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from app.governance import prediction_store  # noqa: E402
from app.orchestration.optimization_engine import ParamStore  # noqa: E402
import migrate_json_predictions as script  # noqa: E402

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def entry(**over):
    base = {"id": "pred-1", "user_id": "u1", "tier": "enterprise", "claim": "Ammonia will stay low", "predicted": True, "tolerance": None,
            "metric": {"kind": "water_quality", "parameter": "ammonia"}, "source_id": "Doc A", "confidence_pct": 85, "agent_id": "cao",
            "created_at": NOW.isoformat(), "resolution_date": (NOW + timedelta(days=5)).isoformat(), "status": "open",
            "condition": {"operator": "<", "threshold": 1.0, "unit": "mg/L"}}
    base.update(over)
    return base


class FakeRows:
    """A minimal stand-in for prediction_store: an in-memory {id: row}."""

    def __init__(self):
        self.rows = {}

    def get_prediction(self, prediction_id):
        return self.rows.get(prediction_id)

    def record_prediction(self, row):
        self.rows[row.id] = row
        return row.id


class MigrateTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.store = ParamStore(Path(self._folder.name) / "params.json")
        self.fake = FakeRows()
        patcher = mock.patch.object(script, "ParamStore", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("get_prediction", "record_prediction"):
            p = mock.patch.object(prediction_store, name, getattr(self.fake, name))
            p.start()
            self.addCleanup(p.stop)

    def seed(self, **entries):
        data = self.store.load()
        data["predictions"] = entries
        self.store.save(data)

    def test_a_dry_run_reports_without_writing_or_clearing(self):
        self.seed(**{"pred-1": entry()})
        results = script.migrate(apply=False, say=lambda *a: None)
        self.assertEqual(results, [{"id": "pred-1", "status": "would_migrate", "reason": ""}])
        self.assertEqual(self.fake.rows, {})
        self.assertIn("pred-1", self.store.load()["predictions"])

    def test_apply_writes_the_row_and_clears_the_json_section(self):
        self.seed(**{"pred-1": entry()})
        results = script.migrate(apply=True, say=lambda *a: None)
        self.assertEqual(results, [{"id": "pred-1", "status": "migrated", "reason": ""}])
        self.assertIn("pred-1", self.fake.rows)
        self.assertEqual(self.fake.rows["pred-1"].status, "open")
        self.assertNotIn("pred-1", self.store.load()["predictions"])

    def test_a_resolved_entry_keeps_its_outcome_not_reopened(self):
        self.seed(**{"pred-2": entry(id="pred-2", status="resolved", accuracy=0.9, actual=440.0, resolved_at=NOW.isoformat())})
        script.migrate(apply=True, say=lambda *a: None)
        self.assertEqual((self.fake.rows["pred-2"].status, self.fake.rows["pred-2"].actual_value), ("resolved_correct", 440.0))

    def test_a_failed_accuracy_maps_to_resolved_incorrect(self):
        self.seed(**{"pred-3": entry(id="pred-3", status="resolved", accuracy=0.1, actual=3.0, resolved_at=NOW.isoformat())})
        script.migrate(apply=True, say=lambda *a: None)
        self.assertEqual(self.fake.rows["pred-3"].status, "resolved_incorrect")

    def test_an_expired_entry_stays_expired(self):
        self.seed(**{"pred-4": entry(id="pred-4", status="expired")})
        script.migrate(apply=True, say=lambda *a: None)
        self.assertEqual(self.fake.rows["pred-4"].status, "expired")

    def test_an_already_migrated_entry_is_skipped_not_duplicated(self):
        self.seed(**{"pred-1": entry()})
        self.fake.rows["pred-1"] = object()  # already in "Postgres"
        results = script.migrate(apply=True, say=lambda *a: None)
        self.assertEqual(results, [{"id": "pred-1", "status": "skipped", "reason": "already migrated"}])

    def test_a_malformed_entry_is_left_in_the_file_and_does_not_stop_the_others(self):
        self.seed(**{"pred-1": entry(), "pred-bad": entry(id="pred-bad", resolution_date="not a date")})
        results = script.migrate(apply=True, say=lambda *a: None)
        statuses = {r["id"]: r["status"] for r in results}
        self.assertEqual(statuses["pred-1"], "migrated")
        self.assertEqual(statuses["pred-bad"], "skipped")
        self.assertIn("pred-bad", self.store.load()["predictions"])
        self.assertNotIn("pred-1", self.store.load()["predictions"])

    def test_an_empty_section_reports_nothing_to_do(self):
        self.assertEqual(script.migrate(apply=True, say=lambda *a: None), [])


if __name__ == "__main__":
    unittest.main()
