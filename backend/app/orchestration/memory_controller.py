"""
THE ORCHESTRATION MEMORY CONTROLLER (the Chief of Staff's side of "AI Orchestration for Memories"): the layer between the agents and the memory stores that decides what is
WRITTEN, what is DISTILLED, and whether a stored claim turned out TRUE.

    controller = get_controller()
    controller.should_save_memory(query_type, agent_id, content)   write-gating: False for routine edits, chitchat, facts and analyses
    controller.consolidate_episodes(user_id, tier=...)             distil many raw episodes into ONE rule; the raw ones are ARCHIVED, never deleted
    controller.record_prediction(...)                              store a prediction with a resolution date and a measurable outcome
    controller.resolve_prediction(prediction_id, actual_outcome)   compare it with what happened -> an accuracy score 0..1
    controller.update_epistemic_weight(source_id, accuracy)        move the source's reliability factor by how its claims fared

WHAT THIS IS NOT. It is NOT app/memory/controller.py, which stays the gate on the executives' own save_memory/search_memory calls (salience, probation, kill switch). This module
REUSES that one's salience score, its clustering, its tier table and its soft archive, and adds the orchestration decisions on top. Nothing in app/agents is changed.

THE SOURCE DOCUMENT. "AI Orchestration for Memories.docx" is not in the repository; its text is quoted in backend/docs/memory_controller_design.md section 2, and this module follows
those quotes: "Routine file edits never reach save_memory"; consolidation is "a scheduled orchestration job" that keeps "the raw episodes archived, not deleted"; "Every prediction is stored
with a resolution date and a measurable outcome" and "a scheduled job resolves it against incoming farm data"; "Source reliability weights ... should shift as evidence accumulates".

SAFETY.
  * Raw episodes are only ARCHIVED (status 'archived', a soft delete that ctl.archive audits); no DELETE is ever issued. The distilled rule is saved FIRST, so nothing is archived without
    a rule to stand in for it. If archiving fails part-way the rule stays and the next cycle retries (the same cluster gives the same rule id, so nothing is duplicated).
  * A reliability factor only DISCOUNTS a source: it stays within FACTOR_MIN..FACTOR_MAX (0.7..1.0) and moves at most FACTOR_STEP per resolved prediction. A confident miss moves it the
    full step; a hedged miss, less; a confident hit only nudges it back toward 1.0.
  * A prediction is resolved only AFTER its resolution date, only once, and only for the tiers that may use epistemic memory (ENTERPRISE and CONSULTATION). With no outcome data it stays
    open (and expires after EXPIRE_AFTER_DAYS) and moves nothing: "Calibration needs outcome data".
  * The write gate FAILS OPEN on its own error (a lesson is never lost to the gate's bug, as in app/memory/controller.py) and CLOSED on an unknown query type or agent.

PERSISTENCE (since Dec 18, 2026). Distilled rules and source factors live in POSTGRES (tables ``MemoryRule`` and ``SourceReliability``, app/governance/learned_state_store.py), reached
through optimization_engine.PgParamStore, which keeps the same load()/update() shape as the ParamStore below and falls back to the JSON file when no database is configured, the migration
is not applied or the database fails. Before that they were the ``rules`` and ``sources`` sections of the Phase 4 parameters file (optimization_engine.ParamStore), which a Render
redeploy wiped; scripts/migrate_json_learned_state.py imports what an old file still holds. The text below describes the file layout, which is still the fallback. There is no
separate epistemic_weights.json: a second file would hold a second, conflicting weight for the same source. PREDICTIONS THEMSELVES (Dec 11, 2026) live in Postgres
(table ``Prediction``, app/governance/prediction_store.py), not in that file: a local JSON file on Render's free plan does not survive a redeploy, and a lost
forecast is exactly the failure predictive memory must not have. This class still owns every RULE about a prediction (validation, tier gating, scoring, the
shadow/off/on modes); it now PERSISTS one through ``self.predictions`` (a prediction_store module, injectable like every other data source) instead of
``self.store``. The business-layer ENTRY shape (claim, tolerance, condition, sources, confidence...) is unchanged and travels as the stored row's ``context``.

TENANTS. ExecutiveMemory has no user or tenant column (the design doc's decision 3: single-tenant, executive pool only). So rules are filed under an OWNER: a tenant user's rules come only from
episodes handed in for that user, and the shared executive pool is consolidated under POOL_USER_ID. A tenant id with no episode source distils nothing: it is never given the pool's raw rows.

MODE. ORCHESTRATION_MEMORY = off | shadow | on (default on; anything unrecognised is OFF). shadow computes and logs but writes, archives and blocks nothing; off does nothing at all.
ARCHIVING needs a second switch, ORCHESTRATION_MEMORY_ARCHIVE=on (default off). So there are three steps up: shadow (nothing changes) -> on (rules are SAVED, raw episodes untouched) ->
on + archive (raw episodes are then ARCHIVED, soft, once their rule is saved).

DECAY (B-086, Doctrine 7.3). The same 24 h job also retires STALE raw episodes: decay_stale_episodes archives (soft) the shared pool's active episodes that are older than
DECAY_AFTER_DAYS (the read gate's max_age_days, so a row it archives was already hidden from readers), counted from the later of creation and last verification. It has its OWN switch,
ORCHESTRATION_MEMORY_DECAY=on (default off): without it the job only REPORTS what it would archive. At most MAX_DECAY_PER_CYCLE rows per cycle, never a CEO lesson, never a user's own row.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.agents import registry as live_registry
from app.governance import db
from app.governance import prediction_store as default_predictions
from app.memory import controller as ctl
from app.models.prediction import Prediction as PredictionRow
from app.orchestration.orchestrator_agent import normalize_tier
from app.shared.constants import TIER_HIERARCHY
from app.shared.utils import naive_utc

logger = logging.getLogger(__name__)

QUERY_TYPES = ("factual", "analytical", "strategic", "routine_code", "chitchat", "scientific")  # the Chief of Staff's labels (a test pins that these are the same)
WRITE_ALLOWED_TYPES = frozenset({"strategic"})  # the only type that may leave a durable lesson (Phase 1: an analysis may recall, never write)
FULL_MEMORY_TIERS = frozenset({"enterprise", "consultation"})  # consolidation, calibration and rule serving are for these tiers only
if not FULL_MEMORY_TIERS <= TIER_HIERARCHY.keys():  # a POLICY subset, not a ladder: it must name real rungs of the shared ladder (app/shared/constants.py)
    raise RuntimeError("memory_controller: FULL_MEMORY_TIERS must be tiers of the shared tier ladder")
# WHO MAY LOG A FORECAST AND HAVE IT CALIBRATE A SOURCE (the predictive leg only): the paying tiers AND the founder's own console. The console's calls reach the CAO and COO as "internal"
# (the platform's server names it on a key-gated call: frontend/src/lib/foundry-proxy.ts fixedFields), so without it the loop prediction -> resolve -> weight never starts from the console.
# Consolidation and rule serving stay on FULL_MEMORY_TIERS (a test pins it).
PREDICTION_TIERS = FULL_MEMORY_TIERS | frozenset({"internal"})
SAVE_TOOL = "save_memory"
POOL_USER_ID = "executive_pool"  # the owner of rules distilled from the shared executive pool

MODE_ENV, MODES, DEFAULT_MODE = "ORCHESTRATION_MEMORY", ("off", "shadow", "on"), "on"
# ARCHIVING raw memories is the one irreversible-looking step, so it needs its OWN switch, off by default: without it consolidation is a PREVIEW (nothing saved, nothing archived).
ARCHIVE_ENV = "ORCHESTRATION_MEMORY_ARCHIVE"
DECAY_ENV = "ORCHESTRATION_MEMORY_DECAY"  # its own switch (off by default): without it the decay step only reports what it would archive
MODE_RANK = {"off": 0, "shadow": 1, "on": 2}
GATE_LOG_MESSAGE = "Memory write gated by controller for query type: {query_type}"

# Predictions and calibration. FACTOR_* equal optimization_engine.SOURCE_FACTOR_* / MAX_SOURCE_STEP (a test pins that).
FACTOR_MIN, FACTOR_MAX, FACTOR_STEP = 0.7, 1.0, 0.05  # FACTOR_STEP is the slow, human-reception step (what the Phase 4 job uses)
MISS_STEP = 0.10  # a MEASURED miss is stronger evidence than a person's reaction, so it moves a factor further (still within FACTOR_MIN)
CONFIRMED_AT = 0.5  # an accuracy at or above this means the claim held
MAX_OPEN_PREDICTIONS = 200
KEEP_RESOLVED = 200
MAX_RESOLUTION_DAYS = 730  # the horizon for every tier that is not in LONG_HORIZON_TIERS (and for a call that names no tier)
MAX_RESOLUTION_DAYS_LONG = 3650  # Tier 4 (Doctrine 11.2): 5 to 10 year forecasting, so a strategic forecast can be filed with a resolution date up to ten years out
LONG_HORIZON_TIERS = frozenset({"consultation", "internal"})  # consultation is Tier 4; internal is the founder's own console, above it (it may do what consultation may). Enterprise keeps 730 days
EXPIRE_AFTER_DAYS = 60
MAX_PER_CYCLE = 100
MAX_CLAIM_CHARS = 200
MAX_ID_CHARS = 200
CONDITION_OPERATORS = ("<", "<=", ">", ">=")  # a THRESHOLD prediction ("ammonia < 1.0 mg/L"): the measured number is turned into held / did not hold
MAX_METADATA_KEYS, MAX_METADATA_TEXT, MAX_METADATA_LIST = 12, 200, 12  # the tags an agent's tool may attach to a prediction (sources, how the confidence was found)

# Consolidation
MIN_EPISODES = 3  # a cluster smaller than this is not worth a rule
MAX_EPISODES_READ = 500
MAX_CLUSTERS = ctl.POLICY["consolidate"]["max_clusters"]
MAX_RULES_PER_OWNER = 50
RULE_MAX_CHARS = 300
MAX_RULES_SERVED = 3
PROTECTED_ROLES = ("CEO",)  # a person's own saved lessons are never consolidated or archived by a job
DECAY_AFTER_DAYS = ctl.POLICY["read"]["max_age_days"]  # the read gate already refuses a note this old ("stale"), so decaying it changes nothing a reader sees
MAX_DECAY_PER_CYCLE = 200  # one cycle never archives more than this: a first run on a large backlog is spread over days, and is easy to stop

AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET = "chief_of_staff", "orchestration_memory", "OrchestrationMemory"


_STOP = frozenset("a an and are as at be by for from in is it its of on or that the then this to was were when with after before".split())
_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def distill_rule(members: list[dict[str, Any]]) -> str:
    """
    ONE short rule that stands for a cluster of similar raw episodes. DETERMINISTIC and model-free (a model summary could invent a cause the episodes never stated; this cannot):
    it takes the cluster's HEAD episode (the most salient, then oldest: app.memory.controller.cluster_episodes picks it) as the rule's wording, and appends how many episodes
    support it and the words that EVERY episode shares, so the rule says what is common to all of them. Never longer than RULE_MAX_CHARS. PURE.
    """
    if not members:
        return ""
    head = max(members, key=lambda m: (ctl.salience(str(m.get("title") or ""), str(m.get("insight") or ""), str(m.get("context") or "")).score, -members.index(m)))
    wording = " ".join(str(head.get("insight") or head.get("title") or "").split()).rstrip(".")
    shared = None
    for member in members:
        words = {w for w in _WORD.findall(f"{member.get('title') or ''} {member.get('insight') or ''}".lower()) if w not in _STOP and len(w) > 2}
        shared = words if shared is None else shared & words
    common = ", ".join(sorted(shared or [])[:6])
    tail = f" [distilled from {len(members)} similar episodes" + (f"; common to all: {common}" if common else "") + "]"
    return (wording[: max(40, RULE_MAX_CHARS - len(tail))] + tail)[:RULE_MAX_CHARS]


def rule_id(owner: str, signatures: list[str]) -> str:
    """A STABLE id for the rule of one cluster: the same episodes always give the same id, so a retried consolidation updates the rule instead of duplicating it."""
    digest = hashlib.sha256((owner + "|" + "|".join(sorted(signatures))).encode("utf-8")).hexdigest()[:20]
    return f"rule-{digest}"


class MemoryControlError(ValueError):
    """A refused request: a bad argument, a tier that may not use the feature, or the controller is off."""


class UnknownPrediction(MemoryControlError):
    """No prediction has this id."""


class PredictionNotDue(MemoryControlError):
    """The prediction's resolution date has not passed yet."""


