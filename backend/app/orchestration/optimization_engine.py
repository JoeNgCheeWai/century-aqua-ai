"""
THE OPTIMIZATION ENGINE (Phase 4 of the AI Orchestration Layer): the Chief of Staff learns from its own telemetry and TIGHTENS its limits where the evidence is strong.

    engine = get_engine()
    engine.analyze_efficiency("routine_code")             tokens, duration, rounds and rejection rate for one query type (from AgentAuditLog.executionMeta)
    engine.recommend_constraints("routine_code")          a lower max_tool_rounds (or a cheaper model) when the data support it, else None
    engine.calibrate_epistemic_weights("<source label>")  a reliability factor for a cited source, from how its answers were received
    engine.learn()                                        one learning cycle over everything (what the 24-hour job runs)

WHAT IT READS. AgentAuditLog.executionMeta. A row is attributed to a query type ONLY through the Chief of Staff's own record (executionMeta.chief_of_staff.plan.query_type, which the
CTO pilot writes); a row with no such record is not guessed at. Rounds, cap hits and duration come from the CTO's telemetry (tool_rounds, max_tool_rounds, hit_round_cap,
duration_seconds); tokens exist only on the executor's rows, which carry no query type, so ``tokens.samples`` is usually 0 and says so. Rejections are the humanAction column
(Rejected over Approved + Modified + Rejected; Pending is not a verdict).

SAFETY FIRST. Everything here can only make a plan CHEAPER or TIGHTER:
  * a cap is lowered by at most MAX_STEP_DOWN per cycle, never below the highest round count ever observed plus ROUNDS_HEADROOM, and never raised;
  * a model is switched only DOWN (sonnet to haiku), only from measured runs on the cheaper model, and a "strategic" request is never downgraded;
  * nothing is recommended unless there are MIN_SAMPLES runs (the 95% upper bound on the chance a run needs more rounds than the new cap is then at most MAX_TAIL_RISK), the success
    rate is at least MIN_SUCCESS_RATE, no run hit the cap, and reviewers have not rejected more than MAX_REJECTION_RATE of the answers they judged;
  * a learned value is checked against the runs made AFTER it was adopted; if quality drops (cap hits, success, rejections) it is REVERTED and the revert is logged;
  * a learned value expires after PARAMS_MAX_AGE_DAYS unless the job renews it, so a stopped job cannot leave stale limits in force;
  * ``tighten`` re-checks at the moment of use that a recommendation really is tighter than the plan's current limit.
The 95% bound uses the rule of three (zero exceedances in n runs: 1 - 0.05^(1/n)); it is a screen, not a proof, and the runs are not independent samples of the future.

TRANSPARENCY. Every decision (applied, shadow, withheld, learned, reverted, source calibrated) is logged and, when a database is configured, written to AdminAuditLog as action
``orchestration_optimization`` with the numbers behind it (never a query or an answer).

PERSISTENCE. Learned parameters live in one JSON file (ORCHESTRATION_PARAMS_PATH, default backend/var/orchestration_params.json), written atomically. LIMIT: on a host with an
ephemeral disk (Render's free plan) the file survives a restart but not a redeploy; the engine then simply starts with nothing learned, which is the safe state.
With ENABLE_GAUSSIAN_RAG_OPTIMIZATION on (default OFF, and only while ORCHESTRATION_OPTIMIZER is not off) the Gaussian Optimizer's state moves to Postgres (GaussianState and
GaussianHarvestState, governance/gaussian_state_store.py) with these files as the fallback, and the platform's own ``internal`` tier is tuned too (effective_optimized_tiers). Off, none of that exists.

CONFIG. ORCHESTRATION_OPTIMIZER = off | shadow | on (default on; anything unrecognised is OFF). shadow computes and logs but applies nothing. The 24-hour job starts only when
ORCHESTRATION_OPTIMIZER_SCHEDULE is on. Only the ENTERPRISE and CONSULTATION tiers are optimized.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from app.governance import db
from app.governance import gaussian_state_store as gss
from app.governance import learned_state_store as default_state
from app.orchestration import gaussian_optimizer as gauss
from app.orchestration import memory_controller as mc
from app.shared.utils import naive_utc

logger = logging.getLogger(__name__)

QUERY_TYPES = ("factual", "analytical", "strategic", "routine_code", "chitchat", "scientific")  # the Chief of Staff's labels (a test pins that these are the same)
OPTIMIZATION_TIERS = frozenset({"enterprise", "consultation"})  # the only tiers whose plans are optimized
NEVER_DOWNGRADE_TYPES = frozenset({"strategic"})  # high-stakes: these crude signals cannot show a cheaper model is good enough
MODEL_ORDER = {"haiku": 0, "sonnet": 1, "opus": 2}

MODE_ENV, MODES, DEFAULT_MODE = "ORCHESTRATION_OPTIMIZER", ("off", "shadow", "on"), "on"
PARAMS_PATH_ENV = "ORCHESTRATION_PARAMS_PATH"
SCHEDULE_ENV = "ORCHESTRATION_OPTIMIZER_SCHEDULE"

# The evidence thresholds. Every one only makes the engine MORE reluctant when raised.
MIN_SAMPLES = 30
MAX_TAIL_RISK = 0.10
MIN_SUCCESS_RATE = 0.95
MAX_REJECTION_RATE = 0.15
MIN_REVIEWED = 5  # reviewed answers needed before the rejection rate counts as evidence
MIN_REVIEWED_FOR_MODEL = 10  # a model switch needs more human judgement than a cap change
MODEL_SUCCESS_MARGIN = 0.02
MODEL_REJECTION_MARGIN = 0.02
ROUNDS_HEADROOM = 1
MAX_STEP_DOWN = 1
MIN_ROUNDS_CAP = 1
MAX_STORED_ROUNDS = 12
ANALYSIS_WINDOW_DAYS = 30
MAX_ROWS = 5000
PARAMS_MAX_AGE_DAYS = 7
REGRESSION_MIN_RUNS = 20
REGRESSION_REJECTION_MARGIN = 0.10
REGRESSION_HIT_CAP_LIMIT = 0.05
REGRESSION_SUCCESS_MARGIN = 0.05
CONFIDENCE_HALF_SAMPLES = 30  # the sample factor n / (n + 30): 30 runs give 0.5, 100 give 0.77
UNREVIEWED_DISCOUNT = 0.8  # quality factor when too few answers were reviewed to judge
LEARN_INTERVAL_SECONDS = 24 * 3600
FIRST_RUN_DELAY_SECONDS = 60
MIN_CLAIMS_FOR_SOURCE = 10
SOURCE_FACTOR_MIN, SOURCE_FACTOR_MAX = 0.7, 1.0  # never above 1.0: a source is never trusted MORE than its curated base reliability
MAX_SOURCE_STEP = 0.05  # a source's factor moves at most this far per cycle
MAX_SOURCES_PER_CYCLE = 50
AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "chief_of_staff", "orchestration_optimization", "OrchestrationParam"
HUMAN_ACTIONS = ("Approved", "Modified", "Rejected", "Pending")


# ----------------------------------------------------------------------------------------------------------- reading a row
def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _whole(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _now(now: Any = None) -> datetime:
    return naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)


def meta_of(row: Any) -> dict[str, Any]:
    """The executionMeta dict of an audit row (the driver may hand back JSON text). {} for anything else."""
    meta = row.get("executionMeta") if isinstance(row, dict) else None
    if isinstance(meta, (str, bytes)):
        try:
            meta = json.loads(meta)
        except ValueError:
            return {}
    return meta if isinstance(meta, dict) else {}


def query_type_of(meta: dict[str, Any]) -> str | None:
    """The Chief of Staff's own label for the run, or None. Never inferred from anything else."""
    cos = meta.get("chief_of_staff")
    plan = cos.get("plan") if isinstance(cos, dict) else None
    label = plan.get("query_type") if isinstance(plan, dict) else None
    return label if label in QUERY_TYPES else None


def model_tier_of(meta: dict[str, Any]) -> str | None:
    """haiku, sonnet or opus from the model id the run used (the executor's ``model``, or the CTO pilot's applied model); None when unknown."""
    cos = meta.get("chief_of_staff")
    applied = cos.get("applied") if isinstance(cos, dict) else None
    model = meta.get("model") or (applied.get("model") if isinstance(applied, dict) else None)
    text = str(model or "").lower()
    return next((tier for tier in MODEL_ORDER if tier in text), None)


