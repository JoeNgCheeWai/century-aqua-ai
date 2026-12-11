"""
Reads and writes for the ``Prediction`` table (see app/models/prediction.py): the orchestration layer's durable forecast tracking, replacing the
pre-Dec-11-2026 storage of predictions inside backend/var/orchestration_params.json, which did NOT survive a Render redeploy.

Plain SQL on the same helpers as the rest of the governance layer (app/governance/db.py), matching the ingestion_audit_store.py /
donation_store.py pattern: generic connection helpers stay in db.py, one table's reads and writes live in their own module. Every function here
is SYNCHRONOUS (app/orchestration/memory_controller.py, which owns every business rule -- validation, tier gating, scoring, calibration -- calls
these directly from its own synchronous methods, which already run inside a worker thread via asyncio.to_thread, exactly as it always has).

UNLIKE ingestion_audit_store.record (best-effort, never raises: losing one audit row costs nothing because the Pinecone upsert it describes has
already happened), a lost PREDICTION is exactly the bug this migration exists to fix. So every write here RAISES on a database problem, like
app/governance/donation_store.py: "any database problem RAISES ... because a lost donation must be visible." memory_controller.py converts
that into its own MemoryControlError, the one exception its callers already catch.

THIS MODULE KNOWS NOTHING OF THE BUSINESS ENTRY SHAPE (the rich dict memory_controller.py works with: claim text, tolerance, the condition, which
sources were used...). It is a thin, generic CRUD layer on the Prediction dataclass; that whole dict travels verbatim as ``context`` (a jsonb
column), and memory_controller.py's own _entry_to_row/_row_to_entry translate between the two. The typed columns (agentRole, predictionType,
metric, predictedValue, targetDate, status, actualValue, confidence) exist ONLY so a query can filter or aggregate without parsing every row's
JSON -- which is exactly what GET /api/admin/prediction-stats (app/api/admin/predictions.py) does.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from app.governance import db
from app.models.prediction import EXPIRED, OPEN, TABLE_NAME, Prediction, utc_now

logger = logging.getLogger(__name__)

_COLUMNS = ('"id","agentRole","predictionType","metric","predictedValue","unit","threshold","targetDate",'
            '"status","actualValue","resolvedAt","confidence","context","createdAt","updatedAt"')
_INSERT = (
    f'INSERT INTO "{TABLE_NAME}" ("id","agentRole","predictionType","metric","predictedValue","unit","threshold","targetDate",'
    '"status","actualValue","resolvedAt","confidence","context","createdAt","updatedAt") '
    'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CAST(%s AS jsonb),%s,%s) RETURNING "id"'
)


def _opt_naive_utc(moment: datetime | None) -> datetime | None:
    return None if moment is None else db.naive_utc(moment)


def _parse_context(value: Any) -> dict[str, Any] | None:
    """A jsonb column comes back parsed from some drivers and as text from others."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _row_to_model(row: dict[str, Any]) -> Prediction:
    return Prediction(
        id=row["id"], agent_role=row["agentRole"], prediction_type=row["predictionType"], metric=row["metric"],
        predicted_value=float(row["predictedValue"]), unit=row.get("unit"),
        threshold=float(row["threshold"]) if row.get("threshold") is not None else None,
        target_date=row["targetDate"], status=row["status"],
        actual_value=float(row["actualValue"]) if row.get("actualValue") is not None else None,
        resolved_at=row.get("resolvedAt"), confidence=float(row["confidence"]) if row.get("confidence") is not None else None,
        context=_parse_context(row.get("context")), created_at=row.get("createdAt"), updated_at=row.get("updatedAt"),
    )


def _record_sync(prediction: Prediction, now: datetime) -> str:
    row_id = prediction.id or str(uuid.uuid4())
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(_INSERT, (
            row_id, prediction.agent_role[:40], prediction.prediction_type[:40], prediction.metric[:120], prediction.predicted_value,
            prediction.unit[:20] if prediction.unit else None, prediction.threshold, db.naive_utc(prediction.target_date), prediction.status,
            prediction.actual_value, _opt_naive_utc(prediction.resolved_at), prediction.confidence,
            db.json_param(prediction.context or {}), db.naive_utc(prediction.created_at or now), db.naive_utc(prediction.updated_at or now),
        ))
        return db.fetch_all(cur)[0]["id"]


