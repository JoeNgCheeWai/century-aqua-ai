"""
COST GOVERNANCE for the Immune System's model tiers (immune_routing.py): an in-memory ledger of what Qwen, Claude and Haiku cost, budgets per day and per month, and an off switch per tier. Pure bookkeeping: no
model, no database, no network.

    get_cost_governor()                      -> the process-wide instance (reset_cost_governor() replaces it: tests)
    gov.check_budget(model, estimated_cost)  -> True when one more call of that cost fits EVERY applicable limit and the model is not switched off. check(...) -> (allowed, reason) says why not.
    gov.record_spend(model, actual_cost)     -> add one call's cost to today's and this month's totals
    gov.get_spend_report()                   -> {period, models: {spend, calls, limit, remaining, disabled}, total, over_budget, settings}
    gov.set_daily_limit(model, usd)          -> a model's daily limit (the CoS tool adjust_routing_budget calls this)
    gov.disable_model(model, reason, minutes) / enable_model(model) / is_disabled(model)

LIMITS (read when the governor is created, from the environment; a bad value is ignored with a warning and the default stands):
    DAILY_BUDGET_USD (10)  and  MONTHLY_BUDGET_USD (200)   all models together; the month is the calendar month, the day is the UTC day
    QWEN_DAILY_BUDGET_USD (3)  and  CLAUDE_DAILY_BUDGET_USD (5)   one model each. Haiku has no limit of its own.
    COST_DISABLE_ON_EXCEEDED (off)   when on, a model whose budget is hit is SWITCHED OFF until enable_model() (a person or the CoS tool) turns it on, instead of being skipped only while over budget.
A call is allowed when spent + estimate is at most the limit (exactly the limit is allowed). A day or month that has rolled over starts again from zero.

WHAT A BUDGET CAN SKIP, AND WHAT IT CANNOT. Only Qwen and Claude (GATED_MODELS) are ever refused: the router then falls through to the next tier. Haiku is the fail-safe that decides what the others could not, so
refusing it would let doubtful messages through unchecked; it is METERED (so the report is honest) but never skipped, which means total spend can pass the budget because of Haiku. It also means that skipping Qwen, the
cheapest tier, can raise spend (the message goes to Haiku instead): a budget bounds the optional tiers, it does not guarantee a total.

TIER 4 MODELS (qwen4-max, claude-opus: tier4_classifier.py). Metered here with record_spend() and read with get_tier4_report(), never gated and never switched off by this class (qwen_client's own QWEN4_MAX_SPEND_CAP_USD bounds
qwen4-max). Their spend is NOT in the all-models totals above (DAILY_BUDGET_USD / MONTHLY_BUDGET_USD) and not in get_spend_report(): those are the security screen's, and a busy consultation day must not use them up.

HONEST LIMITS.
  * ESTIMATES. Every dollar figure is the tiers' own estimate (qwen_client's token prices and claude_client's flat price are unverified placeholders; Haiku's check is a flat HAIKU_COST_PER_CHECK_USD, the same
    assumption as the Claude tier). None is read from an invoice.
  * Only the prompt-injection screen's Haiku calls are metered here (screen()); the other Haiku users (output validation, the router, the conflict detector ...) are not.
  * IN MEMORY, PER PROCESS. A restart zeroes the ledger and restores the environment's limits; workers do not share it, so with N workers the real ceiling is about N times a limit.
  * A call that failed before a reply is recorded as costing nothing (a timed-out call may still be billed; this cannot see it).
"""

from __future__ import annotations

import logging
import math
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

