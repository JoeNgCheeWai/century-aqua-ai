"""
Regression guard for the orchestration id collision: the id the planner gives each orchestration must be unique even when the clock does not move.

    cd backend; python -m unittest tests.test_orchestration_id_unique

The id used to be a hash of the query and datetime.now(). On Windows the clock ticks about every 15 ms, so plans made in one tick got the same id, and CostTracker.record_actual
(which updates the FIRST record that has a given id) then put one run's spend on another run's record. The id now ends in a uuid4, so uniqueness does not depend on the clock.

No database, no network, no model. Most tests FREEZE the clock (every datetime.now() returns the same instant): that is the worst case of the collision, reproduced
deterministically on every platform, instead of hoping the real clock is slow enough to trip it.
"""

import hashlib
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.orchestration import orchestrator_agent as oa  # noqa: E402

QUERY = "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones"
FROZEN = datetime(2026, 12, 6, 10, 0, 0, 123000)
MANY = 2000


class FrozenClock:
    """Stands in for the datetime class inside orchestrator_agent: now() never moves, which is the 15 ms tick collision at its worst."""

    @staticmethod
    def now():
        return FROZEN


def frozen_clock():
    return mock.patch.object(oa, "datetime", FrozenClock)


def plan_ids(orch, count):
    return [orch.plan_orchestration(QUERY, "consultation")["orchestration_id"] for _ in range(count)]


class OrchestrationIdUniquenessTests(unittest.TestCase):
    def test_a_frozen_clock_really_reproduces_the_old_collision(self):
        # The premise of the tests below: with the clock frozen, the OLD formula (hash of query + clock, 12 hex characters) gives every call the same value.
        with frozen_clock():
            old = {hashlib.sha256(f"{QUERY}{oa.datetime.now().isoformat()}".encode()).hexdigest()[:12] for _ in range(MANY)}
        self.assertEqual(len(old), 1)

    def test_thousands_of_plans_in_a_tight_loop_all_get_different_ids_even_when_the_clock_does_not_move(self):
        orch = oa.OrchestratorV1()
        with frozen_clock():
            ids = plan_ids(orch, MANY)
        self.assertEqual((len(ids), len(set(ids))), (MANY, MANY))
        self.assertEqual(len({record.orchestration_id for record in orch.cost_tracker.orchestrations}), MANY)  # the tracker holds MANY distinct records, one per plan

    def test_thousands_of_plans_in_a_tight_loop_are_unique_with_the_real_clock_too(self):
        ids = plan_ids(oa.OrchestratorV1(), MANY)
        self.assertEqual((len(ids), len(set(ids))), (MANY, MANY))

    def test_ids_made_by_several_threads_at_once_are_unique(self):
        orch = oa.OrchestratorV1()
        with frozen_clock(), ThreadPoolExecutor(max_workers=8) as pool:
            ids = [i for chunk in pool.map(lambda _: plan_ids(orch, MANY // 8), range(8)) for i in chunk]
        self.assertEqual((len(ids), len(set(ids))), (MANY, MANY))

    def test_the_id_keeps_the_old_12_character_base_and_is_still_lowercase_hex(self):
        with frozen_clock():
            legacy = hashlib.sha256(f"{QUERY}{FROZEN.isoformat()}".encode()).hexdigest()[:12]
            orch_id = plan_ids(oa.OrchestratorV1(), 1)[0]
        self.assertTrue(orch_id.startswith(legacy))  # the format is a superset of the old one: nothing that read the first 12 characters changes
        self.assertRegex(orch_id, r"^[0-9a-f]{44}$")  # 12 (the old base) + 32 (uuid4 hex)


class SpendAttributionTests(unittest.TestCase):
    """The consequence of a collision, which is why it mattered: record_actual must put a run's spend on THAT run's record."""

    def test_two_runs_planned_in_the_same_tick_each_get_their_own_spend(self):
        tracker = oa.CostTracker()
        cls = oa.enforce_tier_limits(oa.classify_query(QUERY, "consultation"))
        with frozen_clock():
            first, second = tracker.log_orchestration(cls, QUERY), tracker.log_orchestration(cls, QUERY)
        self.assertNotEqual(first.orchestration_id, second.orchestration_id)
        tracker.record_actual(second.orchestration_id, input_tokens=700, output_tokens=270, cost_usd=0.025, status="completed")
        self.assertEqual((second.actual_input_tokens, second.actual_output_tokens, second.actual_cost_usd, second.status), (700, 270, 0.025, "completed"))
        self.assertEqual((first.actual_input_tokens, first.actual_output_tokens, first.actual_cost_usd, first.status), (None, None, None, "planned"))  # untouched
        tracker.record_actual(first.orchestration_id, input_tokens=5, output_tokens=6, cost_usd=0.001, status="failed")
        self.assertEqual((first.actual_input_tokens, first.status, second.actual_input_tokens, second.status), (5, "failed", 700, "completed"))
        self.assertEqual(tracker.get_total_spend(), round(0.025 + 0.001, 4))  # each actual counted once


if __name__ == "__main__":
    unittest.main()