def record_prediction(prediction: Prediction) -> str:
    """Insert one Prediction row. Returns its id. RAISES on any database problem: a lost forecast must be visible, never silently swallowed."""
    return _record_sync(prediction, utc_now())


async def record_prediction_async(prediction: Prediction) -> str:
    return await db.run(record_prediction, prediction)


def _get_sync(prediction_id: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_COLUMNS} FROM "{TABLE_NAME}" WHERE "id" = %s', (prediction_id,))
        rows = db.fetch_all(cur)
        return rows[0] if rows else None


def get_prediction(prediction_id: str) -> Prediction | None:
    """One prediction by id, or None. RAISES on a database problem (the caller decides what 'unknown' should mean)."""
    row = _get_sync(prediction_id)
    return _row_to_model(row) if row is not None else None


async def get_prediction_async(prediction_id: str) -> Prediction | None:
    return await db.run(get_prediction, prediction_id)


def _open_sync(agent_role: str | None) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        if agent_role:
            cur.execute(f'SELECT {_COLUMNS} FROM "{TABLE_NAME}" WHERE "status" = %s AND "agentRole" = %s ORDER BY "targetDate"', (OPEN, agent_role))
        else:
            cur.execute(f'SELECT {_COLUMNS} FROM "{TABLE_NAME}" WHERE "status" = %s ORDER BY "targetDate"', (OPEN,))
        return db.fetch_all(cur)


def get_open_predictions(agent_role: str | None = None) -> list[Prediction]:
    """Every OPEN prediction, oldest resolution date first; ``agent_role`` narrows it to one agent (cao, coo, ...). RAISES on a database problem."""
    return [_row_to_model(row) for row in _open_sync(agent_role)]


async def get_open_predictions_async(agent_role: str | None = None) -> list[Prediction]:
    return await db.run(get_open_predictions, agent_role)


def _count_open_sync() -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) AS n FROM "{TABLE_NAME}" WHERE "status" = %s', (OPEN,))
        return int(db.fetch_all(cur)[0]["n"])


def count_open_predictions() -> int:
    """How many predictions are OPEN right now (the bound MAX_OPEN_PREDICTIONS checks against). RAISES on a database problem."""
    return _count_open_sync()


MAX_DUE_READ = 2000  # a generous safety net, not a real limit: the table is bounded in practice by MAX_OPEN_PREDICTIONS and the resolved history


def _due_sync(before: datetime, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
    marks = ",".join(["%s"] * len(statuses))
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_COLUMNS} FROM "{TABLE_NAME}" WHERE "targetDate" <= %s AND "status" IN ({marks}) ORDER BY "targetDate" LIMIT %s',
                    (db.naive_utc(before), *statuses, MAX_DUE_READ))
        return db.fetch_all(cur)


def get_predictions_due(before: datetime, statuses: tuple[str, ...]) -> list[Prediction]:
    """Every prediction in one of ``statuses`` whose targetDate is on or before ``before``, oldest first. RAISES on a database problem."""
    return [_row_to_model(row) for row in _due_sync(before, statuses)]


async def get_predictions_due_async(before: datetime, statuses: tuple[str, ...]) -> list[Prediction]:
    return await db.run(get_predictions_due, before, statuses)


def _resolve_sync(prediction_id: str, actual_value: float | None, status: str, context: dict[str, Any] | None, now: datetime) -> bool:
    with db.transaction() as conn:
        cur = conn.cursor()
        if context is None:
            cur.execute(f'UPDATE "{TABLE_NAME}" SET "actualValue"=%s,"status"=%s,"resolvedAt"=%s,"updatedAt"=%s WHERE "id"=%s AND "status"=%s RETURNING "id"',
                        (actual_value, status, db.naive_utc(now), db.naive_utc(now), prediction_id, OPEN))
        else:
            cur.execute(f'UPDATE "{TABLE_NAME}" SET "actualValue"=%s,"status"=%s,"resolvedAt"=%s,"context"=CAST(%s AS jsonb),"updatedAt"=%s '
                        f'WHERE "id"=%s AND "status"=%s RETURNING "id"',
                        (actual_value, status, db.naive_utc(now), db.json_param(context), db.naive_utc(now), prediction_id, OPEN))
        return bool(db.fetch_all(cur))