# ----------------------------------------------------------------------------------------------------------- small helpers
def mode() -> str:
    """off | shadow | on, read on every call. An unrecognised value is OFF, never ON: a typo must not start archiving memories."""
    value = os.getenv(MODE_ENV)
    if value is None or not value.strip():
        return DEFAULT_MODE
    value = value.strip().lower()
    return value if value in MODES else "off"


def combine_modes(*modes: str) -> str:
    """The most RESTRICTIVE of several modes (off < shadow < on)."""
    return min((m if m in MODE_RANK else "off" for m in modes), key=MODE_RANK.get)


def archive_enabled() -> bool:
    return os.getenv(ARCHIVE_ENV, "").strip().lower() in ("on", "true", "1", "yes")


def decay_enabled() -> bool:
    return os.getenv(DECAY_ENV, "").strip().lower() in ("on", "true", "1", "yes")


def apply_component(entry: Any, *, reception: float | None = None, prediction: float | None = None, **extra: Any) -> dict[str, Any]:
    """
    One source's stored entry with a component updated and the COMBINED ``factor`` recomputed. PURE (returns a new dict).
    A source's weight has TWO independent signals that must not undo each other: ``reception_factor`` (how people received answers that cited it: the Phase 4 job) and
    ``prediction_factor`` (whether its measured predictions held: this controller). ``factor`` = the product, kept within FACTOR_MIN..FACTOR_MAX: this is the number readers use.
    An entry from before the split (only ``factor``) counts as its reception factor.
    """
    old = copy.deepcopy(entry) if isinstance(entry, dict) else {}
    legacy = _number(old.get("factor"))
    r = _number(old.get("reception_factor"))
    if r is None:
        r = legacy if legacy is not None and _number(old.get("prediction_factor")) is None else FACTOR_MAX
    p = _number(old.get("prediction_factor"))
    p = FACTOR_MAX if p is None else p
    r = _clamp_factor(reception if reception is not None else r)
    p = _clamp_factor(prediction if prediction is not None else p)
    return {**old, **extra, "reception_factor": r, "prediction_factor": p, "factor": _clamp_factor(r * p)}


def tier_allowed(tier: Any) -> bool:
    """True for the tiers that get full memory consolidation and epistemic calibration. An unknown tier is 'free' (never allowed)."""
    return normalize_tier(tier) in FULL_MEMORY_TIERS


def max_resolution_days(tier: Any = None) -> int:
    """How many days ahead a prediction may be resolved for this tier: MAX_RESOLUTION_DAYS_LONG (3650) for consultation and internal, MAX_RESOLUTION_DAYS (730) for anyone else, an unknown tier and no tier at all."""
    return MAX_RESOLUTION_DAYS_LONG if normalize_tier(tier) in LONG_HORIZON_TIERS else MAX_RESOLUTION_DAYS


def prediction_tier_allowed(tier: Any) -> bool:
    """True for the tiers that may record a forecast and have its result move a source's weight: enterprise, consultation and the founder's internal console. Unknown is 'free' (never)."""
    return normalize_tier(tier) in PREDICTION_TIERS


