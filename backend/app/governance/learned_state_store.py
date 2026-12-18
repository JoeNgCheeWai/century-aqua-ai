"""
Reads and writes for the two tables that hold the orchestration memory controller's LEARNED STATE: ``MemoryRule`` (the distilled rules) and ``SourceReliability``
(how far each knowledge source is trusted). They replace the "rules" and "sources" sections of backend/var/orchestration_params.json, which lives on Render's
ephemeral disk and was lost on every redeploy.

Plain SQL on the same helpers as the rest of the governance layer (app/governance/db.py), like prediction_store.py. Every function is SYNCHRONOUS (the orchestration
layer calls them from worker threads) and RAISES on a database problem: the caller (the orchestration layer's PgParamStore) decides what 'unavailable' means, and falls
back to the JSON file. THIS MODULE KNOWS NOTHING OF THE BUSINESS RULES (clamping, tiers, idempotency): it only moves the entry dicts the memory controller already works with
to and from columns, so a row looks exactly like the JSON entry it replaces.

Not stored, on purpose: an entry key that has no column (the controller only ever writes the ones below) is dropped on the way in. Rows are never deleted here.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from app.governance import db

RULES_TABLE, SOURCES_TABLE = "MemoryRule", "SourceReliability"
MAX_LIST_ITEMS = 500  # a rule stands for at most this many raw episodes; a source remembers at most this many prediction ids (the controller keeps 200)

_RULE_COLUMNS = '"id","owner","role","rule","episodes","sourceVectorIds","status","createdAt","updatedAt"'
_SOURCE_COLUMNS = '"source","receptionFactor","predictionFactor","factor","claims","confirmed","rejected","resolved","missed","appliedPredictions","createdAt","updatedAt"'
_UPSERT_RULE = (f'INSERT INTO "{RULES_TABLE}" ({_RULE_COLUMNS}) VALUES (%s,%s,%s,%s,%s,CAST(%s AS text[]),%s,%s,%s) '
                'ON CONFLICT ("id") DO UPDATE SET "owner"=EXCLUDED."owner","role"=EXCLUDED."role","rule"=EXCLUDED."rule","episodes"=EXCLUDED."episodes",'
                '"sourceVectorIds"=EXCLUDED."sourceVectorIds","status"=EXCLUDED."status","updatedAt"=EXCLUDED."updatedAt"')
_UPSERT_SOURCE = (f'INSERT INTO "{SOURCES_TABLE}" ({_SOURCE_COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,CAST(%s AS text[]),%s,%s) '
                  'ON CONFLICT ("source") DO UPDATE SET "receptionFactor"=EXCLUDED."receptionFactor","predictionFactor"=EXCLUDED."predictionFactor","factor"=EXCLUDED."factor",'
                  '"claims"=EXCLUDED."claims","confirmed"=EXCLUDED."confirmed","rejected"=EXCLUDED."rejected","resolved"=EXCLUDED."resolved","missed"=EXCLUDED."missed",'
                  '"appliedPredictions"=EXCLUDED."appliedPredictions","updatedAt"=EXCLUDED."updatedAt"')


# ----------------------------------------------------------------------------------------------------------- small readers
def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value: Any, default: datetime) -> datetime:
    """A datetime or ISO text as naive UTC (how Prisma's TIMESTAMP(3) columns are written), else ``default``."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return default
    return db.naive_utc(value) if isinstance(value, datetime) else default


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _whole(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _strings(value: Any) -> list[str]:
    return [str(item) for item in list(value)[:MAX_LIST_ITEMS]] if isinstance(value, (list, tuple)) else []


def is_missing_table(exc: BaseException) -> bool:
    """Postgres 42P01 (undefined_table): the migration that adds these tables has not been applied to this database. Not the same as 'the database is down'."""
    first = exc.args[0] if exc.args else None
    return isinstance(first, dict) and first.get("C") == "42P01"


# ----------------------------------------------------------------------------------------------------------- entry <-> row
def rule_params(rule_id: str, entry: dict[str, Any], now: datetime) -> tuple:
    return (str(rule_id)[:60], str(entry.get("owner") or "")[:200], str(entry.get("role") or "")[:20], str(entry.get("rule") or ""), _whole(entry.get("episodes")),
            db.text_array_param(_strings(entry.get("source_vector_ids"))), str(entry.get("status") or "active")[:20],
            _naive(entry.get("created_at"), now), _naive(entry.get("updated_at"), now))


def source_params(label: str, entry: dict[str, Any], now: datetime) -> tuple:
    """The same reading of an entry as memory_controller.apply_component: a legacy entry (only ``factor``) counts as its RECEPTION factor."""
    legacy, reception, prediction = _number(entry.get("factor")), _number(entry.get("reception_factor")), _number(entry.get("prediction_factor"))
    if reception is None:
        reception = legacy if legacy is not None and prediction is None else 1.0
    prediction = 1.0 if prediction is None else prediction
    factor = legacy if legacy is not None else round(reception * prediction, 4)
    return (str(label)[:200], reception, prediction, factor, _whole(entry.get("claims")), _whole(entry.get("confirmed")), _whole(entry.get("rejected")),
            _whole(entry.get("resolved")), _whole(entry.get("missed")), db.text_array_param(_strings(entry.get("applied_predictions"))), now, _naive(entry.get("updated_at"), now))


def rule_entry(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "owner": row["owner"], "role": row["role"], "rule": row["rule"], "episodes": int(row["episodes"]), "source_vector_ids": list(row.get("sourceVectorIds") or []),
            "status": row["status"], "created_at": row["createdAt"].isoformat(), "updated_at": row["updatedAt"].isoformat()}


def source_entry(row: dict[str, Any]) -> dict[str, Any]:
    return {"reception_factor": float(row["receptionFactor"]), "prediction_factor": float(row["predictionFactor"]), "factor": float(row["factor"]), "claims": int(row["claims"]),
            "confirmed": int(row["confirmed"]), "rejected": int(row["rejected"]), "resolved": int(row["resolved"]), "missed": int(row["missed"]),
            "applied_predictions": list(row.get("appliedPredictions") or []), "updated_at": row["updatedAt"].isoformat()}


# ----------------------------------------------------------------------------------------------------------- the two calls the store makes
def load_all() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """({rule id: entry}, {source label: entry}) from Postgres, in ONE transaction. RAISES on a database problem (see is_missing_table)."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_RULE_COLUMNS} FROM "{RULES_TABLE}"')
        rules = {row["id"]: rule_entry(row) for row in db.fetch_all(cur)}
        cur.execute(f'SELECT {_SOURCE_COLUMNS} FROM "{SOURCES_TABLE}"')
        sources = {row["source"]: source_entry(row) for row in db.fetch_all(cur)}
    return rules, sources


def save_changes(rules: dict[str, dict[str, Any]], sources: dict[str, dict[str, Any]], now: datetime | None = None) -> int:
    """Upsert these rules and sources in ONE transaction (all of them or none). Returns how many rows were written. RAISES on a database problem. Never deletes."""
    moment = now or _utc_now()
    with db.transaction() as conn:
        cur = conn.cursor()
        for rule_id, entry in rules.items():
            cur.execute(_UPSERT_RULE, rule_params(rule_id, entry, moment))
        for label, entry in sources.items():
            cur.execute(_UPSERT_SOURCE, source_params(label, entry, moment))
    return len(rules) + len(sources)

