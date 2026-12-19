"""
THE GAUSSIAN OPTIMIZER (the Optimizer Control Plane): tunes how much the platform retrieves and remembers, per tier and query type, from what past runs measured.

    opt = GaussianOptimizer()
    opt.record_outcome(params, relevance_score, token_cost, tier="enterprise", query_type="strategic")     one measured run
    opt.tune_parameters("enterprise", "strategic", current_params)                                          a suggestion, or "no change" with the reason

PARAMETERS (SPACE). RAG: top_k, chunk_size, similarity_threshold. Memory: salience_threshold (the episodic WRITE floor), decay_rate (how fast memories fade in consolidation).
chunk_size acts at INGESTION and decay_rate in consolidation: they are suggested and stored, but a request cannot change them. top_k and similarity_threshold act per request.

THE MODEL. Two Gaussian Processes over the same points (RBF kernel, fixed length scale, observation noise): one for relevance (0 to 1), one for token cost (units of COST_REF_TOKENS).
Utility = relevance - cost_weight * cost; cost_weight is per tier (Pro prizes speed, Consultation depth). Hyper-parameters are FIXED, not fitted: with a few dozen noisy points a fitted
length scale is mostly noise. A suggestion is judged against the CURRENT parameters through the posterior of the DIFFERENCE, so correlated uncertainty cancels.

SAFETY (enforced in code, in this order). 1. Nothing is suggested before MIN_OBSERVATIONS runs for that tier and query type. 2. A candidate stays within MAX_STEP of the current values and
inside the tier's bounds (top_k never above the tier's cap). 3. TIGHTEN OR PROVE IT: a cheaper setting is fine; one that raises predicted cost is allowed only when the tier may spend more AND
the relative relevance gain is at least MIN_GAIN_PER_COST times the relative cost rise AND the rise is at most MAX_COST_INCREASE. Pro never spends more. 4. Predicted relevance may not fall by
more than MAX_RELEVANCE_DROP. 5. P(new beats current) must exceed CONFIDENCE_REQUIRED (0.90). Otherwise: "no change", and the current parameters stand.

LIMITS. The 0.90 is a model probability under a Gaussian, fixed-hyper-parameter, independent-noise assumption, not a guarantee; runs are not independent draws of the future. State is one JSON
file, written atomically, kept to MAX_OBSERVATIONS per tier and query type, so the model learns across restarts. Pure Python (no numpy): a few dozen points.

DURABLE STATE (ENABLE_GAUSSIAN_RAG_OPTIMIZATION, default OFF). With the flag off nothing below applies and the optimizer is exactly what it was: a JSON file. With it on, an optional ``durable`` store
(governance/gaussian_state_store.py, handed in by the optimization engine: this module imports nothing from the governance layer) holds the observations and the harvest watermark in Postgres, and the
JSON file becomes the FALLBACK: Postgres is asked first and is the authority whenever it answers; a write it refuses goes to the file, so nothing is dropped. The flag also lets the platform's own
``internal`` tier (the CTO's) be tuned, under its own policy (INTERNAL_TIER_POLICY, never allowed to spend more); see policy_for and active_tiers. OPTIMIZED_TIERS and TIER_POLICY are NOT changed by the flag.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

OPTIMIZED_TIERS = ("pro", "enterprise", "consultation")
QUERY_TYPES = ("factual", "analytical", "strategic", "routine_code", "chitchat", "scientific")
STATE_PATH_ENV = "ORCHESTRATION_GAUSSIAN_PATH"

# name: (low, high, default, whole number?). Defaults are what the code uses today: retrieval.DEFAULT_TOP_K = 5, DEFAULT_CHUNK_SIZE = 500, no library threshold,
# memory POLICY write.reject_below = 0.30, a 90-day half-life = ln 2 / 90 per day.
SPACE: dict[str, tuple[float, float, float, bool]] = {
    "top_k": (1, 10, 5, True), "chunk_size": (200, 800, 500, True), "similarity_threshold": (0.0, 0.6, 0.0, False),
    "salience_threshold": (0.30, 0.70, 0.30, False), "decay_rate": (0.002, 0.030, 0.0077, False),
}
NAMES = tuple(SPACE)
RAG_KEYS = ("top_k", "chunk_size", "similarity_threshold")
MEMORY_KEYS = ("salience_threshold", "decay_rate")
# Which way is CHEAPER: -1 lower is cheaper (fewer tokens), +1 higher is cheaper (a stricter filter). decay_rate is not about tokens: it has no cheap direction (0).
CHEAPER = {"top_k": -1, "chunk_size": -1, "similarity_threshold": +1, "salience_threshold": +1, "decay_rate": 0}

# Per tier: how much a token costs against relevance, the most excerpts it may ask for, and whether it may ever spend more.
TIER_POLICY: dict[str, dict[str, Any]] = {
    "pro": {"cost_weight": 0.50, "max_top_k": 5, "may_spend_more": False},
    "enterprise": {"cost_weight": 0.20, "max_top_k": 8, "may_spend_more": True},
    "consultation": {"cost_weight": 0.10, "max_top_k": 10, "may_spend_more": True},
}

# The optional extension (see DURABLE STATE above). Read on every call, like the other switches: exactly on / true / 1 / yes turns it on, anything else (unset included) is OFF.
GAUSSIAN_RAG_ENV = "ENABLE_GAUSSIAN_RAG_OPTIMIZATION"
OPTIMIZER_MODE_ENV = "ORCHESTRATION_OPTIMIZER"  # the engine's own switch (off | shadow | on, default on, a typo means off): the extension is an ADDITIONAL gate on top of it
INTERNAL_TIER = "internal"  # the platform's own staff tier: the CTO is internal-only (api/cto.py COS_PILOT_TIER), so without this tier its retrieval records are never learned from
# Used ONLY while the flag is on. Enterprise's cost weight and top_k cap, but NEVER allowed to spend more: nothing has been learned for this tier yet, so it may only tighten until the data says otherwise.
INTERNAL_TIER_POLICY: dict[str, Any] = {"cost_weight": 0.20, "max_top_k": 8, "may_spend_more": False}

COST_REF_TOKENS = 4000.0
MIN_OBSERVATIONS = 20
MAX_OBSERVATIONS = 60
CONFIDENCE_REQUIRED = 0.90
MAX_STEP = 0.25  # of each parameter's range, per cycle
MAX_COST_INCREASE = 0.25  # relative, per cycle
MIN_GAIN_PER_COST = 1.0  # relative relevance gain needed per unit of relative cost increase
MAX_RELEVANCE_DROP = 0.05
MIN_UTILITY_GAIN = 0.01
LENGTH_SCALE = 0.5
NOISE_VAR = 0.0005  # the FLOOR on the noise variance (the real value is estimated from repeated runs, see estimate_noise)
MIN_SIGNAL_VAR = 0.01
STEP_FRACTIONS = (-1.0, -0.5, 0.5, 1.0)  # of MAX_STEP: 5 parameters x 4 moves = at most 20 candidates, which keeps the multiple-comparison correction below workable


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _optimizer_not_off() -> bool:
    """ORCHESTRATION_OPTIMIZER is not off: unset or blank is the default (on); shadow and on count; anything else, a typo included, is OFF. The same reading as the engine's own mode() (a test pins that they agree)."""
    value = os.getenv(OPTIMIZER_MODE_ENV)
    return True if value is None or not value.strip() else value.strip().lower() in ("shadow", "on")


