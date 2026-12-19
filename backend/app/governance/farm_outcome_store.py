"""
The WRITE path for ground-truth farm outcomes: the rows the 24 h learning job settles predictions against.

WHY IT EXISTS. orchestration/memory_controller.py::fetch_farm_outcome READS ``FarmRecord`` for the number that settles a prediction, and governance/farm_records.py READS it for the CAO and
the COO. Nothing wrote to it, so every prediction expired unresolved after 60 days. This module is the one writer. farm_records.py stays read-only (a test pins that).

THE TABLE IS THE EXISTING ``FarmRecord`` (schema.prisma): no new table and no migration. How an outcome maps onto it:
    farm_id      -> site          the pond or site text. A prediction that named a site matches only a record whose site is EXACTLY the same text, so use the agent's words.
                                  A prediction with no site matches any site.
    record_date  -> recordedAt    naive UTC, cut to milliseconds. A prediction is settled by the FIRST record dated on or after its resolution date and before that date + 7 days
                                  (fetch_farm_outcome). A date-only resolution date means 23:59:59 of that day, so a record dated midnight OF that day is too early: date it the day after.
    kind         -> kind          a kind a role may read (farm_records.ROLE_KINDS), the word the agent gave as ``metric_kind``. Required: without it nothing matches.
    metric_name  -> parameter     snake_case by the SAME rule as prediction_tools._slug ("Dissolved oxygen" -> dissolved_oxygen); a test pins the two together.
    actual_value -> value         a finite number, at most 1e12 in size.
    measured_unit, source, notes  text, secrets masked, cut to the column's use.
``predicted_value`` is NOT stored: the forecast is already in the Prediction table, and the result is judged against that.

ONE TRANSACTION, AUDIT INCLUDED. Every row of a request and its AdminAuditLog row (action ``cso_upload_outcome``) are written together: if the audit row cannot be written nothing is kept
(no audit row, no data). The row holds counts, the batch id and a SHA-256 of the cleaned records, never a note, a value or a farm name. ``importBatch`` is the batch id, so a bad upload can be
found and removed as one batch.

DUPLICATES are skipped, not inserted again: a row with the same (kind, parameter, site, recordedAt, value) as one that exists counts as a duplicate, so re-sending a file is safe. There is no
unique index behind that check, so two identical uploads at the very same instant could both insert.

Every function is SYNCHRONOUS and RAISES on a database problem: api/cso_outcomes.py runs it in a worker thread and turns any failure into a 503. Nothing here logs a value.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents.execution_plan import redact_secrets
from app.governance import db
from app.governance.farm_records import ROLE_KINDS

AUDIT_ACTION = "cso_upload_outcome"
AUDIT_TARGET_TYPE = "FarmRecordBatch"
KINDS = tuple(sorted({kind for kinds in ROLE_KINDS.values() for kind in kinds}))
MAX_RECORDS = 200  # one INSERT per record inside one transaction: this keeps a request to a few seconds
MAX_ABS_VALUE = 1e12  # the same bound as prediction_tools.MAX_ABS_VALUE
MAX_TEXT = 200  # the same cut farm_records applies when it reads a field back
MAX_FUTURE = timedelta(days=1)  # a measurement cannot be from tomorrow; one day of clock and time-zone slack
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")  # identical to prediction_tools._WORD

# Every parameter is CAST so Postgres never has to guess the type of a bare parameter (None included).
_INSERT = (
    'INSERT INTO "FarmRecord" ("kind","site","parameter","value","measuredUnit","recordedAt","source","notes","importBatch") '
    "SELECT CAST(%s AS text), CAST(%s AS text), CAST(%s AS text), CAST(%s AS double precision), CAST(%s AS text), CAST(%s AS timestamp), CAST(%s AS text), CAST(%s AS text), CAST(%s AS text) "
    'WHERE NOT EXISTS (SELECT 1 FROM "FarmRecord" WHERE "kind" = CAST(%s AS text) AND "parameter" = CAST(%s AS text) AND "site" IS NOT DISTINCT FROM CAST(%s AS text) '
    'AND "recordedAt" = CAST(%s AS timestamp) AND "value" = CAST(%s AS double precision)) RETURNING "id"'
)
_AUDIT = 'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING "id"'


def slug(text: Any) -> str:
    """The FarmRecord ``parameter`` for a metric name: the same snake_case rule as prediction_tools._slug (words that start with a letter, lower-cased, joined by underscores, 80 characters)."""
    return "_".join(word.lower() for word in _WORD.findall(str(text)))[:80]


def clean_text(value: Any, limit: int = MAX_TEXT) -> str | None:
    """One line, whitespace collapsed, secret-looking text masked, cut to ``limit``. None for nothing."""
    text = " ".join(str(value).split()) if value is not None else ""
    return redact_secrets(text)[:limit] or None


def naive_utc_ms(moment: datetime) -> datetime:
    """Naive UTC, cut to whole milliseconds, so an identical row compares equal in a TIMESTAMP(3) column."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment.replace(microsecond=(moment.microsecond // 1000) * 1000)



def payload_hash(rows: list[dict[str, Any]]) -> str:
    """SHA-256 (hex) of the CLEANED records in the order sent. The same upload gives the same hash; any changed value, date or order gives another."""
    canonical = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def new_batch_id(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return f"outcome-{moment:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"


def to_row(record: dict[str, Any]) -> dict[str, Any]:
    """A validated request record as the cleaned FarmRecord values. PURE. ``record`` has farm_id, record_date, kind, metric_name, actual_value and optionally measured_unit, source, notes."""
    return {
        "kind": record["kind"], "site": clean_text(record["farm_id"], 80), "parameter": slug(record["metric_name"]), "value": float(record["actual_value"]),
        "measuredUnit": clean_text(record.get("measured_unit"), 20), "recordedAt": naive_utc_ms(record["record_date"]),
        "source": clean_text(record.get("source"), 100), "notes": clean_text(record.get("notes")),
    }


def ingest(rows: list[dict[str, Any]], actor: str, now: datetime | None = None) -> dict[str, Any]:
    """
    Insert the cleaned ``rows`` (``to_row`` output) and the audit row in ONE transaction. Returns {batch, received, inserted, duplicates, payload_hash, audit_id}.
    RAISES on any database problem, and then nothing was kept.
    """
    batch = new_batch_id(now)
    digest = payload_hash([{**row, "recordedAt": row["recordedAt"].isoformat()} for row in rows])
    inserted = 0
    with db.transaction() as conn:
        cur = conn.cursor()
        for row in rows:
            cur.execute(_INSERT, (row["kind"], row["site"], row["parameter"], row["value"], row["measuredUnit"], row["recordedAt"], row["source"], row["notes"], batch,
                                  row["kind"], row["parameter"], row["site"], row["recordedAt"], row["value"]))
            inserted += 1 if db.fetch_all(cur) else 0
        details = {"batch": batch, "received": len(rows), "inserted": inserted, "duplicates": len(rows) - inserted, "payload_hash": digest, "kinds": sorted({row["kind"] for row in rows})}
        cur.execute(_AUDIT, (actor, AUDIT_ACTION, AUDIT_TARGET_TYPE, batch, db.json_param(details)))
        audit_id = db.fetch_all(cur)[0]["id"]
    return {"batch": batch, "received": len(rows), "inserted": inserted, "duplicates": len(rows) - inserted, "payload_hash": digest, "audit_id": audit_id}
