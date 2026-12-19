"""
POST /api/cso/upload_outcome: the CEO feeds GROUND-TRUTH farm outcomes to the system, so the 24 h learning job can settle open predictions and move the source weights.

    header    X-Internal-CEO-Key: <INTERNAL_CEO_KEY>          (required)
              X-Admin-Id: <who is uploading>                  (optional; recorded as the audit actor, "ceo" when absent; a malformed one is a 400)
    body      a JSON ARRAY of 1 to 200 records:
              {"farm_id": str (the pond or site, 1-80), "record_date": ISO date or date-time (UTC when no zone is given), "kind": one of
               water_quality | feeding | mortality | sampling | inventory | cost, "metric_name": str ("Dissolved oxygen" -> dissolved_oxygen),
               "actual_value": a number, "measured_unit": str | null, "source": str | null, "notes": str | null, "predicted_value": number | null (accepted, NOT stored)}
    200       {"batch", "received", "inserted", "duplicates", "payload_hash", "audit_id", "note"}
    401/503   a missing or wrong key / INTERNAL_CEO_KEY not set on the server (fails closed)
    413       the body is over 256 KB
422       the body is not valid JSON, or not an array of 1 to 200 records, or a record has a missing or unknown field, a kind that is not listed, a value that is not a finite number
          (NaN and Infinity included), a date that is not text, not real or more than a day ahead. The answer lists WHERE and WHY, never the value that was sent.
    503       the database is not configured or could not be written: NOTHING was kept (no audit row, no data), and the answer never carries the database's error text

WHAT IT DOES. It writes the records to the existing ``FarmRecord`` table (governance/farm_outcome_store.py) together with ONE AdminAuditLog row, action ``cso_upload_outcome``, in a single
transaction. The audit row holds the counts, the batch id and a SHA-256 of the cleaned records, never a value, a note or a farm name. Nothing is settled here: the next 24 h learning job
(optimization_engine._learn_memory) finds the record, scores the prediction and moves the source's weight. That job runs only when ORCHESTRATION_OPTIMIZER and ORCHESTRATION_MEMORY are both
``on`` (the code defaults) and ORCHESTRATION_OPTIMIZER_SCHEDULE is true (render.yaml). See SYSTEM_MANUAL 6.5.

AUTHENTICATION. The CEO's own key (app/api/security.require_ceo_key), checked as a dependency BEFORE the body is even read: a caller without the key learns nothing about the schema, and a body
that is not JSON at all is a 401 too (unlike POST /api/cso/upload, whose body FastAPI parses first). No other key opens this. The CSO's kill switch does not apply: this route calls neither
the CSO nor any model.

WHY THE BODY IS PARSED HERE and not by FastAPI: a JSON NaN or Infinity makes FastAPI's own 422 answer fail to serialise (a 500), and its answer repeats the value that was sent. Here the
answer is built from the error's place and reason only.

The router's prefix is /api/cso, like cso_upload.py. No text of a record is ever logged.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from app.api.security import require_actor, require_ceo_key
from app.governance import db, farm_outcome_store as store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/cso", tags=["outcomes"])

DEFAULT_ACTOR = "ceo"
MAX_BODY_BYTES = 256 * 1024  # 200 records of the longest allowed fields are about 100 KB
NOTE = "Stored. Open predictions that match are settled by the next 24 h learning job, not now."


def require_ceo_outcome_key(x_internal_ceo_key: str | None = Header(default=None)) -> None:
    """The CEO's gate as a dependency (401 for a missing or wrong key, 503 when INTERNAL_CEO_KEY is not set). Runs before the body is validated."""
    require_ceo_key(x_internal_ceo_key)


class OutcomeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt field is an error, never a silently dropped one

    farm_id: str = Field(..., min_length=1, max_length=80)
    record_date: datetime
    kind: str
    metric_name: str = Field(..., min_length=2, max_length=80)
    actual_value: float = Field(..., strict=True, allow_inf_nan=False)
    measured_unit: str | None = Field(default=None, max_length=20)
    source: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=store.MAX_TEXT)
    predicted_value: float | None = Field(default=None, strict=True, allow_inf_nan=False)  # in the brief's schema; the forecast already lives in the Prediction table, so it is not stored

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        found = value.strip().lower()
        if found not in store.KINDS:
            raise ValueError("kind must be one of: " + ", ".join(store.KINDS))
        return found

    @field_validator("farm_id")
    @classmethod
    def _farm(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("farm_id must not be blank")
        return value

    @field_validator("metric_name")
    @classmethod
    def _metric(cls, value: str) -> str:
        if not store.slug(value):
            raise ValueError("metric_name must contain a word that starts with a letter")
        return value

    @field_validator("actual_value", "predicted_value")
    @classmethod
    def _number(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or abs(value) > store.MAX_ABS_VALUE):
            raise ValueError("the number is outside any realistic range")
        return value

    @field_validator("record_date", mode="before")
    @classmethod
    def _date_is_text(cls, value: Any) -> str:
        if not isinstance(value, str):  # pydantic would read a bare number as a Unix timestamp (5 -> 1970): an outcome date is always written out
            raise ValueError("record_date must be an ISO date or date-time written as text")
        return value

    @field_validator("record_date")
    @classmethod
    def _date(cls, value: datetime) -> datetime:
        moment = value if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)
        if moment > datetime.now(timezone.utc).replace(tzinfo=None) + store.MAX_FUTURE:
            raise ValueError("record_date is in the future: an outcome is something that already happened")
        return value


class OutcomeResponse(BaseModel):
    batch: str
    received: int
    inserted: int
    duplicates: int
    payload_hash: str
    audit_id: int
    note: str


RECORDS = TypeAdapter(Annotated[list[OutcomeRecord], Field(min_length=1, max_length=store.MAX_RECORDS)])
REQUEST_BODY_SCHEMA = {"type": "array", "minItems": 1, "maxItems": store.MAX_RECORDS, "items": OutcomeRecord.model_json_schema()}
BODY_TOO_BIG = f"The body is over {MAX_BODY_BYTES // 1024} KB. Send at most {store.MAX_RECORDS} records."


def parse_records(raw: bytes) -> tuple[list[OutcomeRecord] | None, list[dict[str, Any]] | None]:
    """(the records, None) or (None, the problems). A problem is its place, rule and message, never the value that was sent."""
    try:
        return RECORDS.validate_json(raw), None
    except ValidationError as exc:
        return None, [{"loc": list(e["loc"]), "type": e["type"], "msg": e["msg"]} for e in exc.errors(include_url=False, include_context=False, include_input=False)]


@router.post("/upload_outcome", response_model=OutcomeResponse, openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": REQUEST_BODY_SCHEMA}}}})
async def upload_outcome(request: Request, _: None = Depends(require_ceo_outcome_key), x_admin_id: str | None = Header(default=None)):
    """The CEO uploads measured outcomes. Requires INTERNAL_CEO_KEY. One transaction writes the records and the audit row."""
    actor = require_actor(x_admin_id, "X-Admin-Id", required=False)  # a malformed header is a 400; none is the default actor
    actor = DEFAULT_ACTOR if actor == "unknown" else actor
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail=BODY_TOO_BIG)
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail=BODY_TOO_BIG)
    records, problems = parse_records(raw)
    if problems is not None:
        return JSONResponse(status_code=422, content={"detail": problems})
    if not db.is_configured():
        raise HTTPException(status_code=503, detail="Outcomes unavailable: the governance database is not configured. Nothing was stored.")
    rows: list[dict[str, Any]] = [store.to_row(record.model_dump()) for record in records]
    try:
        result = await db.run(store.ingest, rows, actor)
    except Exception as exc:  # never the error text: it could carry a connection string
        logger.error("outcome upload: nothing was stored, the database failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Outcomes unavailable: the database could not be written. Nothing was stored (no records, no audit row).") from exc
    logger.warning("outcome upload: %d received, %d inserted, %d duplicates, batch %s", result["received"], result["inserted"], result["duplicates"], result["batch"])
    return OutcomeResponse(**result, note=NOTE)