def view_of(row: Any) -> dict[str, Any] | None:
    """One audit row as the facts this module uses, or None for a row that is not an audit row. Never raises."""
    if not isinstance(row, dict):
        return None
    meta = meta_of(row)
    rounds, cap = _whole(meta.get("tool_rounds")), _whole(meta.get("max_tool_rounds"))
    hit_cap, stop, status = bool(meta.get("hit_round_cap")), meta.get("stop_reason"), meta.get("status")
    action = row.get("humanAction")
    return {
        "agent": row.get("agentId"), "qt": query_type_of(meta), "tier": model_tier_of(meta), "rounds": rounds, "cap": cap, "hit_cap": hit_cap,
        "duration": _number(meta.get("duration_seconds")), "in_tokens": _whole(meta.get("input_tokens")), "out_tokens": _whole(meta.get("output_tokens")),
        "ok": status in (None, "success") and not hit_cap and stop != "max_tokens", "action": action if action in HUMAN_ACTIONS else None,
        "when": naive_utc(row.get("timestamp")),
    }


# ----------------------------------------------------------------------------------------------------------- small statistics
def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile (no interpolation: the number returned is one that was observed)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(q * len(ordered))) - 1]


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def tail_risk_upper_bound(n: int) -> float | None:
    """The 95% upper bound on the chance that a run exceeds everything seen in n runs with no exceedance (the rule of three): 1 - 0.05 ** (1 / n)."""
    return round(1 - 0.05 ** (1 / n), 4) if n > 0 else None



# ----------------------------------------------------------------------------------------------------------- mode and persistence
def mode() -> str:
    """off | shadow | on. Read on every call (a change takes effect at once). An unrecognised value is OFF, never ON: a typo must not start changing limits."""
    value = os.getenv(MODE_ENV)
    if value is None or not value.strip():
        return DEFAULT_MODE
    value = value.strip().lower()
    return value if value in MODES else "off"


def effective_optimized_tiers() -> tuple[str, ...]:
    """
    The tiers the Gaussian Optimizer learns from and tunes RIGHT NOW. ENABLE_GAUSSIAN_RAG_OPTIMIZATION off (the default), or ORCHESTRATION_OPTIMIZER off: exactly gaussian_optimizer.OPTIMIZED_TIERS,
    as it always was. Both allow it: those plus ``internal``, the tier the CTO (internal-only) runs on, whose retrieval records were otherwise thrown away. Read on every call. Nothing is mapped to
    another tier. (``OPTIMIZATION_TIERS`` above, the tiers whose CONSTRAINTS are tightened, is a different list and is not touched.)
    """
    return gauss.active_tiers()


def params_path() -> Path:
    configured = os.getenv(PARAMS_PATH_ENV, "").strip()
    return Path(configured) if configured else Path(__file__).resolve().parents[2] / "var" / "orchestration_params.json"


# constraints + sources + rag_config + memory_config: this module (the last two from the Gaussian Optimizer, keyed tier -> query type); predictions + rules: orchestration/memory_controller.py
PARAM_SECTIONS = ("constraints", "sources", "predictions", "rules", "rag_config", "memory_config")


def _empty_params() -> dict[str, Any]:
    return {"version": 1, "updated_at": None, "constraints": {}, "sources": {}, "predictions": {}, "rules": {}, "rag_config": {}, "memory_config": {}, "last_run": None}


class ParamStore:
    """The learned parameters in one JSON file. Thread-safe, atomic writes, and NEVER raises: an unreadable or corrupt file reads as 'nothing learned'."""

    def __init__(self, path: Path | None = None) -> None:
        self._path, self._lock = path, threading.RLock()

    @property
    def path(self) -> Path:
        return self._path or params_path()

    def load(self) -> dict[str, Any]:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return _empty_params()
            except (OSError, ValueError) as exc:
                logger.warning("optimization_engine: the parameters file could not be read (%s); nothing is learned", type(exc).__name__)
                return _empty_params()
        if not isinstance(data, dict) or data.get("version") != 1:
            return _empty_params()
        merged = _empty_params()
        for key in PARAM_SECTIONS:
            if isinstance(data.get(key), dict):
                merged[key] = data[key]
        merged["updated_at"], merged["last_run"] = data.get("updated_at"), data.get("last_run") if isinstance(data.get("last_run"), dict) else None
        return merged

    def update(self, change: Callable[[dict[str, Any]], None]) -> bool:
        """
        ATOMIC read-modify-write: load the file, let ``change`` edit the dict, save it, all under the store's lock, so two writers (the 24-hour job and a request) cannot overwrite
        each other's section with a stale copy. An exception from ``change`` propagates and nothing is saved. False when the save failed. LIMIT: the lock is in-process; two
        PROCESSES sharing one file could still race (Render runs one instance).
        """
        with self._lock:
            data = self.load()
            change(data)
            return self.save(data)

    def save(self, data: dict[str, Any]) -> bool:
        """Write atomically (a temp file in the same folder, then a rename), so a crash never leaves half a file. False when it could not be written."""
        with self._lock:
            try:
                path = self.path
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = json.dumps(data, indent=1, sort_keys=True, default=str)
                fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(payload)
                    os.replace(temp, path)
                except BaseException:
                    try:
                        os.unlink(temp)
                    except OSError:
                        pass
                    raise
                return True
            except Exception as exc:
                logger.error("optimization_engine: the parameters could not be saved (%s)", type(exc).__name__)
                return False


