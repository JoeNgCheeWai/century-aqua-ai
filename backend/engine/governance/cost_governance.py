"""
COST GOVERNANCE: a daily dollar budget and a subscription-tier ladder, both read from the domain plugin's config.yaml.

    CostGovernance(config)            config = the parsed config.yaml (dict) or a path to it. Uses ``tiers`` (lowest first) and ``budget.daily_usd``.
        .tier_level(tier)  -> int     rank of a tier; an unknown tier ranks 0 (fails CLOSED: it can never unlock anything)
        .tier_allows(user_tier, min_tier) -> bool
        .check_budget(cost) -> bool   True when spent + cost fits the daily budget (exactly the limit is allowed)
        .record_spend(cost) -> bool   add one call's cost; a value that is not an amount of dollars is refused (False)
        .report() -> dict             {day, spent, limit, remaining}
        .reset()                      start again from zero (tests, an operator)

In memory and per process: a restart zeroes it, and N workers have N ledgers (the same honest limits as the ledgers of the reference host (app/): governance/cost_governance.py).
DEPENDENCIES: the standard library; engine.plugin when given a path.
"""

from __future__ import annotations

import math
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping


def _amount(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


class CostGovernance:
    def __init__(self, config: Mapping[str, Any] | str | Path, *, clock: Callable[[], datetime] | None = None) -> None:
        if isinstance(config, (str, Path)):
            from engine.plugin import load_yaml

            config = load_yaml(Path(config))
        self.tiers: list[str] = [str(t) for t in config["tiers"]]
        self.daily_limit = float((config.get("budget") or {}).get("daily_usd", 0.0))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._day, self._spent = "", 0.0
        self._roll()

    def _roll(self) -> None:
        day = self._clock().strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self._spent = day, 0.0

    def tier_level(self, tier: Any) -> int:
        name = tier.strip().lower() if isinstance(tier, str) else ""
        return self.tiers.index(name) if name in self.tiers else 0

    def tier_allows(self, user_tier: Any, min_tier: str) -> bool:
        """True when the caller's tier is at least ``min_tier``. An unknown caller tier is the lowest; an unknown ``min_tier`` refuses everyone."""
        if min_tier not in self.tiers:
            return False
        return self.tier_level(user_tier) >= self.tiers.index(min_tier)

    def check_budget(self, cost: float) -> bool:
        if not _amount(cost):
            return False
        with self._lock:
            self._roll()
            return self._spent + float(cost) <= self.daily_limit + 1e-12

    def record_spend(self, cost: float) -> bool:
        if not _amount(cost):
            return False
        with self._lock:
            self._roll()
            self._spent += float(cost)
            return True

    def report(self) -> dict[str, Any]:
        with self._lock:
            self._roll()
            return {"day": self._day, "spent": round(self._spent, 8), "limit": self.daily_limit, "remaining": round(max(0.0, self.daily_limit - self._spent), 8)}

    def reset(self) -> None:
        with self._lock:
            self._day, self._spent = "", 0.0
            self._roll()
