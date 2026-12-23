"""
Tests for POST /api/cso/upload_outcome (app/api/cso_outcomes.py) and the writer behind it (app/governance/farm_outcome_store.py).

    cd backend; python -m unittest tests.test_cso_outcomes

Four groups. (1) The endpoint, with the writer replaced: the CEO key, validation, the 503s, the actor. (2) The writer's SQL, through a recording connection: one transaction, the audit row,
duplicates, rollback. (3) Guards: the slug rule matches prediction_tools, FarmRecord has exactly one writer, the audit action is on the admin allow-list. (4) The REAL local database (skipped
unless the local `prisma dev` server is there; never Neon): rows land with the right columns, a repeat is skipped, a failed audit write keeps nothing, and the whole loop runs: upload an outcome,
run the real 24 h learning cycle, and a prediction resolves and a source weight moves. Every row they make is removed.

NOT proven here: a deployment (the real key, Neon, the migration state there).
"""

import contextlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import prediction_tools  # noqa: E402
from app.api import cso_outcomes, security  # noqa: E402
from app.governance import admin_store, db, farm_outcome_store as store, farm_records, prediction_store  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from app.shared.utils import naive_utc  # noqa: E402
from tests.test_mission_control_api import DB_READY, LOCAL_URL, _sql  # noqa: E402

URL = "/api/cso/upload_outcome"
CEO_KEY = "ce0ce0ce0ce0ce0c" * 4
HEADERS = {security.CEO_KEY_HEADER: CEO_KEY}
TAG = "outcometest"  # the `source` of every FarmRecord these tests write, so cleanup is exact
OTHER_KEYS = {"INTERNAL_CAO_KEY": ("X-Internal-CAO-Key", "cao-key"), "INTERNAL_COO_KEY": ("X-Internal-COO-Key", "coo-key"), "INTERNAL_CSO_KEY": ("X-Internal-CSO-Key", "5c" * 32),
              "INTERNAL_ADMIN_KEY": ("X-Internal-Admin-Key", "admin-key"), "INTERNAL_BOARDROOM_KEY": ("X-Internal-Boardroom-Key", "boardroom-key"),
              "INTERNAL_COUNCIL_KEY": ("X-Internal-Council-Key", "council-key"), "INTERNAL_FOUNDER_KEY": ("X-Internal-Founder-Key", "founder-key")}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def rec(**over):
    """One valid record, dated two days ago. ``field=...`` leaves a field OUT."""
    base = {"farm_id": "pond 3", "record_date": (utcnow() - timedelta(days=2)).isoformat(), "kind": "water_quality", "metric_name": "Ammonia", "actual_value": 0.4,
            "measured_unit": "mg/L", "source": TAG, "notes": "morning sample"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not ...}


def fake_ingest(rows, actor, now=None):
    return {"batch": "outcome-20261219000000-abcd1234", "received": len(rows), "inserted": len(rows), "duplicates": 0, "payload_hash": "ab" * 32, "audit_id": 7}


class EndpointCase(unittest.TestCase):
    """The CEO key set, the database 'configured', the writer replaced by a spy. Everything undone after each test."""

    def setUp(self):
        self.ingest = mock.Mock(side_effect=fake_ingest)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO_KEY}), mock.patch("app.governance.db.is_configured", return_value=True),
                        mock.patch.object(store, "ingest", self.ingest)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, body=None, headers=HEADERS):
        return self.client.post(URL, json=[rec()] if body is None else body, headers=headers)

    def post_raw(self, raw, headers=HEADERS):
        return self.client.post(URL, content=raw, headers={**headers, "Content-Type": "application/json"})

    def stored_nothing(self):
        self.ingest.assert_not_called()