class PgParamStore(ParamStore):
    """
    ParamStore with the LEARNED memory state in Postgres: the ``rules`` section (table MemoryRule) and the ``sources`` section (table SourceReliability), which used to be lost on
    every Render redeploy with the JSON file. The other sections (constraints, rag_config, memory_config, last_run) stay in the JSON file, so ``load()`` and ``update()`` keep the
    exact shape and meaning every caller already relies on. EXCEPT while ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on (default off): then rag_config and memory_config (the Gaussian Optimizer's tuned
    entries) are read from and written to Postgres too (governance/gaussian_state_store.py), by the same rule: Postgres is the authority when it answers, the file is the fallback and keeps its
    own copy as found. Off, none of that code runs and this class is exactly what it was.

      * READ: load() returns the file's sections with rules and sources replaced by Postgres's, cached for CACHE_SECONDS (rules_for runs on every request).
      * WRITE: update() runs ``change`` on that merged dict, then upserts ONLY the rules and sources the change touched (one transaction), and writes the JSON file only when one of
        ITS sections changed. It never deletes a row, and it leaves the file's own rules and sources exactly as found, so scripts/migrate_json_learned_state.py can still import them.
      * FALLBACK: with no database configured, the tables missing (migration not applied), or the database failing, everything works from the JSON file exactly as before, and the
        failing database is not asked again for FAILURE_COOLDOWN_SECONDS (a down database must not add its connect timeout to every request). A write that Postgres refused is
        written to the file instead, so a change is never silently dropped. LIMIT: those file-only changes are invisible once Postgres is back (it is the authority again), and the
        lock is in-process (Render runs one instance).
    """

    CACHE_SECONDS = 15.0
    FAILURE_COOLDOWN_SECONDS = 60.0
    PG_SECTIONS = ("rules", "sources")
    GAUSSIAN_SECTIONS = ("rag_config", "memory_config")  # in Postgres too, but ONLY while ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on

    def __init__(self, path: Path | None = None, state: Any = None, gaussian_state: Any = None) -> None:
        super().__init__(path)
        self._state = state  # a module like app.governance.learned_state_store (load_all, save_changes, is_missing_table); None means that module
        self._gaussian_state = gaussian_state  # a gaussian_state_store.GaussianStateStore; None means the shared one, unless ``state`` was injected (a test store never reaches the real database)
        self._cache: tuple[float, dict[str, Any], dict[str, Any]] | None = None
        self._skip_until = 0.0

    @property
    def state(self) -> Any:
        return self._state or default_state

    @property
    def gaussian_state(self) -> Any:
        """The Gaussian state store this store and the Gaussian Optimizer share (one cache, one failure cooldown); None for a store built with an injected ``state`` and no ``gaussian_state``."""
        if self._gaussian_state is not None:
            return self._gaussian_state
        return gss.get_store() if self._state is None else None

    def _gaussian(self) -> Any:
        """The Gaussian state store while ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on (and ORCHESTRATION_OPTIMIZER is not off), else None. Read per call."""
        return self.gaussian_state if gauss.rag_flag_on() else None

    def reset(self) -> None:
        """Forget the cache and the failure cooldown (tests, and a deploy that has just applied the migration)."""
        with self._lock:
            self._cache, self._skip_until = None, 0.0
        if self.gaussian_state is not None and hasattr(self.gaussian_state, "reset"):
            self.gaussian_state.reset()

    def _usable(self) -> bool:
        return (self._state is not None or db.is_configured()) and time.monotonic() >= self._skip_until

    def _failed(self, exc: BaseException, what: str) -> None:
        self._skip_until, self._cache = time.monotonic() + self.FAILURE_COOLDOWN_SECONDS, None
        if self.state.is_missing_table(exc):
            logger.warning("optimization_engine: the MemoryRule/SourceReliability tables do not exist on this database (apply the add_memory_rule_and_source_reliability migration); "
                           "the learned state stays in the parameters file")
        else:
            logger.error("optimization_engine: the learned state could not be %s in Postgres (%s); using the parameters file for %.0f s", what, type(exc).__name__, self.FAILURE_COOLDOWN_SECONDS)

    def _pg_state(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(rules, sources) from the cache or Postgres, as private copies, or None when Postgres cannot be used (the caller then uses the file). Never raises."""
        if not self._usable():
            return None
        cached = self._cache
        if cached is None or time.monotonic() - cached[0] >= self.CACHE_SECONDS:
            try:
                rules, sources = self.state.load_all()
            except Exception as exc:
                self._failed(exc, "read")
                return None
            cached = self._cache = (time.monotonic(), rules, sources)
        return copy.deepcopy(cached[1]), copy.deepcopy(cached[2])

    def load(self) -> dict[str, Any]:
        with self._lock:
            data = super().load()
            pg = self._pg_state()
            if pg is not None:
                data["rules"], data["sources"] = pg
            configs = self._gaussian_configs()
            if configs is not None:  # Postgres answered (an empty answer is 'nothing tuned yet'): it is the authority over the file's rag_config and memory_config
                data["rag_config"], data["memory_config"] = configs
            return data

    def _gaussian_configs(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(rag_config, memory_config) from Postgres while the flag is on, else None (the file's own are used). Never raises."""
        try:
            gaussian = self._gaussian()
            return gaussian.load_configs() if gaussian is not None else None
        except Exception as exc:
            logger.error("optimization_engine: the Gaussian configuration could not be read (%s); using the parameters file", type(exc).__name__)
            return None

    def _write_gaussian(self, data: dict[str, Any], before: dict[str, Any] | None) -> bool:
        """
        Send the rag_config and memory_config entries that changed (all of them when ``before`` is None) to Postgres. True when Postgres has them, or when nothing changed and it answers: the file then
        keeps ITS rag_config and memory_config as found. False when the flag is off, nothing can be reached or Postgres refused: the file carries them, as it always did. Never raises.
        """
        try:
            gaussian = self._gaussian()
            if gaussian is None:
                return False
            keys = [(tier, query_type) for section in self.GAUSSIAN_SECTIONS for tier, by_type in data[section].items() if isinstance(by_type, dict)
                    for query_type, entry in by_type.items() if isinstance(entry, dict) and (before is None or ((before.get(section) or {}).get(tier) or {}).get(query_type) != entry)]
            if not keys:
                return gaussian.load_configs() is not None
            return bool(gaussian.save_configs(data["rag_config"], data["memory_config"], list(dict.fromkeys(keys))))
        except Exception as exc:
            logger.error("optimization_engine: the Gaussian configuration could not be written (%s); the parameters file carries it", type(exc).__name__)
            return False

    def update(self, change: Callable[[dict[str, Any]], None]) -> bool:
        with self._lock:
            data = self.load()
            before = {key: copy.deepcopy(data[key]) for key in (*self.PG_SECTIONS, *self.GAUSSIAN_SECTIONS)}
            change(data)  # an exception propagates and nothing is saved, as in ParamStore
            return self._write(data, before)

    def save(self, data: dict[str, Any]) -> bool:
        with self._lock:
            return self._write(data, None)

    def _write(self, data: dict[str, Any], before: dict[str, Any] | None) -> bool:
        """
        Save ``data``. ``before`` is the rules and sources as they were when ``change`` started (None for a whole-dict save(): every entry then counts as changed).
        Only entries that differ from ``before`` are sent to Postgres. Postgres first, then the file: if Postgres accepts the change the file keeps its own rules and sources
        and is rewritten only when one of ITS sections changed; if Postgres is unusable or refuses, the whole dict goes to the file, as it always did.
        """
        changed = {key: {k: v for k, v in data[key].items() if isinstance(v, dict) and (before is None or before[key].get(k) != v)} for key in self.PG_SECTIONS}
        kept = (*self.PG_SECTIONS, *(self.GAUSSIAN_SECTIONS if self._write_gaussian(data, before) else ()))  # the sections Postgres holds: the file's own copy of them is left exactly as found
        authority = self._usable()
        wrote_pg = False
        if authority and (changed["rules"] or changed["sources"]):
            try:
                self.state.save_changes(changed["rules"], changed["sources"])
                wrote_pg, self._cache = True, None  # the next read comes from Postgres
            except Exception as exc:
                self._failed(exc, "written")
        if not (wrote_pg or (authority and not (changed["rules"] or changed["sources"]))):
            return ParamStore.save(self, data)  # Postgres is not usable, or just refused this write: everything goes to the file
        on_file = ParamStore.load(self)
        payload = {**data, **{key: on_file[key] for key in kept}}  # the file's OWN copy of what Postgres holds is left exactly as found
        if all(payload.get(key) == on_file.get(key) for key in (*(k for k in PARAM_SECTIONS if k not in kept), "updated_at", "last_run")):
            return True  # nothing of the file's own changed: no rewrite
        return ParamStore.save(self, payload)


def default_store() -> ParamStore:
    """The store the optimization engine and the memory controller use unless they are handed one: learned rules and source weights in Postgres, the rest in the JSON file."""
    return PgParamStore()


# ----------------------------------------------------------------------------------------------------------- reading history, and the audit trail
def _fetch_rows_sync(since: datetime, limit: int) -> list[dict[str, Any]]:
    """Audit rows that carry telemetry, newest first, bounded. Only the columns this module reads."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "agentId","humanAction","timestamp","executionMeta" FROM "AgentAuditLog" '
                    'WHERE "executionMeta" IS NOT NULL AND "timestamp" >= %s ORDER BY "timestamp" DESC LIMIT %s', (db.naive_utc(since), limit))
        return db.fetch_all(cur)


def fetch_history(window_days: int = ANALYSIS_WINDOW_DAYS, now: Any = None) -> list[dict[str, Any]]:
    """The recent audit rows with telemetry. [] when the database is not configured or cannot be read (never raises): no history means no recommendation."""
    if not db.is_configured():
        return []
    try:
        return _fetch_rows_sync(_now(now) - timedelta(days=window_days), MAX_ROWS)
    except Exception as exc:
        logger.error("optimization_engine: the audit history could not be read (%s)", type(exc).__name__)
        return []


def _fetch_outcomes_sync(since: datetime, limit: int) -> list[dict[str, Any]]:
    """One row per (source cited, human decision): the answers a person has judged, unnested by the sources they cited."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT s AS source, CAST("humanAction" AS text) AS action FROM "AgentAuditLog", unnest("sourcesCited") AS s '
                    'WHERE "humanAction" <> \'Pending\' AND "timestamp" >= %s LIMIT %s', (db.naive_utc(since), limit))
        return db.fetch_all(cur)


def fetch_source_outcomes(window_days: int = 90, now: Any = None) -> dict[str, list[str]]:
    """{source label: [Approved | Modified | Rejected, ...]} for the answers a person has judged. {} when the database is unavailable (never raises)."""
    if not db.is_configured():
        return {}
    try:
        rows = _fetch_outcomes_sync(_now(now) - timedelta(days=window_days), MAX_ROWS * 4)
    except Exception as exc:
        logger.error("optimization_engine: the source outcomes could not be read (%s)", type(exc).__name__)
        return {}
    found: dict[str, list[str]] = {}
    for row in rows:
        if isinstance(row.get("source"), str) and row.get("action") in ("Approved", "Modified", "Rejected"):
            found.setdefault(row["source"], []).append(row["action"])
    return found


def _write_audit_sync(entry: dict[str, Any], target: str) -> None:
    with db.transaction() as conn:
        conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                              (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, target[:60], db.json_param(entry)))


def _default_audit_sink(entry: dict[str, Any]) -> None:
    """Log the decision and, when a database is configured, write it to AdminAuditLog. Blocking (it is called from worker threads or the job). NEVER raises."""
    logger.info("orchestration optimization: %s", json.dumps(entry, sort_keys=True, default=str)[:1500])
    if not db.is_configured():
        return
    try:
        _write_audit_sync(entry, f"{entry.get('query_type') or entry.get('source') or 'learn'}")
    except Exception as exc:
        logger.error("optimization_engine: the decision could not be written to the audit trail (%s)", type(exc).__name__)



# ----------------------------------------------------------------------------------------------------------- the decision rules (pure functions)

