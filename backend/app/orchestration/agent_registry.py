"""
THE ORCHESTRATION AGENT REGISTRY (Phase 1 of the AI Orchestration Layer, the "Chief of Staff").

WHAT IT IS. A small, in-memory table of the six core agents (dr_aqua, cao, coo, cmo, cto, cso) with just the facts a ROUTER needs: what each agent is for
(``capabilities``), which model tier it runs on by default (``default_model``), who may use it (``max_tier``), how expensive it is to call (``cost_weight``, 1 to 10)
and which tools it owns (``tools``). Plain frozen dataclasses in a dict, so moving it to Postgres later means replacing ``AGENT_REGISTRY`` and nothing that reads it.

WHAT IT IS NOT. It is not the live roster. ``app/agents/registry.py`` stays the one source of truth for the kill switch, the endpoints and the council, and nothing here
changes it. This table is read only by app/orchestration/chief_of_staff.py. tests/test_chief_of_staff.py compares the two (same agents, same model tiers, same tool names)
so they cannot drift apart without a test failing.

``max_tier`` (the name is the brief's) is the tier that UNLOCKS the agent: that tier and every tier above it may use it. The ladder is free < pro < enterprise <
consultation < internal, the same ladder as orchestrator_agent.TIER_HIERARCHY. "free" is on the ladder because Dr. Aqua is the free tier's agent. An unknown tier name
fails CLOSED to "free", never upwards.

KNOWN DIFFERENCE FROM THE LIVE REGISTRY (a decision for a person, not a bug): the live registry gates the CTO at "internal". The Phase 1 brief routes a routine code task
from an "enterprise" user to the CTO, so the CTO is "enterprise" here. Nothing in the live system reads this table yet.
"""

from __future__ import annotations

from dataclasses import dataclass

TIERS: tuple[str, ...] = ("free", "pro", "enterprise", "consultation", "internal")
MODEL_CHOICES: tuple[str, ...] = ("haiku", "sonnet")  # tier names, never model ids: app/agents/model_tiers.py maps them to ids from an allow-list
LOWEST_TIER = TIERS[0]


@dataclass(frozen=True)
class RegisteredAgent:
    agent_id: str
    capabilities: tuple[str, ...]  # plain labels: what the agent is for
    default_model: str  # "haiku" (fast, cheap) or "sonnet" (deep reasoning, code)
    max_tier: str  # the tier that unlocks the agent (see the module note)
    cost_weight: int  # 1 (cheapest) to 10 (dearest): a relative weight, not dollars
    tools: tuple[str, ...] = ()  # every tool the live agent offers its model, in the order it offers them

    def __post_init__(self) -> None:
        if not self.agent_id or not self.capabilities:
            raise ValueError(f"agent {self.agent_id!r} needs an id and at least one capability")
        if self.default_model not in MODEL_CHOICES:
            raise ValueError(f"agent {self.agent_id!r}: default_model must be one of {MODEL_CHOICES}, not {self.default_model!r}")
        if self.max_tier not in TIERS:
            raise ValueError(f"agent {self.agent_id!r}: max_tier must be one of {TIERS}, not {self.max_tier!r}")
        if not (isinstance(self.cost_weight, int) and not isinstance(self.cost_weight, bool) and 1 <= self.cost_weight <= 10):
            raise ValueError(f"agent {self.agent_id!r}: cost_weight must be a whole number from 1 to 10, not {self.cost_weight!r}")


_MEMORY = ("save_memory", "search_memory")

