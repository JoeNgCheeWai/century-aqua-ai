"""
AGENT ORCHESTRATOR: the generic request pipeline. One call, in a fixed order, each step able to stop the request:

    1 immune screen     ImmuneSystem.screen(message)            a blocked message never reaches a model or a tool
    2 tier gate         the agent's min_tier vs the caller's    an unknown caller tier ranks lowest (fails closed)
    3 budget gate       CostGovernance.check_budget(agent cost) over budget: refused, nothing is called
    4 agent run         the tool loop with ONLY the tools this role is offered
    5 spend + polish    record_spend, then the tone polisher (fail-open)
    6 audit             one AuditLog entry with hashes and counts, never the text

    AgentOrchestrator(config, prompts, tools, model, handlers, immune, governance, audit, memory=None, polisher=None)
        .agents -> {agent id: {"title", "min_tier", "prompt", "tools"}}            built from config["agents"], the prompts folder and tools.yaml ``roles``
        .handle(agent_id, message, user_tier="free", user_id="anonymous") -> Reply

    Reply(status, text, agent, tools_used, blocked_by, cost_usd): status is ok | blocked | tier_refused | budget_refused | unknown_agent | error.

The agent's prompt is the prompt file named after the agent (prompts/<agent>.md, section ``main``). Nothing in this module names a domain. DEPENDENCIES: engine.orchestration.tool_loop, and whatever is injected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from engine.governance.audit_log import AuditLog, audit_hash
from engine.orchestration.tool_loop import LoopResult, run_tool_loop


@dataclass
class Reply:
    status: str
    text: str
    agent: str = ""
    tools_used: list[str] = field(default_factory=list)
    blocked_by: str = ""
    cost_usd: float = 0.0


class AgentOrchestrator:
    def __init__(self, config: Mapping[str, Any], prompts: Mapping[str, Any], tools: Any, model: Callable[..., Any], handlers: Mapping[str, Callable[[dict[str, Any]], str]],
                 immune: Any, governance: Any, audit: AuditLog, memory: Any = None, polisher: Any = None, agent_cost_usd: float = 0.01) -> None:
        self.model, self.handlers, self.immune, self.governance, self.audit = model, handlers, immune, governance, audit
        self.memory, self.polisher, self.agent_cost_usd = memory, polisher, agent_cost_usd
        self.agents: dict[str, dict[str, Any]] = {}
        for agent_id, body in (config.get("agents") or {}).items():
            prompt = prompts.get(agent_id)
            self.agents[agent_id] = {"title": str((body or {}).get("title") or agent_id), "min_tier": str((body or {}).get("min_tier") or (config["tiers"][0])),
                                     "prompt": prompt.get("main") if prompt is not None and "main" in prompt.sections else (prompt.text if prompt is not None else ""), "tools": tools.tool_names(agent_id)}
        self._specs = {a: [tools.spec(n) for n in info["tools"] if n in tools.tools] for a, info in self.agents.items()}

    def _done(self, reply: Reply, message: str, user_tier: str) -> Reply:
        self.audit.record("orchestrator", "agent_request", reply.agent or "-", {"status": reply.status, "tier": user_tier, "message_hash": audit_hash(message), "length": len(message),
                                                                                "tools": reply.tools_used, "blocked_by": reply.blocked_by, "cost_usd": reply.cost_usd})
        return reply

    def handle(self, agent_id: str, message: str, user_tier: str = "free", user_id: str = "anonymous") -> Reply:
        """Never raises. ``message`` that is not text is refused as an error."""
        if not isinstance(message, str) or not message.strip():
            return self._done(Reply("error", "The message is empty.", agent_id), str(message or ""), user_tier)
        info = self.agents.get(agent_id)
        if info is None:
            return self._done(Reply("unknown_agent", f"There is no agent called {agent_id!r}.", agent_id), message, user_tier)
        verdict = self.immune.screen(message)
        if verdict.blocked:
            return self._done(Reply("blocked", "That message was blocked by the safety screen.", agent_id, blocked_by=f"tier{verdict.tier}:{verdict.reason}"), message, user_tier)
        if not self.governance.tier_allows(user_tier, info["min_tier"]):
            return self._done(Reply("tier_refused", f"{info['title']} needs the {info['min_tier']} plan or higher.", agent_id), message, user_tier)
        if not self.governance.check_budget(self.agent_cost_usd):
            return self._done(Reply("budget_refused", "The daily budget is used up.", agent_id), message, user_tier)
        history = self.memory["episodic"].history(user_id) if isinstance(self.memory, Mapping) and "episodic" in self.memory else []
        try:
            outcome: LoopResult = run_tool_loop(self.model, info["prompt"], [*history, {"role": "user", "content": message}], self._specs[agent_id], self.handlers)
        except Exception as exc:  # the loop does not raise; this is a last guard
            return self._done(Reply("error", f"The request failed ({type(exc).__name__}).", agent_id), message, user_tier)
        self.governance.record_spend(self.agent_cost_usd)
        text = self.polisher.polish(outcome.text, agent_id) if self.polisher is not None else outcome.text
        if isinstance(self.memory, Mapping) and "episodic" in self.memory:
            self.memory["episodic"].add(user_id, "user", message)
            self.memory["episodic"].add(user_id, "assistant", text)
        return self._done(Reply("ok", text, agent_id, [c["name"] for c in outcome.calls if c["ok"]], cost_usd=self.agent_cost_usd), message, user_tier)
