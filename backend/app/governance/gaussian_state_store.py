"""
Reads and writes for the two tables that hold the GAUSSIAN OPTIMIZER's learned state: ``GaussianState`` (one row per tier and query type: the newest observations, and the RAG and memory
configuration the daily job adopted) and ``GaussianHarvestState`` (the harvest watermark: the newest AgentAuditLog row time already turned into observations). They replace
backend/var/gaussian_optimizer.json and the ``rag_config`` / ``memory_config`` sections of backend/var/orchestration_params.json, which live on Render's ephemeral disk and were lost on every redeploy.

ONLY USED WHILE ENABLE_GAUSSIAN_RAG_OPTIMIZATION IS ON (the callers check; this module does not read the flag). Off, nothing here is ever called and the JSON files are all there is.

TWO LAYERS, as in learned_state_store.py plus the orchestration layer's PgParamStore:
  * module functions (load_all, save_observations, save_configs): plain SQL on app/governance/db.py, SYNCHRONOUS, and they RAISE on a database problem;
  * GaussianStateStore: the safe wrapper the optimizer and the engine use. It NEVER RAISES. It caches reads for CACHE_SECONDS, and after a database failure it does not ask again for
    FAILURE_COOLDOWN_SECONDS (a down database must not add its connect timeout to every call), answering None / False so the caller falls back to its JSON file.

WHAT IS STORED, AND WHAT IS NOT. Numbers, short status words and ISO timestamps only. Every observation and every configuration entry goes through an ALLOW-LIST (clean_observation, clean_entry)
both on the way in and on the way out: a key that is not listed, a string that is not a short label and any nested free text are dropped. No query, answer or document excerpt can reach these
tables, because nothing in the optimizer's data model holds one and this module would refuse it anyway. Rows are never deleted here.

THE WATERMARK IS WRITTEN IN THE SAME TRANSACTION as the observations it covers (save_observations), so it can never run ahead of them: if the write fails, neither is stored and the next
cycle reads the same audit rows again.

LIMITS. Postgres is the authority whenever it answers; a write it refuses goes to the optimizer's JSON file instead, and such file-only changes are invisible once Postgres is back. The lock
and the cache are per process (Render runs one instance). Turning the flag on does not import an existing JSON file: the first read of an empty table means 'nothing learned yet'.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from app.governance import db

logger = logging.getLogger(__name__)

STATE_TABLE, HARVEST_TABLE = "GaussianState", "GaussianHarvestState"
HARVEST_KEY = "audit_log"
MIGRATION_NAME = "add_gaussian_rag_state"
# The optimizer's own parameter names (orchestration/gaussian_optimizer.SPACE; a test pins that they agree). Written out here because the governance layer imports nothing from orchestration.
PARAM_NAMES = ("top_k", "chunk_size", "similarity_threshold", "salience_threshold", "decay_rate")
PREDICTED_KEYS = ("relevance_gain", "cost_change_pct", "utility_gain")
MAX_OBSERVATIONS = 200  # the optimizer keeps 60; this is only a bound on what one row may hold
MAX_KEY_CHARS = 40

_STATE_COLUMNS = '"tier","queryType","observations","ragConfig","memoryConfig"'
_UPSERT_OBSERVATIONS = (f'INSERT INTO "{STATE_TABLE}" ("id","tier","queryType","observations","createdAt","updatedAt") VALUES (%s,%s,%s,CAST(%s AS jsonb),%s,%s) '
                        'ON CONFLICT ("tier","queryType") DO UPDATE SET "observations"=EXCLUDED."observations","updatedAt"=EXCLUDED."updatedAt"')
_UPSERT_CONFIGS = (f'INSERT INTO "{STATE_TABLE}" ("id","tier","queryType","ragConfig","memoryConfig","createdAt","updatedAt") VALUES (%s,%s,%s,CAST(%s AS jsonb),CAST(%s AS jsonb),%s,%s) '
                   'ON CONFLICT ("tier","queryType") DO UPDATE SET "ragConfig"=COALESCE(EXCLUDED."ragConfig","' + STATE_TABLE + '"."ragConfig"),'
                   '"memoryConfig"=COALESCE(EXCLUDED."memoryConfig","' + STATE_TABLE + '"."memoryConfig"),"updatedAt"=EXCLUDED."updatedAt"')
_UPSERT_HARVEST = (f'INSERT INTO "{HARVEST_TABLE}" ("key","harvestedUntil","updatedAt") VALUES (%s,%s,%s) '
                   'ON CONFLICT ("key") DO UPDATE SET "harvestedUntil"=EXCLUDED."harvestedUntil","updatedAt"=EXCLUDED."updatedAt"')


# ----------------------------------------------------------------------------------------------------------- the allow-list (pure)
def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _scalar(value: Any) -> int | float | None:
    """A finite number (an int stays an int), else None. A bool is not a number here."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return float(value) if isinstance(value, float) and math.isfinite(value) else None