def rag_flag_on() -> bool:
    """True only when ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on (default OFF) AND ORCHESTRATION_OPTIMIZER is not off. Read on every call. With the optimizer off the extension is off, whatever its own flag says."""
    return os.getenv(GAUSSIAN_RAG_ENV, "").strip().lower() in ("on", "true", "1", "yes") and _optimizer_not_off()


def policy_for(tier: Any) -> dict[str, Any] | None:
    """The tier's safety policy, or None for a tier that is not tuned. The three paid tiers always; ``internal`` only while the flag is on. Nothing is mapped: a tier is itself or it is unknown."""
    if not isinstance(tier, str):
        return None
    if tier in TIER_POLICY:
        return TIER_POLICY[tier]
    return INTERNAL_TIER_POLICY if tier == INTERNAL_TIER and rag_flag_on() else None


def active_tiers() -> tuple[str, ...]:
    """The tiers this optimizer tunes right now: OPTIMIZED_TIERS exactly as it is with the extension off, plus ``internal`` with it on (the flag on and the optimizer not off: see rag_flag_on)."""
    return (*OPTIMIZED_TIERS, INTERNAL_TIER) if rag_flag_on() else OPTIMIZED_TIERS


def defaults() -> dict[str, float]:
    return {name: spec[2] for name, spec in SPACE.items()}