class AuthenticationTests(EndpointCase):
    def test_the_valid_ceo_key_is_200_and_the_answer_has_the_batch_the_counts_and_the_hash(self):
        response = self.post([rec(), rec(metric_name="Nitrite")])
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["received"], body["inserted"], body["duplicates"], body["audit_id"], len(body["payload_hash"])), (2, 2, 0, 7, 64))
        self.assertIn("24 h learning job", body["note"])

    def test_a_wrong_key_is_401_and_nothing_is_stored(self):
        for key in ("wrong", "x" * 64, CEO_KEY[:-1], CEO_KEY + "0", "A" * 64):
            self.assertEqual(self.post(headers={security.CEO_KEY_HEADER: key}).status_code, 401, key[:8])
        self.stored_nothing()

    def test_a_missing_or_blank_key_is_401_and_nothing_is_stored(self):
        for headers in ({}, {security.CEO_KEY_HEADER: ""}):
            self.assertEqual(self.post(headers=headers).status_code, 401, headers)
        self.stored_nothing()

    def test_every_other_roles_key_is_401(self):
        with mock.patch.dict(os.environ, {env: value for env, (_, value) in OTHER_KEYS.items()}):
            for env, (header, value) in OTHER_KEYS.items():
                self.assertEqual(self.post(headers={header: value}).status_code, 401, env)
                self.assertEqual(self.post(headers={security.CEO_KEY_HEADER: value}).status_code, 401, env)
        self.stored_nothing()

    def test_an_unconfigured_server_key_is_503_and_fails_closed(self):
        for value in ("", None):
            env = {k: v for k, v in os.environ.items() if k != "INTERNAL_CEO_KEY"}
            if value is not None:
                env["INTERNAL_CEO_KEY"] = value
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(self.post().status_code, 503)
                self.assertEqual(self.post(headers={}).status_code, 503)
        self.stored_nothing()

    def test_the_key_is_checked_before_the_body_so_an_unauthenticated_caller_learns_nothing(self):
        for raw in ("not json at all", "{", "", "NaN"):
            self.assertEqual(self.post_raw(raw, headers={}).status_code, 401, raw)
            self.assertEqual(self.post_raw(raw, headers={security.CEO_KEY_HEADER: "wrong"}).status_code, 401, raw)
        for body in ([], {}, [{}], [{"junk": 1}], [rec(kind="nonsense")], "text"):
            self.assertEqual(self.client.post(URL, json=body).status_code, 401, body)
            self.assertEqual(self.client.post(URL, json=body, headers={security.CEO_KEY_HEADER: "wrong"}).status_code, 401, body)
        self.stored_nothing()

    def test_the_route_is_post_only_and_uses_the_existing_ceo_key(self):
        self.assertEqual(sorted(app.openapi()["paths"][URL]), ["post"])
        self.assertEqual((security.CEO_KEY_ENV, security.CEO_KEY_HEADER), ("INTERNAL_CEO_KEY", "X-Internal-CEO-Key"))
        self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 405)

    def test_the_existing_document_upload_route_is_untouched(self):
        self.assertEqual(sorted(app.openapi()["paths"]["/api/cso/upload"]), ["post"])


