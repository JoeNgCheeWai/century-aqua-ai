"""
DIAGNOSTIC LOG LINES for the specialists' model calls (CAO, COO, CMO, CSO). LOGGING ONLY: nothing here changes a request, a token cap, a thinking setting, a prompt
or any validation. It is the same idea as the CTO's ``[CTO DEBUG]`` lines (cto_agent._logged_create), shared so no call path of these four agents can skip it.

Why it exists. A specialist answer that fails its format check ("scenarios were present but incomplete or malformed", "has no 'Diagnosis / Assessment' section") could be
(a) cut off at max_tokens, (b) spending its cap on hidden thinking because the ``thinking`` setting was not sent (for example a *_MODEL value that is not exactly a tier's
model id, so specialist_thinking_kwargs returns {}), or (c) a complete answer in the wrong shape. These lines tell the three apart on the first real run:
stop_reason (max_tokens or end_turn), thinking_tokens, and thinking_sent (what was REALLY in the request).

One line per model call, printed (not logger.info, so Render shows it) AFTER the call:
    [CAO DEBUG] Response complete. stop_reason=end_turn, usage=Usage(...), input_tokens=1234, output_tokens=567, thinking_tokens=0
    (call=initial, model=claude-sonnet-5-5, max_tokens=8192, thinking_sent={'type': 'between_tools'}, seconds=21.4)
Sizes, names and numbers only: never the prompt, a message, an answer or a key. A call that raises prints a "Call failed" line (the exception TYPE only) and re-raises it unchanged.
"""

from __future__ import annotations

import time
from typing import Any

from app.agents import llm_cache


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def thinking_tokens_of(response: Any) -> int | None:
    """usage.output_tokens_details.thinking_tokens, or None when the response does not report it (an older model, a test double)."""
    details = getattr(getattr(response, "usage", None), "output_tokens_details", None)
    return _int(getattr(details, "thinking_tokens", None))


def _name(agent: str) -> str:
    return str(agent or "?").upper()


def response_line(agent: str, response: Any, *, call: str, params: dict[str, Any], seconds: float) -> str:
    """The one line for a finished call. Never raises."""
    try:
        usage = getattr(response, "usage", None)
        return (f"[{_name(agent)} DEBUG] Response complete. stop_reason={getattr(response, 'stop_reason', None)}, usage={usage}, "
                f"input_tokens={_int(getattr(usage, 'input_tokens', None))}, output_tokens={_int(getattr(usage, 'output_tokens', None))}, "
                f"thinking_tokens={thinking_tokens_of(response)} "
                f"(call={call}, model={params.get('model')}, max_tokens={params.get('max_tokens')}, thinking_sent={params.get('thinking')}, seconds={seconds:.1f})")
    except Exception as exc:  # a diagnostic must never cost an answer
        return f"[{_name(agent)} DEBUG] Response complete (the usage could not be read: {type(exc).__name__}) (call={call}, seconds={seconds:.1f})"


def failure_line(agent: str, exc: BaseException, *, call: str, params: dict[str, Any], seconds: float) -> str:
    return (f"[{_name(agent)} DEBUG] Call failed: {type(exc).__name__} "
            f"(call={call}, model={params.get('model')}, max_tokens={params.get('max_tokens')}, thinking_sent={params.get('thinking')}, seconds={seconds:.1f})")


async def logged_create(agent: str, client: Any, *, call: str, **params: Any) -> Any:
    """``llm_cache.create(client, **params)`` plus the diagnostic line. ``llm_cache.create`` is looked up at call time, so a test that patches it still sees every call."""
    started = time.perf_counter()
    try:
        response = await llm_cache.create(client, **params)
    except BaseException as exc:
        try:
            print(failure_line(agent, exc, call=call, params=params, seconds=time.perf_counter() - started), flush=True)
        except Exception:
            pass
        raise
    try:
        print(response_line(agent, response, call=call, params=params, seconds=time.perf_counter() - started), flush=True)
    except Exception:
        pass
    return response


def creator(agent: str):
    """
    A drop-in for ``llm_cache.create`` for one answer's tool loop: ``await create(client, **params)``. It labels each call by its place in the loop: ``initial`` (the first),
    ``tool-round-N`` (each later one) and ``final-tools-off`` (the last, with tool_choice none). One creator per answer, so the count starts again for the next answer.
    """
    count = [0]

    async def create(client: Any, **params: Any) -> Any:
        tool_choice = params.get("tool_choice")
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "none":
            call = "final-tools-off"
        else:
            call = "initial" if count[0] == 0 else f"tool-round-{count[0]}"
        count[0] += 1
        return await logged_create(agent, client, call=call, **params)

    return create
