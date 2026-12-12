"""
Sliding-window rate limit for cross-validation: at most N checks per window for
each ORDERED agent pair (A asking B is counted separately from B asking A).

State is in memory, per process. That is the right size for the single Render
instance this backend runs on; with several instances each would allow N, so the
real ceiling would be N times the instance count. Documented, not hidden.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

MAX_CHECKS = 5
WINDOW_SECONDS = 60.0


class PairRateLimiter:
    def __init__(self, max_calls: int = MAX_CHECKS, window: float = WINDOW_SECONDS, clock=time.monotonic):
        self.max_calls = max_calls
        self.window = window
        self._clock = clock
        self._calls: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def acquire(self, agent_a: str, agent_b: str) -> float:
        """
        Take one slot. Returns 0.0 if allowed, otherwise the seconds to wait
        (nothing is recorded for a refused call).
        """
        now = self._clock()
        with self._lock:
            calls = self._calls[(agent_a, agent_b)]
            while calls and now - calls[0] >= self.window:
                calls.popleft()
            if len(calls) >= self.max_calls:
                return max(0.001, self.window - (now - calls[0]))
            calls.append(now)
            return 0.0

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()


limiter = PairRateLimiter()


class RollingWindowLimiter:
    """
    A ROLLING window limit per key: at most ``max_calls`` in any ``window`` seconds (not a fixed block that resets all at once: each call frees its own slot ``window`` seconds after it
    was made). Used by the public Dr. Aqua endpoint (10 messages per 5 hours). Same limits as PairRateLimiter, stated plainly: the state is in memory, per process, so a restart clears
    it and N instances would allow N times the limit (Render runs one instance). The key table is bounded (MAX_KEYS): when it is full, keys whose window has passed are dropped first.
    """

    MAX_KEYS = 50_000

    def __init__(self, max_calls: int, window: float, clock=time.monotonic):
        self.max_calls = max_calls
        self.window = window
        self._clock = clock
        self._calls: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _trim(self, calls: deque[float], now: float) -> None:
        while calls and now - calls[0] >= self.window:
            calls.popleft()

    def _make_room(self, now: float) -> None:
        if len(self._calls) < self.MAX_KEYS:
            return
        for key in [k for k, c in self._calls.items() if not c or now - c[-1] >= self.window]:
            del self._calls[key]
        while len(self._calls) >= self.MAX_KEYS:  # still full of live keys: drop the oldest-inserted one (a flood of fake keys cannot grow memory without bound)
            del self._calls[next(iter(self._calls))]

    def acquire(self, key: str) -> float:
        """Take one slot. 0.0 if allowed; otherwise the seconds until a slot frees (and nothing is recorded for the refused call)."""
        now = self._clock()
        with self._lock:
            calls = self._calls.get(key)
            if calls is None:
                self._make_room(now)
                calls = self._calls[key] = deque()
            self._trim(calls, now)
            if len(calls) >= self.max_calls:
                return max(0.001, self.window - (now - calls[0]))
            calls.append(now)
            return 0.0

    def refund(self, key: str) -> None:
        """Give back the newest slot of ``key`` (the message got no answer, so it must not be charged)."""
        with self._lock:
            calls = self._calls.get(key)
            if calls:
                calls.pop()

    def used(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            calls = self._calls.get(key)
            if not calls:
                return 0
            self._trim(calls, now)
            return len(calls)

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()


DR_AQUA_MAX_MESSAGES = 10
DR_AQUA_WINDOW_SECONDS = 5 * 3600.0
dr_aqua_limiter = RollingWindowLimiter(DR_AQUA_MAX_MESSAGES, DR_AQUA_WINDOW_SECONDS)


# The founder console's read endpoints (app/api/founder_console.py): at most 100 requests in any 60 seconds PER KEY (the founder key and the CEO key each have their own budget, shared by
# every endpoint that key opens). Checked only AFTER the key is verified, so a caller with a wrong key cannot spend the real key's budget.
CONSOLE_MAX_REQUESTS = 100
CONSOLE_WINDOW_SECONDS = 60.0
console_limiter = RollingWindowLimiter(CONSOLE_MAX_REQUESTS, CONSOLE_WINDOW_SECONDS)

# The Chief of Staff's conversation endpoint (app/api/cos.py): at most 30 requests in any 60 seconds for the endpoint as a whole. Every request is a model call (the console's reads are not),
# so the budget is lower than the console's 100. Taken only AFTER the key is verified and given back when the model fails.
COS_MAX_REQUESTS = 30
COS_WINDOW_SECONDS = 60.0
cos_limiter = RollingWindowLimiter(COS_MAX_REQUESTS, COS_WINDOW_SECONDS)

# The Chief Science Officer's endpoint (app/api/cso.py): the same budget as the CoS, for the same reason (every request is a model call, often with document search on top). Same rules:
# taken only AFTER the key, the tier gate and the kill switch have passed, and given back when the model fails. A separate limiter, so one agent's chat cannot use up the other's budget.
CSO_MAX_REQUESTS = 30
CSO_WINDOW_SECONDS = 60.0
cso_limiter = RollingWindowLimiter(CSO_MAX_REQUESTS, CSO_WINDOW_SECONDS)