MODELS = ("qwen", "claude", "haiku")
GATED_MODELS = ("qwen", "claude")  # the optional tiers: the only ones a budget or a switch may skip. Haiku is the fail-safe: metered, never skipped.
TIER4_MODELS = ("qwen4-max", "claude-opus")  # the Tier 4 consultation models (tier4_classifier.py): METERED here, never gated, and NOT part of the security screen's all-models totals (see _screen_total)
DEFAULT_DAILY_USD, DEFAULT_MONTHLY_USD = 10.0, 200.0
DEFAULT_MODEL_DAILY_USD = {"qwen": 3.0, "claude": 5.0}
DAILY_ENV, MONTHLY_ENV, DISABLE_ENV = "DAILY_BUDGET_USD", "MONTHLY_BUDGET_USD", "COST_DISABLE_ON_EXCEEDED"
MODEL_DAILY_ENV = {"qwen": "QWEN_DAILY_BUDGET_USD", "claude": "CLAUDE_DAILY_BUDGET_USD"}
_ON = ("on", "true", "1", "yes")
HAIKU_COST_PER_CHECK_USD = 0.00025  # the brief's Haiku estimate (an assumption, not a price list), the same figure claude_client uses
DECIMALS = 8
MAX_DISABLE_MINUTES = 7 * 24 * 60