class ValidationTests(EndpointCase):
    def bad(self, body):
        response = self.post(body)
        self.assertEqual(response.status_code, 422, (body, response.text))
        self.stored_nothing()

    def test_the_required_fields_each_matter(self):
        for field in ("farm_id", "record_date", "kind", "metric_name", "actual_value"):
            self.bad([rec(**{field: ...})])

    def test_the_body_must_be_a_non_empty_array_of_at_most_200(self):
        for body in ({}, rec(), [], "x", 5):
            self.bad(body)
        self.assertEqual(self.post_raw("null").status_code, 422)
        self.assertEqual(self.post_raw("").status_code, 422)
        self.bad([rec() for _ in range(store.MAX_RECORDS + 1)])
        self.assertEqual(self.post([rec() for _ in range(store.MAX_RECORDS)]).status_code, 200)

    def test_a_kind_must_be_one_a_role_can_read(self):
        for kind in ("", "weather", "water quality", "../x", 5):
            self.bad([rec(kind=kind)])
        for kind in store.KINDS:
            self.assertEqual(self.post([rec(kind=kind)]).status_code, 200, kind)
        self.assertEqual(sorted(store.KINDS), sorted(k for kinds in farm_records.ROLE_KINDS.values() for k in kinds))

    def test_a_value_must_be_a_real_finite_number_not_a_string_a_bool_or_a_huge_one(self):
        for value in ("0.4", True, None, [1], {"a": 1}, 1e13, -1e13):
            self.bad([rec(actual_value=value)])
        self.bad([rec(predicted_value="x")])
        for value in (0, -3.5, 12):
            self.assertEqual(self.post([rec(actual_value=value)]).status_code, 200, value)

    def test_nan_and_infinity_are_refused_even_though_python_parses_them(self):
        for word in ("NaN", "Infinity", "-Infinity"):
            raw = json.dumps([rec()]).replace("0.4", word)
            response = self.post_raw(raw)
            self.assertEqual(response.status_code, 422, word)
            self.assertNotIn(word, response.text)  # the answer never echoes what was sent
        self.stored_nothing()

    def test_a_body_that_is_not_json_is_422_and_the_answer_never_repeats_what_was_sent(self):
        for raw in ("not json at all", '[{"farm_id": ', "{", "SECRET-WORD"):
            response = self.post_raw(raw)
            self.assertEqual(response.status_code, 422, raw)
            self.assertNotIn("SECRET-WORD", response.text)
        self.stored_nothing()

    def test_a_422_names_the_place_and_the_reason_but_never_the_value(self):
        response = self.post([rec(actual_value="LEAK-VALUE-123", farm_id="LEAK-FARM")])
        self.assertEqual(response.status_code, 422)
        for leak in ("LEAK-VALUE-123",):
            self.assertNotIn(leak, response.text)
        problem = response.json()["detail"][0]
        self.assertEqual((problem["loc"], set(problem)), ([0, "actual_value"], {"loc", "type", "msg"}))

    def test_a_body_over_256_kb_is_413_and_nothing_is_stored(self):
        big = json.dumps([rec(notes="n" * 200) for _ in range(200)]) + " " * (cso_outcomes.MAX_BODY_BYTES + 10)
        self.assertEqual(self.post_raw(big).status_code, 413)
        self.stored_nothing()

    def test_a_misspelt_or_unknown_field_is_an_error_and_never_silently_dropped(self):
        self.bad([rec(actual_val=1)])
        self.bad([{**rec(), "extra": 1}])

    def test_a_metric_name_needs_a_word_that_starts_with_a_letter(self):
        for name in ("", "x", "123", "___", "%%"):
            self.bad([rec(metric_name=name)])

    def test_a_date_must_be_real_and_not_from_the_future(self):
        for date in ("yesterday", "2026-13-40", "", 5, 1700000000, None, True):
            self.bad([rec(record_date=date)])
        self.bad([rec(record_date=(utcnow() + timedelta(days=3)).isoformat())])
        for date in ("2026-12-01", "2026-12-01T08:30:00Z", "2026-12-01T08:30:00+08:00", "2026-12-01T08:30:00"):
            self.assertEqual(self.post([rec(record_date=date)]).status_code, 200, date)

    def test_lengths_are_bounded(self):
        for field, too_long in (("farm_id", "p" * 81), ("metric_name", "m" * 81), ("measured_unit", "u" * 21), ("source", "s" * 101), ("notes", "n" * 201)):
            self.bad([rec(**{field: too_long})])
        self.bad([rec(farm_id="")])

    def test_the_forecast_is_accepted_but_not_stored(self):
        self.assertEqual(self.post([rec(predicted_value=0.9)]).status_code, 200)
        (rows, _), _ = self.ingest.call_args
        self.assertEqual({"predicted_value", "predictedValue"} & set(rows[0]), set())


