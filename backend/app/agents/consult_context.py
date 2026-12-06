"""
The REQUEST-SCOPED CONTEXT STORE for one consultation: in memory, one request, one writer.

WHO WRITES IT: only the consultation pipeline (app/agents/consultation.py), in code. No agent can write to it and none is given a tool to: an agent receives a
PROMPT built from the store, and what it answers is read back by the pipeline. There is no agent-to-agent channel, and no agent output is ever an instruction.

WHAT IT IS NOT: it is not the memory controller and touches no executive memory (durable lessons, role-private, salience-gated). Nothing here outlives the
request. The cost of that choice: a process restart mid-run loses the store. Each model call is already in AgentAuditLog, so what is lost is the pipeline's
progress, not the evidence.

WHAT IT HOLDS: the question and tier, the plan's facts, one SubTask per domain (status, the normalized Council turn, tokens), the gaps (a domain nobody
answered for, with the reason), and a ledger with one entry per model call. Totals are always SUMS OF THE LEDGER, never a separate counter that can drift.
snapshot() is what goes to the audit log: ids, statuses, counts and numbers, NEVER the question or any model text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# A sub-task's status. blocked = kept out before any call (kill switch); failed = called, no usable answer; not_run = never reached.
PENDING, COMPLETED, FAILED, BLOCKED, NOT_RUN = "pending", "completed", "failed", "blocked", "not_run"
SUBTASK_STATUSES = (PENDING, COMPLETED, FAILED, BLOCKED, NOT_RUN)
# Why a domain has a gap.
GAP_TIER, GAP_KILLED, GAP_UNREADABLE, GAP_FAILED, GAP_BUDGET = "tier", "blocked_by_kill_switch", "kill_switch_unreadable", "failed", "budget"


@dataclass
class SubTask:
    """One domain's piece of the question, owned by one agent."""

    agent_id: str
    domain: str
    brief: str
    status: str = PENDING
    turn: dict[str, Any] | None = None  # the normalized Council turn (position, stance, confidence, hard_constraints, ...)
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_creation_input_tokens: int = 0  # of input_tokens: written to Anthropic's prompt cache
    cache_read_input_tokens: int = 0  # of input_tokens: read from it
    stop_reason: str | None = None
    audit_id: int | None = None
    error: str | None = None


@dataclass
class Gap:
    """A domain the memo cannot speak for, and why. A gap is reported, never silently omitted, and never rerouted to another agent."""

    domain: str
    agent_id: str
    reason: str
    stage: str
    detail: str = ""  # e.g. "needs the internal tier"


@dataclass
class LedgerEntry:
    stage: str
    agent_id: str
    model: str
    input_tokens: int
    output_tokens: int
    thinking_tokens: int
    flat_cost_usd: float
    status: str  # ok | failed | timed_out | blocked
    seconds: float = 0.0


@dataclass
class ConsultContext:
    orchestration_id: str
    tier: str
    query: str
    plan: dict[str, Any] = field(default_factory=dict)  # the planner's facts only: agents, risk, required approver (never a way to widen the tier)
    subtasks: list[SubTask] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    ledger: list[LedgerEntry] = field(default_factory=list)
    stage_log: list[dict[str, Any]] = field(default_factory=list)  # what each stage's tier and kill-switch gate decided
    synthesis: dict[str, Any] | None = None
    gate: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ writes (called only by the pipeline)
    def subtask(self, agent_id: str) -> SubTask | None:
        return next((t for t in self.subtasks if t.agent_id == agent_id), None)

    def add_gap(self, domain: str, agent_id: str, reason: str, stage: str, detail: str = "") -> None:
        if not any(g.agent_id == agent_id and g.reason == reason and g.stage == stage for g in self.gaps):
            self.gaps.append(Gap(domain, agent_id, reason, stage, detail))

    def record_call(self, entry: LedgerEntry) -> None:
        self.ledger.append(entry)

    # ------------------------------------------------------------------ reads
    def completed(self) -> list[SubTask]:
        return [t for t in self.subtasks if t.status == COMPLETED]

    def covered_agents(self) -> list[str]:
        return [t.agent_id for t in self.completed()]

    def totals(self) -> dict[str, Any]:
        """Sums of the ledger. ``flat_cost_usd`` is the registry's flat price per call, NOT token pricing."""
        return {
            "calls": len(self.ledger),
            "input_tokens": sum(e.input_tokens for e in self.ledger),
            "output_tokens": sum(e.output_tokens for e in self.ledger),
            "thinking_tokens": sum(e.thinking_tokens for e in self.ledger),
            "flat_cost_usd": round(sum(e.flat_cost_usd for e in self.ledger), 6),
            "cost_basis": "registry cost_per_query_usd per model call (not token pricing)",
        }

    def by_agent(self) -> dict[str, dict[str, Any]]:
        """The shape CostTracker.record_actual takes for by_agent: per agent, calls, tokens and flat cost."""
        out: dict[str, dict[str, Any]] = {}
        for e in self.ledger:
            row = out.setdefault(e.agent_id, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
            row["calls"] += 1
            row["input_tokens"] += e.input_tokens
            row["output_tokens"] += e.output_tokens
            row["cost_usd"] = round(row["cost_usd"] + e.flat_cost_usd, 6)
        return out

    def snapshot(self) -> dict[str, Any]:
        """ids, statuses, counts and numbers ONLY: the question, the plan text, every model reply and the gate's reason and violation text are deliberately absent."""
        return {
            "orchestration_id": self.orchestration_id,
            "tier": self.tier,
            "subtasks": [{"agent_id": t.agent_id, "domain": t.domain, "status": t.status, "input_tokens": t.input_tokens,
                          "output_tokens": t.output_tokens, "audit_id": t.audit_id, "error": t.error} for t in self.subtasks],
            "covered": self.covered_agents(),
            "gaps": [{"domain": g.domain, "agent_id": g.agent_id, "reason": g.reason, "stage": g.stage} for g in self.gaps],
            "stages_gated": [{"stage": g["stage"], "allowed": g["allowed"], "blocked": sorted(g["blocked"])} for g in self.stage_log],
            "ledger": [{"stage": e.stage, "agent_id": e.agent_id, "status": e.status, "input_tokens": e.input_tokens,
                        "output_tokens": e.output_tokens, "flat_cost_usd": e.flat_cost_usd} for e in self.ledger],
            "totals": self.totals(),
            # The COO quality gate, as a status and numbers only: its reason and its violations are the model's words about the memo, so (like every model text) they stay out.
            "gate": {"status": self.gate.get("status"), "decided_by": self.gate.get("decided_by"), "violations": len(self.gate.get("violations") or []),
                     "calls": self.gate.get("calls", 0)} if self.gate else None,
        }