def _now(now: Any = None) -> datetime:
    return naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _text(value: Any, limit: int = MAX_ID_CHARS) -> str | None:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _run_sync(coroutine: Any) -> Any:
    """Run a coroutine to completion from SYNCHRONOUS code (the learning cycle runs in a worker thread): asyncio.run, or a helper thread when a loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


def _clamp_factor(value: float) -> float:
    return round(min(FACTOR_MAX, max(FACTOR_MIN, value)), 4)



# ----------------------------------------------------------------------------------------------------------- accuracy, and how a miss moves a source (pure)
def score_prediction(predicted: Any, actual: Any, tolerance: Any = None, kind: str | None = None) -> float | None:
    """
    The accuracy of ONE prediction against what happened, 0.0 to 1.0, or None when the two cannot be compared (never a guess).
      boolean  predicted and actual both bool: 1.0 when equal, else 0.0
      number   a tolerance (an absolute error, > 0) is REQUIRED: 1.0 at zero error, falling in a straight line to 0.0 at the tolerance. Without one there is no measurable outcome.
      text     a label such as "rise" or "no spike": 1.0 when equal ignoring case and surrounding space, else 0.0
    Pure arithmetic; never raises. A bool is never treated as a number.
    """
    try:
        if isinstance(predicted, bool) or isinstance(actual, bool):
            return (1.0 if predicted == actual else 0.0) if isinstance(predicted, bool) and isinstance(actual, bool) else None
        p, a, t = _number(predicted), _number(actual), _number(tolerance)
        if p is not None and a is not None:
            if t is None or t <= 0:
                return None
            return round(max(0.0, 1.0 - abs(p - a) / t), 4)
        if isinstance(predicted, str) and isinstance(actual, str) and predicted.strip() and actual.strip():
            return 1.0 if predicted.strip().lower() == actual.strip().lower() else 0.0
    except Exception:
        return None
    return None


def condition_holds(condition: Any, actual: Any) -> bool | None:
    """
    Whether a MEASURED number satisfies a stored threshold condition ({operator, threshold}): True or False, or None when that cannot be told (no condition, an operator that is not
    one of CONDITION_OPERATORS, or an ``actual`` that is not a plain number: a bool is never a number). Pure; never raises. This is what lets "Ammonia < 1.0 mg/L" be resolved against
    a FarmRecord value: the stored prediction is the bool "this will hold" and the number is reduced to the bool "it did".
    """
    if not isinstance(condition, dict):
        return None
    value, limit, operator = _number(actual), _number(condition.get("threshold")), condition.get("operator")
    if value is None or limit is None or operator not in CONDITION_OPERATORS:
        return None
    return {"<": value < limit, "<=": value <= limit, ">": value > limit, ">=": value >= limit}[operator]


def _valid_condition(condition: Any) -> dict[str, Any] | None:
    if not isinstance(condition, dict):
        return None
    operator, limit, unit = condition.get("operator"), _number(condition.get("threshold")), _text(condition.get("unit"), 20)
    if operator not in CONDITION_OPERATORS or limit is None:
        return None
    return {"operator": operator, "threshold": limit, **({"unit": unit} if unit else {})}


def _clean_metadata(metadata: Any) -> dict[str, Any]:
    """The tags a caller attached to a prediction, made BOUNDED and JSON-safe: at most MAX_METADATA_KEYS keys; a value is a bool, a finite number, a short text or a short list of
    short texts; anything else is dropped (never stored half-way). Pure; never raises."""
    if not isinstance(metadata, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in list(metadata.items())[:MAX_METADATA_KEYS]:
        name = _text(key, 40)
        if not name:
            continue
        if isinstance(value, bool) or _number(value) is not None:
            clean[name] = value
        elif isinstance(value, str):
            clean[name] = value.strip()[:MAX_METADATA_TEXT]
        elif isinstance(value, (list, tuple)):
            clean[name] = [t for t in (_text(item, MAX_METADATA_TEXT) for item in list(value)[:MAX_METADATA_LIST]) if t]
    return clean


def adjusted_factor(old: float, accuracy: float, confidence_pct: int | None = None) -> float:
    """
    The new reliability factor for a source after ONE resolved claim. Only ever within FACTOR_MIN..FACTOR_MAX, at most FACTOR_STEP per call.
      a MISS (accuracy below CONFIRMED_AT) lowers it by MISS_STEP x (1 - accuracy) x stated confidence: a source that said "90% sure" and was wrong is punished harder than one
        that said "55%" and was wrong. No stated confidence counts as 75%.
      a HIT raises it by a quarter of MISS_STEP x accuracy (it only restores a discount: the factor never goes above FACTOR_MAX).
    """
    old = _clamp_factor(old if _number(old) is not None else FACTOR_MAX)
    accuracy = min(1.0, max(0.0, _number(accuracy) or 0.0))
    stated = (confidence_pct if isinstance(confidence_pct, int) and not isinstance(confidence_pct, bool) and 0 <= confidence_pct <= 100 else 75) / 100
    if accuracy < CONFIRMED_AT:
        return _clamp_factor(old - MISS_STEP * (1.0 - accuracy) * stated)
    return _clamp_factor(old + MISS_STEP * 0.25 * accuracy)


def downgrade_claim(claim_pct: Any, factor: Any) -> dict[str, Any]:
    """
    How a claim's stated confidence looks once its source's learned reliability factor is applied: effective = claim x factor (the factor is at most 1.0, so a claim is never RAISED). PURE.
    The source's BASE weight (peer reviewed, blog ...) is already inside app.memory.controller.confidence(), so it is deliberately not applied here a second time.
    Returns {"claimed_pct", "factor", "effective_pct", "band_before", "band_after", "downgraded"}; the bands are the memory controller's (High >= 75, Medium >= 50).
    """
    claimed = int(claim_pct) if isinstance(claim_pct, int) and not isinstance(claim_pct, bool) and 0 <= claim_pct <= 100 else None
    fac = _clamp_factor(_number(factor) if _number(factor) is not None else FACTOR_MAX)
    effective = None if claimed is None else min(claimed, int(math.floor(claimed * fac + 0.5)))
    return {"claimed_pct": claimed, "factor": fac, "effective_pct": effective, "band_before": ctl.confidence_band(claimed), "band_after": ctl.confidence_band(effective),
            "downgraded": effective is not None and effective < claimed}


# ----------------------------------------------------------------------------------------------------------- write gating (pure)
def should_save_memory(query_type: Any, agent_id: Any = None, content: Any = None, salience_floor: Any = None) -> bool:
    """
    The write gate: may this agent write to EPISODIC memory? PURE (no database, no model); never raises; the module function behind MemoryController.should_save_memory.
    ``salience_floor`` (optional, the Gaussian Optimizer's tuned salience_threshold): the lowest salience a call-time write may have. It can only RAISE the bar above the policy's own
    reject_below (0.30), never lower it; None, or a value that is not a number, means the policy floor, exactly as before.
      * routine_code, chitchat, factual: False (a routine edit or small talk is not a lesson: "Routine file edits never reach save_memory"; a factual answer is not a lesson either)
      * analytical: False (an analysis may RECALL but not write, the Phase 1 tool policy)
      * strategic: True, and when ``content`` is given, also only if it is not itself routine (app.memory.controller.salience at or above its reject floor)
      * ``content`` None means PLAN TIME ("may this agent write at all for this kind of request?"): the Chief of Staff asks this before any agent runs, when no content exists yet.
        An empty or non-text content is a call-time question with nothing to save: False.
      * an unknown query type or agent: False (fail CLOSED: a label this gate has never seen is not a reason to write)
    The executives' own gate (app/memory/controller.py: salience, probation, kill switch) still runs after this one; this decides only whether the call may be MADE.
    """
    try:
        if query_type not in QUERY_TYPES or not isinstance(agent_id, str) or not live_registry.is_known(agent_id):
            return False
        if query_type not in WRITE_ALLOWED_TYPES:
            return False
        if content is None:
            return True  # plan time: the type and the agent are what can be judged
        if isinstance(content, dict):
            title, insight, context = content.get("title"), content.get("insight"), content.get("context")
        else:
            title, insight, context = "", content, ""
        if not isinstance(insight, str) or not insight.strip():
            return False  # nothing to save
        floor = ctl.POLICY["write"]["reject_below"]
        if isinstance(salience_floor, (int, float)) and not isinstance(salience_floor, bool) and math.isfinite(salience_floor):
            floor = max(floor, float(salience_floor))  # tuned values only ever tighten the gate
        return ctl.salience(str(title or ""), insight, str(context or "")).score >= floor
    except Exception as exc:  # fail OPEN on the gate's own bug for a strategic request, as app/memory/controller.py does: a real lesson is never lost to a gate fault
        logger.error("memory_controller: the write gate failed (%s)", type(exc).__name__)
        return query_type in WRITE_ALLOWED_TYPES



# ----------------------------------------------------------------------------------------------------------- default data sources (blocking; the learning cycle runs in a worker thread)
def _log_only(entry: dict[str, Any]) -> None:
    logger.info("orchestration memory: %s", json.dumps(entry, sort_keys=True, default=str)[:1500])


def _pool_episodes_sync() -> list[dict[str, Any]]:
    """
    The shared executive pool's raw episodes: ACTIVE rows the executives saved themselves (sourceType user_interaction), never a person's own (CEO) lessons, and ONLY the pool's
    rows (ownerId NULL, B-054). A memory that belongs to one user (ownerId set) is never distilled into a rule that is served to every Enterprise and Consultation user, and is never
    archived by this job. Before the add_user_isolation_to_memory migration every row is the pool's, so a missing column (Postgres 42703) falls back to the unscoped read, which is then the
    same set. Any other database error is raised (fetch_pool_episodes turns it into no episodes).
    """
    marks = ",".join(["%s"] * len(PROTECTED_ROLES))
    select = ('SELECT "vectorId","role","title","insight","context","createdAt" FROM "ExecutiveMemory" '
              f'WHERE "status" = %s AND "sourceType" = %s AND "role" NOT IN ({marks})')
    tail = ' ORDER BY "createdAt","vectorId" LIMIT %s'
    params = ("active", "user_interaction", *PROTECTED_ROLES, MAX_EPISODES_READ)
    for scoped in (True, False):
        try:
            with db.transaction() as conn:  # a failed statement aborts its transaction, so the fallback gets a new one
                cur = conn.cursor()
                cur.execute(select + (' AND "ownerId" IS NULL' if scoped else "") + tail, params)
                return db.fetch_all(cur)
        except Exception as exc:
            if not scoped or not ctl._undefined_column(exc):
                raise
    return []


def fetch_pool_episodes(user_id: str) -> list[dict[str, Any]]:
    """Raw episodes for an OWNER. Only the executive pool has an episode source (and only its own rows: ownerId NULL), so any other owner gets [] and distils nothing: a tenant is
    never handed the pool's rows, and the pool never swallows a tenant's. [] when the database is unavailable (never raises)."""
    if user_id != POOL_USER_ID or not db.is_configured():
        return []
    try:
        return _pool_episodes_sync()
    except Exception as exc:
        logger.error("memory_controller: the episodes could not be read (%s)", type(exc).__name__)
        _default_audit({"decision": "episodes_read_failed", "owner": user_id, "error": type(exc).__name__})  # a failed read is not "nothing to distil": it leaves an audit row
        return []


def _stale_pool_sync(cutoff: datetime, limit: int) -> list[dict[str, Any]]:
    """
    The shared pool's ACTIVE raw episodes that are older than ``cutoff``: sourceType user_interaction, never a CEO lesson, ONLY the pool's rows (ownerId NULL), oldest first, at most ``limit``.
    "Older" counts from the later of creation and last verification (the epistemic recency rule). A database without a newer migration falls back one step at a time: no lastVerifiedAt
    (the age is then the creation date), then no ownerId (every row is then the pool's, B-054). Any other database error is raised.
    """
    marks = ",".join(["%s"] * len(PROTECTED_ROLES))
    select = f'SELECT "vectorId","role","createdAt" FROM "ExecutiveMemory" WHERE "status" = %s AND "sourceType" = %s AND "role" NOT IN ({marks})'
    tail = ' ORDER BY "createdAt","vectorId" LIMIT %s'
    clauses = (' AND "ownerId" IS NULL AND COALESCE("lastVerifiedAt","createdAt") < %s', ' AND "ownerId" IS NULL AND "createdAt" < %s', ' AND "createdAt" < %s')
    params = ("active", "user_interaction", *PROTECTED_ROLES, db.naive_utc(cutoff), limit)
    for position, clause in enumerate(clauses):
        try:
            with db.transaction() as conn:  # a failed statement aborts its transaction, so each fallback gets a new one
                cur = conn.cursor()
                cur.execute(select + clause + tail, params)
                return db.fetch_all(cur)
        except Exception as exc:
            if position == len(clauses) - 1 or not ctl._undefined_column(exc):
                raise
    return []


def fetch_stale_pool_episodes(user_id: str, now: datetime) -> list[dict[str, Any]]:
    """Stale raw episodes for an OWNER. Only the executive pool has a source (a tenant's rows are never read here), so any other owner gets []. [] with no database. RAISES on a database
    error, unlike fetch_pool_episodes: decay_stale_episodes turns that into an audit row, so a failed read is never mistaken for nothing to decay."""
    if user_id != POOL_USER_ID or not db.is_configured():
        return []
    return _stale_pool_sync(now - timedelta(days=DECAY_AFTER_DAYS), MAX_DECAY_PER_CYCLE)


def _farm_outcome_sync(metric: dict[str, Any], start: datetime, end: datetime) -> Any:
    site = metric.get("site")
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "value","valueText" FROM "FarmRecord" WHERE "kind" = %s AND "parameter" = %s' + (' AND "site" = %s' if site else "")
                    + ' AND "recordedAt" >= %s AND "recordedAt" < %s ORDER BY "recordedAt" LIMIT 1',
                    (metric["kind"], metric["parameter"], *([site] if site else []), db.naive_utc(start), db.naive_utc(end)))
        rows = db.fetch_all(cur)
    if not rows:
        return None
    return rows[0]["value"] if rows[0].get("value") is not None else rows[0].get("valueText")


def fetch_farm_outcome(prediction: dict[str, Any], window_days: int = 7) -> Any:
    """The first farm record for the prediction's metric on or after its resolution date (within ``window_days``): the 'incoming farm data' a prediction is resolved against. None
    when the prediction has no metric, the database is unavailable, or no record has arrived yet (the prediction then simply stays open). Never raises."""
    metric = prediction.get("metric") if isinstance(prediction, dict) else None
    due = naive_utc(prediction.get("resolution_date")) if isinstance(prediction, dict) else None
    if not isinstance(metric, dict) or due is None or not db.is_configured():
        return None
    try:
        return _farm_outcome_sync(metric, due, due + timedelta(days=window_days))
    except Exception as exc:
        logger.error("memory_controller: the farm outcome could not be read (%s)", type(exc).__name__)
        return None


def _archive_default(vector_id: str, actor: str, reason: str) -> bool:
    """SOFT archive through the executives' own controller (status 'archived', audited, never a DELETE). True when the row is archived."""
    result = _run_sync(ctl.archive(vector_id, actor, reason, by_vector_id=True))
    return bool(result.get("ok"))


def _valid_metric(metric: Any) -> dict[str, str] | None:
    if not isinstance(metric, dict):
        return None
    kind, parameter, site = _text(metric.get("kind"), 60), _text(metric.get("parameter"), 80), _text(metric.get("site"), 80)
    return None if not kind or not parameter else {"kind": kind, "parameter": parameter, **({"site": site} if site else {})}


def _entry_to_row(prediction_id: str, entry: dict[str, Any], checked_condition: dict[str, Any] | None, checked_metric: dict[str, str] | None, stored: Any,
                   pct: int | None, due: datetime) -> PredictionRow:
    """
    The TYPED Postgres columns for one prediction ENTRY (the business-layer dict record_prediction already builds): a thin, advisory view for
    GET /api/admin/prediction-stats and simple filtering. ``entry`` itself -- the real source of truth for every rule this module enforces --
    travels unchanged as ``context``. PURE.
    """
    tagged_unit = _text((entry.get("metadata") or {}).get("unit"), 20) if isinstance(entry.get("metadata"), dict) else None
    if checked_condition is not None:
        kind, predicted_value, unit, threshold = "threshold", checked_condition["threshold"], checked_condition.get("unit") or tagged_unit, checked_condition["threshold"]
    elif _number(stored) is not None:
        kind, predicted_value, unit, threshold = "target", float(stored), tagged_unit, None
    else:  # a plain bool or a short label: not reachable through prediction_tools.py today, but the lower-level API still accepts it
        kind, predicted_value, unit, threshold = "trend", (1.0 if stored is True else 0.0), None, None
    metric = (checked_metric or {}).get("parameter") or "unspecified"
    return PredictionRow(id=prediction_id, agent_role=entry.get("agent_id") or "unknown", prediction_type=kind, metric=metric,
                         predicted_value=predicted_value, unit=unit, threshold=threshold, target_date=due, status="open",
                         confidence=float(pct) if pct is not None else None, context=entry)


def _default_audit(entry: dict[str, Any]) -> None:
    """Log the decision and, when a database is configured, write it to AdminAuditLog (action orchestration_memory; never memory text). Blocking. NEVER raises."""
    _log_only(entry)
    if not db.is_configured():
        return
    try:
        with db.transaction() as conn:
            conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                                  (AUDIT_ACTOR, AUDIT_ACTION, AUDIT_TARGET, str(entry.get("prediction_id") or entry.get("source") or entry.get("owner") or "memory")[:60], db.json_param(entry)))
    except Exception as exc:
        logger.error("memory_controller: the decision could not be written to the audit trail (%s)", type(exc).__name__)


# ----------------------------------------------------------------------------------------------------------- the controller
class MemoryController:
    """
    The orchestration memory controller (see the module note). Every data source is injectable so it is tested with no database and no model:
      store       a ParamStore (optimization_engine; the default is a PgParamStore: ``rules`` and ``sources`` in Postgres, JSON file fallback; NOT predictions: see ``predictions`` below)
      predictions a prediction_store module (or a fake with the same five functions) PERSISTING one Prediction row in Postgres: record_prediction,
                  get_prediction, get_open_predictions, get_predictions_due, resolve_prediction, update_context, expire_prediction, count_open_predictions,
                  get_prediction_stats (default: app.governance.prediction_store, the real table)
      episodes    callable(owner) -> raw episode rows                     (default: the executive pool in ExecutiveMemory)
      outcome     callable(prediction) -> the actual value, or None       (default: the first matching FarmRecord on or after the resolution date)
      archiver    callable(vector_id, actor, reason) -> bool              (default: app.memory.controller.archive: a SOFT archive)
      stale_episodes callable(owner, now) -> stale raw episode rows       (default: the pool's active rows older than DECAY_AFTER_DAYS; it RAISES on a database error)
      audit       callable(entry)                                         (default: a log line, plus AdminAuditLog when a database is configured)
    """

    def __init__(self, store: Any = None, episodes: Callable[[str], list[dict[str, Any]]] | None = None, outcome: Callable[[dict[str, Any]], Any] | None = None,
                 archiver: Callable[[str, str, str], bool] | None = None, audit: Callable[[dict[str, Any]], None] | None = None,
                 predictions: Any = None, stale_episodes: Callable[[str, datetime], list[dict[str, Any]]] | None = None) -> None:
        if store is None:
            from app.orchestration.optimization_engine import default_store  # imported here: that module imports this one

            store = default_store()  # rules and source weights in Postgres (JSON file fallback); see optimization_engine.PgParamStore
        self.store = store
        self.predictions = predictions or default_predictions
        self._episodes = episodes or fetch_pool_episodes
        self._outcome = outcome or fetch_farm_outcome
        self._archiver = archiver or _archive_default
        self._stale = stale_episodes or fetch_stale_pool_episodes
        self._audit = audit or _default_audit

    def record(self, decision: str, **facts: Any) -> dict[str, Any]:
        """One decision, with the numbers behind it, to the audit trail (never memory text). Never raises."""
        entry = {"decision": decision, "at": datetime.now(timezone.utc).isoformat(), **facts}
        try:
            self._audit(entry)
        except Exception as exc:
            logger.error("memory_controller: an audit sink failed (%s)", type(exc).__name__)
        return entry

    # --- step 1a: the write gate
    def should_save_memory(self, query_type: Any, agent_id: Any = None, content: Any = None, salience_floor: Any = None) -> bool:
        """The write gate (see the module function should_save_memory, including the optional tuned ``salience_floor``). A False is logged with the exact line the brief asks for."""
        # The floor goes down ONLY when there is one, so with nothing tuned this is exactly the three-argument call it always was.
        allowed = should_save_memory(query_type, agent_id, content) if salience_floor is None else should_save_memory(query_type, agent_id, content, salience_floor)
        if not allowed:
            logger.info(GATE_LOG_MESSAGE.format(query_type=query_type))
        return allowed

    # --- predictions: store one
    def record_prediction(self, user_id: Any, claim: Any, predicted: Any, resolution_date: Any, source_id: Any, *, tier: Any, tolerance: Any = None, metric: Any = None,
                          confidence_pct: Any = None, agent_id: Any = None, now: Any = None, condition: Any = None, measurable_outcome: Any = None, query_id: Any = None,
                          metadata: Any = None) -> str:
        """
        Store a prediction with a RESOLUTION DATE and a MEASURABLE outcome. ``predicted`` is a bool, a number (then ``tolerance``, an absolute error > 0, is required) or a short label;
        ``metric`` ({kind, parameter, site?}) says which FarmRecord resolves it (omit it when a person will supply the outcome); ``source_id`` is the knowledge source whose weight the
        result will move. Raises MemoryControlError for a bad argument, a tier below Enterprise, a date that is not in the future (or is further away than max_resolution_days(tier): 730 days, 3650 for consultation and internal) or a full queue.
        Returns the id. In SHADOW mode nothing is stored (the id has a 'shadow-' prefix); in OFF mode it raises.

        A THRESHOLD prediction ("Ammonia < 1.0 mg/L") passes ``condition`` ({operator, threshold, unit?}) and ``predicted`` True (or None): the stored prediction is "this will hold" and
        ``resolve_prediction`` turns the measured number into held / did not hold. ``measurable_outcome`` is the outcome as the agent wrote it, kept as text; ``query_id`` is the answer the
        prediction came from; ``metadata`` is a bounded dict of tags (the agent's confidence, the sources used), cleaned by _clean_metadata. All of them are stored with the prediction.
        """
        current = mode()
        if current == "off":
            raise MemoryControlError("the memory controller is switched off")
        if not prediction_tier_allowed(tier):
            raise MemoryControlError("predictive memory is available on the enterprise and consultation tiers (and the founder's internal console)")
        moment, due = _now(now), naive_utc(resolution_date)
        who, text, source = _text(user_id), _text(claim, MAX_CLAIM_CHARS), _text(source_id)
        if not who or not text or not source:
            raise MemoryControlError("a prediction needs a user, a claim and the source it rests on")
        horizon = max_resolution_days(tier)
        if due is None or due <= moment or due > moment + timedelta(days=horizon):
            raise MemoryControlError(f"the resolution date must be in the future and within {horizon} days")
        checked_condition = _valid_condition(condition) if condition is not None else None
        if condition is not None and checked_condition is None:
            raise MemoryControlError("the condition needs an operator (<, <=, > or >=) and a numeric threshold")
        if checked_condition is not None:
            if predicted is not None and predicted is not True:
                raise MemoryControlError("a threshold prediction states that the condition WILL hold: predicted must be true (or left out)")
            stored: Any = True
        elif isinstance(predicted, bool):
            stored = predicted
        elif _number(predicted) is not None:
            if _number(tolerance) is None or _number(tolerance) <= 0:
                raise MemoryControlError("a numeric prediction needs a tolerance greater than zero: without one the outcome is not measurable")
            stored = _number(predicted)
        elif _text(predicted, 100):
            stored = _text(predicted, 100)
        else:
            raise MemoryControlError("the predicted outcome must be true/false, a number or a short label")
        checked = _valid_metric(metric) if metric is not None else None
        if metric is not None and checked is None:
            raise MemoryControlError("the metric needs a kind and a parameter")
        pct = confidence_pct if isinstance(confidence_pct, int) and not isinstance(confidence_pct, bool) and 0 <= confidence_pct <= 100 else None
        prediction_id = ("shadow-" if current == "shadow" else "") + "pred-" + uuid.uuid4().hex[:16]
        entry = {"id": prediction_id, "user_id": who, "tier": normalize_tier(tier), "claim": text, "predicted": stored, "tolerance": _number(tolerance), "metric": checked,
                 "source_id": source, "confidence_pct": pct, "agent_id": _text(agent_id, 40), "created_at": moment.isoformat(), "resolution_date": due.isoformat(), "status": "open"}
        if checked_condition is not None:
            entry["condition"] = checked_condition
        if _text(measurable_outcome, MAX_CLAIM_CHARS):
            entry["measurable_outcome"] = _text(measurable_outcome, MAX_CLAIM_CHARS)
        if _text(query_id):
            entry["query_id"] = _text(query_id)
        extra = _clean_metadata(metadata)
        if extra:
            entry["metadata"] = extra
        if current == "shadow":
            self.record("shadow_prediction", prediction_id=prediction_id, source=source, resolution_date=due.isoformat())
            return prediction_id
        try:
            if self.predictions.count_open_predictions() >= MAX_OPEN_PREDICTIONS:
                raise MemoryControlError(f"{MAX_OPEN_PREDICTIONS} predictions are already waiting to be resolved")
            row = _entry_to_row(prediction_id, entry, checked_condition, checked, stored, pct, due)
            self.predictions.record_prediction(row)
        except MemoryControlError:
            raise
        except Exception as exc:
            raise MemoryControlError(f"the prediction could not be stored ({type(exc).__name__})") from exc
        self.record("prediction_recorded", prediction_id=prediction_id, source=source, resolution_date=due.isoformat(), numeric=_number(stored) is not None)
        return prediction_id

    def tag_confidence(self, prediction_id: Any, confidence_pct: Any) -> bool:
        """
        Attach the confidence the FINISHED answer stated (0-100) to an OPEN prediction that has none yet. The answer's confidence is only known after the answer is written, which is
        after the tool stored the prediction, so the agent layer calls this once. Returns True when it was stored. It never overwrites a confidence and never touches a resolved,
        expired or shadow prediction, so a source cannot be re-weighted by editing history. Never raises.
        """
        pct = confidence_pct if isinstance(confidence_pct, int) and not isinstance(confidence_pct, bool) and 0 <= confidence_pct <= 100 else None
        if pct is None or not isinstance(prediction_id, str) or prediction_id.startswith("shadow-") or mode() != "on":
            return False
        try:
            row = self.predictions.get_prediction(prediction_id)
            entry = row.context if row is not None else None
            if row is None or row.status != "open" or not isinstance(entry, dict) or entry.get("confidence_pct") is not None:
                return False
            entry["confidence_pct"] = pct
            entry["metadata"] = {**(entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}), "confidence_tagged": True}
            done = self.predictions.update_context(prediction_id, entry, confidence=float(pct))
        except Exception as exc:
            logger.error("memory_controller: a confidence could not be tagged (%s)", type(exc).__name__)
            return False
        if done:
            self.record("prediction_confidence_tagged", prediction_id=prediction_id, confidence_pct=pct)
        return bool(done)

    def get_prediction(self, prediction_id: Any) -> dict[str, Any] | None:
        if not isinstance(prediction_id, str):
            return None
        try:
            row = self.predictions.get_prediction(prediction_id)
        except Exception as exc:
            logger.error("memory_controller: a prediction could not be read (%s)", type(exc).__name__)
            return None
        return copy.deepcopy(row.context) if row is not None and isinstance(row.context, dict) else None

    def due_predictions(self, now: Any = None, limit: int = MAX_PER_CYCLE) -> list[dict[str, Any]]:
        """Predictions whose RESOLUTION DATE HAS PASSED and that still need work: OPEN ones, plus RESOLVED ones whose weight update never ran (a crash between the two steps).
        Oldest first, at most ``limit``. A prediction before its date is never returned."""
        moment = _now(now)
        rows = self.predictions.get_predictions_due(moment, ("open", "resolved_correct", "resolved_incorrect"))
        found = [copy.deepcopy(row.context) for row in rows if isinstance(row.context, dict) and
                 (row.context.get("status") == "open" or (row.context.get("status") == "resolved" and not row.context.get("weight_applied")))]
        return sorted(found, key=lambda e: (e["resolution_date"], e["id"]))[:limit]

    def outcome_for(self, prediction: dict[str, Any]) -> Any:
        """The actual value for a prediction from the farm data (None until a record has arrived). Never raises."""
        try:
            return self._outcome(prediction)
        except Exception as exc:
            logger.error("memory_controller: the outcome lookup failed (%s)", type(exc).__name__)
            return None

    # --- step 1c: resolve
    def resolve_prediction(self, prediction_id: Any, actual_outcome: Any, now: Any = None) -> float:
        """
        Compare a stored prediction with what really happened and return its ACCURACY SCORE, 0.0 to 1.0 (see score_prediction). Raises UnknownPrediction for an id that is not stored,
        PredictionNotDue BEFORE its resolution date (nothing is resolved early), and MemoryControlError when the outcome cannot be compared (the prediction stays open). A prediction
        resolves ONCE: asking again returns the same score and changes nothing. In SHADOW mode the score is computed and returned but nothing is stored. It does NOT move any source
        weight: pass the score to update_epistemic_weight (the learning cycle does).
        """
        if mode() == "off":
            raise MemoryControlError("the memory controller is switched off")
        entry = self.get_prediction(prediction_id)
        if entry is None:
            raise UnknownPrediction("no prediction has this id")
        if entry.get("status") == "resolved":
            return float(entry["accuracy"])
        if entry.get("status") != "open":
            raise MemoryControlError(f"the prediction is {entry.get('status')} and cannot be resolved")
        moment, due = _now(now), naive_utc(entry["resolution_date"])
        if due is None or moment < due:
            raise PredictionNotDue(f"the resolution date is {entry['resolution_date']}: it has not passed")
        held = condition_holds(entry.get("condition"), actual_outcome) if entry.get("condition") else None
        if entry.get("condition") and held is None:  # a threshold claim is judged only on a measured NUMBER: a label or a bool says nothing about it
            raise MemoryControlError("the actual outcome cannot be compared with the prediction's condition (it needs a measured number)")
        accuracy = score_prediction(entry["predicted"], held if held is not None else actual_outcome, entry.get("tolerance"))
        if accuracy is None:
            raise MemoryControlError("the actual outcome cannot be compared with the prediction (a different kind of value, or no tolerance)")
        if mode() == "shadow":
            self.record("shadow_resolution", prediction_id=prediction_id, accuracy=accuracy, source=entry["source_id"])
            return accuracy
        shown = actual_outcome if isinstance(actual_outcome, (bool, int, float)) else str(actual_outcome)[:100]
        entry.update(status="resolved", accuracy=accuracy, actual=shown, resolved_at=moment.isoformat(), weight_applied=False)
        try:
            ok = self.predictions.resolve_prediction(prediction_id, _number(shown), "resolved_correct" if accuracy >= CONFIRMED_AT else "resolved_incorrect", context=entry)
        except Exception as exc:
            raise MemoryControlError(f"the prediction could not be resolved ({type(exc).__name__})") from exc
        if not ok:  # resolved by a concurrent call between our read and this write: that call's result stands
            logger.warning("memory_controller: prediction %s was already resolved by another caller", prediction_id)
        self.record("prediction_resolved", prediction_id=prediction_id, source=entry["source_id"], accuracy=accuracy, claimed_confidence=entry.get("confidence_pct"))
        return accuracy

    # --- step 1d: move a source's weight
    def update_epistemic_weight(self, source_id: Any, accuracy_score: Any, *, confidence_pct: Any = None, tier: Any = "enterprise", prediction_id: Any = None) -> dict[str, Any]:
        """
        Adjust the PREDICTION factor of a knowledge source from one accuracy score (adjusted_factor: a miss lowers it, more when the claim was confident; a hit nudges it back up; always
        within 0.7..1.0). The source's combined ``factor`` (what readers use) is the product of this and the reception factor the Phase 4 job keeps. Returns {source, applied, old_factor,
        new_factor, accuracy, reason}. ``prediction_id`` makes it idempotent: the same prediction moves a weight ONCE. Only ENTERPRISE and CONSULTATION; SHADOW computes and logs only.
        A bad score returns applied False with a reason; it never raises.
        """
        result: dict[str, Any] = {"source": _text(source_id), "applied": False, "old_factor": FACTOR_MAX, "new_factor": FACTOR_MAX, "accuracy": None, "reason": ""}
        current = mode()
        if current == "off":
            return {**result, "reason": "the memory controller is switched off"}
        if not prediction_tier_allowed(tier):
            return {**result, "reason": "epistemic calibration is available on the enterprise and consultation tiers (and the founder's internal console)"}
        label, score = _text(source_id), _number(accuracy_score)
        if not label or score is None or not 0.0 <= score <= 1.0:
            return {**result, "reason": "a source and an accuracy score between 0 and 1 are required"}
        result["accuracy"] = round(score, 4)
        outcome: dict[str, Any] = {}

        def change(data: dict[str, Any]) -> None:
            entry = data["sources"].get(label)
            old = apply_component(entry)
            if prediction_id is not None and isinstance(entry, dict) and prediction_id in (entry.get("applied_predictions") or []):
                outcome.update(already=True, old=old["prediction_factor"], new=old["prediction_factor"])
                return
            new_p = adjusted_factor(old["prediction_factor"], score, confidence_pct)
            done = list(old.get("applied_predictions") or [])
            if prediction_id is not None:
                done = (done + [prediction_id])[-KEEP_RESOLVED:]
            updated = apply_component(old, prediction=new_p, applied_predictions=done, resolved=int(old.get("resolved") or 0) + 1,
                                      missed=int(old.get("missed") or 0) + (1 if score < CONFIRMED_AT else 0), updated_at=datetime.now(timezone.utc).isoformat())
            outcome.update(old=old["prediction_factor"], new=new_p, combined=updated["factor"])
            if current == "on":
                data["sources"][label] = updated
        self.store.update(change)
        if outcome.get("already"):
            return {**result, "old_factor": outcome["old"], "new_factor": outcome["new"], "reason": "this prediction already moved the weight"}
        result.update(old_factor=outcome["old"], new_factor=outcome["new"], applied=current == "on" and outcome["new"] != outcome["old"],
                      reason="calibrated from a resolved prediction" if current == "on" else "shadow mode: computed and logged, not stored")
        self.record("epistemic_weight_updated" if current == "on" else "shadow_weight_update", source=label, prediction_id=prediction_id, accuracy=result["accuracy"],
                    claimed_confidence=confidence_pct, old_factor=outcome["old"], new_factor=outcome["new"], combined_factor=outcome.get("combined"))
        return result

    def mark_weight_applied(self, prediction_id: Any) -> None:
        """Record that a RESOLVED prediction's weight update has run, so it is never applied twice. Postgres holds every resolved row (unlike the old
        JSON file, nothing needs pruning to stay small): KEEP_RESOLVED no longer bounds anything here."""
        try:
            row = self.predictions.get_prediction(prediction_id)
            entry = row.context if row is not None else None
            if row is None or row.status not in ("resolved_correct", "resolved_incorrect") or not isinstance(entry, dict) or entry.get("status") != "resolved":
                return
            entry["weight_applied"] = True
            self.predictions.update_context(prediction_id, entry)
        except Exception as exc:
            logger.error("memory_controller: the weight-applied flag could not be set (%s)", type(exc).__name__)

    def expire_stale(self, now: Any = None) -> list[str]:
        """Mark OPEN predictions whose resolution date passed more than EXPIRE_AFTER_DAYS ago with no outcome as expired (they move no weight: no data is not a miss). Returns their ids."""
        moment, expired = _now(now), []
        if mode() != "on":
            return expired
        try:
            for row in self.predictions.get_predictions_due(moment, ("open",)):
                if moment - row.target_date <= timedelta(days=EXPIRE_AFTER_DAYS):  # the exact same strict bound the JSON version used
                    continue
                entry = row.context if isinstance(row.context, dict) else {}
                entry.update(status="expired", expired_at=moment.isoformat())
                if self.predictions.expire_prediction(row.id, entry):
                    expired.append(row.id)
        except Exception as exc:
            logger.error("memory_controller: expiring stale predictions failed (%s)", type(exc).__name__)
            return expired
        for pid in expired:
            self.record("prediction_expired", prediction_id=pid, reason=f"no outcome arrived within {EXPIRE_AFTER_DAYS} days of the resolution date")
        return expired

    def source_factor(self, source_id: Any) -> float:
        """The COMBINED learned factor for a source (reception x prediction), 1.0 when none. Always within FACTOR_MIN..FACTOR_MAX. Reads the file only; never raises."""
        try:
            entry = self.store.load()["sources"].get(source_id)
            return apply_component(entry)["factor"] if isinstance(entry, dict) else FACTOR_MAX
        except Exception:
            return FACTOR_MAX

    # --- step 1b: consolidate
    def consolidate_episodes(self, user_id: Any, tier: Any = "enterprise", now: Any = None) -> str:
        """
        The scheduled consolidation: take an OWNER's raw episodes, group the similar ones (app.memory.controller.cluster_episodes) and distil each group of MIN_EPISODES or more into ONE rule
        (distill_rule). Returns a plain-text report. Only ENTERPRISE and CONSULTATION. NOTHING IS EVER DELETED. Per cluster, in this order: (1) the rule is SAVED to the rules store;
        (2) only then, and only when ORCHESTRATION_MEMORY_ARCHIVE is on, each raw episode is ARCHIVED (a soft status change through the executives' controller, audited). The rule is
        what is served to agents (rules_for); the archived episodes stay in the database. SHADOW and an unset archive switch change nothing about the episodes; shadow also saves no rule.
        A CEO's own lessons are never touched. Never raises.
        """
        current, owner = mode(), _text(user_id)
        if current == "off":
            return "Memory consolidation did not run: the memory controller is switched off. Nothing was changed."
        if not owner:
            return "Memory consolidation did not run: no user was given. Nothing was changed."
        if not tier_allowed(tier):
            return "Memory consolidation is available on the enterprise and consultation tiers. Nothing was changed."
        try:
            rows = [r for r in (self._episodes(owner) or []) if isinstance(r, dict) and str(r.get("role") or "").upper() not in PROTECTED_ROLES]
            clusters = [c for c in ctl.cluster_episodes(rows) if len(c["members"]) >= MIN_EPISODES][:MAX_CLUSTERS]
        except Exception as exc:
            logger.error("memory_controller: consolidation could not read the episodes (%s)", type(exc).__name__)
            return "Memory consolidation could not read the episodes. Nothing was changed."
        archiving = current == "on" and archive_enabled()
        saved = archived = failed = 0
        lines = []
        for cluster in clusters:
            signatures = sorted(str(m["vectorId"]) for m in cluster["members"])
            text, rid = distill_rule(cluster["members"]), rule_id(owner, signatures)
            lines.append(f"- {cluster['role']}: '{text}'")
            if current != "on":
                continue
            try:
                self.store.update(lambda data, rid=rid, text=text, cluster=cluster, signatures=signatures: self._save_rule(data, owner, rid, text, cluster["role"], signatures, now))
                saved += 1  # (1) the rule is saved FIRST
            except MemoryControlError as exc:
                failed += 1
                lines[-1] += f" [not saved: {exc}]"
                continue
            if archiving:
                ok, bad = self._archive_members(signatures, rid)  # (2) then, and only then, the raw episodes are archived (soft)
                archived, failed = archived + ok, failed + bad
        verb = "distilled" if current == "on" else "WOULD distil (shadow mode: nothing saved, nothing archived)"
        self.record("episodes_consolidated", owner=owner, mode=current, considered=len(rows), clusters=len(clusters), rules_saved=saved, archived=archived, failed=failed,
                    archive_enabled=archiving)
        if not clusters:
            return f"Memory consolidation: nothing to distil ({len(rows)} episodes compared; no group of {MIN_EPISODES} or more is similar enough). Nothing was changed."
        if archiving:
            tail = f"\n{saved} rule(s) saved; {archived} raw episode(s) archived (kept, never deleted)" + (f"; {failed} could not be archived and stay active." if failed else ".")
        elif current == "on":
            tail = f"\n{saved} rule(s) saved. The raw episodes were NOT archived (set {ARCHIVE_ENV}=on to archive them; they are never deleted)."
        else:
            tail = ""
        return f"Memory consolidation {verb} {len(clusters)} rule(s) from {len(rows)} episodes:\n" + "\n".join(lines) + tail

    # --- step 1c: decay
    def decay_stale_episodes(self, user_id: Any = POOL_USER_ID, tier: Any = "enterprise", now: Any = None) -> dict[str, Any]:
        """
        The scheduled DECAY (Doctrine 7.3): soft-ARCHIVE an OWNER's raw episodes older than DECAY_AFTER_DAYS, so the table does not grow without end. Only the shared pool has a source
        (any other owner has none: a user's own rows are never read), only ENTERPRISE and CONSULTATION (the same gate as consolidation), never a CEO lesson. NOTHING IS DELETED: each row's status
        becomes 'archived' through the executives' controller (audited, the row and its vector stay), and a rule distilled from it keeps its ``source_vector_ids``. It archives only with
        ORCHESTRATION_MEMORY on AND ORCHESTRATION_MEMORY_DECAY on; otherwise it REPORTS what it would archive (``preview``). At most MAX_DECAY_PER_CYCLE per call. A failed read is an audit row
        (episodes_decay_failed), never a silent "nothing to do". Never raises. Returns {ran, mode, preview, stale, archived, failed, reason}.
        """
        current, owner = mode(), _text(user_id)
        result: dict[str, Any] = {"ran": False, "mode": current, "preview": True, "stale": 0, "archived": 0, "failed": 0, "reason": ""}
        if current == "off":
            return {**result, "reason": "the memory controller is switched off"}
        if not owner:
            return {**result, "reason": "no owner was given"}
        if not tier_allowed(tier):
            return {**result, "reason": "memory decay is available on the enterprise and consultation tiers"}
        moment = _now(now)
        try:
            rows = [r for r in (self._stale(owner, moment) or []) if isinstance(r, dict) and r.get("vectorId") and str(r.get("role") or "").upper() not in PROTECTED_ROLES][:MAX_DECAY_PER_CYCLE]
        except Exception as exc:
            logger.error("memory_controller: the stale episodes could not be read (%s)", type(exc).__name__)
            self.record("episodes_decay_failed", owner=owner, error=type(exc).__name__)
            return {**result, "reason": "the stale episodes could not be read"}
        archiving = current == "on" and decay_enabled()
        archived = failed = 0
        if archiving:
            for row in rows:
                try:
                    done = self._archiver(str(row["vectorId"]), "chief_of_staff", f"decayed: older than {DECAY_AFTER_DAYS} days")
                except Exception as exc:
                    logger.error("memory_controller: archiving a stale episode failed (%s)", type(exc).__name__)
                    done = False
                archived, failed = archived + (1 if done else 0), failed + (0 if done else 1)
        result.update(ran=True, preview=not archiving, stale=len(rows), archived=archived, failed=failed, reason="" if archiving else
                      ("shadow mode: nothing archived" if current != "on" else f"{DECAY_ENV} is not on: nothing archived"))
        self.record("episodes_decayed", owner=owner, mode=current, stale=len(rows), archived=archived, failed=failed, decay_enabled=archiving, older_than_days=DECAY_AFTER_DAYS)
        return result

    @staticmethod
    def _save_rule(data: dict[str, Any], owner: str, rid: str, text: str, role: str, signatures: list[str], now: Any) -> None:
        """Add or refresh one rule inside a store update. The SAME cluster gives the same id, so a retry refreshes it. Raises MemoryControlError when the owner's rule quota is full."""
        if rid not in data["rules"] and sum(1 for r in data["rules"].values() if isinstance(r, dict) and r.get("owner") == owner) >= MAX_RULES_PER_OWNER:
            raise MemoryControlError(f"{owner} already holds {MAX_RULES_PER_OWNER} rules")
        previous = data["rules"].get(rid) if isinstance(data["rules"].get(rid), dict) else {}
        data["rules"][rid] = {**previous, "id": rid, "owner": owner, "role": role, "rule": text, "episodes": len(signatures), "source_vector_ids": signatures, "status": "active",
                              "created_at": previous.get("created_at") or _now(now).isoformat(), "updated_at": _now(now).isoformat()}

    def _archive_members(self, signatures: list[str], rid: str) -> tuple[int, int]:
        """Soft-archive each raw episode of a cluster whose rule is already saved. Returns (archived, failed). A failure leaves that episode ACTIVE (never lost); the next cycle retries."""
        archived = failed = 0
        for signature in signatures:
            try:
                done = self._archiver(signature, "chief_of_staff", f"consolidated into {rid}")
            except Exception as exc:
                logger.error("memory_controller: archiving an episode failed (%s)", type(exc).__name__)
                done = False
            archived, failed = archived + (1 if done else 0), failed + (0 if done else 1)
        return archived, failed

    def rules_for(self, tier: Any, owner: Any = POOL_USER_ID, query_words: set[str] | None = None, limit: int = MAX_RULES_SERVED) -> list[dict[str, Any]]:
        """The distilled rules that may be SERVED to an agent: ENTERPRISE and CONSULTATION only, ACTIVE rules of this owner only, best match first when ``query_words`` is given.
        Each is {id, rule, episodes, role}; the raw episodes are not returned. [] in off mode and for any other tier. Never raises."""
        try:
            if mode() == "off" or not tier_allowed(tier):
                return []
            rules = [r for r in self.store.load()["rules"].values() if isinstance(r, dict) and r.get("status") == "active" and r.get("owner") == owner]
            hits = (lambda r: len(query_words & set(_WORD.findall(str(r.get("rule", "")).lower())))) if query_words else (lambda r: 0)
            if query_words:
                rules = [r for r in rules if hits(r) >= 1]
            rules.sort(key=lambda r: str(r.get("id")))
            rules.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)  # newest first ...
            rules.sort(key=lambda r: -hits(r))  # ... then best match first (a stable sort keeps the order above among equals)
            return [{"id": r["id"], "rule": r["rule"], "episodes": r.get("episodes"), "role": r.get("role")} for r in rules[: max(0, limit)]]
        except Exception as exc:
            logger.error("memory_controller: the rules could not be read (%s)", type(exc).__name__)
            return []


_controller: MemoryController | None = None
_controller_lock = threading.Lock()


def get_controller() -> MemoryController:
    """The process-wide controller (built on first use). Tests build their own MemoryController instead."""
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = MemoryController()
        return _controller