def normalize_params(params: Any, tier: str | None = None) -> dict[str, float]:
    """A complete, in-range parameter set: a missing or bad value becomes its default, a value is clamped to its range (top_k also to the tier's cap), whole numbers are whole."""
    out = defaults()
    source = params if isinstance(params, dict) else {}
    for name, (low, high, _, _) in SPACE.items():
        value = _num(source.get(name))
        if value is not None:
            out[name] = min(high, max(low, value))
    policy = policy_for(tier)
    if policy is not None:
        out["top_k"] = min(out["top_k"], policy["max_top_k"])
    return {n: (int(round(v)) if SPACE[n][3] else round(v, 4)) for n, v in out.items()}


def _unit(params: dict[str, float]) -> list[float]:
    return [(params[n] - SPACE[n][0]) / (SPACE[n][1] - SPACE[n][0]) for n in NAMES]


def _from_unit(point: list[float], tier: str) -> dict[str, float]:
    return normalize_params({n: SPACE[n][0] + min(1.0, max(0.0, u)) * (SPACE[n][1] - SPACE[n][0]) for n, u in zip(NAMES, point)}, tier)


def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


# ----------------------------------------------------------------------------------------------------------- the Gaussian process (pure Python)
def _rbf(a: list[float], b: list[float], variance: float) -> float:
    return variance * math.exp(-0.5 * sum((x - y) ** 2 for x, y in zip(a, b)) / (LENGTH_SCALE ** 2))


def _cholesky(matrix: list[list[float]]) -> list[list[float]]:
    n = len(matrix)
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            total = matrix[i][j] - sum(low[i][k] * low[j][k] for k in range(j))
            if i == j:
                if total <= 1e-12:
                    raise ValueError("the kernel matrix is not positive definite")
                low[i][j] = math.sqrt(total)
            else:
                low[i][j] = total / low[j][j]
    return low


def _solve_lower(low: list[list[float]], b: list[float]) -> list[float]:
    out = []
    for i in range(len(b)):
        out.append((b[i] - sum(low[i][k] * out[k] for k in range(i))) / low[i][i])
    return out