def _quality_ok(stats: dict[str, Any]) -> tuple[bool, list[str]]:
    """The gate every recommendation passes: enough runs, a high success rate, no cap hit, and reviewers not rejecting. (ok, why not)."""
    why: list[str] = []
    if stats["samples"] < MIN_SAMPLES:
        why.append(f"only {stats['samples']} runs; {MIN_SAMPLES} are needed")
    if stats["success_rate"] is None or stats["success_rate"] < MIN_SUCCESS_RATE:
        why.append(f"success rate {stats['success_rate']} is below {MIN_SUCCESS_RATE}")
    if stats["cap"]["hit"]:
        why.append(f"{stats['cap']['hit']} run(s) hit the round cap: the limit is not slack")
    if stats["reviewed"] >= MIN_REVIEWED and stats["rejection_rate"] is not None and stats["rejection_rate"] > MAX_REJECTION_RATE:
        why.append(f"reviewers rejected {stats['rejection_rate']:.0%} of judged answers (limit {MAX_REJECTION_RATE:.0%})")
    return not why, why


def confidence_of(stats: dict[str, Any], evidence_gain: float = 1.0) -> float:
    """How far the Chief of Staff trusts a recommendation, 0..1: the sample factor n/(n+30), times the success rate, times a quality factor (1.0 when enough answers were reviewed
    and few were rejected, UNREVIEWED_DISCOUNT when too few were reviewed to say), times ``evidence_gain``. It is a heuristic for ranking, not a probability."""
    n = stats["samples"]
    if not n or stats["success_rate"] is None:
        return 0.0
    quality = UNREVIEWED_DISCOUNT if stats["reviewed"] < MIN_REVIEWED else 1.0 - (stats["rejection_rate"] or 0.0)
    return round(max(0.0, min(1.0, (n / (n + CONFIDENCE_HALF_SAMPLES)) * stats["success_rate"] * quality * evidence_gain)), 4)



def _model_switch(stats: dict[str, Any], current: dict[str, Any], query_type: str) -> tuple[str, str] | None:
    """(cheaper tier, why) only when runs on that cheaper tier were MEASURED and were at least as good as the current tier's. None otherwise."""
    if query_type in NEVER_DOWNGRADE_TYPES:
        return None
    now = current.get("model_override")
    if now not in MODEL_ORDER:
        return None
    for cheaper in sorted((t for t in MODEL_ORDER if MODEL_ORDER[t] < MODEL_ORDER[now]), key=lambda t: MODEL_ORDER[t]):  # the cheapest that qualifies
        mine, theirs = stats["by_model"].get(cheaper), stats["by_model"].get(now)
        if not mine or not theirs or mine["samples"] < MIN_SAMPLES or theirs["samples"] < MIN_SAMPLES:
            continue
        if mine["reviewed"] < MIN_REVIEWED_FOR_MODEL or theirs["reviewed"] < MIN_REVIEWED_FOR_MODEL:
            continue  # a model switch needs human judgement on BOTH sides, not just a success flag
        if mine["success_rate"] < MIN_SUCCESS_RATE or mine["success_rate"] < theirs["success_rate"] - MODEL_SUCCESS_MARGIN:
            continue
        if mine["rejection_rate"] > MAX_REJECTION_RATE or mine["rejection_rate"] > theirs["rejection_rate"] + MODEL_REJECTION_MARGIN:
            continue
        return cheaper, (f"measured runs on {cheaper} ({mine['samples']}, success {mine['success_rate']:.0%}, rejected {mine['rejection_rate']:.0%}) were at least as good as on "
                         f"{now} ({theirs['samples']}, success {theirs['success_rate']:.0%}, rejected {theirs['rejection_rate']:.0%}), so {cheaper} is cheaper with no loss")
    return None