def _label(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def clean_params(value: Any) -> dict[str, int | float]:
    """Only the five parameter names, only numbers."""
    source = value if isinstance(value, dict) else {}
    return {name: number for name in PARAM_NAMES if (number := _scalar(source.get(name))) is not None}


def clean_observation(row: Any) -> dict[str, Any] | None:
    """{params, relevance, cost, at} from a stored or new observation, or None when it is not one (no usable relevance or cost). Nothing else survives."""
    if not isinstance(row, dict):
        return None
    relevance, cost = _scalar(row.get("relevance")), _scalar(row.get("cost"))
    if relevance is None or cost is None:
        return None
    out: dict[str, Any] = {"params": clean_params(row.get("params")), "relevance": relevance, "cost": cost}
    stamp = _label(row.get("at"), 40)
    if stamp is not None:
        out["at"] = stamp
    return out


def clean_observations(rows: Any) -> list[dict[str, Any]]:
    cleaned = [found for row in (rows if isinstance(rows, list) else []) if (found := clean_observation(row)) is not None]
    return cleaned[-MAX_OBSERVATIONS:]


def clean_entry(entry: Any) -> dict[str, Any] | None:
    """One tuned configuration entry as the daily job writes it ({status, adopted_at, renewed_at, confidence, predicted, observations, params, previous}), reduced to those keys and to numbers and
    short labels. None when it is not a dict."""
    if not isinstance(entry, dict):
        return None
    out: dict[str, Any] = {}
    for key, limit in (("status", 20), ("adopted_at", 40), ("renewed_at", 40)):
        if (text := _label(entry.get(key), limit)) is not None:
            out[key] = text
    for key in ("confidence", "observations"):
        if (number := _scalar(entry.get(key))) is not None:
            out[key] = number
    predicted = entry.get("predicted")
    if isinstance(predicted, dict):
        out["predicted"] = {k: number for k in PREDICTED_KEYS if (number := _scalar(predicted.get(k))) is not None}
    for key in ("params", "previous"):
        if isinstance(entry.get(key), dict):
            out[key] = clean_params(entry[key])
    return out


def is_missing_table(exc: BaseException) -> bool:
    """Postgres 42P01 (undefined_table): the add_gaussian_rag_state migration has not been applied to this database. Not the same as 'the database is down'."""
    first = exc.args[0] if exc.args else None
    return isinstance(first, dict) and first.get("C") == "42P01"


def split_key(key: Any) -> tuple[str, str] | None:
    """The optimizer's "tier|query_type" key as (tier, query type), or None for anything else."""
    if not isinstance(key, str) or key.count("|") != 1:
        return None
    tier, query_type = key.split("|")
    return (tier, query_type) if tier.strip() and query_type.strip() and len(tier) <= MAX_KEY_CHARS and len(query_type) <= MAX_KEY_CHARS else None


def _json(value: Any) -> Any:
    """What a jsonb column returns: pg8000 gives Python objects, but accept text too."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


# ----------------------------------------------------------------------------------------------------------- the module functions (raise)
def load_all() -> tuple[dict[str, list[dict[str, Any]]], str | None, dict[str, Any], dict[str, Any]]:
    """(observations {"tier|query_type": [...]}, harvested_until, rag_config {tier: {query type: entry}}, memory_config) from Postgres, in ONE transaction. RAISES on a database problem."""
    observations: dict[str, list[dict[str, Any]]] = {}
    rag: dict[str, Any] = {}
    memory: dict[str, Any] = {}
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_STATE_COLUMNS} FROM "{STATE_TABLE}"')
        for row in db.fetch_all(cur):
            tier, query_type = str(row["tier"]), str(row["queryType"])
            rows = clean_observations(_json(row.get("observations")))
            if rows:
                observations[f"{tier}|{query_type}"] = rows
            for target, column in ((rag, "ragConfig"), (memory, "memoryConfig")):
                entry = clean_entry(_json(row.get(column)))
                if entry is not None:
                    target.setdefault(tier, {})[query_type] = entry
        cur.execute(f'SELECT "harvestedUntil" FROM "{HARVEST_TABLE}" WHERE "key" = %s', (HARVEST_KEY,))
        marker = db.fetch_all(cur)
    harvested = marker[0].get("harvestedUntil") if marker else None
    return observations, harvested if isinstance(harvested, str) and harvested else None, rag, memory


def save_observations(observations: dict[str, list[dict[str, Any]]], harvested_until: str | None = None, now: datetime | None = None) -> int:
    """Upsert these keys' observations and, when ``harvested_until`` is given, the watermark, in ONE transaction (all or nothing). Returns how many rows were written. RAISES on a database problem."""
    moment, written = now or _utc_now(), 0
    with db.transaction() as conn:
        cur = conn.cursor()
        for key, rows in observations.items():
            pair = split_key(key)
            if pair is None:
                continue
            cur.execute(_UPSERT_OBSERVATIONS, (str(uuid.uuid4()), pair[0], pair[1], db.json_param(clean_observations(rows)), moment, moment))
            written += 1
        if harvested_until:
            cur.execute(_UPSERT_HARVEST, (HARVEST_KEY, str(harvested_until)[:40], moment))
            written += 1
    return written


def save_configs(rag: dict[str, Any], memory: dict[str, Any], keys: list[tuple[str, str]], now: datetime | None = None) -> int:
    """Upsert the RAG and memory configuration entries of these (tier, query type) pairs in ONE transaction. A pair whose entry is missing keeps what the row has. Returns the rows written. RAISES on a database problem."""
    moment, written = now or _utc_now(), 0
    with db.transaction() as conn:
        cur = conn.cursor()
        for tier, query_type in keys:
            if not isinstance(tier, str) or not isinstance(query_type, str):
                continue
            rag_entry = clean_entry(((rag or {}).get(tier) or {}).get(query_type))
            memory_entry = clean_entry(((memory or {}).get(tier) or {}).get(query_type))
            if rag_entry is None and memory_entry is None:
                continue
            cur.execute(_UPSERT_CONFIGS, (str(uuid.uuid4()), tier[:MAX_KEY_CHARS], query_type[:MAX_KEY_CHARS], None if rag_entry is None else db.json_param(rag_entry),
                                          None if memory_entry is None else db.json_param(memory_entry), moment, moment))
            written += 1
    return written


# ----------------------------------------------------------------------------------------------------------- the safe wrapper (never raises)
class GaussianStateStore:
    """
    The optimizer's and the engine's way to Postgres. Every method answers None / False instead of raising, so the caller uses its JSON file. ``state`` is a module with load_all,
    save_observations, save_configs and is_missing_table (the default is this module; tests hand in an in-memory stand-in).
    """

    CACHE_SECONDS = 15.0
    FAILURE_COOLDOWN_SECONDS = 60.0

    def __init__(self, state: Any = None) -> None:
        self._state = state
        self._lock = threading.RLock()
        self._cache: tuple[float, tuple[Any, ...]] | None = None
        self._skip_until = 0.0

    @property
    def state(self) -> Any:
        return self._state or sys.modules[__name__]

    def reset(self) -> None:
        """Forget the cache and the failure cooldown (tests, and a deploy that has just applied the migration)."""
        with self._lock:
            self._cache, self._skip_until = None, 0.0

    def _usable(self) -> bool:
        return (self._state is not None or db.is_configured()) and time.monotonic() >= self._skip_until

    def _failed(self, exc: BaseException, what: str) -> None:
        self._skip_until, self._cache = time.monotonic() + self.FAILURE_COOLDOWN_SECONDS, None
        if self.state.is_missing_table(exc):
            logger.warning("gaussian_state_store: the GaussianState/GaussianHarvestState tables do not exist on this database (apply the %s migration); the Gaussian state stays in the JSON files", MIGRATION_NAME)
        else:
            logger.error("gaussian_state_store: the Gaussian state could not be %s in Postgres (%s); using the JSON files for %.0f s", what, type(exc).__name__, self.FAILURE_COOLDOWN_SECONDS)

    def _snapshot(self) -> tuple[Any, ...] | None:
        """(observations, harvested_until, rag_config, memory_config) from the cache or Postgres, as private copies, or None when Postgres cannot be used."""
        if not self._usable():
            return None
        cached = self._cache
        if cached is None or time.monotonic() - cached[0] >= self.CACHE_SECONDS:
            try:
                loaded = self.state.load_all()
            except Exception as exc:
                self._failed(exc, "read")
                return None
            cached = self._cache = (time.monotonic(), loaded)
        return copy.deepcopy(cached[1])

    def load(self) -> dict[str, Any] | None:
        """{observations, harvested_until} or None (Postgres unusable: the optimizer reads its file)."""
        with self._lock:
            snapshot = self._snapshot()
        return None if snapshot is None else {"observations": snapshot[0], "harvested_until": snapshot[1]}

    def load_configs(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(rag_config, memory_config), each tier -> query type -> entry, or None (Postgres unusable: the engine reads its params file)."""
        with self._lock:
            snapshot = self._snapshot()
        return None if snapshot is None else (snapshot[2], snapshot[3])

    def _write(self, action: Any) -> bool:
        with self._lock:
            if not self._usable():
                return False
            try:
                action()
            except Exception as exc:
                self._failed(exc, "written")
                return False
            self._cache = None  # the next read comes from Postgres
            return True

    def save_observations(self, observations: dict[str, list[dict[str, Any]]], harvested_until: str | None = None) -> bool:
        """True when Postgres stored them (and the watermark, in the same transaction); False when it could not, with nothing stored."""
        return self._write(lambda: self.state.save_observations(observations, harvested_until))

    def save_configs(self, rag: dict[str, Any], memory: dict[str, Any], keys: list[tuple[str, str]]) -> bool:
        """True when Postgres stored these configuration entries; False when it could not, with nothing stored."""
        return self._write(lambda: self.state.save_configs(rag, memory, keys))


_store: GaussianStateStore | None = None
_singleton_lock = threading.Lock()


def get_store() -> GaussianStateStore:
    """The process-wide store (created on first use), so the optimizer and the engine share one cache and one failure cooldown."""
    global _store
    with _singleton_lock:
        if _store is None:
            _store = GaussianStateStore()
        return _store


def reset_store() -> GaussianStateStore:
    """A fresh store replaces the current one (tests)."""
    global _store
    with _singleton_lock:
        _store = GaussianStateStore()
        return _store