def _solve_upper_t(low: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    out = [0.0] * n
    for i in reversed(range(n)):
        out[i] = (b[i] - sum(low[k][i] * out[k] for k in range(i + 1, n))) / low[i][i]
    return out


REPLICATE_DISTANCE = 0.05  # two runs closer than this (in unit space) are treated as repeats of the same setting
MIN_REPLICATE_PAIRS = 3


def estimate_noise(points: list[list[float]], targets: list[float]) -> float:
    """
    The observation-noise variance, read from the data itself: half the mean squared difference between runs of (nearly) the SAME setting, which differ only by noise. At least NOISE_VAR (a floor),
    so a lucky run of agreeing repeats can never make the model more certain than the floor allows. Without MIN_REPLICATE_PAIRS such pairs, the floor is used. A FIXED noise value would make the
    model overconfident exactly when the data is noisiest: it would fit the noise and report a confident improvement that is not there.
    """
    diffs = [(targets[i] - targets[j]) ** 2 / 2.0 for i in range(len(points)) for j in range(i)
             if math.dist(points[i], points[j]) < REPLICATE_DISTANCE]
    if len(diffs) < MIN_REPLICATE_PAIRS:
        return NOISE_VAR
    return max(NOISE_VAR, sum(diffs) / len(diffs))


class GaussianProcess:
    """A zero-mean GP on centred targets with an RBF kernel, a fixed length scale and a noise variance estimated from replicate runs (see estimate_noise). Raises ValueError for bad data."""

    def __init__(self, points: list[list[float]], targets: list[float]) -> None:
        if not points or len(points) != len(targets) or any(not math.isfinite(t) for t in targets):
            raise ValueError("a GP needs matching, finite points and targets")
        n = len(targets)
        self.points, self.mean = points, sum(targets) / n
        centred = [t - self.mean for t in targets]
        self.noise = estimate_noise(points, targets)
        self.variance = max(MIN_SIGNAL_VAR, sum(c * c for c in centred) / n)
        kernel = [[_rbf(points[i], points[j], self.variance) + (self.noise if i == j else 0.0) for j in range(n)] for i in range(n)]
        self._low = _cholesky(kernel)
        self._alpha = _solve_upper_t(self._low, _solve_lower(self._low, centred))

    def _k(self, x: list[float]) -> list[float]:
        return [_rbf(x, p, self.variance) for p in self.points]

    def predict(self, x: list[float]) -> float:
        return self.mean + sum(k * a for k, a in zip(self._k(x), self._alpha))

    def difference(self, a: list[float], b: list[float]) -> tuple[float, float]:
        """(mean, variance) of f(a) - f(b) under the posterior. The shared uncertainty cancels, so two nearby points are compared fairly."""
        ka, kb = self._k(a), self._k(b)
        diff = [x - y for x, y in zip(ka, kb)]
        solved = _solve_lower(self._low, diff)
        variance = _rbf(a, a, self.variance) + _rbf(b, b, self.variance) - 2 * _rbf(a, b, self.variance) - sum(s * s for s in solved)
        return self.predict(a) - self.predict(b), max(variance, 1e-12)


# ----------------------------------------------------------------------------------------------------------- the optimizer
def state_path() -> Path:
    configured = os.getenv(STATE_PATH_ENV, "").strip()
    return Path(configured) if configured else Path(__file__).resolve().parents[2] / "var" / "gaussian_optimizer.json"


def _key(tier: str, query_type: str) -> str:
    return f"{tier}|{query_type}"


class GaussianOptimizer:
    """
    Learns, per (tier, query type), which retrieval and memory parameters give the best relevance for their token cost. ``path`` is the state file (default backend/var/gaussian_optimizer.json).
    Thread-safe; never raises for a bad observation or a corrupt file (a bad observation is refused and reported by the False it returns; a corrupt file reads as 'nothing learned').
    """

    def __init__(self, path: Path | None = None, durable: Any = None) -> None:
        """``durable``: an optional Postgres-backed state (governance/gaussian_state_store.GaussianStateStore: ``load()`` answers {observations, harvested_until} or None, ``save_observations`` answers
        True or False; neither raises). Used ONLY while ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on; ``path`` stays the fallback. The tuned rag_config and memory_config are not kept here: the engine's
        params store holds them (its PgParamStore puts them in Postgres under the same flag)."""
        self._path, self._lock, self._durable = path, threading.RLock(), durable

    @property
    def path(self) -> Path:
        return self._path or state_path()

    # --- persistence
    def _durable_store(self) -> Any:
        """The durable store while the flag is on (read per call, so the switch acts at once), else None: the optimizer is then the JSON file it always was."""
        return self._durable if self._durable is not None and rag_flag_on() else None

    def _load(self) -> dict[str, Any]:
        durable = self._durable_store()
        snapshot = durable.load() if durable is not None else None
        if snapshot is not None:  # Postgres answered: it is the authority (an empty answer means nothing learned yet, not 'look in the file')
            return {"version": 1, "updated_at": None, "observations": snapshot["observations"], "harvested_until": snapshot["harvested_until"]}
        return self._load_file()

    def _save(self, data: dict[str, Any], touched: list[str] | None = None, watermark: bool = False) -> bool:
        """Postgres first when it is on and usable: the ``touched`` keys' observations (all of them when None) and, with ``watermark``, the harvest marker, in ONE transaction, so the marker can never
        run ahead of the observations it covers. When Postgres is off, unusable or refuses, the whole state goes to the file, as it always did."""
        durable = self._durable_store()
        if durable is not None:
            keys = list(data["observations"]) if touched is None else touched
            if durable.save_observations({key: data["observations"].get(key, []) for key in keys}, data.get("harvested_until") if watermark else None):
                return True
        return self._save_file(data)

    def _load_file(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "updated_at": None, "observations": {}}
        except (OSError, ValueError) as exc:
            logger.warning("gaussian_optimizer: the state file could not be read (%s); nothing is learned", type(exc).__name__)
            return {"version": 1, "updated_at": None, "observations": {}}
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("observations"), dict):
            return {"version": 1, "updated_at": None, "observations": {}}
        return data

    def _save_file(self, data: dict[str, Any]) -> bool:
        try:
            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(data, indent=1, sort_keys=True))
                os.replace(temp, path)
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:
            logger.error("gaussian_optimizer: the state could not be saved (%s)", type(exc).__name__)
            return False

    def observations(self, tier: str, query_type: str) -> list[dict[str, Any]]:
        """The stored runs for one tier and query type (copies, oldest first)."""
        with self._lock:
            rows = self._load()["observations"].get(_key(tier, query_type), [])
        return [dict(r) for r in rows if isinstance(r, dict)]

    # --- training data
    def record_outcome(self, params: Any, relevance_score: Any, token_cost: Any, *, tier: str, query_type: str) -> bool:
        """
        Log one measured run: the parameters it used, how relevant what it retrieved was (0 to 1) and what it cost in tokens. Returns True when it was stored; False (and nothing is
        stored) for an unknown tier or query type, a relevance outside 0 to 1, or a cost that is negative or not a number. At most MAX_OBSERVATIONS are kept per tier and query type (the newest).
        """
        relevance, cost = _num(relevance_score), _num(token_cost)
        if policy_for(tier) is None or query_type not in QUERY_TYPES or relevance is None or cost is None or not 0.0 <= relevance <= 1.0 or cost < 0 or not isinstance(params, dict):
            return False
        row = {"params": normalize_params(params, tier), "relevance": round(relevance, 4), "cost": round(cost, 2), "at": datetime.now(timezone.utc).isoformat()}
        with self._lock:
            data = self._load()
            rows = data["observations"].setdefault(_key(tier, query_type), [])
            rows.append(row)
            del rows[:-MAX_OBSERVATIONS]
            data["updated_at"] = row["at"]
            return self._save(data, touched=[_key(tier, query_type)])


    def record_batch(self, items: list[dict[str, Any]], harvested_until: str | None = None) -> int:
        """Log many runs with ONE file write (the daily job reads a month of history). Each item is {params, relevance_score, token_cost, tier, query_type}; a bad one is skipped.
        ``harvested_until`` (an ISO time) is stored as the watermark so the next cycle skips what this one read. Returns how many were stored."""
        stored, touched = 0, []
        with self._lock:
            data = self._load()
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                tier, query_type, relevance, cost = item.get("tier"), item.get("query_type"), _num(item.get("relevance_score")), _num(item.get("token_cost"))
                if policy_for(tier) is None or query_type not in QUERY_TYPES or relevance is None or cost is None or not 0.0 <= relevance <= 1.0 or cost < 0 or not isinstance(item.get("params"), dict):
                    continue
                touched.append(_key(tier, query_type))
                rows = data["observations"].setdefault(_key(tier, query_type), [])
                rows.append({"params": normalize_params(item["params"], tier), "relevance": round(relevance, 4), "cost": round(cost, 2), "at": datetime.now(timezone.utc).isoformat()})
                del rows[:-MAX_OBSERVATIONS]
                stored += 1
            if harvested_until:
                data["harvested_until"] = harvested_until
            if stored or harvested_until:
                data["updated_at"] = datetime.now(timezone.utc).isoformat()
                self._save(data, touched=list(dict.fromkeys(touched)), watermark=bool(harvested_until))  # the observations and the marker are written together: both persist or neither does
        return stored

    def harvested_until(self) -> str | None:
        """The watermark: the newest audit row time already turned into observations (None before the first harvest)."""
        with self._lock:
            value = self._load().get("harvested_until")
        return value if isinstance(value, str) else None

    # --- the suggestion
    def tune_parameters(self, tier: str, query_type: str, current_params: Any) -> dict[str, Any]:
        """
        Suggest a better parameter set, or say plainly that nothing should change. NEVER RAISES. Returns
          {"changed": bool, "params": the set to use (the suggestion, or the current set normalised), "current": the current set, "reason": why, "confidence": P(new beats current) or None,
           "observations": n, "predicted": {"relevance_gain", "cost_change_pct", "utility_gain"} or None}
        See the module note for the five gates a suggestion must pass; ``changed`` is True only when it passed every one.
        """
        current = normalize_params(current_params, tier)
        result: dict[str, Any] = {"changed": False, "params": current, "current": current, "reason": "", "confidence": None, "observations": 0, "predicted": None}
        try:
            if policy_for(tier) is None:
                result["reason"] = f"{tier!r} is not an optimized tier"
                return result
            if query_type not in QUERY_TYPES:
                result["reason"] = f"{query_type!r} is not a known query type"
                return result
            rows = [r for r in self.observations(tier, query_type) if isinstance(r.get("params"), dict) and _num(r.get("relevance")) is not None and _num(r.get("cost")) is not None]
            result["observations"] = len(rows)
            if len(rows) < MIN_OBSERVATIONS:
                result["reason"] = f"only {len(rows)} of the {MIN_OBSERVATIONS} runs needed to learn from are recorded"
                return result
            points = [_unit(normalize_params(r["params"], tier)) for r in rows]
            relevance = GaussianProcess(points, [float(r["relevance"]) for r in rows])
            cost = GaussianProcess(points, [float(r["cost"]) / COST_REF_TOKENS for r in rows])
            best = self._search(tier, query_type, current, relevance, cost, len(rows))
            if best is None:
                result["reason"] = "no candidate passed every safety gate with more than 90% confidence of improving on the current parameters"
                return result
            result.update(changed=True, params=best["params"], confidence=best["confidence"], predicted=best["predicted"],
                          reason="a candidate beat the current parameters with " + f"{best['confidence']:.0%} confidence and passed the cost and relevance gates")
            return result
        except Exception as exc:  # a numerical failure (an ill-conditioned matrix) must never reach the caller as an error
            logger.warning("gaussian_optimizer: tuning failed (%s); the current parameters stand", type(exc).__name__)
            result["reason"] = f"the model could not be fitted ({type(exc).__name__})"
            return result

    def _search(self, tier: str, query_type: str, current: dict[str, float], relevance: GaussianProcess, cost: GaussianProcess, n: int) -> dict[str, Any] | None:
        policy, here = policy_for(tier) or TIER_POLICY[tier], _unit(current)
        cur_rel = max(relevance.predict(here), 1e-3)
        cur_cost = max(cost.predict(here), 1e-3)
        best, seen, tested = None, {tuple(current.values())}, 0
        # CANDIDATES: ONE parameter at a time, at a few fractions of the step limit, the others held. Deterministic (the same data gives the same suggestion), explainable (the change is
        # one named parameter), and a parameter the data never varied is rightly never chosen: the model is uncertain about it, so it cannot reach the confidence bar.
        for index, fraction in [(i, f) for i in range(len(NAMES)) for f in STEP_FRACTIONS]:
            point = list(here)
            point[index] = min(1.0, max(0.0, point[index] + fraction * MAX_STEP))
            candidate = _from_unit(point, tier)
            signature = tuple(candidate.values())
            if signature in seen:
                continue
            seen.add(signature)
            if policy["may_spend_more"] is False and any(CHEAPER[k] and (candidate[k] - current[k]) * CHEAPER[k] < 0 for k in NAMES):
                continue  # Pro never moves a cost parameter toward the costlier side
            there = _unit(candidate)
            d_rel, v_rel = relevance.difference(there, here)
            d_cost, v_cost = cost.difference(there, here)
            rise = d_cost / cur_cost
            if d_rel < -MAX_RELEVANCE_DROP:
                continue
            if d_cost > 0:  # tighten or prove it: more spend needs a tier that may, a bounded rise and a proportional relevance gain
                if not policy["may_spend_more"] or rise > MAX_COST_INCREASE or (d_rel / cur_rel) < MIN_GAIN_PER_COST * rise:
                    continue
            gain = d_rel - policy["cost_weight"] * d_cost
            confidence = _phi(gain / math.sqrt(v_rel + (policy["cost_weight"] ** 2) * v_cost))
            tested += 1
            if gain < MIN_UTILITY_GAIN or confidence <= CONFIDENCE_REQUIRED:
                continue
            if best is None or gain > best["gain"]:
                best = {"gain": gain, "params": candidate, "confidence": round(confidence, 4), "raw": confidence,
                        "predicted": {"relevance_gain": round(d_rel, 4), "cost_change_pct": round(100 * rise, 1), "utility_gain": round(gain, 4)}}
        # THE WINNER'S CURSE: the best of ``tested`` candidates looks better than it is, so the bar for the PICKED one is raised by the number tested (Bonferroni: the chance that ANY
        # of them clears the bar by luck stays at or below 1 - CONFIDENCE_REQUIRED). Without this, pure noise passes a 90% test about as often as it has candidates to try.
        if best is not None and best.pop("raw") < 1.0 - (1.0 - CONFIDENCE_REQUIRED) / max(1, tested):
            return None
        return best