class WriteAndFailureTests(EndpointCase):
    def test_what_reaches_the_writer_is_cleaned_and_the_actor_is_the_header_or_ceo(self):
        self.post([rec(farm_id="  Pond   3 ", metric_name="Dissolved oxygen", kind=" Water_Quality ", record_date="2026-12-01T08:30:00+08:00", notes="key sk-ant-" + "Z" * 30)])
        (rows, actor), _ = self.ingest.call_args
        row = rows[0]
        self.assertEqual((row["kind"], row["site"], row["parameter"], row["value"], actor), ("water_quality", "Pond 3", "dissolved_oxygen", 0.4, "ceo"))
        self.assertEqual(row["recordedAt"], datetime(2026, 12, 1, 0, 30, 0))  # +08:00 is stored as UTC
        self.assertNotIn("sk-ant-", row["notes"])
        self.assertIn("REDACTED", row["notes"])
        self.post(headers={**HEADERS, "X-Admin-Id": "joe"})
        self.assertEqual(self.ingest.call_args[0][1], "joe")

    def test_a_malformed_admin_id_is_400_and_nothing_is_stored(self):
        self.assertEqual(self.post(headers={**HEADERS, "X-Admin-Id": "bad id with spaces"}).status_code, 400)
        self.stored_nothing()

    def test_no_database_is_503_with_a_clear_message_and_nothing_stored(self):
        with mock.patch("app.governance.db.is_configured", return_value=False):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertIn("not configured", response.json()["detail"])
        self.stored_nothing()

    def test_a_database_failure_is_503_never_a_crash_and_never_leaks_the_error_text(self):
        self.ingest.side_effect = RuntimeError("could not connect to postgres://admin:hunter2@db.example.com/prod")
        with self.assertLogs("app.api.cso_outcomes", level="ERROR") as logs:
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertIn("Nothing was stored", response.json()["detail"])
        for leak in ("hunter2", "postgres://", "db.example.com"):
            self.assertNotIn(leak, response.text)
            self.assertNotIn(leak, " ".join(logs.output))
        self.assertIn("RuntimeError", " ".join(logs.output))

    def test_a_boot_guard_or_connection_error_is_also_a_503(self):
        for error in (db.GovernanceDBError("x"), db.BootGuardError("y"), TimeoutError()):
            self.ingest.side_effect = error
            self.assertEqual(self.post().status_code, 503, type(error).__name__)

    def test_the_log_line_has_counts_and_the_batch_and_no_record_text(self):
        with self.assertLogs("app.api.cso_outcomes", level="WARNING") as logs:
            self.post([rec(farm_id="SECRET-POND-NAME", notes="SECRET-NOTE-TEXT")])
        text = " ".join(logs.output)
        for leak in ("SECRET-POND-NAME", "SECRET-NOTE-TEXT", "0.4"):
            self.assertNotIn(leak, text)
        self.assertIn("1 received", text)


class RecordingConnection:
    """Records every statement. ``duplicates`` is a set of record indexes whose INSERT ... WHERE NOT EXISTS returns no row. ``fail_audit`` makes the audit insert raise."""

    def __init__(self, duplicates=(), fail_audit=False):
        self.duplicates, self.fail_audit, self.statements, self.committed, self.rolled_back = set(duplicates), fail_audit, [], False, False
        self.description, self._rows, self._insert_index = None, [], 0

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.statements.append((flat, tuple(params)))
        self.description = [("id",)]
        if flat.startswith('INSERT INTO "AdminAuditLog"'):
            if self.fail_audit:
                raise RuntimeError("audit insert failed")
            self._rows = [(99,)]
        else:
            index, self._insert_index = self._insert_index, self._insert_index + 1
            self._rows = [] if index in self.duplicates else [(index + 1,)]

    def fetchall(self):
        return self._rows

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def run_store(rows, conn, actor="joe"):
    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    with mock.patch.object(db, "transaction", transaction):
        return store.ingest(rows, actor, now=datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc))


def clean_rows(n=2, **over):
    return [store.to_row({"farm_id": "pond 3", "record_date": datetime(2026, 12, 18, 8, 0, 0) + timedelta(hours=i), "kind": "water_quality", "metric_name": "Ammonia",
                          "actual_value": 0.4 + i, "measured_unit": "mg/L", "source": TAG, "notes": None, **over}) for i in range(n)]