def resolve_prediction(prediction_id: str, actual_value: float | None, status: str, context: dict[str, Any] | None = None, now: datetime | None = None) -> bool:
    """
    Mark an OPEN prediction resolved: its measured ``actual_value`` (None for a non-numeric outcome; see ``context``), the final ``status``
    (resolved_correct / resolved_incorrect / expired) and, when given, a full replacement of ``context`` (the business layer's entry, re-saved with
    its new accuracy, actual and resolved_at). Only a row that is still OPEN is changed (WHERE status='open'): True when one was. RAISES on a
    database problem.
    """
    return _resolve_sync(prediction_id, actual_value, status, context, now or utc_now())


async def resolve_prediction_async(prediction_id: str, actual_value: float | None, status: str, context: dict[str, Any] | None = None) -> bool:
    return await db.run(resolve_prediction, prediction_id, actual_value, status, context)


def _update_context_sync(prediction_id: str, context: dict[str, Any], confidence: float | None, now: datetime) -> bool:
    with db.transaction() as conn:
        cur = conn.cursor()
        if confidence is None:
            cur.execute(f'UPDATE "{TABLE_NAME}" SET "context"=CAST(%s AS jsonb),"updatedAt"=%s WHERE "id"=%s RETURNING "id"',
                        (db.json_param(context), db.naive_utc(now), prediction_id))
        else:
            cur.execute(f'UPDATE "{TABLE_NAME}" SET "context"=CAST(%s AS jsonb),"confidence"=%s,"updatedAt"=%s WHERE "id"=%s RETURNING "id"',
                        (db.json_param(context), confidence, db.naive_utc(now), prediction_id))
        return bool(db.fetch_all(cur))


def update_context(prediction_id: str, context: dict[str, Any], confidence: float | None = None) -> bool:
    """Replace ``context`` (and, when given, the ``confidence`` column) on a row, WITHOUT touching its status. True when a row was found. RAISES on a database problem."""
    return _update_context_sync(prediction_id, context, confidence, utc_now())


async def update_context_async(prediction_id: str, context: dict[str, Any], confidence: float | None = None) -> bool:
    return await db.run(update_context, prediction_id, context, confidence)


def _expire_sync(prediction_id: str, context: dict[str, Any], now: datetime) -> bool:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'UPDATE "{TABLE_NAME}" SET "status"=%s,"context"=CAST(%s AS jsonb),"updatedAt"=%s WHERE "id"=%s AND "status"=%s RETURNING "id"',
                    (EXPIRED, db.json_param(context), db.naive_utc(now), prediction_id, OPEN))
        return bool(db.fetch_all(cur))


def expire_prediction(prediction_id: str, context: dict[str, Any]) -> bool:
    """Mark an OPEN prediction expired (no outcome arrived in time): never moves a source's weight. True when a row was found. RAISES on a database problem."""
    return _expire_sync(prediction_id, context, utc_now())


def _stats_sync() -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT "status" AS status, COUNT(*) AS n FROM "{TABLE_NAME}" GROUP BY "status"')
        by_status = {row["status"]: int(row["n"]) for row in db.fetch_all(cur)}
        cur.execute(f'SELECT "agentRole" AS agent_role, COUNT(*) AS n FROM "{TABLE_NAME}" GROUP BY "agentRole" ORDER BY n DESC')
        by_agent = {row["agent_role"]: int(row["n"]) for row in db.fetch_all(cur)}
        return {"by_status": by_status, "by_agent": by_agent}


def get_prediction_stats() -> dict[str, Any]:
    """
    {total, open, resolved_correct, resolved_incorrect, expired, accuracy_rate, by_agent} for GET /api/admin/prediction-stats. ``accuracy_rate`` is
    resolved_correct / (resolved_correct + resolved_incorrect), or None with nothing resolved yet (never a divide-by-zero guess). RAISES on a
    database problem, like every other Mission Control read.
    """
    raw = _stats_sync()
    by_status, by_agent = raw["by_status"], raw["by_agent"]
    correct, incorrect = by_status.get("resolved_correct", 0), by_status.get("resolved_incorrect", 0)
    resolved = correct + incorrect
    return {
        "total": sum(by_status.values()),
        "open": by_status.get(OPEN, 0),
        "resolved_correct": correct,
        "resolved_incorrect": incorrect,
        "expired": by_status.get(EXPIRED, 0),
        "accuracy_rate": round(correct / resolved, 4) if resolved else None,
        "by_agent": by_agent,
    }


async def get_prediction_stats_async() -> dict[str, Any]:
    return await db.run(get_prediction_stats)