def recommend_from_stats(stats: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The pure decision behind recommend_constraints. See the module note for the rules."""
    query_type = stats["query_type"]
    if not _quality_ok(stats)[0]:
        return None
    current = current or {}
    given = _whole(current.get("max_tool_rounds"))
    cap_now = given if given is not None else stats["cap"]["current"]
    reasons: list[str] = []
    out: dict[str, Any] = {"query_type": query_type}
    highest, seen = stats["tool_rounds"]["max"], stats["tool_rounds"]["samples"]
    risk = tail_risk_upper_bound(seen)
    if cap_now is not None and highest is not None and seen >= MIN_SAMPLES:
        target = max(MIN_ROUNDS_CAP, highest + ROUNDS_HEADROOM, cap_now - MAX_STEP_DOWN)
        if risk is not None and risk <= MAX_TAIL_RISK and target < cap_now:
            out["max_tool_rounds"] = target
            reasons.append(f"the most rounds any of {seen} runs used was {highest} (mean {stats['tool_rounds']['mean']}); the cap is {cap_now}, so it can be lowered to {target} "
                           f"(never below the highest seen + {ROUNDS_HEADROOM}; one step per cycle; 95% bound on a run needing more: {risk:.1%})")
    switch = _model_switch(stats, current, query_type)
    if switch:
        out["model_override"] = switch[0]
        reasons.append(switch[1])
    if "max_tool_rounds" not in out and "model_override" not in out:
        return None
    out["reasons"] = reasons
    out["confidence_score"] = confidence_of(stats)
    out["evidence"] = {"samples": stats["samples"], "rounds_samples": seen, "tail_risk": risk, "tool_rounds_max": highest, "tool_rounds_mean": stats["tool_rounds"]["mean"],
                       "success_rate": stats["success_rate"],
                       "cap_hits": stats["cap"]["hit"], "reviewed": stats["reviewed"], "rejection_rate": stats["rejection_rate"], "duration_mean": stats["duration_seconds"]["mean"]}
    return out


# ----------------------------------------------------------------------------------------------------------- the engine
# ----------------------------------------------------------------------------------------------------------- the Gaussian Optimizer's telemetry
GAUSSIAN_MAX_AGE_DAYS = 30  # a tuned RAG/memory config is read only this long after the job last adopted or renewed it
FEEDBACK_WEIGHT = 0.30  # how much a person's verdict counts in a run's relevance (the rest is how well the retrieved excerpts matched)
FEEDBACK_VALUE = {"Approved": 1.0, "Modified": 0.5, "Rejected": 0.0}  # Pending is not a verdict


def retrieval_observation(row: Any) -> dict[str, Any] | None:
    """
    One audit row as a Gaussian Optimizer observation, or None. The row must carry a retrieval record written by the answering agent under executionMeta.chief_of_staff.applied.retrieval
    ({params, relevance_score, token_cost}) AND the Chief of Staff's own query type and tier (never inferred). relevance_score is how well the retrieved excerpts matched (0 to 1); when a
    person judged the answer it is blended with their verdict (FEEDBACK_WEIGHT). Never raises. LIMIT: a row from an endpoint that records no retrieval yields nothing.
    """
    try:
        meta = meta_of(row)
        cos = meta.get("chief_of_staff")
        plan = cos.get("plan") if isinstance(cos, dict) else None
        applied = cos.get("applied") if isinstance(cos, dict) else None
        record = applied.get("retrieval") if isinstance(applied, dict) else None
        tier = plan.get("user_tier") if isinstance(plan, dict) else None
        qt = query_type_of(meta)
        if not isinstance(record, dict) or tier not in effective_optimized_tiers() or qt is None or not isinstance(record.get("params"), dict):
            return None
        relevance, cost = _number(record.get("relevance_score")), _number(record.get("token_cost"))
        if relevance is None or cost is None or not 0.0 <= relevance <= 1.0 or cost < 0:
            return None
        verdict = FEEDBACK_VALUE.get(row.get("humanAction")) if isinstance(row, dict) else None
        if verdict is not None:
            relevance = (1 - FEEDBACK_WEIGHT) * relevance + FEEDBACK_WEIGHT * verdict
        return {"tier": tier, "query_type": qt, "params": record["params"], "relevance_score": relevance, "token_cost": cost}
    except Exception:
        return None


def harvest_observations(history: list[dict[str, Any]], after: datetime | None) -> tuple[list[dict[str, Any]], str | None]:
    """(observations from the rows NEWER than ``after``, oldest first, and the newest row time seen). A row with no usable time is skipped: it could not be placed after the watermark."""
    items: list[tuple[datetime, dict[str, Any]]] = []
    newest = after
    for row in history:
        when = naive_utc(row.get("timestamp")) if isinstance(row, dict) else None
        if when is None or (after is not None and when <= after):
            continue
        newest = when if newest is None or when > newest else newest
        found = retrieval_observation(row)
        if found is not None:
            items.append((when, found))
    items.sort(key=lambda pair: pair[0])
    return [item for _, item in items], newest.isoformat() if newest is not None else None


class OptimizationEngine:
    """
    Learns from AgentAuditLog.executionMeta. ``history`` is a callable returning audit rows (the default reads the database; tests hand in rows), ``store`` holds the learned
    parameters and ``audit`` receives every decision. All three are injectable so the engine is tested with no database and no file system beyond a temp folder.
    """

    def __init__(self, store: ParamStore | None = None, history: Callable[[], list[dict[str, Any]]] | None = None,
                 audit: Callable[[dict[str, Any]], None] | None = None, claims: Callable[[], dict[str, list[str]]] | None = None,
                 memory: Any = None, gaussian: Any = None) -> None:
        self.store = store or default_store()
        self._gaussian = gaussian  # a gaussian_optimizer.GaussianOptimizer; None builds one on its default state file the first time it is needed
        self._history = history or fetch_history
        self._audit = audit or _default_audit_sink
        self._claims = claims or fetch_source_outcomes  # {source label: [human decisions on the answers that cited it]}
        self._memory = memory  # an mc.MemoryController; None builds one on THIS engine's store and audit sink the first time it is needed

    @property
    def memory(self) -> Any:
        """The orchestration memory controller this engine's learning cycle calls. It shares the engine's params file and audit trail (one file, one set of source weights)."""
        if self._memory is None:
            self._memory = mc.MemoryController(store=self.store, audit=self._audit)
        return self._memory

    # --- the audit trail
    def record(self, decision: str, **facts: Any) -> dict[str, Any]:
        """One decision, with the numbers behind it, to the audit trail. Never raises. Returns the entry."""
        entry = {"decision": decision, "at": datetime.now(timezone.utc).isoformat(), **facts}
        try:
            self._audit(entry)
        except Exception as exc:
            logger.error("optimization_engine: an audit sink failed (%s)", type(exc).__name__)
        return entry

    # --- step 1: analyze
    def _views(self, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        try:
            source = self._history() if rows is None else rows
        except Exception as exc:
            logger.error("optimization_engine: the history could not be read (%s)", type(exc).__name__)
            return []
        return [v for v in (view_of(r) for r in (source if isinstance(source, list) else [])) if v is not None]

    def analyze_efficiency(self, query_type: str, agent_id: str | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """
        What the history says about ONE query type (and, when given, one agent): sample counts, average and 95th-percentile duration, average tokens, the rounds distribution, how
        often the cap was hit, the success rate and the rejection rate. Pure arithmetic over audit rows; never raises. ``samples`` is 0 when there is no history for it, and every
        average is then None (never a made-up zero). Rows with no Chief of Staff label are not counted for any type.
        """
        found = [v for v in self._views(rows) if v["qt"] == query_type and (agent_id is None or v["agent"] == agent_id)]
        rounds = [v["rounds"] for v in found if v["rounds"] is not None]
        caps = [v["cap"] for v in found if v["cap"] is not None]
        durations = [v["duration"] for v in found if v["duration"] is not None]
        tokens = [v["in_tokens"] + v["out_tokens"] for v in found if v["in_tokens"] is not None and v["out_tokens"] is not None]
        reviewed = [v for v in found if v["action"] in ("Approved", "Modified", "Rejected")]
        rejected = sum(1 for v in reviewed if v["action"] == "Rejected")
        by_tier: dict[str, dict[str, Any]] = {}
        for v in found:
            if v["tier"]:
                bucket = by_tier.setdefault(v["tier"], {"samples": 0, "ok": 0, "reviewed": 0, "rejected": 0})
                bucket["samples"] += 1
                bucket["ok"] += 1 if v["ok"] else 0
                if v["action"] in ("Approved", "Modified", "Rejected"):
                    bucket["reviewed"] += 1
                    bucket["rejected"] += 1 if v["action"] == "Rejected" else 0
        for bucket in by_tier.values():
            bucket["success_rate"], bucket["rejection_rate"] = _rate(bucket["ok"], bucket["samples"]), _rate(bucket["rejected"], bucket["reviewed"])
        return {
            "query_type": query_type, "agent_id": agent_id, "samples": len(found),
            "tool_rounds": {"samples": len(rounds), "mean": _mean(rounds), "max": max(rounds) if rounds else None, "p95": _percentile(rounds, 0.95),
                            "distribution": {str(k): rounds.count(k) for k in sorted(set(rounds))}},
            "cap": {"current": max(set(caps), key=caps.count) if caps else None, "hit": sum(1 for v in found if v["hit_cap"]),
                    "hit_rate": _rate(sum(1 for v in found if v["hit_cap"]), len(found))},
            "duration_seconds": {"samples": len(durations), "mean": _mean(durations), "p95": _percentile(durations, 0.95)},
            "tokens": {"samples": len(tokens), "mean": _mean(tokens)},
            "success_rate": _rate(sum(1 for v in found if v["ok"]), len(found)),
            "reviewed": len(reviewed), "rejected": rejected, "rejection_rate": _rate(rejected, len(reviewed)),
            "by_model": by_tier,
        }


    # --- step 2: recommend
    def recommend_constraints(self, query_type: str, current: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """
        A recommended change to this query type's limits, or None when the evidence does not support one (the usual answer). ``current`` is the limits now in force
        ({"max_tool_rounds": n, "model_override": "haiku"|"sonnet"|None}); without it the cap the runs were made under is taken from the history. The result:
          {"query_type", "max_tool_rounds"?: lower, "model_override"?: cheaper, "reasons": [...], "evidence": {...numbers...}, "confidence_score": 0..1}
        A recommendation only ever LOWERS the round cap or moves to a CHEAPER model; see the module note for every rule. Never raises.
        """
        try:
            stats = self.analyze_efficiency(query_type, rows=rows)
            return recommend_from_stats(stats, current)
        except Exception as exc:
            logger.error("optimization_engine: recommend_constraints failed (%s)", type(exc).__name__)
            return None

    # --- the live path: read what was learned, never the database
    def learned_for(self, query_type: str, now: Any = None) -> dict[str, Any] | None:
        """The ACTIVE learned parameters for a query type from the stored file (no database, no model): {"max_tool_rounds"?, "model_override"?, "confidence_score", "adopted_at",
        "evidence"} or None. An entry older than PARAMS_MAX_AGE_DAYS is not active (a stopped job cannot leave stale limits in force). Never raises."""
        try:
            entry = self.store.load()["constraints"].get(query_type)
            if not isinstance(entry, dict) or entry.get("status") != "active":
                return None
            adopted = naive_utc(entry.get("renewed_at") or entry.get("adopted_at"))
            if adopted is None or _now(now) - adopted > timedelta(days=PARAMS_MAX_AGE_DAYS):
                return None
            return copy.deepcopy(entry)
        except Exception as exc:
            logger.error("optimization_engine: learned_for failed (%s)", type(exc).__name__)
            return None

    # --- step 3: the learning cycle
    def learn(self, now: Any = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """
        ONE learning cycle (what the 24-hour job runs): read the history once; for every query type check that an active learned value has not made things worse (revert it if so),
        else renew it or find a further step down; calibrate the sources; save; and put every decision in the audit trail. In ``shadow`` mode it computes and logs but saves
        no limit. Returns a summary. Never raises.
        """
        moment, current_mode = _now(now), mode()
        summary: dict[str, Any] = {"mode": current_mode, "at": moment.isoformat(), "analyzed": {}, "adopted": [], "reverted": [], "renewed": [], "sources": 0, "saved": False}
        if current_mode == "off":
            self.record("learning_skipped", reason="the optimizer is switched off")
            return summary
        try:
            source = self._history() if rows is None else rows
            history = source if isinstance(source, list) else []
            params = self.store.load()
            for query_type in QUERY_TYPES:
                stats = self.analyze_efficiency(query_type, rows=history)
                summary["analyzed"][query_type] = {"samples": stats["samples"], "rounds_max": stats["tool_rounds"]["max"], "success_rate": stats["success_rate"],
                                                   "rejection_rate": stats["rejection_rate"], "cap_hits": stats["cap"]["hit"]}
                self._learn_one(query_type, stats, history, params, moment, current_mode, summary)
            source_changes = self._learn_sources(current_mode)
            summary["sources"] = len(source_changes)
            last_run = {"at": moment.isoformat(), "mode": current_mode, "analyzed": {k: v["samples"] for k, v in summary["analyzed"].items()}}

            def merge(data: dict[str, Any]) -> None:  # ONLY this module's sections are written; predictions and rules (the memory controller's) are left exactly as found
                data["constraints"] = params["constraints"]
                for label, new_factor, result in source_changes:
                    data["sources"][label] = self._with_reception(data["sources"].get(label), new_factor, result)
                data["updated_at"], data["last_run"] = moment.isoformat(), last_run
            summary["saved"] = self.store.update(merge)
            self.record("learning_cycle", **{k: summary[k] for k in ("mode", "adopted", "reverted", "renewed", "sources", "saved")}, analyzed=summary["analyzed"])
            self._learn_memory(moment, current_mode, summary)
            self._learn_gaussian(moment, current_mode, history, summary)
        except Exception as exc:
            logger.error("optimization_engine: the learning cycle failed (%s)", type(exc).__name__)
            self.record("learning_failed", error=type(exc).__name__)
        return summary


    def _learn_memory(self, moment: datetime, current_mode: str, summary: dict[str, Any]) -> None:
        """
        The memory half of the daily cycle (Memory Controller integration). It runs ONLY when both this optimizer and the memory controller are ``on`` (the most restrictive wins:
        shadow in either reports what is waiting and changes nothing). Then: (1) mark long-unresolvable predictions expired; (2) for every prediction whose RESOLUTION DATE HAS PASSED
        (the controller never returns an earlier one) and whose recorded tier is Enterprise or Consultation, look up the farm outcome; with none yet it stays open and moves nothing;
        otherwise ``resolve_prediction`` scores it and ``update_epistemic_weight`` moves the source's PREDICTION factor in the SAME params file the reception factors live in;
        (3) consolidate the executive pool's raw episodes into distilled rules. Never raises: a failure here is logged and never costs the constraint learning above its result.
        """
        memory_summary: dict[str, Any] = {"mode": mc.combine_modes(current_mode, mc.mode()), "due": 0, "resolved": 0, "weights_updated": 0, "waiting_for_data": 0, "skipped_tier": 0,
                                          "expired": 0, "consolidation": None, "decay": None}
        summary["memory"] = memory_summary
        try:
            effective = memory_summary["mode"]
            if effective == "off":
                return
            controller = self.memory
            due = controller.due_predictions(moment)
            memory_summary["due"] = len(due)
            if effective != "on":
                self.record("memory_shadow", due=len(due), reason="shadow mode: nothing was resolved, weighted, expired or consolidated")
                return
            memory_summary["expired"] = len(controller.expire_stale(moment))
            for prediction in due:
                if not mc.prediction_tier_allowed(prediction.get("tier")):  # epistemic calibration is for Enterprise, Consultation and the founder's internal console only
                    memory_summary["skipped_tier"] += 1
                    continue
                if prediction.get("status") == "open":
                    actual = controller.outcome_for(prediction)
                    if actual is None:  # "Calibration needs outcome data": no data is not a miss
                        memory_summary["waiting_for_data"] += 1
                        continue
                    try:
                        accuracy = controller.resolve_prediction(prediction["id"], actual, now=moment)
                    except mc.MemoryControlError as exc:
                        logger.warning("optimization_engine: a prediction could not be resolved (%s)", type(exc).__name__)
                        continue
                    memory_summary["resolved"] += 1
                else:  # resolved earlier, but its weight update never ran
                    accuracy = float(prediction["accuracy"])
                update = controller.update_epistemic_weight(prediction["source_id"], accuracy, confidence_pct=prediction.get("confidence_pct"), tier=prediction.get("tier"),
                                                            prediction_id=prediction["id"])
                controller.mark_weight_applied(prediction["id"])
                memory_summary["weights_updated"] += 1 if update.get("applied") else 0
            memory_summary["consolidation"] = controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=moment)  # the pool is the platform's: it is SERVED only to enterprise and consultation (rules_for)
            memory_summary["decay"] = controller.decay_stale_episodes(mc.POOL_USER_ID, tier="enterprise", now=moment)  # AFTER consolidation: a rule is saved before an old episode is archived. Never raises
            self.record("memory_cycle", **{k: v for k, v in memory_summary.items() if k not in ("consolidation", "decay")}, consolidated=bool(memory_summary["consolidation"]),
                        decayed=(memory_summary["decay"] or {}).get("archived", 0), decay_preview=(memory_summary["decay"] or {}).get("stale", 0) if (memory_summary["decay"] or {}).get("preview") else 0)
        except Exception as exc:
            logger.error("optimization_engine: the memory step failed (%s)", type(exc).__name__)
            self.record("memory_step_failed", error=type(exc).__name__)

    @property
    def gaussian(self) -> Any:
        """The Gaussian Optimizer this engine's daily cycle calls. Its state file (the model's observations) is kept apart from the learned limits but lives NEXT TO this engine's own params
        file, so an engine on a temporary store (every test) gets a temporary optimizer file and can never touch the real one. With the default store that is backend/var/gaussian_optimizer.json
        (or ORCHESTRATION_GAUSSIAN_PATH when set)."""
        if self._gaussian is None:
            configured = os.getenv(gauss.STATE_PATH_ENV, "").strip()
            # durable: the Postgres state, only on a store that has one (the default PgParamStore, not a test's temporary store) and only used while the flag is on
            self._gaussian = gauss.GaussianOptimizer(Path(configured) if configured else self.store.path.with_name("gaussian_optimizer.json"), durable=getattr(self.store, "gaussian_state", None))
        return self._gaussian

    def gaussian_for(self, tier: str, query_type: str, now: Any = None) -> dict[str, Any] | None:
        """
        The ACTIVE tuned RAG and memory parameters for one tier and query type, from the stored file (no database, no model): {"rag": {...}, "memory": {...}, "confidence", "adopted_at"} or None.
        Only for the tiers the optimizer tunes. An entry older than GAUSSIAN_MAX_AGE_DAYS since it was adopted or renewed is not active (a stopped job cannot leave stale tuning in force). Never raises.
        """
        try:
            if tier not in effective_optimized_tiers():
                return None
            data = self.store.load()
            rag = (data["rag_config"].get(tier) or {}).get(query_type)
            memory = (data["memory_config"].get(tier) or {}).get(query_type)
            if not isinstance(rag, dict) or rag.get("status") != "active":
                return None
            adopted = naive_utc(rag.get("renewed_at") or rag.get("adopted_at"))
            if adopted is None or _now(now) - adopted > timedelta(days=GAUSSIAN_MAX_AGE_DAYS):
                return None
            return {"rag": copy.deepcopy(rag.get("params") or {}), "memory": copy.deepcopy((memory or {}).get("params") or {}), "confidence": rag.get("confidence"), "adopted_at": rag.get("adopted_at")}
        except Exception as exc:
            logger.error("optimization_engine: gaussian_for failed (%s)", type(exc).__name__)
            return None

    def _learn_gaussian(self, moment: datetime, current_mode: str, history: list[dict[str, Any]], summary: dict[str, Any]) -> None:
        """
        The Gaussian Optimizer's half of the daily cycle. (1) Turn the audit rows newer than the last cycle into training observations (the answering agent's recorded retrieval parameters,
        relevance and token cost, blended with the reviewer's verdict). (2) For each tier (Pro, Enterprise, Consultation) and query type, ask GaussianOptimizer.tune_parameters for a better
        set, starting from what is stored now (or the defaults). The optimizer itself enforces the >90% confidence and the tighten-or-prove-it cost rule; a "no change" renews a stored entry
        that is still supported, so it does not expire. (3) Save the RAG half under rag_config and the memory half under memory_config, keyed tier then query type.
        In ``shadow`` mode nothing is recorded or saved: the suggestions are only logged. Never raises: a failure here never costs the limits learned above.
        """
        report: dict[str, Any] = {"mode": current_mode, "harvested": 0, "tuned": 0, "changed": [], "renewed": 0, "saved": False}
        summary["gaussian"] = report
        try:
            if current_mode == "off":
                return
            optimizer, shadow = self.gaussian, current_mode != "on"
            observations, newest = harvest_observations(history, naive_utc(optimizer.harvested_until()))
            report["harvested"] = len(observations)
            if not shadow and (observations or newest):
                optimizer.record_batch(observations, harvested_until=newest)
            params = self.store.load()
            changes: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
            renewals: list[tuple[str, str]] = []
            for tier in effective_optimized_tiers():
                for query_type in QUERY_TYPES:
                    entry_rag = (params["rag_config"].get(tier) or {}).get(query_type) or {}
                    entry_mem = (params["memory_config"].get(tier) or {}).get(query_type) or {}
                    result = optimizer.tune_parameters(tier, query_type, {**(entry_rag.get("params") or {}), **(entry_mem.get("params") or {})})
                    report["tuned"] += 1
                    if result["changed"]:
                        changes.append((tier, query_type, result, entry_rag))
                        report["changed"].append({"tier": tier, "query_type": query_type, "confidence": result["confidence"], "predicted": result["predicted"],
                                                  "top_k": result["params"]["top_k"], "similarity_threshold": result["params"]["similarity_threshold"]})
                    elif entry_rag.get("status") == "active" and result["observations"] >= gauss.MIN_OBSERVATIONS:
                        renewals.append((tier, query_type))
            report["renewed"] = len(renewals)
            if not shadow and (changes or renewals):
                report["saved"] = self.store.update(self._gaussian_merge(moment.isoformat(), changes, renewals))
            self.record("gaussian_cycle", mode=current_mode, harvested=report["harvested"], tuned=report["tuned"], changed=report["changed"], renewed=report["renewed"], saved=report["saved"])
        except Exception as exc:
            logger.error("optimization_engine: the Gaussian step failed (%s)", type(exc).__name__)
            self.record("gaussian_step_failed", error=type(exc).__name__)

    @staticmethod
    def _gaussian_merge(stamp: str, changes: list[tuple[str, str, dict[str, Any], dict[str, Any]]], renewals: list[tuple[str, str]]) -> Callable[[dict[str, Any]], None]:
        """The ParamStore.update callback: writes ONLY rag_config and memory_config and leaves every other section exactly as found."""
        def merge(data: dict[str, Any]) -> None:
            for tier, query_type, result, previous in changes:
                facts = {"status": "active", "adopted_at": stamp, "renewed_at": stamp, "confidence": result["confidence"], "predicted": result["predicted"], "observations": result["observations"]}
                new = result["params"]
                data["rag_config"].setdefault(tier, {})[query_type] = {**facts, "params": {k: new[k] for k in gauss.RAG_KEYS}, "previous": previous.get("params") or gauss.normalize_params({}, tier)}
                data["memory_config"].setdefault(tier, {})[query_type] = {**facts, "params": {k: new[k] for k in gauss.MEMORY_KEYS}}
            for tier, query_type in renewals:
                for section in ("rag_config", "memory_config"):
                    kept = (data[section].get(tier) or {}).get(query_type)
                    if isinstance(kept, dict) and kept.get("status") == "active":
                        kept["renewed_at"] = stamp
        return merge

    def _learn_one(self, query_type: str, stats: dict[str, Any], history: list[dict[str, Any]], params: dict[str, Any], moment: datetime, current_mode: str,
                   summary: dict[str, Any]) -> None:
        entry = params["constraints"].get(query_type)
        active = entry if isinstance(entry, dict) and entry.get("status") == "active" else None
        if active is not None:
            problem = self._regression(active, history, query_type)
            if problem:
                params["constraints"][query_type] = {**active, "status": "reverted", "reverted_at": moment.isoformat(), "revert_reason": problem}
                summary["reverted"].append(query_type)
                self.record("reverted", query_type=query_type, reason=problem, undone={k: active.get(k) for k in ("max_tool_rounds", "model_override")})
                return
        current = {"max_tool_rounds": (active or {}).get("max_tool_rounds"), "model_override": (active or {}).get("model_override")}
        if current["max_tool_rounds"] is None:
            current["max_tool_rounds"] = stats["cap"]["current"]
        if current["model_override"] is None and stats["by_model"]:  # the model the runs were MOSTLY made on is the one now in force (the plan is re-checked at the moment of use)
            current["model_override"] = max(stats["by_model"], key=lambda t: stats["by_model"][t]["samples"])
        recommendation = recommend_from_stats(stats, current)
        if recommendation is None:
            if active is not None and current_mode == "on":  # nothing worse and nothing further to tighten: keep it in force
                params["constraints"][query_type] = {**active, "renewed_at": moment.isoformat()}
                summary["renewed"].append(query_type)
            else:
                why = _quality_ok(stats)[1] or ["the limits cannot be tightened any further on this evidence"]
                self.record("withheld", query_type=query_type, reasons=why, samples=stats["samples"])
            return
        kept = {k: active[k] for k in ("max_tool_rounds", "model_override") if active and active.get(k) is not None}
        merged = {**kept, **{k: recommendation[k] for k in ("max_tool_rounds", "model_override") if k in recommendation}}
        if current_mode != "on":
            self.record("shadow_recommendation", query_type=query_type, would_set=merged, reasons=recommendation["reasons"], evidence=recommendation["evidence"],
                        confidence_score=recommendation["confidence_score"])
            return
        baseline = {"samples": stats["samples"], "success_rate": stats["success_rate"], "rejection_rate": stats["rejection_rate"], "cap_hit_rate": stats["cap"]["hit_rate"]}
        previous = {k: current.get(k) for k in ("max_tool_rounds", "model_override")}
        params["constraints"][query_type] = {**merged, "status": "active", "adopted_at": moment.isoformat(), "renewed_at": moment.isoformat(),
                                             "confidence_score": recommendation["confidence_score"], "evidence": recommendation["evidence"], "reasons": recommendation["reasons"],
                                             "baseline": baseline, "from": previous}
        summary["adopted"].append(query_type)
        self.record("adopted", query_type=query_type, set=merged, previous=previous, reasons=recommendation["reasons"], evidence=recommendation["evidence"],
                    confidence_score=recommendation["confidence_score"])

    def _regression(self, active: dict[str, Any], history: list[dict[str, Any]], query_type: str) -> str | None:
        """Did quality drop since this learned value was adopted? Looks ONLY at runs made after adoption (the history is newest first and may include older runs). Returns the
        reason to revert, or None. Too few new runs to judge is None: it neither confirms nor refutes."""
        adopted = naive_utc(active.get("adopted_at"))
        if adopted is None:
            return "the adoption time is unreadable, so the value cannot be checked"
        later = [v for v in self._views(history) if v["qt"] == query_type and v["when"] is not None and v["when"] > adopted]
        if len(later) < REGRESSION_MIN_RUNS:
            return None
        base = active.get("baseline") if isinstance(active.get("baseline"), dict) else {}
        hits = sum(1 for v in later if v["hit_cap"])
        ok = sum(1 for v in later if v["ok"])
        reviewed = [v for v in later if v["action"] in ("Approved", "Modified", "Rejected")]
        rejected = sum(1 for v in reviewed if v["action"] == "Rejected")
        if hits / len(later) > REGRESSION_HIT_CAP_LIMIT:
            return f"{hits} of {len(later)} runs since adoption hit the new round cap (limit {REGRESSION_HIT_CAP_LIMIT:.0%})"
        if base.get("success_rate") is not None and ok / len(later) < base["success_rate"] - REGRESSION_SUCCESS_MARGIN:
            return f"success fell to {ok / len(later):.0%} from {base['success_rate']:.0%} over {len(later)} runs since adoption"
        if len(reviewed) >= MIN_REVIEWED and base.get("rejection_rate") is not None and rejected / len(reviewed) > base["rejection_rate"] + REGRESSION_REJECTION_MARGIN:
            return f"rejections rose to {rejected / len(reviewed):.0%} from {base['rejection_rate']:.0%} over {len(reviewed)} reviewed runs since adoption"
        return None


    # --- step 1c: epistemic source weights
    def calibrate_epistemic_weights(self, source_id: str, outcomes: list[str] | None = None, persist: bool = True, applied: bool | None = None) -> dict[str, Any]:
        """
        Update the reliability FACTOR of one knowledge source (the label an answer cites, as stored in AgentAuditLog.sourcesCited) from how people received the answers that cited
        it: Approved and Modified count as confirmed, Rejected as rejected. The factor starts at 1.0, moves toward the confirmed share by at most MAX_SOURCE_STEP per call, and
        stays within SOURCE_FACTOR_MIN..SOURCE_FACTOR_MAX: it can only DISCOUNT a source's curated base reliability, never raise it above 1.0. Fewer than MIN_CLAIMS_FOR_SOURCE judged
        answers change nothing. ``outcomes`` (a list of decisions) overrides the database. Returns the old and new factor and the evidence; never raises.
        THIS MEASURES RECEPTION, NOT TRUTH: an answer is judged as a whole, so a rejection may have nothing to do with the source. That is why the factor is bounded and slow.
        """
        result: dict[str, Any] = {"source": str(source_id)[:200], "changed": False, "old_factor": 1.0, "new_factor": 1.0, "claims": 0, "confirmed": 0, "rejected": 0}
        try:
            if not isinstance(source_id, str) or not source_id.strip():
                return {**result, "reason": "no source given"}
            label = source_id.strip()[:200]
            decided = outcomes if outcomes is not None else self._claims().get(label, [])
            confirmed = sum(1 for d in decided if d in ("Approved", "Modified"))
            rejected = sum(1 for d in decided if d == "Rejected")
            result.update(source=label, claims=confirmed + rejected, confirmed=confirmed, rejected=rejected)
            old = mc.apply_component(self.store.load()["sources"].get(label))["reception_factor"]  # this module owns the RECEPTION factor; the prediction factor is the memory controller's
            result["old_factor"] = result["new_factor"] = round(old, 4)
            if result["claims"] < MIN_CLAIMS_FOR_SOURCE:
                return {**result, "reason": f"only {result['claims']} judged answers; {MIN_CLAIMS_FOR_SOURCE} are needed"}
            target = min(SOURCE_FACTOR_MAX, max(SOURCE_FACTOR_MIN, confirmed / result["claims"]))
            step = max(-MAX_SOURCE_STEP, min(MAX_SOURCE_STEP, target - old))
            new = round(min(SOURCE_FACTOR_MAX, max(SOURCE_FACTOR_MIN, old + step)), 4)
            result.update(new_factor=new, changed=new != old, target=round(target, 4), reason="calibrated from how people received the answers that cited it")
            if result["changed"] and persist and mode() == "on":
                self.store.update(lambda data: data["sources"].__setitem__(label, self._with_reception(data["sources"].get(label), new, result)))
            if result["changed"]:
                self.record("source_calibrated", source=label, old_factor=old, new_factor=new, claims=result["claims"], confirmed=confirmed, rejected=rejected,
                            applied=applied if applied is not None else (persist and mode() == "on"))
            return result
        except Exception as exc:
            logger.error("optimization_engine: calibrate_epistemic_weights failed (%s)", type(exc).__name__)
            return {**result, "reason": f"failed ({type(exc).__name__})"}

    @staticmethod
    def _with_reception(entry: Any, new_factor: float, result: dict[str, Any]) -> dict[str, Any]:
        """A source's stored entry with its RECEPTION factor set (the prediction factor, kept by the memory controller, is preserved) and the combined ``factor`` recomputed."""
        return mc.apply_component(entry, reception=new_factor, claims=result["claims"], confirmed=result["confirmed"], rejected=result["rejected"],
                                  updated_at=datetime.now(timezone.utc).isoformat())

    def source_factor(self, source_id: str) -> float:
        """The learned COMBINED factor for a source (reception x prediction; 1.0 when none): what a reader multiplies a source's base reliability by. Always within
        SOURCE_FACTOR_MIN..SOURCE_FACTOR_MAX."""
        try:
            entry = self.store.load()["sources"].get(source_id)
            return mc.apply_component(entry)["factor"] if isinstance(entry, dict) else 1.0
        except Exception:
            return 1.0

    def _learn_sources(self, current_mode: str) -> list[tuple[str, float, dict[str, Any]]]:
        """Calibrate every source with enough judged answers (at most MAX_SOURCES_PER_CYCLE). Writes NOTHING: returns [(label, new reception factor, result)] for the sources that
        changed (only in ``on`` mode), and learn() merges them into the file atomically so it never overwrites the memory controller's sections."""
        try:
            outcomes = self._claims()
        except Exception as exc:
            logger.error("optimization_engine: the source outcomes could not be read (%s)", type(exc).__name__)
            return []
        changes = []
        for label in sorted(outcomes, key=lambda s: -len(outcomes[s]))[:MAX_SOURCES_PER_CYCLE]:
            result = self.calibrate_epistemic_weights(label, outcomes=outcomes[label], persist=False, applied=current_mode == "on")
            if result["changed"] and current_mode == "on":
                changes.append((result["source"], result["new_factor"], result))
        return changes