class StoreSqlTests(unittest.TestCase):
    def test_every_record_and_the_audit_row_are_written_in_one_committed_transaction(self):
        conn = RecordingConnection()
        result = run_store(clean_rows(3), conn)
        kinds = [sql.split(" (")[0] for sql, _ in conn.statements]
        self.assertEqual(kinds, ['INSERT INTO "FarmRecord"'] * 3 + ['INSERT INTO "AdminAuditLog"'])
        self.assertTrue(conn.committed)
        self.assertFalse(conn.rolled_back)
        self.assertEqual((result["received"], result["inserted"], result["duplicates"], result["audit_id"]), (3, 3, 0, 99))

    def test_the_audit_row_has_the_action_counts_batch_and_hash_and_no_record_text(self):
        conn = RecordingConnection()
        result = run_store(clean_rows(2, farm_id="SECRET-POND", notes="SECRET-NOTE"), conn, actor="joe")
        _, params = conn.statements[-1]
        self.assertEqual(params[:4], ("joe", "cso_upload_outcome", "FarmRecordBatch", result["batch"]))
        details = json.loads(params[4])
        self.assertEqual((details["received"], details["inserted"], details["duplicates"], details["payload_hash"], details["kinds"]), (2, 2, 0, result["payload_hash"], ["water_quality"]))
        for leak in ("SECRET-POND", "SECRET-NOTE", "0.4", "ammonia"):
            self.assertNotIn(leak, params[4])
        self.assertEqual(set(details), {"batch", "received", "inserted", "duplicates", "payload_hash", "kinds"})

    def test_a_duplicate_is_skipped_counted_and_still_audited(self):
        conn = RecordingConnection(duplicates={1})
        result = run_store(clean_rows(3), conn)
        self.assertEqual((result["received"], result["inserted"], result["duplicates"]), (3, 2, 1))
        self.assertEqual(json.loads(conn.statements[-1][1][4])["duplicates"], 1)

    def test_a_failed_audit_write_rolls_everything_back_so_no_data_without_a_trail(self):
        conn = RecordingConnection(fail_audit=True)
        with self.assertRaises(RuntimeError):
            run_store(clean_rows(2), conn)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)

    def test_every_insert_is_parameterised_and_carries_the_batch_as_import_batch(self):
        conn = RecordingConnection()
        result = run_store(clean_rows(1, farm_id="x'); DROP TABLE \"FarmRecord\"; --"), conn)
        sql, params = conn.statements[0]
        self.assertNotIn("DROP", sql)
        self.assertIn("DROP TABLE", " ".join(str(p) for p in params))  # the text is DATA, bound as a parameter
        self.assertEqual(params[8], result["batch"])
        self.assertEqual(sql.count("%s"), len(params))
        self.assertIn("NOT EXISTS", sql)

    def test_the_same_upload_gives_the_same_hash_and_any_change_gives_another(self):
        a, b = run_store(clean_rows(2), RecordingConnection()), run_store(clean_rows(2), RecordingConnection())
        self.assertEqual(a["payload_hash"], b["payload_hash"])
        self.assertNotEqual(a["batch"], b["batch"])
        self.assertNotEqual(a["payload_hash"], run_store(clean_rows(2, actual_value=9.9), RecordingConnection())["payload_hash"])
        self.assertNotEqual(a["payload_hash"], run_store(list(reversed(clean_rows(2))), RecordingConnection())["payload_hash"])


