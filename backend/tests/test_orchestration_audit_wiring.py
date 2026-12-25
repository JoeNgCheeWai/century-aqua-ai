"""
Tests for the ORCHESTRATION COST LEDGER AND PLAN AUDIT wiring (Doctrine 1.3 Law 3 and Part 6.1), all behind ENABLE_ORCHESTRATION_COST_TRACKING (default OFF).

    cd backend; python -m unittest tests.test_orchestration_audit_wiring

NO network, NO real model, NO database: every client is a scripted fake and the audit writers are stubbed (the SQL writer is checked against a fake connection). What is proven:
  * a multi-agent plan writes ONE ``plan_created`` AdminAuditLog row BEFORE its first specialist runs, with ids, limits and the estimated dollars and never the question or a sub-task's text;
  * with the switch off, for a plan-only call, or for a single task, no such row is written; a failed write never stops the run;
  * the unified ledger accumulates every sub-task's tokens and dollars (per sub-task and per phase), also when the sub-tasks run in parallel;
  * the Chief of Staff is offered, and can call, the read-only planning tools ``estimate_plan_cost`` and ``get_query_cost`` (and still cannot change a budget).
NOT proven here: real spend, or a real model deciding to call a tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cos_agent, cos_cost_tools, exec_tools, llm_cache  # noqa: E402
from app.agents.model_tiers import tier_model  # noqa: E402
from app.governance import db  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import orchestration_ledger as ol  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from tests.test_chief_of_staff import COMPLEX_QUERY  # noqa: E402
from tests.test_orchestration_cost_tracking import AsyncClient, CosLoopCase, FakeAgents, PlanRun, TrackingCase, haiku_cost, reply, sonnet_cost, tool_reply  # noqa: E402

DELTA = 1e-8
CREATED_KEYS = {"plan_id", "user_tier", "query_type", "selected_agents", "decomposition_reason", "sub_task_count", "sub_tasks", "will_synthesize", "estimate", "estimate_basis",
                "message_chars", "message_hash"}
SUB_TASK_KEYS = {"sub_task_id", "agent", "dependencies", "max_output_tokens", "max_tool_rounds"}
ESTIMATE_KEYS = {"total_usd", "specialists_usd", "synthesis_usd", "spent_usd", "projected_run_usd", "tokens_in", "tokens_out", "tokens_total", "skipped"}


class OrderedAgents(FakeAgents):
    """The specialists, recording WHEN each one ran into a shared event list, so a test can say what came before what."""

    def __init__(self, events, **kwargs):
        super().__init__(**kwargs)
        self.events = events

    def answer_for(self, agent):
        inner = super().answer_for(agent)

        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.events.append(f"agent:{agent}")
            return await inner(prompt, history, use_rag, audit, user_id)
        return answer


def ordered_run(**kwargs):
    """A PlanRun whose plan_created writer and specialists record into one list; returns (run, events)."""
    events: list[str] = []
    run = PlanRun(OrderedAgents(events), **kwargs)

    async def created(details, run_id):
        events.append("plan_created")
        return "55"
    run.created = mock.AsyncMock(side_effect=created)
    return run, events


class PlanCreatedRowTests(TrackingCase):
    def setUp(self):
        super().setUp()
        self.switch()

    def test_a_multi_agent_plan_writes_one_plan_created_row_before_any_specialist_runs(self):
        run, events = ordered_run()
        plan = run()
        run.created.assert_awaited_once()
        self.assertEqual(events[0], "plan_created")  # the row comes FIRST
        self.assertEqual(sorted(events[1:]), ["agent:cao", "agent:cmo"])
        self.assertEqual((plan["status"], plan["execution_mode"]), ("ready", "parallel"))

    def test_the_row_has_the_documented_schema_and_the_plans_own_numbers(self):
        run, _ = ordered_run()
        plan = run()
        details, run_id = run.created.await_args.args
        self.assertEqual(set(details), CREATED_KEYS)
        self.assertEqual(run_id, plan["cost"]["breakdown"]["run_id"])
        self.assertEqual((details["plan_id"], details["user_tier"], details["query_type"], details["sub_task_count"], details["will_synthesize"]), (run_id, "consultation", "strategic", 2, True))
        self.assertEqual([t["agent"] for t in details["sub_tasks"]], ["cao", "cmo"])
        for task in details["sub_tasks"]:
            self.assertEqual(set(task), SUB_TASK_KEYS)
        self.assertEqual(set(details["estimate"]), ESTIMATE_KEYS)
        wanted = ol.estimate_plan_cost(plan["decomposition"]["sub_tasks"], synthesize=True)
        self.assertAlmostEqual(details["estimate"]["total_usd"], wanted["total_usd"], delta=DELTA)
        self.assertGreater(details["estimate"]["total_usd"], 0)
        self.assertAlmostEqual(details["estimate"]["spent_usd"], haiku_cost(120, 5) + sonnet_cost(300, 120), delta=DELTA)  # the router and decomposer were already paid for

    def test_the_row_never_holds_the_question_or_a_sub_task_description(self):
        run, _ = ordered_run()
        plan = run("SECRET-QUESTION " + COMPLEX_QUERY)
        details, _ = run.created.await_args.args
        text = json.dumps(details, default=str)
        self.assertNotIn("SECRET", text)
        for task in plan["decomposition"]["sub_tasks"]:
            self.assertNotIn(task["description"][:30], text)
        self.assertEqual((details["message_chars"], len(details["message_hash"])), (len("SECRET-QUESTION " + COMPLEX_QUERY), 16))

    def test_the_id_reaches_the_ledger_and_the_finished_runs_own_row(self):
        run, _ = ordered_run()
        plan = run()
        breakdown = plan["cost"]["breakdown"]
        self.assertEqual(breakdown["plan_audit_id"], "55")
        self.assertEqual(breakdown["plan_estimate"]["total_usd"], run.created.await_args.args[0]["estimate"]["total_usd"])
        self.assertEqual(run.audit.await_args.args[0]["plan_created_audit_id"], "55")  # the orchestration_plan row points back at the plan_created row

    def test_the_estimate_and_the_actuals_sit_in_one_breakdown(self):
        run, _ = ordered_run()
        breakdown = run()["cost"]["breakdown"]
        self.assertGreater(breakdown["plan_estimate"]["total_usd"], 0)
        self.assertGreater(breakdown["total_cost_usd"], 0)  # both numbers in ONE place: that is what lets the estimate be checked


class PlanCreatedGateTests(TrackingCase):
    def setUp(self):
        super().setUp()
        self.switch()

    def test_with_the_switch_off_there_is_no_row_and_no_cost_key(self):
        del os.environ[ol.COST_TRACKING_ENV]
        run, events = ordered_run()
        plan = run()
        run.created.assert_not_called()
        self.assertEqual(sorted(events), ["agent:cao", "agent:cmo"])
        self.assertNotIn("cost", plan)

    def test_a_plan_only_call_writes_no_row_because_nothing_will_run(self):
        run, _ = ordered_run()
        plan = run(execute=False)
        run.created.assert_not_called()
        self.assertEqual(plan["execution_mode"], "plan_only")

    def test_a_single_task_plan_writes_no_row(self):
        run, _ = ordered_run()
        plan = run("What does RAS stand for in aquaculture?", tier="pro")
        run.created.assert_not_called()
        self.assertEqual(plan["execution_mode"], "single")

    def test_a_row_that_cannot_be_written_is_a_note_and_never_stops_the_run(self):
        run, events = ordered_run()
        run.created = mock.AsyncMock(return_value=None)
        plan = run()
        self.assertEqual(plan["execution_mode"], "parallel")
        self.assertTrue(any("plan_created row could not be written" in note for note in plan["notes"]))
        self.assertIsNone(plan["cost"]["breakdown"]["plan_audit_id"])
        self.assertEqual(sorted(events), ["agent:cao", "agent:cmo"])

    def test_a_writer_that_raises_never_stops_the_run_either(self):
        run, events = ordered_run()
        run.created = mock.AsyncMock(side_effect=RuntimeError("db down"))
        with self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            plan = run()
        self.assertEqual(sorted(events), ["agent:cao", "agent:cmo"])
        self.assertEqual(plan["status"], "ready")


class RealWriterTests(TrackingCase):
    """The real writer, against a fake connection: the action, actor, target and JSON the AdminAuditLog row will hold."""

    def test_the_sql_row_is_a_plan_created_action_by_the_chief_of_staff(self):
        executed = []

        class Cursor:
            def execute(self, sql, params):
                executed.append((sql, params))

        class Conn:
            def cursor(self):
                return Cursor()

        @contextmanager
        def fake_transaction():
            yield Conn()

        with mock.patch.object(db, "transaction", fake_transaction), mock.patch.object(db, "fetch_all", return_value=[{"id": 9}]):
            row_id = cos._write_plan_audit_sync({"plan_id": "r1", "sub_task_count": 2}, "r1", cos.datetime.now(cos.timezone.utc), cos.PLAN_CREATED_ACTION)
        sql, params = executed[0]
        self.assertEqual(row_id, "9")
        self.assertIn('INSERT INTO "AdminAuditLog"', sql)
        self.assertEqual(tuple(params[:4]), ("chief_of_staff", "plan_created", "OrchestrationRun", "r1"))
        self.assertEqual(json.loads(params[4]), {"plan_id": "r1", "sub_task_count": 2})

    def test_the_finished_runs_own_row_keeps_its_old_action(self):
        self.assertEqual((cos.PLAN_AUDIT_ACTION, cos.PLAN_CREATED_ACTION), ("orchestration_plan", "plan_created"))
        self.assertEqual(cos._write_plan_audit_sync.__defaults__, (cos.PLAN_AUDIT_ACTION,))  # called with no action it writes what it always wrote

    def test_with_no_database_or_a_failing_one_the_writer_answers_none(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertIsNone(asyncio.run(cos._record_plan_created({"a": 1}, "r1")))
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", mock.AsyncMock(side_effect=RuntimeError("x"))), \
                self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            self.assertIsNone(asyncio.run(cos._record_plan_created({"a": 1}, "r1")))

    def test_the_real_writer_is_handed_the_plan_created_action(self):
        calls = []

        async def fake_run(function, *args, **kwargs):
            calls.append(args)
            return "12"

        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", fake_run):
            self.assertEqual(asyncio.run(cos._record_plan_created({"a": 1}, "r1")), "12")
        self.assertEqual(calls[0][3], "plan_created")


class SlowAgents(FakeAgents):
    """Specialists that overlap in time (each waits for the other to have started), so the ledger really is written to by parallel sub-tasks."""

    def __init__(self, parties=2, **kwargs):
        super().__init__(**kwargs)
        self.started, self.parties = 0, parties

    def answer_for(self, agent):
        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.calls.append(agent)
            self.started += 1
            while self.started < self.parties:  # none finishes until all have begun: they ARE concurrent
                await asyncio.sleep(0)
            await llm_cache.create(self.client, model=tier_model("sonnet"), max_tokens=100, system="s", messages=[{"role": "user", "content": prompt}])
            return f"{agent.upper()} analysis"
        return answer


def sub_task_plan(*agents):
    return [{"sub_task_id": f"st-{i}", "description": f"Do the {a} part of the job.", "assigned_agent": a, "dependencies": [], "constraints": {"max_output_tokens": 500, "max_tool_rounds": 0}}
            for i, a in enumerate(agents, 1)]


class LedgerAccumulationTests(TrackingCase):
    def setUp(self):
        super().setUp()
        self.switch()

    def execute(self, agents, plan):
        patches = (mock.patch.object(pe, "_answer_function", agents.answer_for), mock.patch.object(pe, "_killed_agents", agents.kill_state))
        for patch in patches:
            patch.start()
        try:
            return asyncio.run(pe.execute_plan(plan, user_tier="consultation", user_id="u"))
        finally:
            for patch in reversed(patches):
                patch.stop()

    def test_parallel_sub_tasks_accumulate_into_one_total_and_one_row_each(self):
        agents = SlowAgents()
        with ol.run_ledger() as ledger:
            result = self.execute(agents, sub_task_plan("cao", "cmo"))
        self.assertEqual(result["status"], "completed")
        breakdown = ledger.get_breakdown()
        self.assertEqual(set(breakdown["by_sub_task"]), {"st-1", "st-2"})
        for row in breakdown["by_sub_task"].values():
            self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"]), (1, 500, 200))
            self.assertAlmostEqual(row["cost_usd"], sonnet_cost(500, 200), delta=DELTA)
        self.assertEqual({v["agent"] for v in breakdown["by_sub_task"].values()}, {"cao", "cmo"})
        self.assertAlmostEqual(breakdown["total_cost_usd"], 2 * sonnet_cost(500, 200), delta=DELTA)  # the one ledger's total is the sum of its sub-tasks
        self.assertAlmostEqual(sum(v["cost_usd"] for v in breakdown["by_sub_task"].values()), breakdown["total_cost_usd"], delta=DELTA)
        self.assertEqual(breakdown["by_phase"]["specialist"]["calls"], 2)

    def test_three_parallel_sub_tasks_are_all_on_the_one_ledger(self):
        agents = SlowAgents(parties=3)
        with ol.run_ledger() as ledger:
            self.execute(agents, sub_task_plan("cao", "cmo", "cso"))
            self.assertEqual(ledger.get_breakdown()["calls"], 3)
            self.assertAlmostEqual(ledger.get_total_cost(), 3 * sonnet_cost(500, 200), delta=DELTA)

    def test_a_call_made_outside_a_sub_task_is_in_the_phase_totals_but_in_no_sub_task(self):
        with ol.run_ledger() as ledger:
            ol.record_response(tier_model("haiku"), "router", reply(tokens_in=120, tokens_out=5))
            with ol.sub_task_scope("st-9", "coo"):
                ol.record_response(tier_model("sonnet"), "specialist", reply(tokens_in=10, tokens_out=10))
            ol.record_response(tier_model("sonnet"), "synthesizer", reply(tokens_in=10, tokens_out=10))
        breakdown = ledger.get_breakdown()
        self.assertEqual(list(breakdown["by_sub_task"]), ["st-9"])
        self.assertEqual((breakdown["calls"], breakdown["by_sub_task"]["st-9"]["calls"], breakdown["by_sub_task"]["st-9"]["agent"]), (3, 1, "coo"))

    def test_with_no_ledger_bound_the_executor_behaves_exactly_as_before(self):
        result = self.execute(SlowAgents(), sub_task_plan("cao", "cmo"))
        self.assertEqual((result["status"], result["completed_count"]), ("completed", 2))
        self.assertIsNone(ol.current_ledger())

    def test_the_tag_does_not_leak_out_of_the_sub_task(self):
        with ol.run_ledger() as ledger:
            with ol.sub_task_scope("st-1", "cao"):
                pass
            ol.record_response(tier_model("sonnet"), "specialist", reply())
        self.assertEqual(ledger.get_breakdown()["by_sub_task"], {})


class EstimateAndLedgerSlotTests(TrackingCase):
    def test_a_plan_is_priced_from_the_ledgers_own_prices(self):
        estimate = ol.estimate_plan_cost(sub_task_plan("cao", "cmo"), synthesize=True, spent_usd=0.01, tier="Consultation")
        tin, tout = ol.ESTIMATE_INPUT_TOKENS_PER_SUB_TASK, 500
        specialists = 2 * sonnet_cost(tin, tout)
        synthesis = sonnet_cost(ol.ESTIMATE_SYNTH_OVERHEAD_TOKENS + 2 * tout, ol.ESTIMATE_SYNTH_OUTPUT_TOKENS)
        self.assertAlmostEqual(estimate["specialists_usd"], specialists, delta=DELTA)
        self.assertAlmostEqual(estimate["synthesis_usd"], synthesis, delta=DELTA)
        self.assertAlmostEqual(estimate["total_usd"], specialists + synthesis, delta=DELTA)
        self.assertAlmostEqual(estimate["projected_run_usd"], 0.01 + specialists + synthesis, delta=DELTA)
        self.assertEqual((estimate["sub_task_count"], estimate["skipped"], estimate["tier"]), (2, 0, "consultation"))

    def test_a_dependency_adds_input_and_a_haiku_agent_is_priced_as_haiku(self):
        plain = ol.estimate_plan_cost([{"agent": "cao", "max_output_tokens": 100}])["total_usd"]
        chained = ol.estimate_plan_cost([{"agent": "cao", "max_output_tokens": 100, "dependencies": ["st-1"]}])["total_usd"]
        self.assertGreater(chained, plain)
        cheap = ol.estimate_plan_cost([{"agent": "dr_aqua", "max_output_tokens": 100}])
        self.assertEqual(cheap["sub_tasks"][0]["model"], "claude-haiku")
        self.assertAlmostEqual(cheap["total_usd"], haiku_cost(ol.ESTIMATE_INPUT_TOKENS_PER_SUB_TASK, 100), delta=DELTA)

    def test_bad_input_is_skipped_or_defaulted_and_never_raises(self):
        for junk in (None, "x", 5, {}, [None, 3, "a", {}, {"agent": 7}]):
            estimate = ol.estimate_plan_cost(junk)
            self.assertEqual((estimate["total_usd"], estimate["sub_task_count"]), (0.0, 0))
        many = ol.estimate_plan_cost([{"agent": "cao"}] * 9)
        self.assertEqual((many["sub_task_count"], many["skipped"]), (ol.ESTIMATE_MAX_SUB_TASKS, 4))
        huge = ol.estimate_plan_cost([{"agent": "cao", "max_output_tokens": 10 ** 9}, {"agent": "cao", "max_output_tokens": True}])
        self.assertEqual([r["tokens_out"] for r in huge["sub_tasks"]], [ol.ESTIMATE_MAX_OUTPUT_TOKENS, ol.ESTIMATE_DEFAULT_OUTPUT_TOKENS])
        self.assertEqual(ol.estimate_plan_cost([{"agent": "cao"}], spent_usd="bad")["spent_usd"], 0.0)

    def test_a_single_sub_task_is_never_given_a_synthesis(self):
        self.assertIsNone(ol.estimate_plan_cost([{"agent": "cao"}], synthesize=True)["synthesis"])

    def test_remaining_budget_and_the_estimate_slots_are_kept_copied_and_cleared(self):
        ledger = ol.OrchestrationLedger()
        ledger.record_call("claude-sonnet", "specialist", 1_000_000, 0)  # $2.00
        self.assertEqual([ledger.get_remaining_budget(b) for b in (5, 1, -1, "x", True)], [3.0, 0.0, None, None, None])
        ledger.set_plan_estimate({"total_usd": 1.5})
        ledger.set_plan_audit_id(7)
        self.assertEqual((ledger.get_breakdown()["plan_estimate"], ledger.get_breakdown()["plan_audit_id"]), ({"total_usd": 1.5}, "7"))
        ledger.get_breakdown()["plan_estimate"]["total_usd"] = 99  # a copy
        self.assertEqual(ledger.get_breakdown()["plan_estimate"]["total_usd"], 1.5)
        ledger.reset()
        self.assertEqual((ledger.get_breakdown()["plan_estimate"], ledger.get_breakdown()["plan_audit_id"], ledger.get_breakdown()["by_sub_task"]), (None, None, {}))


def call_tool(name, args=None, caller="cos"):
    return asyncio.run(cos_cost_tools.handle(name, {} if args is None else args, caller=caller))


class CosPlanningToolTests(TrackingCase):
    SUBS = [{"agent": "cao", "max_output_tokens": 1500}, {"agent": "cmo", "max_output_tokens": 1500, "depends_on": [1]}]

    def test_the_cos_can_call_estimate_plan_cost_and_gets_a_priced_plan(self):
        answer = call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS, "synthesize": True})
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["estimate"]["sub_task_count"], 2)
        self.assertGreater(answer["estimate"]["total_usd"], 0)
        self.assertEqual((answer["budget_usd"], answer["fits_budget"]), (None, None))
        self.assertIn("not a ceiling", answer["message"])

    def test_with_a_budget_it_says_whether_the_plan_fits(self):
        total = call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS})["estimate"]["total_usd"]
        fits = call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS, "budget_usd": total + 1})
        over = call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS, "budget_usd": total / 2})
        self.assertEqual((fits["fits_budget"], over["fits_budget"]), (True, False))
        self.assertIn("OVER", over["message"])
        self.assertAlmostEqual(fits["remaining_after_plan_usd"], 1.0, delta=1e-6)

    def test_what_a_run_has_already_spent_counts_against_the_budget(self):
        with ol.run_ledger() as ledger:
            ledger.record_call("claude-sonnet", "decomposer", 1_000_000, 0)  # $2.00 already spent
            answer = call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS, "budget_usd": 2.0})
        self.assertEqual((answer["estimate"]["spent_usd"], answer["fits_budget"]), (2.0, False))

    def test_get_query_cost_reads_the_run_in_progress_and_the_remaining_budget(self):
        with ol.run_ledger() as ledger:
            ledger.record_call("claude-sonnet", "specialist", 1_000_000, 0)
            answer = call_tool("get_query_cost", {"budget_usd": 5})
        self.assertTrue(answer["ok"] and answer["run_in_progress"])
        self.assertEqual((answer["breakdown"]["total_cost_usd"], answer["remaining_usd"], answer["breakdown"]["calls"]), (2.0, 3.0, 1))

    def test_get_query_cost_with_no_run_says_so_plainly(self):
        answer = call_tool("get_query_cost")
        self.assertEqual((answer["ok"], answer["run_in_progress"], answer["breakdown"]), (True, False, None))
        self.assertIn("No orchestration run is in progress", answer["message"])

    def test_nobody_but_the_cos_may_use_them_and_bad_input_is_refused_not_raised(self):
        for other in ("cao", "coo", "cmo", "dr_aqua", "ghost", "", None, 5):
            for name in ("estimate_plan_cost", "get_query_cost"):
                self.assertEqual(call_tool(name, {"sub_tasks": self.SUBS}, caller=other)["error"], "not_authorized", (name, other))
        for junk in (None, [], "x", [None], [{"no_agent": 1}]):
            self.assertEqual(call_tool("estimate_plan_cost", {"sub_tasks": junk})["error"], "invalid_request", junk)
        self.assertEqual(call_tool("estimate_plan_cost", "not a dict")["error"], "invalid_request")

    def test_the_planning_tools_change_nothing_and_are_not_the_routing_tools(self):
        self.assertEqual(cos_cost_tools.PLANNING_TOOL_NAMES, ("estimate_plan_cost", "get_query_cost"))
        self.assertFalse(set(cos_cost_tools.PLANNING_TOOL_NAMES) & set(cos_cost_tools.TOOL_NAMES))  # the three routing tools are exactly what they were
        self.assertEqual(cos_cost_tools.planning_tools_for("cos"), cos_cost_tools.PLANNING_TOOL_NAMES)
        self.assertEqual(cos_cost_tools.planning_tools_for("cao"), ())
        for role in ("cao", "coo", "cmo"):
            self.assertFalse(set(cos_cost_tools.PLANNING_TOOL_NAMES) & set(exec_tools.tool_names(role)), role)
        with mock.patch.object(cos_cost_tools, "_audit", mock.AsyncMock()) as audit:
            call_tool("estimate_plan_cost", {"sub_tasks": self.SUBS})
            call_tool("get_query_cost")
        audit.assert_not_called()


class CosLoopPlanningTests(CosLoopCase):
    """The CoS's own model loop: the planning tools are on offer and a call to one is answered from the real handler."""

    def setUp(self):
        super().setUp()
        self.switch()

    def test_the_planning_tools_are_offered_beside_the_report_and_never_a_write_tool(self):
        _, client, _ = self.ask()
        names = self.tool_names(client)
        self.assertEqual(names, [cos_cost_tools.REPORT_TOOL, "estimate_plan_cost", "get_query_cost"])
        self.assertFalse({cos_cost_tools.BUDGET_TOOL, cos_cost_tools.DISABLE_TOOL} & set(names))
        self.assertIn("estimate_plan_cost", llm_cache.text_of(client.calls[0]["system"]))  # the prompt note tells the model about them

    def test_the_model_calling_estimate_plan_cost_gets_the_estimate_and_then_answers(self):
        args = {"sub_tasks": CosPlanningToolTests.SUBS, "synthesize": True, "budget_usd": 100}
        replies = [tool_reply(("estimate_plan_cost", args)), reply("It fits. Confidence: 70%.\n\nRecommendation for human review: none.")]
        answer, client, report = self.ask("What would a two-agent plan cost against our budget?", replies=replies)
        self.assertEqual(len(client.calls), 2)
        result = client.calls[1]["messages"][-1]["content"][0]
        payload = json.loads(result["content"])
        self.assertEqual((result["tool_use_id"], result["is_error"], payload["ok"], payload["fits_budget"]), ("tu_0", False, True, True))
        self.assertEqual(payload["estimate"]["sub_task_count"], 2)
        report.assert_not_called()  # the screen-tier report was not what it asked for
        self.assertEqual(answer.execution_meta["cost_report_tool"], {"reads": 0, "timed_out": False, "planning_reads": 1})

    def test_get_query_cost_in_a_plain_conversation_says_no_run_is_in_progress(self):
        replies = [tool_reply(("get_query_cost", {})), reply("Nothing is running. Confidence: 70%.\n\nRecommendation for human review: none.")]
        _, client, _ = self.ask(replies=replies)
        payload = json.loads(client.calls[1]["messages"][-1]["content"][0]["content"])
        self.assertEqual((payload["ok"], payload["run_in_progress"]), (True, False))

    def test_a_bad_call_is_handed_back_as_an_error_not_raised(self):
        replies = [tool_reply(("estimate_plan_cost", {"sub_tasks": "nonsense"})), reply("Could not price it.")]
        _, client, _ = self.ask(replies=replies)
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_the_planning_reads_are_capped_however_many_the_model_asks_for(self):
        many = [("get_query_cost", {})] * (cos_agent.MAX_PLANNING_READS + 2)
        answer, client, _ = self.ask(replies=[tool_reply(*many), reply("done")])
        results = client.calls[1]["messages"][-1]["content"]
        self.assertEqual([r["is_error"] for r in results], [False] * cos_agent.MAX_PLANNING_READS + [True] * 2)
        self.assertEqual(answer.execution_meta["cost_report_tool"]["planning_reads"], cos_agent.MAX_PLANNING_READS)

    def test_a_write_tool_is_still_refused_and_never_run(self):
        spy = mock.AsyncMock(return_value={"ok": True})
        replies = [tool_reply((cos_cost_tools.BUDGET_TOOL, {"model": "qwen", "new_daily_limit": 0})), reply("Done.")]
        with mock.patch.object(cos_cost_tools, "adjust_routing_budget", spy):
            _, client, _ = self.ask(replies=replies)
        spy.assert_not_called()
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_with_the_switch_off_no_planning_tool_is_offered(self):
        del os.environ[ol.COST_TRACKING_ENV]
        _, client, _ = self.ask()
        self.assertEqual(self.tool_names(client), [])


if __name__ == "__main__":
    unittest.main()
