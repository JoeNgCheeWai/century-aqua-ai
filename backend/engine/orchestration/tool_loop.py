"""
GENERIC TOOL LOOP: let a model call tools for a few rounds, run each call through a server-side handler, and stop with a final answer.

    run_tool_loop(model, system, messages, specs, handlers, max_rounds=6, max_result_chars=6000) -> LoopResult

    model(system, messages, specs) -> ModelTurn(text, tool_calls)     the model call, injected (an Anthropic adapter, or a rule-based mock)
    specs     the tools OFFERED to this caller: [{"name", "description", "input_schema"}]. A call to any other tool is refused, so the role scope is enforced HERE, in code, not by the prompt.
    handlers  {tool name: callable(args: dict) -> str}

RULES (all in code): at most ``max_rounds`` rounds, then ONE last call with no tools offered; an unknown or un-offered tool, a handler that raises, and a result that is too long are each reported to the model as text, never raised;
only the exception TYPE is shown. NEVER RAISES for a model or a handler failure: the result says ``stopped`` (``end_turn``, ``max_rounds`` or ``model_error``).
DEPENDENCIES: the standard library. No domain knowledge: names, prompts and tools all come in as arguments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ModelTurn:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass
class LoopResult:
    text: str
    calls: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    stopped: str = "end_turn"


def _result_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit] + f"\n[cut: {len(text) - limit} more characters]"


def run_tool_loop(model: Callable[[str, list[dict[str, Any]], list[dict[str, Any]]], ModelTurn], system: str, messages: Sequence[Mapping[str, Any]], specs: Sequence[Mapping[str, Any]],
                  handlers: Mapping[str, Callable[[dict[str, Any]], str]], max_rounds: int = 6, max_result_chars: int = 6000) -> LoopResult:
    offered = {s["name"] for s in specs}
    history: list[dict[str, Any]] = [dict(m) for m in messages]
    result = LoopResult(text="")
    for round_number in range(1, max_rounds + 2):
        last = round_number > max_rounds  # the extra call after the last round: tools off
        try:
            turn = model(system, history, [] if last else list(specs))
        except Exception as exc:  # only the TYPE: the message can carry a key or a request body
            result.stopped, result.text = "model_error", result.text or f"The model could not be reached ({type(exc).__name__})."
            return result
        result.rounds = round_number
        if not turn.tool_calls or last:
            result.text = turn.text
            result.stopped = "max_rounds" if turn.tool_calls else ("end_turn" if not last else "max_rounds")
            return result
        history.append({"role": "assistant", "text": turn.text, "tool_calls": [{"id": c.id, "name": c.name, "args": c.args} for c in turn.tool_calls]})
        for call in turn.tool_calls:
            if call.name not in offered or call.name not in handlers:
                outcome, ok = f"ERROR: the tool {call.name!r} is not available to you.", False
            else:
                try:
                    outcome, ok = _result_text(handlers[call.name](dict(call.args)), max_result_chars), True
                except Exception as exc:
                    outcome, ok = f"ERROR: the tool failed ({type(exc).__name__}).", False
            result.calls.append({"name": call.name, "args": dict(call.args), "ok": ok, "result": outcome})
            history.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": outcome})
    return result