class GuardTests(unittest.TestCase):
    def test_the_slug_rule_is_the_same_as_the_one_predictions_use(self):
        for text in ("Dissolved oxygen", "Ammonia", "Feed cost (USD)", "pH", "Mortality rate %", "  Harvest   weight ", "3rd pond count", "Nitrite-N", "DO_mg_L"):
            self.assertEqual(store.slug(text), prediction_tools._slug(text), text)

    def test_the_kinds_are_exactly_what_the_roles_can_read(self):
        self.assertEqual(set(store.KINDS), {"water_quality", "feeding", "mortality", "sampling", "inventory", "cost"})

    def test_the_value_bound_is_the_predictions_bound(self):
        self.assertEqual(store.MAX_ABS_VALUE, prediction_tools.MAX_ABS_VALUE)

    def test_farm_records_the_reader_is_still_read_only_and_the_new_module_is_the_only_writer(self):
        reader = (BACKEND_DIR / "app" / "governance" / "farm_records.py").read_text(encoding="utf-8")
        for statement in ("INSERT INTO", 'UPDATE "', "DELETE FROM"):
            self.assertNotIn(statement, reader)
        writers = [p.relative_to(BACKEND_DIR).as_posix() for p in (BACKEND_DIR / "app").rglob("*.py") if 'INSERT INTO "FarmRecord"' in p.read_text(encoding="utf-8", errors="ignore")]
        self.assertEqual(writers, ["app/governance/farm_outcome_store.py"])

    def test_the_audit_action_is_on_the_admin_allow_list_with_no_free_text_key(self):
        keys = admin_store.DETAIL_KEYS[store.AUDIT_ACTION]
        self.assertEqual(set(keys), {"batch", "received", "inserted", "duplicates", "payload_hash", "kinds"})
        for free_text in ("note", "notes", "reason", "text", "context", "farm_id", "site", "value"):
            self.assertNotIn(free_text, keys)
        self.assertEqual(store.AUDIT_ACTION, "cso_upload_outcome")

    def test_the_route_is_registered_in_main(self):
        self.assertIn("/api/cso/upload_outcome", app.openapi()["paths"])
        self.assertIs(cso_outcomes.store, store)

    def test_a_date_only_resolution_means_the_end_of_that_day(self):
        due = prediction_tools.parse_date((utcnow() + timedelta(days=10)).date().isoformat())
        self.assertEqual((due.hour, due.minute, due.second), (23, 59, 59))  # so an outcome dated midnight OF that day is too early: the docs tell the CEO to date it the day after


# ================================================================================================ 4. THE REAL LOCAL DATABASE
NEEDS_DB = "needs the LOCAL prisma dev database (cd frontend; npx prisma dev start caip-local). Never runs against Neon."
PRED_TAG = "outcometest-pred"  # the Prediction.agentRole is a real role; these rows are found by their claim text instead


class WithDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not DB_READY:
            raise unittest.SkipTest(NEEDS_DB)

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL, "INTERNAL_CEO_KEY": CEO_KEY})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.first_log_id = _sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self._clean()
        self.addCleanup(self._clean)
        self.client = TestClient(app)

    def _clean(self):
        _sql('DELETE FROM "FarmRecord" WHERE "source" = %s', (TAG,))
        _sql('DELETE FROM "Prediction" WHERE "context"->>\'claim\' LIKE %s', (PRED_TAG + "%",))
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s', (self.first_log_id, store.AUDIT_ACTION))

    def rows(self):
        return _sql('SELECT * FROM "FarmRecord" WHERE "source" = %s ORDER BY "recordedAt"', (TAG,))

    def audit(self):
        return _sql('SELECT * FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s ORDER BY "id"', (self.first_log_id, store.AUDIT_ACTION))