# ----------------------------------------------------------------------------------------------------------- the live path (used by the Chief of Staff)
def tighten(constraints: dict[str, Any], learned: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """
    Apply learned parameters to a plan's constraints and return (new constraints, what changed). It ONLY tightens: a learned round cap is used only when it is LOWER than the cap in
    the plan (and at least MIN_ROUNDS_CAP), a learned model only when it is CHEAPER than the plan's model. Anything else is ignored, so a corrupt or hostile params file cannot
    raise a limit or buy a dearer model. The input is not modified. Never raises (a bad ``learned`` changes nothing).
    """
    out, changes = copy.deepcopy(constraints), []
    if not isinstance(learned, dict) or not isinstance(out, dict):
        return out, changes
    rounds, cap = _whole(learned.get("max_tool_rounds")), _whole(out.get("max_tool_rounds"))
    if rounds is not None and cap is not None and MIN_ROUNDS_CAP <= rounds < cap and rounds <= MAX_STORED_ROUNDS:
        out["max_tool_rounds"] = rounds
        changes.append(f"max_tool_rounds {cap} -> {rounds}")
    wanted, have = learned.get("model_override"), out.get("model_override")
    if wanted in MODEL_ORDER and have in MODEL_ORDER and MODEL_ORDER[wanted] < MODEL_ORDER[have]:
        out["model_override"] = wanted
        changes.append(f"model_override {have} -> {wanted}")
    return out, changes


def is_significant(learned: Any) -> tuple[bool, str]:
    """
    Re-check, at the moment of use, that a stored learned entry still meets the evidence bar its own recorded evidence claims: enough runs, a high success rate, no cap hit and,
    for a lowered round cap, a tail-risk bound within MAX_TAIL_RISK. (ok, why not). A file that was edited by hand, or written under looser thresholds, fails here instead of
    being applied. This reads only what is stored; it cannot prove the evidence was real.
    """
    evidence = learned.get("evidence") if isinstance(learned, dict) else None
    if not isinstance(evidence, dict):
        return False, "the stored parameters carry no evidence"
    samples, success, hits = _whole(evidence.get("samples")), _number(evidence.get("success_rate")), _whole(evidence.get("cap_hits"))
    if samples is None or samples < MIN_SAMPLES:
        return False, f"the evidence is {samples} runs; {MIN_SAMPLES} are needed"
    if success is None or success < MIN_SUCCESS_RATE:
        return False, f"the recorded success rate {success} is below {MIN_SUCCESS_RATE}"
    if hits is None or hits > 0:
        return False, "the evidence includes runs that hit the round cap"
    if learned.get("max_tool_rounds") is not None:
        risk = _number(evidence.get("tail_risk"))
        if risk is None or risk > MAX_TAIL_RISK:
            return False, f"the tail-risk bound {risk} is not within {MAX_TAIL_RISK}"
    return True, "significant"


_engine: OptimizationEngine | None = None
_engine_lock = threading.Lock()


def get_engine() -> OptimizationEngine:
    """The process-wide engine (built on first use). Tests build their own OptimizationEngine instead."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = OptimizationEngine()
        return _engine


# ----------------------------------------------------------------------------------------------------------- the scheduled job
def schedule_enabled() -> bool:
    return os.getenv(SCHEDULE_ENV, "").strip().lower() in ("on", "true", "1", "yes")


async def run_learning_job(engine: OptimizationEngine | None = None, interval_seconds: float = LEARN_INTERVAL_SECONDS, first_delay_seconds: float = FIRST_RUN_DELAY_SECONDS,
                           max_cycles: int | None = None) -> int:
    """
    The background job: wait ``first_delay_seconds``, run one learning cycle in a worker thread (the history query and the file write block), sleep ``interval_seconds`` (24 hours),
    repeat. A cycle that fails is logged and the loop carries on; only cancellation ends it. ``max_cycles`` exists for tests. Returns the number of cycles run.
    """
    engine = engine or get_engine()
    cycles = 0
    try:
        await asyncio.sleep(first_delay_seconds)
        while max_cycles is None or cycles < max_cycles:
            try:
                await asyncio.to_thread(engine.learn)
            except Exception as exc:  # learn() does not raise; this guards the thread hand-off
                logger.error("optimization_engine: a learning cycle failed (%s)", type(exc).__name__)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        logger.info("optimization_engine: the learning job was stopped after %d cycle(s)", cycles)
        raise
    return cycles


_job: asyncio.Task | None = None


def start_learning_job() -> asyncio.Task | None:
    """Start the 24-hour job on the running event loop when ORCHESTRATION_OPTIMIZER_SCHEDULE is on and the optimizer is not off. One job per process (a second call returns the
    first). None when it is not enabled or there is no running loop. Never raises."""
    global _job
    if not schedule_enabled() or mode() == "off":
        return None
    if _job is not None and not _job.done():
        return _job
    try:
        _job = asyncio.get_running_loop().create_task(run_learning_job())
    except RuntimeError:
        return None
    logger.info("optimization_engine: the 24-hour learning job is scheduled")
    return _job


async def stop_learning_job() -> None:
    """Cancel the job (the app is shutting down) and wait for it to finish."""
    global _job
    task, _job = _job, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

