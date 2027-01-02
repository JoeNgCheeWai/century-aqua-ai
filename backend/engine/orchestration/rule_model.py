"""
RULE MODEL: a deterministic stand-in for a language model, driven by rules in the domain's config.yaml. It exists to test a domain plugin end to end (prompts, tools, tiers, immune, budget, audit)
without an API key or a network call. It is NOT intelligent and must never be used where a real answer matters.

config.yaml:
    model:
      provider: rules
      rules:
        - match: "(?i)scan\\s+(?:the\\s+)?asset\\s+(\\S+)"      a regex tried against the last user message
          tool: scan_asset_mock                                the tool to call
          args: {target: "$1"}                                 "$1" is the first regex group
          reply: "Scan finished: {result}"                     the final answer; {result} is the tool's output
      fallback: "I can only help with the requests I have rules for."

    RuleModel(config["model"])   is callable as model(system, messages, specs) -> ModelTurn
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from engine.orchestration.tool_loop import ModelTurn, ToolCall

DEFAULT_FALLBACK = "I can only help with the requests I have rules for."


class RuleModel:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self.fallback = str(config.get("fallback") or DEFAULT_FALLBACK)
        self.rules = [{"re": re.compile(str(r["match"])), "tool": r.get("tool"), "args": dict(r.get("args") or {}), "reply": str(r.get("reply") or "{result}")} for r in config.get("rules") or []]

    @staticmethod
    def _last(messages: list[dict[str, Any]], role: str) -> dict[str, Any] | None:
        return next((m for m in reversed(messages) if m.get("role") == role), None)

    def __call__(self, system: str, messages: list[dict[str, Any]], specs: list[dict[str, Any]]) -> ModelTurn:
        user = self._last(messages, "user")
        text = str((user or {}).get("content") or "")
        for rule in self.rules:
            found = rule["re"].search(text)
            if not found:
                continue
            tool_message = self._last(messages, "tool")
            if tool_message is not None and messages.index(tool_message) > messages.index(user):  # the tool already ran for this question: answer from its result
                return ModelTurn(text=rule["reply"].replace("{result}", str(tool_message["content"])))
            if rule["tool"] and any(s["name"] == rule["tool"] for s in specs):
                args = {k: (found.group(int(v[1:])) if isinstance(v, str) and re.fullmatch(r"\$\d", v) else v) for k, v in rule["args"].items()}
                return ModelTurn(tool_calls=(ToolCall(id="rule-1", name=rule["tool"], args=args),))
            return ModelTurn(text="That tool is not available to you.")
        return ModelTurn(text=self.fallback)
