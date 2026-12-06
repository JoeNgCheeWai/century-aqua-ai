"""
The DETERMINISTIC DECOMPOSER: one sub-task per reachable domain, no model call.

    decomposition = decompose(plan_agents, tier)

WHY NOT A MODEL. The consultation's decomposition is a fixed four-domain template (feasibility, market, operations, technology). A model decomposer would add
a call, a cost, an injection surface (the question is untrusted text) and nondeterminism, for a gain nobody has measured. THE COST OF THE DETERMINISTIC
CHOICE: every reachable domain is asked, relevant or not (a pure market question still gets a feasibility memo). The model is never given a say in WHICH
agents run, so it can never widen the tier.

WHAT IT DOES:
  * a domain whose agent the tier can reach (and that the planner listed) becomes a SubTask with a fixed domain brief from DOMAINS below;
  * a domain whose agent the tier CANNOT reach becomes a GAP with its reason ("tier", and which tier is needed). It is reported, never silently omitted,
    and never rerouted: another agent would be answering outside its domain;
  * fewer than MIN_COVERED reachable domains is not a decomposition (one voice is not a consultation): ``viable`` is False and the caller declines.
The tier caps are NOT changed here or anywhere: reach is decided by council_governance.tier_allows, i.e. the registry's min_tier and the orchestrator's one tier
ladder. A killed agent is a different gap, found later by the per-stage kill-switch read (it can change between planning and running).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agents import council_governance as governance
from app.agents.consult_context import GAP_TIER, Gap, SubTask

# agent -> (domain, what its sub-task asks). The domains follow the orchestration design doc's four-domain consultation (feasibility, market, operations,
# technology). Each brief names what the agent must NOT guess at, so a missing piece is reported as missing data instead of invented.
DOMAINS: dict[str, tuple[str, str]] = {
    "cao": ("biological and technical feasibility",
            "Is it biologically and technically feasible? Species, biology, water quality, farm science, aquaculture regulation and the evidence for each. "
            "Name the biological risks and what trial evidence exists."),
    "cmo": ("market demand and competition",
            "Is there demand, and who else serves it? Customers, competition, pricing and how the offer would reach the market. "
            "Do not invent market sizes or prices: say what data is missing."),
    "coo": ("operations and regulatory compliance",
            "Can it be run? Budget and cost, staffing, timeline, supply chain, operational risk and regulatory compliance. "
            "Do not invent costs or dates: say what data is missing."),
    "cto": ("technology and data infrastructure",
            "What technology and data does it need? Systems, infrastructure, data requirements and security. "
            "Do not invent system capabilities: say what you would need to check."),
    "cso": ("science, fish health and technology feasibility",
            "Is it scientifically sound, and what does it do to fish health? Disease and biosecurity risk, genetics, nutrition and water-quality science, and the "
            "evidence for each. Evaluate any emerging technology or innovation the question relies on with a practical, evidence-based lens: what is proven and what is "
            "hype, and whether it works in real farm operations or solves one problem and creates others. Do not invent studies or figures: say what evidence is missing."),
}
DOMAIN_ORDER = ("cao", "cmo", "coo", "cto", "cso")  # the order the planner lists a strategic question's agents in (the CSO last, so the existing order is unchanged)
MIN_COVERED = 2


@dataclass
class Decomposition:
    subtasks: list[SubTask] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)

    @property
    def viable(self) -> bool:
        return len(self.subtasks) >= MIN_COVERED


def decompose(plan_agents: list[str], tier: str) -> Decomposition:
    """
    One SubTask per domain whose agent is in ``plan_agents`` (the planner's already tier-filtered list) AND reachable at ``tier``; a Gap for every other
    domain. Deterministic: the same inputs always give the same output, and no input can add a domain that is not in DOMAINS.
    """
    wanted = set(plan_agents or [])
    result = Decomposition()
    for agent_id in DOMAIN_ORDER:
        domain, brief = DOMAINS[agent_id]
        if agent_id in wanted and governance.tier_allows(tier, agent_id):
            result.subtasks.append(SubTask(agent_id, domain, brief))
        else:
            result.gaps.append(Gap(domain, agent_id, GAP_TIER, "decomposition", f"needs the {governance.min_tier_of(agent_id)} tier"))
    return result