def _env_amount(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.warning("cost_governance: %s is not an amount of dollars (a number, 0 or more); the default %s stands", name, default)
        return default
    return value


def _amount(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def _money(value: float) -> float:
    return round(float(value), DECIMALS)


class CostGovernor:
    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._daily_total = _env_amount(DAILY_ENV, DEFAULT_DAILY_USD)
        self._monthly_total = _env_amount(MONTHLY_ENV, DEFAULT_MONTHLY_USD)
        self._model_daily = {m: _env_amount(MODEL_DAILY_ENV[m], DEFAULT_MODEL_DAILY_USD[m]) for m in GATED_MODELS}
        self._disable_on_exceeded = os.getenv(DISABLE_ENV, "").strip().lower() in _ON
        self._day = self._month = ""
        self._day_spend: dict[str, float] = {}
        self._month_spend: dict[str, float] = {}
        self._calls: dict[str, int] = {}
        self._disabled: dict[str, dict[str, Any]] = {}
        self._warned: set[tuple[str, str, str]] = set()
        self._roll()

    # ------------------------------------------------------------------------------------------------ time
    def _roll(self) -> None:
        """Start a new day / month's totals when the clock has moved on. Called under the lock by every public method."""
        now = self._clock()
        day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
        if day != self._day:
            self._day, self._day_spend, self._calls = day, {}, {}
        if month != self._month:
            self._month, self._month_spend = month, {}

    @staticmethod
    def _known(model: Any) -> str:
        name = model.strip().lower() if isinstance(model, str) else ""
        if name not in MODELS and name not in TIER4_MODELS:
            raise ValueError(f"unknown model: {model!r} (expected one of {', '.join(MODELS + TIER4_MODELS)})")
        return name

    @staticmethod
    def _screen_total(ledger: dict[str, float]) -> float:
        """The all-models total for the security screen's budgets: Qwen, Claude and Haiku only. A Tier 4 model's spend is metered but never counts here, so a busy consultation day cannot use up the screen's budget."""
        return sum(value for name, value in ledger.items() if name in MODELS)

    # ------------------------------------------------------------------------------------------------ the switch
    def is_disabled(self, model: str) -> bool:
        """True while the model is switched off (a timed switch-off ends by itself). An unknown model is not disabled."""
        with self._lock:
            self._roll()
            name = model.strip().lower() if isinstance(model, str) else ""
            entry = self._disabled.get(name)
            if entry is None:
                return False
            until = entry.get("until")
            if until is not None and self._clock() >= until:
                del self._disabled[name]
                logger.info("cost_governance: %s is back on (its timed switch-off ended)", name)
                return False
            return True

    def disable_model(self, model: str, reason: str = "", minutes: float | None = None) -> dict[str, Any]:
        """Switch a GATED model (qwen or claude) off, for ``minutes`` (at most a week) or until enable_model(). ValueError for Haiku (the fail-safe is never switched off), an unknown model or bad minutes."""
        name = self._known(model)
        if name not in GATED_MODELS:
            raise ValueError(f"{name} cannot be switched off: it is the fail-safe tier that decides what the others could not" if name in MODELS
                             else f"{name} cannot be switched off here: a Tier 4 model is only metered by the governor")
        if minutes is not None and (not _amount(minutes) or minutes <= 0):
            raise ValueError(f"minutes must be a positive number, got {minutes!r}")
        with self._lock:
            self._roll()
            now = self._clock()
            until = now + timedelta(minutes=min(float(minutes), MAX_DISABLE_MINUTES)) if minutes is not None else None
            clean = " ".join(str(reason or "").split())[:200]
            self._disabled[name] = {"reason": clean, "since": now, "until": until}
        logger.warning("cost_governance: %s is switched OFF%s", name, f" for {minutes} minutes" if minutes is not None else " until it is switched back on")
        return {"model": name, "disabled": True, "reason": clean, "until": until.isoformat(timespec="seconds") if until else None}

    def enable_model(self, model: str) -> bool:
        """Switch a model back on. True when it was off."""
        name = self._known(model)
        with self._lock:
            was_off = self._disabled.pop(name, None) is not None
        if was_off:
            logger.warning("cost_governance: %s is switched back ON", name)
        return was_off

    # ------------------------------------------------------------------------------------------------ the limits
    def get_daily_limit(self, model: str) -> float | None:
        with self._lock:
            return self._model_daily.get(self._known(model))

    def set_daily_limit(self, model: str, new_daily_limit: float) -> dict[str, Any]:
        """Change a GATED model's daily limit (0 means no calls today). ValueError for Haiku (it has no limit of its own), an unknown model, or a limit that is not an amount of dollars."""
        name = self._known(model)
        if name not in GATED_MODELS:
            raise ValueError(f"{name} has no budget of its own: it is the fail-safe tier. Only {', '.join(GATED_MODELS)} can be limited" if name in MODELS
                             else f"{name} has no budget here: a Tier 4 model is only metered by the governor (its client has its own spend cap). Only {', '.join(GATED_MODELS)} can be limited")
        if not _amount(new_daily_limit):
            raise ValueError(f"the daily limit must be an amount of dollars (a number, 0 or more), got {new_daily_limit!r}")
        with self._lock:
            old = self._model_daily[name]
            self._model_daily[name] = _money(new_daily_limit)
        return {"model": name, "old_daily_limit": old, "new_daily_limit": _money(new_daily_limit)}


    # ------------------------------------------------------------------------------------------------ the check and the ledger
    def check(self, model: str, estimated_cost: float) -> tuple[bool, str]:
        """(True, "ok") when one more call of ``estimated_cost`` fits, else (False, why): "disabled", "model_daily", "daily" or "monthly". Haiku is only ever allowed (see the module note). NEVER RAISES."""
        try:
            name = self._known(model)
            cost = float(estimated_cost) if _amount(estimated_cost) else 0.0
            with self._lock:
                self._roll()
                if name not in GATED_MODELS:
                    return True, "ok"
                if self.is_disabled(name):
                    return False, "disabled"
                limits = (("model_daily", self._day_spend.get(name, 0.0), self._model_daily[name]), ("daily", self._screen_total(self._day_spend), self._daily_total),
                          ("monthly", self._screen_total(self._month_spend), self._monthly_total))
                for why, spent, limit in limits:
                    if spent + cost > limit + 1e-12:
                        self._exceeded(name, why, spent, limit)
                        return False, why
                return True, "ok"
        except Exception as exc:  # only the TYPE
            logger.error("cost_governance: the budget check failed (%s); the call is allowed", type(exc).__name__)
            return True, "check_failed"

    def check_budget(self, model: str, estimated_cost: float) -> bool:
        """True when the call is within budget (and the model is on). See check() for the reason it is not."""
        return self.check(model, estimated_cost)[0]

    def _exceeded(self, name: str, why: str, spent: float, limit: float) -> None:
        """Log (and, when COST_DISABLE_ON_EXCEEDED is on, switch the model off). Called under the lock."""
        key = (name, why, self._day)  # once per model, limit and day: a used-up budget must not log a line for every message
        if key not in self._warned:
            self._warned.add(key)
            logger.warning("cost_governance: the %s budget for %s is used up (spent $%.6f of $%.6f); the tier is skipped", why.replace("_", " "), name, spent, limit)
        if self._disable_on_exceeded and name not in self._disabled:
            self._disabled[name] = {"reason": f"{why} budget exceeded", "since": self._clock(), "until": None}
            logger.warning("cost_governance: %s is switched OFF until someone switches it back on (COST_DISABLE_ON_EXCEEDED)", name)

    def record_spend(self, model: str, actual_cost: float) -> bool:
        """Add one call's cost to today's and this month's totals. True when recorded; False, with nothing changed, for an unknown model or a cost that is not an amount. NEVER RAISES."""
        try:
            name = self._known(model)
            if not _amount(actual_cost):
                return False
            with self._lock:
                self._roll()
                self._day_spend[name] = self._day_spend.get(name, 0.0) + float(actual_cost)
                self._month_spend[name] = self._month_spend.get(name, 0.0) + float(actual_cost)
                self._calls[name] = self._calls.get(name, 0) + 1
            return True
        except Exception:
            return False

    def spend_today(self, model: str) -> float:
        """What a model has cost so far today (UTC), in dollars. 0.0 for an unknown model."""
        with self._lock:
            self._roll()
            return _money(self._day_spend.get(model.strip().lower() if isinstance(model, str) else "", 0.0))

    def get_spend_report(self) -> dict[str, Any]:
        """Spend by model, the period and what is left: {period, models: {name: {spend_today, spend_month, calls_today, daily_limit, remaining_today, disabled, disabled_reason}}, total, over_budget, settings}."""
        with self._lock:
            self._roll()
            models: dict[str, Any] = {}
            for name in MODELS:
                limit = self._model_daily.get(name)
                spent = self._day_spend.get(name, 0.0)
                off = self._disabled.get(name) if self.is_disabled(name) else None
                models[name] = {"spend_today": _money(spent), "spend_month": _money(self._month_spend.get(name, 0.0)), "calls_today": self._calls.get(name, 0), "daily_limit": limit,
                                "remaining_today": _money(max(0.0, limit - spent)) if limit is not None else None, "disabled": off is not None, "disabled_reason": off["reason"] if off else None}
            day, month = self._screen_total(self._day_spend), self._screen_total(self._month_spend)
            total = {"spend_today": _money(day), "spend_month": _money(month), "daily_limit": self._daily_total, "monthly_limit": self._monthly_total,
                     "remaining_today": _money(max(0.0, self._daily_total - day)), "remaining_month": _money(max(0.0, self._monthly_total - month))}
            over = [name for name in GATED_MODELS if self._day_spend.get(name, 0.0) >= self._model_daily[name] > 0]
            over += (["daily"] if day >= self._daily_total > 0 else []) + (["monthly"] if month >= self._monthly_total > 0 else [])
            return {"period": {"day": self._day, "month": self._month}, "models": models, "total": total, "over_budget": over, "settings": {"disable_on_exceeded": self._disable_on_exceeded}}

    def get_tier4_report(self) -> dict[str, Any]:
        """What the Tier 4 consultation models cost: {period, models: {name: {spend_today, spend_month, calls_today}}, total: {spend_today, spend_month}}. Kept apart from get_spend_report(), whose shape and totals are the security screen's."""
        with self._lock:
            self._roll()
            models = {name: {"spend_today": _money(self._day_spend.get(name, 0.0)), "spend_month": _money(self._month_spend.get(name, 0.0)), "calls_today": self._calls.get(name, 0)} for name in TIER4_MODELS}
            return {"period": {"day": self._day, "month": self._month}, "models": models,
                    "total": {"spend_today": _money(sum(m["spend_today"] for m in models.values())), "spend_month": _money(sum(m["spend_month"] for m in models.values()))}}


_governor: CostGovernor | None = None
_singleton_lock = threading.Lock()


def get_cost_governor() -> CostGovernor:
    """The process-wide governor (created on first use, with the limits the environment gives)."""
    global _governor
    with _singleton_lock:
        if _governor is None:
            _governor = CostGovernor()
        return _governor


def reset_cost_governor() -> CostGovernor:
    """A fresh governor (the environment's limits, an empty ledger, nothing switched off) replaces the current one: a test, or an operator starting over."""
    global _governor
    with _singleton_lock:
        _governor = CostGovernor()
        return _governor



# ---------------------------------------------------------------------------------------------------- the JIT literature fetch's own daily budget
JIT_BUDGET_ENV = "JIT_FETCH_DAILY_BUDGET_USD"
DEFAULT_JIT_DAILY_USD = 2.0


class JitFetchBudget:
    """
    The DAILY BUDGET of the just-in-time literature fetch (app/orchestration/jit_fetcher.py, the tool exec_tools.fetch_literature_on_demand). It is deliberately NOT a model of CostGovernor: it never
    touches the security screen's totals, report or limits, and a busy fetch day cannot use them up (nor they it).

        reserve(estimate)   -> (True, "ok") and HOLDS the estimate, or (False, "daily") when spent + held + estimate would pass the limit. The check and the hold are ONE step under a lock, so two
                               calls at once cannot both fit into the last dollar.
        settle(estimate, actual)   release the hold and record what the run really cost (a failed run settles with 0.0).
        spend_today() / report()   what has been spent, held and what is left. The day is the UTC day; a new day starts again from zero.

    The limit is JIT_FETCH_DAILY_BUDGET_USD (default 2.0 dollars; a value that is not an amount of dollars, 0 or more, is the default, with a warning). It is read on every call, so a change takes
    effect at once. A limit of 0 refuses every run. HONEST LIMITS: the same as the governor's: ESTIMATES (a flat figure per Haiku call), IN MEMORY and PER PROCESS (a restart zeroes it; with N workers the
    real ceiling is about N times the limit).
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._day = ""
        self._spent = 0.0
        self._held = 0.0
        self._runs = 0
        self._refused = 0
        self._roll()

    def _roll(self) -> None:
        day = self._clock().strftime("%Y-%m-%d")
        if day != self._day:  # holds are in-flight runs: they carry over a midnight and settle into the new day
            self._day, self._spent, self._runs, self._refused = day, 0.0, 0, 0

    @staticmethod
    def limit() -> float:
        return _env_amount(JIT_BUDGET_ENV, DEFAULT_JIT_DAILY_USD)

    def reserve(self, estimated_cost: float) -> tuple[bool, str]:
        """(True, "ok") with the estimate held, or (False, "daily") when it does not fit. A cost that is not an amount is refused. NEVER RAISES."""
        try:
            if not _amount(estimated_cost):
                return False, "bad_estimate"
            limit = self.limit()
            with self._lock:
                self._roll()
                if self._spent + self._held + float(estimated_cost) > limit + 1e-12:
                    self._refused += 1
                    return False, "daily"
                self._held += float(estimated_cost)
                return True, "ok"
        except Exception as exc:  # only the TYPE; a broken budget must not let a run through
            logger.error("cost_governance: the JIT budget check failed (%s); the run is refused", type(exc).__name__)
            return False, "check_failed"

    def settle(self, estimated_cost: float, actual_cost: float) -> bool:
        """Release a hold made by reserve() and record the actual cost. False (the hold is still released) when the actual cost is not an amount. NEVER RAISES."""
        try:
            with self._lock:
                self._roll()
                if _amount(estimated_cost):
                    self._held = max(0.0, self._held - float(estimated_cost))
                if not _amount(actual_cost):
                    return False
                self._spent += float(actual_cost)
                self._runs += 1
                return True
        except Exception:
            return False

    def spend_today(self) -> float:
        with self._lock:
            self._roll()
            return _money(self._spent)

    def report(self) -> dict[str, Any]:
        """{day, spend_today, held, daily_limit, remaining_today, runs_today, refused_today}."""
        limit = self.limit()
        with self._lock:
            self._roll()
            return {"day": self._day, "spend_today": _money(self._spent), "held": _money(self._held), "daily_limit": limit,
                    "remaining_today": _money(max(0.0, limit - self._spent - self._held)), "runs_today": self._runs, "refused_today": self._refused}


_jit_budget: JitFetchBudget | None = None


def get_jit_budget() -> JitFetchBudget:
    """The process-wide JIT fetch budget (created on first use)."""
    global _jit_budget
    with _singleton_lock:
        if _jit_budget is None:
            _jit_budget = JitFetchBudget()
        return _jit_budget


def reset_jit_budget() -> JitFetchBudget:
    """A fresh, empty JIT budget replaces the current one: a test, or an operator starting over."""
    global _jit_budget
    with _singleton_lock:
        _jit_budget = JitFetchBudget()
        return _jit_budget