class RealDatabaseTests(WithDb):
    def test_rows_land_with_the_right_columns_and_one_audit_row_is_written(self):
        response = self.client.post(URL, json=[rec(farm_id="Pond 3", metric_name="Dissolved oxygen", actual_value=5.2, record_date="2026-12-01T08:30:00+08:00")],
                                    headers={**HEADERS, "X-Admin-Id": "joe"})
        self.assertEqual(response.status_code, 200, response.text)
        (row,) = self.rows()
        self.assertEqual((row["kind"], row["site"], row["parameter"], row["value"], row["measuredUnit"], row["importBatch"]),
                         ("water_quality", "Pond 3", "dissolved_oxygen", 5.2, "mg/L", response.json()["batch"]))
        self.assertEqual(row["recordedAt"], datetime(2026, 12, 1, 0, 30, 0))
        (log,) = self.audit()
        self.assertEqual((log["actorId"], log["targetType"], log["targetId"]), ("joe", "FarmRecordBatch", response.json()["batch"]))
        details = log["details"] if isinstance(log["details"], dict) else json.loads(log["details"])
        self.assertEqual((details["received"], details["inserted"], details["payload_hash"]), (1, 1, response.json()["payload_hash"]))

    def test_sending_the_same_file_twice_stores_it_once_and_audits_both_requests(self):
        body = [rec(actual_value=1.1), rec(actual_value=2.2, record_date=(utcnow() - timedelta(days=3)).isoformat())]
        first = self.client.post(URL, json=body, headers=HEADERS).json()
        second = self.client.post(URL, json=body, headers=HEADERS).json()
        self.assertEqual((first["inserted"], first["duplicates"], second["inserted"], second["duplicates"]), (2, 0, 0, 2))
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(len(self.audit()), 2)
        self.assertEqual(first["payload_hash"], second["payload_hash"])

    def test_a_failed_audit_write_keeps_no_data(self):
        original = store._AUDIT
        with mock.patch.object(store, "_AUDIT", original.replace('"AdminAuditLog"', '"NoSuchAuditTable"')), self.assertLogs("app.api.cso_outcomes", level="ERROR"):
            response = self.client.post(URL, json=[rec(), rec(actual_value=9.9)], headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertEqual((self.rows(), self.audit()), ([], []))

    def test_the_agents_reader_sees_what_was_uploaded(self):
        self.client.post(URL, json=[rec(farm_id="pond 3", metric_name="Ammonia", actual_value=0.7)], headers=HEADERS)
        text, count = farm_records.read_records("cao", "water_quality", parameter="ammonia", site="pond 3")
        self.assertEqual(count >= 1, True, text)
        self.assertIn("ammonia = 0.7", text)

    def test_a_value_of_zero_and_a_negative_value_are_stored_as_they_are(self):
        self.client.post(URL, json=[rec(actual_value=0), rec(actual_value=-2.5, record_date=(utcnow() - timedelta(days=4)).isoformat())], headers=HEADERS)
        self.assertEqual([r["value"] for r in self.rows()], [-2.5, 0.0])

    def test_a_record_for_one_site_never_matches_a_prediction_for_another(self):
        self.client.post(URL, json=[rec(farm_id="pond 9")], headers=HEADERS)
        found = mc.fetch_farm_outcome({"metric": {"kind": "water_quality", "parameter": "ammonia", "site": "pond 3"}, "resolution_date": (utcnow() - timedelta(days=6)).isoformat()})
        self.assertIsNone(found)


class TheWholeLoopTests(WithDb):
    """Upload an outcome, then run the REAL 24 h learning cycle (optimization_engine._learn_memory) over the REAL Prediction table: it resolves and moves a weight."""

    def setUp(self):
        super().setUp()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.store = oe.ParamStore(Path(self.folder.name) / "params.json")  # source weights go to a temp file, never to the real one
        self.controller = mc.MemoryController(store=self.store, episodes=lambda owner: [], audit=lambda entry: None)  # default predictions (the real table) and default outcome (fetch_farm_outcome)
        self.engine = oe.OptimizationEngine(store=self.store, history=lambda: [], audit=lambda entry: None, claims=lambda: {}, memory=self.controller)
        patcher = mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def predict(self, outcome="Ammonia < 1.0 mg/L", days_ago=3, source="Outcome Doc", site="pond 3", due=None):
        """A prediction whose resolution date is already in the PAST: it is made 'then' (now= ten days before), because an outcome can only be uploaded once it has happened."""
        due = due or (utcnow() - timedelta(days=days_ago))
        pid = self.controller.record_prediction("u1", f"{PRED_TAG} ammonia in {site} stays low", None, due, source, tier="enterprise", now=due - timedelta(days=10),
                                                condition={"operator": "<", "threshold": 1.0, "unit": "mg/L"}, measurable_outcome=outcome, confidence_pct=90, agent_id="cao",
                                                metric={"kind": "water_quality", "parameter": "ammonia", "site": site})
        return pid, naive_utc(self.controller.get_prediction(pid)["resolution_date"])

    def row(self, pid):
        return prediction_store.get_prediction(pid)

    def upload(self, records):
        response = self.client.post(URL, json=records, headers=HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_before_an_outcome_exists_the_prediction_stays_open_and_moves_nothing(self):
        pid, due = self.predict()
        summary = self.engine.learn(now=due + timedelta(hours=2))
        self.assertEqual((summary["memory"]["due"], summary["memory"]["waiting_for_data"], summary["memory"]["resolved"]), (1, 1, 0))
        self.assertEqual(self.row(pid).status, "open")
        self.assertEqual(self.controller.source_factor("Outcome Doc"), 1.0)

    def test_an_uploaded_outcome_resolves_the_prediction_and_moves_the_sources_weight(self):
        pid, due = self.predict()
        when = (due + timedelta(hours=3)).isoformat()  # on or after the resolution date, inside the 7-day window
        self.upload([rec(farm_id="pond 3", metric_name="Ammonia", actual_value=2.5, record_date=when)])
        summary = self.engine.learn(now=due + timedelta(days=1))
        self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"], summary["memory"]["waiting_for_data"]), (1, 1, 0))
        row = self.row(pid)
        self.assertEqual((row.status, row.actual_value), ("resolved_incorrect", 2.5))  # "Ammonia < 1.0" did not hold at 2.5
        self.assertLess(self.controller.source_factor("Outcome Doc"), 1.0)
        self.assertGreaterEqual(self.controller.source_factor("Outcome Doc"), mc.FACTOR_MIN)

    def test_a_good_outcome_resolves_it_correct_and_does_not_lower_the_weight(self):
        pid, due = self.predict(source="Good Doc")
        self.upload([rec(actual_value=0.3, record_date=(due + timedelta(hours=1)).isoformat())])
        self.engine.learn(now=due + timedelta(days=1))
        self.assertEqual(self.row(pid).status, "resolved_correct")
        self.assertEqual(self.controller.source_factor("Good Doc"), 1.0)

    def test_the_same_prediction_never_moves_the_weight_twice(self):
        pid, due = self.predict()
        self.upload([rec(actual_value=2.5, record_date=(due + timedelta(hours=1)).isoformat())])
        self.engine.learn(now=due + timedelta(days=1))
        after_first = self.controller.source_factor("Outcome Doc")
        again = self.engine.learn(now=due + timedelta(days=2))
        self.assertEqual((again["memory"]["resolved"], self.controller.source_factor("Outcome Doc")), (0, after_first))

    def test_an_outcome_dated_before_the_resolution_date_or_for_another_site_does_not_settle_it(self):
        pid, due = self.predict()
        self.upload([rec(actual_value=2.5, record_date=(due - timedelta(days=1)).isoformat()),
                     rec(farm_id="pond 9", actual_value=2.5, record_date=(due + timedelta(hours=1)).isoformat())])
        summary = self.engine.learn(now=due + timedelta(days=1))
        self.assertEqual((summary["memory"]["resolved"], summary["memory"]["waiting_for_data"], self.row(pid).status), (0, 1, "open"))

    def test_an_outcome_cannot_be_uploaded_before_it_has_happened(self):
        response = self.client.post(URL, json=[rec(record_date=(utcnow() + timedelta(days=5)).isoformat())], headers=HEADERS)
        self.assertEqual((response.status_code, self.rows()), (422, []))

    def test_an_outcome_after_the_seven_day_window_does_not_settle_it(self):
        pid, due = self.predict(days_ago=12)
        self.upload([rec(actual_value=2.5, record_date=(due + timedelta(days=8)).isoformat())])
        self.assertIsNone(mc.fetch_farm_outcome(self.controller.get_prediction(pid)))

    def test_a_date_only_outcome_on_the_resolution_day_is_too_early_and_the_next_day_works(self):
        end_of_day = datetime.combine((utcnow() - timedelta(days=5)).date(), datetime.max.time().replace(microsecond=0))  # 23:59:59, what a date-only resolution date means
        pid, due = self.predict(due=end_of_day)
        self.assertEqual((due.hour, due.minute, due.second), (23, 59, 59))
        self.upload([rec(actual_value=2.5, record_date=due.date().isoformat())])  # midnight OF the day: before 23:59:59
        self.assertIsNone(mc.fetch_farm_outcome(self.controller.get_prediction(pid)))
        self.upload([rec(actual_value=2.5, record_date=(due.date() + timedelta(days=1)).isoformat())])
        self.assertEqual(mc.fetch_farm_outcome(self.controller.get_prediction(pid)), 2.5)


if __name__ == "__main__":
    unittest.main()
