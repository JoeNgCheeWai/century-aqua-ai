"""
TRAJECTORY RUN: the small, import-light collector the model-call sites report to while a trajectory is being captured (see trajectory_capture.py and engine/governance/trajectory_exporter.py).

    collecting(enabled) -> context manager yielding a ``Run`` (or None when not enabled)     binds a collector to the current context for one request
    note_response(model, source, response)                                                   called by llm_cache.create and the synthesizer after each model call. NEVER RAISES
    Run.thinking(sources=None) -> str                                                        the model's own thinking text collected so far (optionally only from some sources)
    Run.usage() -> list[(model, tokens_in, tokens_out)]                                      the measured usage of every reported call
    for_capture(params, source) -> params                                                    the request parameters with the CAPTURE thinking setting (see below); unchanged when no collector is bound
    wanted() -> bool                                                                         True when ENABLE_TRAJECTORY_EXPORT is on (one environment read)
    offer_single(agent_id, run, **facts) -> str                                              hand one finished single-agent answer to trajectory_capture. NEVER RAISES

Why a context variable: the agents keep only ``block.text`` of a response, so the thinking blocks and the usage are gone by the time an answer is finished. This module is the one place they are
copied, and only while a collector is bound. Unbound (the normal case, and always while ENABLE_TRAJECTORY_EXPORT is off) note_response is one ContextVar read. The Run is a MUTABLE object shared by
copies of the context, so a call made in a worker thread (asyncio.to_thread, the synthesizer) reports to the same Run.
CAPTURE THINKING. Sonnet is normally sent thinking "between_tools" (llm_executor.THINKING_BY_TIER), which measured 0 thinking tokens: cheap, but there is nothing to export. While a collector is bound (so ONLY while
ENABLE_TRAJECTORY_EXPORT is on, and only on a captured path) for_capture swaps that one setting for ``{"type": "adaptive", "display": "summarized"}`` with ``output_config.effort`` medium (TRAJECTORY_THINKING_EFFORT:
medium, high, or off to keep between_tools), and adds THINKING_ALLOWANCE_TOKENS to max_tokens because thinking counts against the cap. Measured against claude-sonnet-5-5 on 2027-01-02: {"type": "enabled", "budget_tokens": N} is
REJECTED (HTTP 400: use adaptive and output_config.effort); adaptive WITHOUT display "summarized" reports thinking tokens but returns EMPTY thinking text; effort "low" does not think at all; the model decides per turn, so a turn that goes
straight to a tool call has no thinking. What comes back is a SUMMARY of the reasoning, not the raw chain of thought. Unbound (the normal case), for_capture is one ContextVar read and returns its argument.
Imports: the standard library only, so llm_cache and the synthesizer can import it without a cycle.
What it stores is the model's thinking text and token counts: the exporter redacts the text before anything is written. Nothing here is logged.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
from typing import Any, Iterator

MAX_CALLS = 64
CAPTURE_EFFORT_ENV = "TRAJECTORY_THINKING_EFFORT"
CAPTURE_EFFORTS = ("medium", "high")
THINKING_ALLOWANCE_TOKENS = 2000  # added to max_tokens while capturing: thinking is paid out of the cap, and a cut-off answer is not worth exporting
CAPTURE_THINKING = {"type": "adaptive", "display": "summarized"}
_MEASURED_SETTING = {"type": "between_tools"}  # the only setting this module replaces: a call that carries anything else (or nothing) is left exactly as it is
MAX_THINKING_CHARS = 60_000
_INPUT_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")  # the ledger's own rule: uncached input plus cache writes and reads
_RUN: contextvars.ContextVar["Run | None"] = contextvars.ContextVar("trajectory_run", default=None)


def _count(obj: Any, name: str) -> int:
    value = getattr(obj, name, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class Run:
    def __init__(self, capture_specialists: bool = False) -> None:
        self._lock = threading.Lock()
        self._calls: list[tuple[str, int, int]] = []
        self._thoughts: list[tuple[str, str]] = []
        self._thinking_tokens: dict[str, int] = {}
        self.capture_specialists = capture_specialists  # True on a single-agent endpoint (its specialist calls ARE the captured answer); False inside orchestrate_request (only the synthesizer's thinking is exported)

    def add(self, model: str, source: str, tokens_in: int, tokens_out: int, thoughts: list[str], thinking_tokens: int = 0) -> None:
        with self._lock:
            self._thinking_tokens[source] = self._thinking_tokens.get(source, 0) + thinking_tokens
            if len(self._calls) < MAX_CALLS:
                self._calls.append((model, tokens_in, tokens_out))
            room = MAX_THINKING_CHARS - sum(len(t) for _, t in self._thoughts)
            for text in thoughts:
                if room <= 0:
                    break
                self._thoughts.append((source, text[:room]))
                room -= len(text)

    def usage(self) -> list[tuple[str, int, int]]:
        with self._lock:
            return list(self._calls)

    def thinking_tokens(self, sources: tuple[str, ...] | None = None) -> int:
        """Hidden-thinking tokens the API reported (they are inside the output tokens), optionally only from some sources."""
        with self._lock:
            return sum(n for source, n in self._thinking_tokens.items() if sources is None or source in sources)

    def thinking(self, sources: tuple[str, ...] | None = None) -> str:
        with self._lock:
            return "\n\n".join(text for source, text in self._thoughts if sources is None or source in sources).strip()[:MAX_THINKING_CHARS]


def current() -> Run | None:
    return _RUN.get()


@contextlib.contextmanager
def collecting(enabled: bool = True, capture_specialists: bool = False) -> Iterator[Run | None]:
    """Bind a fresh Run to this context for the block (yields None, binding nothing, when ``enabled`` is false). The previous binding, if any, comes back afterwards."""
    if not enabled:
        yield None
        return
    run = Run(capture_specialists)
    token = _RUN.set(run)
    try:
        yield run
    finally:
        _RUN.reset(token)


def capture_effort() -> str | None:
    """The effort the capture setting uses: TRAJECTORY_THINKING_EFFORT medium (default) or high; off/false/0/none means None (keep between_tools while exporting). Anything else is medium. Read on every call."""
    raw = os.getenv(CAPTURE_EFFORT_ENV, "").strip().lower()
    if raw in ("off", "false", "0", "none", "no"):
        return None
    return raw if raw in CAPTURE_EFFORTS else "medium"


def for_capture(params: dict[str, Any], source: str = "specialist") -> dict[str, Any]:
    """``params`` with the capture thinking setting, or ``params`` itself. Changed ONLY when all hold: a collector is bound; it wants this source (a specialist call only on a single-agent endpoint; the synthesizer always);
    the call carries exactly the measured between_tools setting; and the effort is not off. Then a COPY has ``thinking`` = adaptive + summarized, ``output_config.effort`` set (an existing output_config is kept) and
    ``max_tokens`` raised by THINKING_ALLOWANCE_TOKENS. NEVER RAISES: on any problem the original parameters are returned."""
    try:
        run = _RUN.get()
        if run is None or (source == "specialist" and not run.capture_specialists) or params.get("thinking") != _MEASURED_SETTING:
            return params
        effort = capture_effort()
        if effort is None:
            return params
        out = dict(params)
        out["thinking"] = dict(CAPTURE_THINKING)
        out["output_config"] = {**(params.get("output_config") if isinstance(params.get("output_config"), dict) else {}), "effort": effort}
        if isinstance(params.get("max_tokens"), int) and not isinstance(params.get("max_tokens"), bool):
            out["max_tokens"] = params["max_tokens"] + THINKING_ALLOWANCE_TOKENS
        return out
    except Exception:
        return params


def wanted() -> bool:
    """True when the exporter is switched on. Read on every call (the engine module owns the switch); False on any problem."""
    try:
        from engine.governance.trajectory_exporter import enabled

        return enabled()
    except Exception:
        return False


def offer_single(agent_id: str, run: "Run | None", **facts: Any) -> str:
    """After a single-agent endpoint has its answer: offer it to trajectory_capture.capture_single. With no collector bound (the switch is off) this is a comparison and nothing else.
    The module is imported only now, so the endpoints stay light. NEVER RAISES, never waits (the exporter only queues)."""
    if run is None:
        return "disabled"
    try:
        from app.orchestration import trajectory_capture

        return trajectory_capture.capture_single(agent_id=agent_id, run=run, **facts)
    except Exception:
        return "error"


def thinking_texts(response: Any) -> list[str]:
    """The text of each ``thinking`` block of a response (an encrypted, redacted block has none). Never raises."""
    found: list[str] = []
    try:
        for block in getattr(response, "content", None) or []:
            if getattr(block, "type", None) == "thinking":
                text = getattr(block, "thinking", None)
                if isinstance(text, str) and text.strip():
                    found.append(text.strip())
    except Exception:
        return []
    return found


def note_response(model: Any, source: str, response: Any) -> None:
    """Copy one response's usage and thinking into the bound Run; a no-op (one ContextVar read) when none is bound. NEVER RAISES, and never logs."""
    try:
        run = _RUN.get()
        if run is None:
            return
        usage = getattr(response, "usage", None)
        details = getattr(usage, "output_tokens_details", None)
        run.add(model if isinstance(model, str) else "", source, sum(_count(usage, f) for f in _INPUT_FIELDS), _count(usage, "output_tokens"), thinking_texts(response), _count(details, "thinking_tokens"))
    except Exception:
        return
