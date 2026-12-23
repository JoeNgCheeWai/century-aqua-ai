"""
The shared helpers (app/shared): the tier ladder and naive_utc. They replaced several private copies, so these tests pin that
  * the ladder is still free < pro < enterprise < consultation < internal (consultation ABOVE enterprise: every tier gate depends on it);
  * every old name (ctl.TIER_LEVELS, orchestrator_agent.TIER_HIERARCHY, agent_registry.TIERS ...) is the one shared object;
  * naive_utc reads datetimes and ISO text exactly as the three private copies did, and never raises;
  * the package imports nothing from the rest of the app.

    python -m unittest tests.test_shared_helpers   (from backend/)
"""

from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.memory import controller as ctl  # noqa: E402
from app.orchestration import agent_registry as reg  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402
from app.shared.constants import LOWEST_TIER, TIER_HIERARCHY, TIERS, normalize_tier, tier_level  # noqa: E402
from app.shared.utils import naive_utc  # noqa: E402


class TheTierLadderTests(unittest.TestCase):
    def test_the_order_is_the_one_every_gate_was_built_on(self):
        self.assertEqual(TIER_HIERARCHY, {"free": 0, "pro": 1, "enterprise": 2, "consultation": 3, "internal": 4})
        self.assertEqual(TIERS, ("free", "pro", "enterprise", "consultation", "internal"))
        self.assertEqual(LOWEST_TIER, "free")

    def test_consultation_is_above_enterprise(self):
        self.assertGreater(tier_level("consultation"), tier_level("enterprise"))
        self.assertGreater(tier_level("enterprise"), tier_level("pro"))

    def test_the_cmo_gate_still_lets_consultation_in_and_enterprise_out(self):
        self.assertEqual(reg.get_agent("cmo").max_tier, "consultation")
        self.assertTrue(reg.can_use("cmo", "consultation"))
        self.assertFalse(reg.can_use("cmo", "enterprise"))

    def test_every_old_name_is_the_one_shared_object(self):
        self.assertIs(ctl.TIER_LEVELS, TIER_HIERARCHY)
        self.assertIs(oa.TIER_HIERARCHY, TIER_HIERARCHY)
        self.assertIs(reg.TIERS, TIERS)
        self.assertEqual(reg.LOWEST_TIER, LOWEST_TIER)
        self.assertIs(oa.normalize_tier, normalize_tier)
        self.assertIs(reg.normalize_tier, normalize_tier)
        self.assertIs(reg.tier_level, tier_level)

    def test_the_memory_policy_tiers_are_rungs_of_the_ladder(self):
        self.assertEqual(mc.FULL_MEMORY_TIERS, frozenset({"enterprise", "consultation"}))
        self.assertTrue(mc.FULL_MEMORY_TIERS <= set(TIER_HIERARCHY))

    def test_normalize_tier_fails_closed_to_free(self):
        for odd in (None, "", "   ", 42, 3.5, True, [], "platinum", "ENTERPRISES"):
            self.assertEqual(normalize_tier(odd), "free", repr(odd))
        self.assertEqual(normalize_tier("  ENTERPRISE "), "enterprise")
        self.assertEqual(normalize_tier("Internal"), "internal")

    def test_tier_level_is_the_rank_and_an_unknown_tier_is_zero(self):
        self.assertEqual([tier_level(t) for t in TIERS], [0, 1, 2, 3, 4])
        for odd in (None, "", 42, "platinum"):
            self.assertEqual(tier_level(odd), 0, repr(odd))
        self.assertEqual(tier_level(" Consultation "), 3)


class NaiveUtcTests(unittest.TestCase):
    def test_a_zoned_datetime_becomes_naive_utc(self):
        plus7 = timezone(timedelta(hours=7))
        self.assertEqual(naive_utc(datetime(2026, 12, 1, 12, 0, tzinfo=plus7)), datetime(2026, 12, 1, 5, 0))
        self.assertIsNone(naive_utc(datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)).tzinfo)

    def test_a_naive_datetime_is_returned_unchanged(self):
        moment = datetime(2026, 12, 1, 12, 30, 5)
        self.assertEqual(naive_utc(moment), moment)

    def test_iso_text_is_read_with_or_without_a_zone(self):
        self.assertEqual(naive_utc("2026-12-01T12:00:00Z"), datetime(2026, 12, 1, 12, 0))
        self.assertEqual(naive_utc("2026-12-01T12:00:00+07:00"), datetime(2026, 12, 1, 5, 0))
        self.assertEqual(naive_utc("2026-12-01T12:00:00"), datetime(2026, 12, 1, 12, 0))

    def test_anything_else_is_none_and_nothing_raises(self):
        for bad in (None, "", "not a date", "2026-13-45", 0, 12345, 1.5, [], {}, date(2026, 12, 1)):
            self.assertIsNone(naive_utc(bad), repr(bad))


class ThePackageStaysAtTheBottomTests(unittest.TestCase):
    def test_app_shared_imports_nothing_from_the_rest_of_the_app(self):
        for path in (BACKEND_DIR / "app" / "shared").glob("*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                self.assertFalse(stripped.startswith(("from app", "import app")), f"{path.name}:{number}: {stripped}")


if __name__ == "__main__":
    unittest.main()
