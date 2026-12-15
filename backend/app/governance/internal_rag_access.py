"""
ACCESS CONTROL FOR THE CENTURY INTERNAL RAG (the "Walled Garden": Century Aquaculture's proprietary knowledge, kept apart from the public ``century-aqua-rag``).

    can_access_internal_rag(agent_role, tier) -> bool                 True ONLY for a Tier 4 internal executive role
    get_internal_rag_access_summary(agent_role, tier) -> dict         {"allowed": bool, "reason": str}, for logging and debugging

THE RULE (hard-coded, no setting can widen it): access needs BOTH ``tier == 4`` AND a role in INTERNAL_RAG_ROLES (CTO, COO, CAO, CSO, CMO, COS).
  * Tier 3 (Enterprise) agents: NO. They only ever see sanitized summaries released through the COO's approval workflow.
  * Tier 1 and Tier 2 users: NEVER.
  * An unknown role at tier 4, or a known role at the wrong tier: NO. Anything that is not a plain int tier (a string, a bool, None) is NO.
The role is compared without regard to case and surrounding spaces ("cao" and "CAO" are the same executive). Pure functions: no I/O, never raise.
"""

from __future__ import annotations

from typing import Any

INTERNAL_RAG_TIER = 4
INTERNAL_RAG_ROLES = frozenset({"CTO", "COO", "CAO", "CSO", "CMO", "COS"})  # the Tier 4 internal executives; the CEO reaches the data through them


def _role(agent_role: Any) -> str:
    return agent_role.strip().upper() if isinstance(agent_role, str) else ""


def _is_tier(tier: Any) -> bool:
    return isinstance(tier, int) and not isinstance(tier, bool)


def can_access_internal_rag(agent_role: str, tier: int) -> bool:
    """True only when ``tier`` is exactly 4 and ``agent_role`` is one of the Tier 4 internal roles. False for everything else, including unknown roles. Never raises."""
    return _is_tier(tier) and tier == INTERNAL_RAG_TIER and _role(agent_role) in INTERNAL_RAG_ROLES


def get_internal_rag_access_summary(agent_role: str, tier: int) -> dict[str, Any]:
    """``{"allowed": bool, "reason": str}``: the decision of can_access_internal_rag and why. The reason is fixed wording (never echoes the caller's text). Never raises."""
    if not _is_tier(tier):
        return {"allowed": False, "reason": "Denied: the tier is not a whole number."}
    if tier != INTERNAL_RAG_TIER:
        if tier == 3:
            return {"allowed": False, "reason": "Denied: Tier 3 (Enterprise) agents may only receive sanitized summaries through the COO approval workflow."}
        if tier in (1, 2):
            return {"allowed": False, "reason": f"Denied: Tier {tier} users never have access to the internal knowledge base."}
        return {"allowed": False, "reason": "Denied: only Tier 4 internal agents have access to the internal knowledge base."}
    role = _role(agent_role)
    if not role:
        return {"allowed": False, "reason": "Denied: no agent role was given."}
    if role not in INTERNAL_RAG_ROLES:
        return {"allowed": False, "reason": "Denied: the role is not a Tier 4 internal role."}
    return {"allowed": True, "reason": f"Allowed: {role} is a Tier 4 internal role."}
