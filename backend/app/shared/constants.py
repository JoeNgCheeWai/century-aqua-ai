"""
SHARED CONSTANTS: the one definition of the subscription tier ladder.

    free < pro < enterprise < consultation < internal

CONSULTATION SITS ABOVE ENTERPRISE. That is the order every gate in the system was built on: an agent's ``min_tier`` (app/agents/registry.py, e.g. the CMO is "consultation"), the router's ``max_tier``
(orchestration/agent_registry.py), the memory controller's tier policy and the orchestrator's refusal rules are all compared against these ranks. Reordering a rung changes who may reach which agent and which memory,
so tests pin the exact ranks (tests/test_shared_helpers.py and the older ``TIER_HIERARCHY`` pins). Do not "tidy" the order.

Every older name is kept and now points here, so nothing that imported it changes:
    memory/controller.py            TIER_LEVELS        is TIER_HIERARCHY
    orchestration/orchestrator_agent.py   TIER_HIERARCHY, normalize_tier
    orchestration/agent_registry.py       TIERS, LOWEST_TIER, normalize_tier, tier_level

This module imports nothing from the rest of ``app``, so any layer may import it.
"""

from __future__ import annotations

from typing import Any

TIER_HIERARCHY: dict[str, int] = {"free": 0, "pro": 1, "enterprise": 2, "consultation": 3, "internal": 4}
TIERS: tuple[str, ...] = tuple(sorted(TIER_HIERARCHY, key=TIER_HIERARCHY.__getitem__))  # lowest first
LOWEST_TIER: str = TIERS[0]


def normalize_tier(user_tier: Any) -> str:
    """A known tier name (case and surrounding spaces are ignored). Anything unrecognised (None, a number, 'platinum') fails closed to the lowest tier, 'free'. Never upwards."""
    tier = user_tier.strip().lower() if isinstance(user_tier, str) else ""
    return tier if tier in TIER_HIERARCHY else LOWEST_TIER


def tier_level(tier: Any) -> int:
    """The numeric rank of a tier (higher is more privileged). An unrecognised tier ranks as 'free' (0): it fails closed and can never unlock anything."""
    return TIER_HIERARCHY[normalize_tier(tier)]
