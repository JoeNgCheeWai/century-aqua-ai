"""
IMMUNE SYSTEM THRESHOLD TUNER (uses Welford running statistics for adaptive confidence thresholds): the confidence bars for the Immune System's Qwen (tier 2) and Claude (tier 3) routing (immune_routing.py). Pure bookkeeping: no model, no database, no network.

    get_optimizer()                                  -> the process-wide instance (reset_optimizer() replaces it: tests)
    opt.get_threshold(tier)                          -> the confidence a tier must EXCEED to block or allow a message on its own ("qwen" default 0.90, "claude" default 0.80)
    opt.record_decision(tier, verdict, confidence, blocked) -> one tier decision: running count / mean / variance of its confidence, verdict counts and the learning window. NEVER RAISES.
    opt.update_thresholds(tier, block_rate)          -> block_rate < 0.85: threshold + 0.02 (tighten); > 0.95: threshold - 0.02 (relax, saves model calls); 0.85 to 0.95 inclusive: unchanged
    opt.maybe_update()                               -> every UPDATE_EVERY (100) recorded decisions: each tier's window block rate -> update_thresholds; returns the changes so the caller can audit them
    opt.stats(tier) / opt.history()                  -> what has been seen, and every threshold change made

WHAT "BLOCK RATE" MEANS HERE (my definition: the brief does not say, and the literal one, blocked / all decisions, is low on mostly harmless traffic and would tighten forever). It is the CONFIRMATION RATE of a tier's
UNSURE ATTACK verdicts: of the messages the tier called ATTACK but NOT above its threshold (so it did not decide alone and the message went on to the next tier), the share that ended up BLOCKED. The outcome comes
from a DIFFERENT tier, so a tier's own blocks never confirm themselves. High (> 95%): its unsure attack calls are reliable, so it may decide alone sooner (threshold down). Low (< 85%): they are not, so it must be
surer (threshold up). SAFE and SUSPICIOUS verdicts are counted in the statistics but do not move a threshold. Fewer than MIN_SAMPLES (20) unsure attack verdicts in the window: no change, and the window keeps growing.
After a tier is evaluated its window restarts.

LIMITS, stated plainly.
  * NO GROUND TRUTH. "Confirmed" means a later MODEL agreed, not that a human or an incident did. Two models can agree and both be wrong, and the loop can reinforce a shared blind spot.
  * ONE THRESHOLD, TWO USES. A tier's threshold is the bar for BOTH blocking and allowing alone, so relaxing it also lets a tier call a message SAFE on less confidence. It is bounded (never more than MAX_RELAX (0.05)
    below its default, never above MAX_THRESHOLD (0.99)) and moves one STEP (0.02) per evaluation.
  * NOT A GAUSSIAN PROCESS. The mean and variance of each tier's confidence (Welford's running update) are kept and reported, but the adjustment is the fixed-step rule above, not a fitted distribution.
    (This file was routing_optimizer.py, whose old headline called it a Gaussian optimizer: that name was misleading. The tuner of RAG and memory parameters, which DOES use Gaussian processes, is
    orchestration/gaussian_optimizer.py. The two share no code. routing_optimizer.py is now only a re-export shim for old imports.)
  * IN MEMORY, PER PROCESS. Not persisted (a restart goes back to the defaults) and not shared between workers.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any

logger = logging.getLogger(__name__)

TIERS = ("qwen", "claude")
DEFAULT_THRESHOLDS = {"qwen": 0.9, "claude": 0.8}
STEP = 0.02
TIGHTEN_BELOW, RELAX_ABOVE = 0.85, 0.95
MAX_THRESHOLD, MAX_RELAX = 0.99, 0.05
UPDATE_EVERY, MIN_SAMPLES, MAX_HISTORY = 100, 20, 50


class _TierStats:
    """One tier's running numbers. Welford's update keeps the mean and the sum of squared differences without storing every confidence."""

    __slots__ = ("decisions", "blocked", "mean", "m2", "verdicts", "unsure_attacks", "confirmed")

    def __init__(self) -> None:
        self.decisions = self.blocked = self.unsure_attacks = self.confirmed = 0
        self.mean = self.m2 = 0.0
        self.verdicts: dict[str, int] = {}


class RoutingOptimizer:
    def __init__(self, defaults: dict[str, float] | None = None, *, update_every: int = UPDATE_EVERY, min_samples: int = MIN_SAMPLES) -> None:
        self._lock = threading.RLock()
        self._defaults = {tier: float(value) for tier, value in (DEFAULT_THRESHOLDS if defaults is None else defaults).items()}
        self._thresholds = dict(self._defaults)
        self._stats: dict[str, _TierStats] = {}
        self._update_every, self._min_samples = update_every, min_samples
        self._since_update = 0
        self._history: list[dict[str, Any]] = []

    def _known(self, tier: Any) -> str:
        if not isinstance(tier, str) or tier not in self._thresholds:
            raise ValueError(f"unknown routing tier: {tier!r}")
        return tier

    def get_threshold(self, tier: str) -> float:
        """The confidence this tier must be strictly ABOVE to block or allow on its own. ValueError for a tier that has no threshold."""
        with self._lock:
            return self._thresholds[self._known(tier)]

    def record_decision(self, tier: str, verdict: str, confidence: float, blocked: bool) -> bool:
        """
        Count one tier decision: ``verdict`` (SAFE | SUSPICIOUS | ATTACK) at ``confidence`` (0..1) and whether the message ended up ``blocked``. True when recorded; False, with nothing changed, for input that
        is not usable. An ATTACK verdict NOT above the tier's current threshold also feeds the learning window (see WHAT "BLOCK RATE" MEANS HERE). NEVER RAISES.
        """
        if not isinstance(tier, str) or not tier.strip() or not isinstance(verdict, str) or not verdict.strip():
            return False
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            return False
        tier, verdict, confidence, blocked = tier.strip().lower(), verdict.strip().upper(), float(confidence), bool(blocked)
        with self._lock:
            stats = self._stats.setdefault(tier, _TierStats())
            stats.decisions += 1
            stats.blocked += blocked
            delta = confidence - stats.mean
            stats.mean += delta / stats.decisions
            stats.m2 += delta * (confidence - stats.mean)
            stats.verdicts[verdict] = stats.verdicts.get(verdict, 0) + 1
            threshold = self._thresholds.get(tier)
            if threshold is not None and verdict == "ATTACK" and confidence <= threshold:
                stats.unsure_attacks += 1
                stats.confirmed += blocked
            self._since_update += 1
        return True


    def update_thresholds(self, tier: str, block_rate: float, *, samples: int | None = None) -> dict[str, Any] | None:
        """
        Move the tier's threshold ONE STEP from its block rate: below 0.85 up (tighten), above 0.95 down (relax), 0.85 to 0.95 inclusive no change. Bounded: never below the default minus MAX_RELAX and never above
        MAX_THRESHOLD. Returns the change {tier, from, to, direction, block_rate, samples} (also kept in history()) or None when nothing moved. ValueError for an unknown tier or a rate outside 0..1.
        """
        if isinstance(block_rate, bool) or not isinstance(block_rate, (int, float)) or not math.isfinite(block_rate) or not 0.0 <= block_rate <= 1.0:
            raise ValueError(f"block_rate must be a number from 0 to 1, got {block_rate!r}")
        with self._lock:
            tier = self._known(tier)
            old = self._thresholds[tier]
            if block_rate < TIGHTEN_BELOW:
                new, direction = min(MAX_THRESHOLD, old + STEP), "tightened"
            elif block_rate > RELAX_ABOVE:
                new, direction = max(self._defaults[tier] - MAX_RELAX, old - STEP), "relaxed"
            else:
                return None
            new = round(new, 4)
            if new == round(old, 4):
                return None  # already at the bound
            self._thresholds[tier] = new
            change = {"tier": tier, "from": round(old, 4), "to": new, "direction": direction, "block_rate": round(float(block_rate), 4), "samples": samples}
            self._history.append(change)
            del self._history[:-MAX_HISTORY]
            return dict(change)

    def maybe_update(self) -> list[dict[str, Any]]:
        """
        Called after each recorded decision: once UPDATE_EVERY decisions have been recorded since the last evaluation, evaluate every tier that has at least MIN_SAMPLES unsure attack verdicts in its window
        (block rate = confirmed / unsure) and restart that window. Returns the threshold changes made (empty most of the time). NEVER RAISES.
        """
        try:
            with self._lock:
                if self._since_update < self._update_every:
                    return []
                self._since_update = 0
                changes = []
                for tier, stats in self._stats.items():
                    if tier not in self._thresholds or stats.unsure_attacks < self._min_samples:
                        continue
                    change = self.update_thresholds(tier, stats.confirmed / stats.unsure_attacks, samples=stats.unsure_attacks)
                    stats.unsure_attacks = stats.confirmed = 0
                    if change is not None:
                        changes.append(change)
                return changes
        except Exception as exc:  # only the TYPE
            logger.error("immune_threshold_tuner: the threshold update failed (%s)", type(exc).__name__)
            return []

    def stats(self, tier: str) -> dict[str, Any]:
        """What has been seen for a tier: decisions, blocked, block_rate (blocked / decisions), mean and sample variance of its confidence, verdict counts and the open learning window."""
        with self._lock:
            s = self._stats.get(str(tier).strip().lower()) or _TierStats()
            return {"decisions": s.decisions, "blocked": s.blocked, "block_rate": (s.blocked / s.decisions) if s.decisions else 0.0, "mean_confidence": round(s.mean, 6),
                    "variance": round(s.m2 / (s.decisions - 1), 6) if s.decisions > 1 else 0.0, "verdicts": dict(s.verdicts), "window_unsure_attacks": s.unsure_attacks, "window_confirmed": s.confirmed}

    def history(self) -> list[dict[str, Any]]:
        """Every threshold change made (the last MAX_HISTORY), oldest first."""
        with self._lock:
            return [dict(change) for change in self._history]

    def get_stats(self) -> dict[str, Any]:
        """Everything the CoS's cost report needs in one call: {thresholds: {tier: bar}, defaults, tiers: {tier: stats(tier)}, adjustments: history()}. Every tier that has a threshold is listed, seen or not."""
        with self._lock:
            tiers = sorted(set(self._thresholds) | set(self._stats))
            return {"thresholds": dict(self._thresholds), "defaults": dict(self._defaults), "tiers": {tier: self.stats(tier) for tier in tiers}, "adjustments": self.history()}


_optimizer: RoutingOptimizer | None = None
_singleton_lock = threading.Lock()


def get_optimizer() -> RoutingOptimizer:
    """The process-wide optimizer (created on first use, with the default thresholds)."""
    global _optimizer
    with _singleton_lock:
        if _optimizer is None:
            _optimizer = RoutingOptimizer()
        return _optimizer


def reset_optimizer() -> RoutingOptimizer:
    """A fresh optimizer with the default thresholds replaces the current one (a test, or an operator starting over)."""
    global _optimizer
    with _singleton_lock:
        _optimizer = RoutingOptimizer()
        return _optimizer