_AGENTS: tuple[RegisteredAgent, ...] = (
    # The customer-facing agent: cheap, fast, no tools. The free tier's only agent, and the fallback every downgrade lands on.
    RegisteredAgent("dr_aqua", ("factual_qa", "general_aquaculture", "chitchat"), "haiku", "free", 2),
    # Strategy and aquaculture biology.
    RegisteredAgent(
        "cao", ("biology", "water_quality", "aquaculture_strategy", "farm_analysis"), "sonnet", "enterprise", 6,
        tools=("read_farm_records", "read_knowledge_base", "diagnose_recommendation", "submit_plan_for_approval", *_MEMORY),
    ),
    # Cost, cash, logistics, compliance and operations. Also the agent that decides the other executives' plans, which is why its decision tools are withheld
    # from an orchestrated run (see chief_of_staff.WITHHELD_IN_ORCHESTRATED_RUNS).
    RegisteredAgent(
        "coo", ("operations", "cost", "logistics", "compliance", "finance"), "haiku", "pro", 3,
        tools=("read_farm_records", "read_audit_log", "read_operations_summary", "diagnose_operational_routing", "manage_fetch_queue", "review_executive_task",
               "notify_ceo_of_critical_decision", "get_all_audit_logs", "generate_audit_report", "promote_memory", "consolidate_memories", "review_immune_flags",
               "recommend_immune_tuning", "coo_approve_hotfix", "review_documentation_draft", *_MEMORY),
    ),
    # Marketing, brand and media. generate_image costs money per call.
    RegisteredAgent(
        "cmo", ("marketing", "brand", "content", "media"), "sonnet", "consultation", 5,
        tools=("generate_image", "read_brand_file", "diagnose_asset_request", "submit_plan_for_approval", *_MEMORY),
    ),
    # Code, architecture, security and devops. The most expensive agent to call: the most tool rounds and the largest prompt.
    RegisteredAgent(
        "cto", ("code", "architecture", "debugging", "security", "devops"), "sonnet", "enterprise", 8,
        tools=("github_read_file", "diagnose_boardroom_session", "submit_plan_for_approval", "get_rejection_feedback", "research_tech_literature", "emergency_fetch", "propose_hotfix", "run_sandbox_tests", "create_emergency_pr", "rollback_hotfix", *_MEMORY),
    ),
    # Fish health, pathology, vaccines, biosecurity and the scientific literature. No tools.
    RegisteredAgent("cso", ("fish_health", "pathology", "vaccinology", "biosecurity", "scientific_synthesis"), "sonnet", "enterprise", 7),
)

AGENT_REGISTRY: dict[str, RegisteredAgent] = {agent.agent_id: agent for agent in _AGENTS}
if len(AGENT_REGISTRY) != len(_AGENTS):
    raise RuntimeError("agent_registry: duplicate agent id")


def normalize_tier(user_tier: object) -> str:
    """A known tier name (case and surrounding spaces are ignored). Anything unrecognised (None, a number, 'platinum') fails closed to the lowest tier."""
    tier = user_tier.strip().lower() if isinstance(user_tier, str) else ""
    return tier if tier in TIERS else LOWEST_TIER


def tier_level(tier: object) -> int:
    return TIERS.index(normalize_tier(tier))


def is_registered(agent_id: object) -> bool:
    return isinstance(agent_id, str) and agent_id in AGENT_REGISTRY


def get_agent(agent_id: str) -> RegisteredAgent:
    """The agent's entry. Raises KeyError for an agent that is not registered (a router must never guess one)."""
    try:
        return AGENT_REGISTRY[agent_id]
    except (KeyError, TypeError):
        raise KeyError(f"unknown agent: {agent_id!r}") from None


def can_use(agent_id: str, user_tier: object) -> bool:
    """True when ``user_tier`` is at or above the tier that unlocks the agent. An unregistered agent is never usable (fail closed)."""
    if not is_registered(agent_id):
        return False
    return tier_level(user_tier) >= TIERS.index(AGENT_REGISTRY[agent_id].max_tier)


def list_agents() -> list[RegisteredAgent]:
    return list(AGENT_REGISTRY.values())


def agents_with_capability(capability: str) -> list[RegisteredAgent]:
    """Every agent that advertises ``capability``, cheapest first (ties broken by id, so the order never depends on the table's order)."""
    found = [agent for agent in AGENT_REGISTRY.values() if capability in agent.capabilities]
    return sorted(found, key=lambda agent: (agent.cost_weight, agent.agent_id))
