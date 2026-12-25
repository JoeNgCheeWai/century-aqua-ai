"""
Tests for ORCHESTRATION COST TRACKING (ENABLE_ORCHESTRATION_COST_TRACKING, default OFF): the ledger's record_response, the four recording hooks (the router and the decomposer in
chief_of_staff.py, the synthesizer, llm_cache.create for the specialists), the Chief of Staff's flag-gated ``cost`` and ``kill_switch`` plan keys and its plan audit row, and the read-only
cost-report tool loop of the CoS (cos_agent.py).

    cd backend; python -m unittest tests.test_orchestration_cost_tracking

NO network, NO real model, NO database: every client is a scripted fake with real-shaped ``usage``, the kill-switch reader and the audit write are stubbed. Prices are read from the modules that own
them. The ledger's own PRICING table is written out here as literals (Haiku 0.10 / 0.50, Sonnet 2.00 / 10.00 dollars per million tokens). What is proven:
  * switch OFF: the plan has exactly the keys it always had, no ledger is bound, nothing is audited, no cost tool is offered (the CoS answers with ONE plain call);
  * switch ON: the router, decomposer, every specialist and the synthesizer are recorded with their REAL tokens, the plan gains ``cost`` and ``kill_switch``, one audit row is written (no question text),
    a failing audit or kill-switch read never costs the plan, and a nested call does not start a second ledger;
  * the CoS tool loop is read-only (the budget and switch tools are never offered and a call to one is refused), bounded (rounds, reads, a timeout that falls back to one plain call), and only runs
    for a question that itself mentions cost or budget.
NOT proven here: real spend, or a real model deciding to call the tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cos_agent, cos_cost_tools, llm_cache  # noqa: E402
from app.agents.model_tiers import tier_model  # noqa: E402
from app.governance import cost_governance as cg  # noqa: E402
from app.governance.scoring import Score  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import llm_executor  # noqa: E402
from app.orchestration import orchestration_ledger as ol  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as synth_module  # noqa: E402
from tests.test_chief_of_staff import COMPLEX_QUERY, SPLIT_PLAN  # noqa: E402

FLAG = ol.COST_TRACKING_ENV
HAIKU_RATES, SONNET_RATES = (0.10, 0.50), (2.00, 10.00)  # the ledger's PRICING table, dollars per million (input, output) tokens: literals, so a price change is a visible change here
DELTA = 1e-8
SYNTHESIS = "Bottom line: scripted synthesis.\n\n## Confidence & Evidence\nScripted.\n\nRecommendation for human review: decide."
OTHER_SWITCHES = ("ENABLE_IMMUNE_SYSTEM", "ENABLE_CONFLICT_DETECTION", "ENABLE_SCENARIO_MODELING", "ENABLE_CONSCIOUS_LAYER", "ENABLE_STRATEGIC_LAYER", "ENABLE_TIER4_ROUTING")


def usage(tokens_in=100, tokens_out=40, cache_write=0, cache_read=0):
    return SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out, cache_creation_input_tokens=cache_write, cache_read_input_tokens=cache_read)


def reply(text="ok", stop="end_turn", **tokens):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=usage(**tokens))


class SyncClient:
    """The Anthropic client as the router, decomposer and synthesizer use it (synchronous), with real-shaped usage."""

    def __init__(self, text="ok", tokens_in=100, tokens_out=40):
        self.calls, self.text, self.tokens = [], text, (tokens_in, tokens_out)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return reply(self.text, tokens_in=self.tokens[0], tokens_out=self.tokens[1])


class AsyncClient:
    """The async client the specialists use (through llm_cache.create): scripted replies, recording every request."""

    def __init__(self, replies=None, tokens_in=100, tokens_out=40):
        self.calls, self.replies, self.tokens = [], list(replies or []), (tokens_in, tokens_out)
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.replies:
            return self.replies.pop(0)
        return reply("ok", tokens_in=self.tokens[0], tokens_out=self.tokens[1])


def sonnet_cost(tokens_in, tokens_out):
    return (tokens_in * SONNET_RATES[0] + tokens_out * SONNET_RATES[1]) / 1_000_000


def haiku_cost(tokens_in, tokens_out):
    return (tokens_in * HAIKU_RATES[0] + tokens_out * HAIKU_RATES[1]) / 1_000_000


class TrackingCase(unittest.TestCase):
    def setUp(self):
        env = {name: "false" for name in OTHER_SWITCHES}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(FLAG, None)
        os.environ.pop("ENABLE_QWEN_ROUTING", None)

    def switch(self, value="true"):
        os.environ[FLAG] = value


class RecordResponseTests(TrackingCase):
    def test_with_no_ledger_bound_it_does_nothing_and_never_raises(self):
        self.assertIsNone(ol.current_ledger())
        for response in (reply(), SimpleNamespace(), None, "text", SimpleNamespace(usage=None)):
            self.assertEqual(ol.record_response("claude-sonnet-5-5", "specialist", response), 0.0)

    def test_it_reads_the_real_tokens_including_cache_writes_and_reads(self):
        with ol.run_ledger() as ledger:
            cost = ol.record_response(tier_model("sonnet"), "specialist", reply(tokens_in=100, tokens_out=40, cache_write=30, cache_read=70))
        row = ledger.get_breakdown()["by_model"]["claude-sonnet"]
        self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"]), (1, 200, 40))
        self.assertAlmostEqual(cost, sonnet_cost(200, 40), delta=DELTA)

    def test_the_model_id_is_filed_under_the_right_ledger_model(self):
        with ol.run_ledger() as ledger:
            for model in (tier_model("haiku"), tier_model("sonnet"), tier_model("opus"), "qwen-flash"):
                ol.record_response(model, "router", reply())
        by_model = ledger.get_breakdown()["by_model"]
        self.assertEqual({m: v["calls"] for m, v in by_model.items()}, {"qwen": 1, "claude-haiku": 1, "claude-sonnet": 1, "claude-opus": 1})

    def test_a_model_the_ledger_does_not_price_is_counted_as_rejected_not_raised(self):
        with ol.run_ledger() as ledger, self.assertLogs("app.orchestration.orchestration_ledger", level="WARNING"):
            self.assertEqual(ol.record_response("qwen4-max", "specialist", reply()), 0.0)
            self.assertEqual(ol.record_response(None, "specialist", reply()), 0.0)
        self.assertEqual((ledger.get_breakdown()["calls"], ledger.get_breakdown()["rejected_calls"]), (0, 2))

    def test_a_response_with_no_usage_still_counts_as_a_call_with_zero_tokens(self):
        with ol.run_ledger() as ledger:
            ol.record_response(tier_model("sonnet"), "decomposer", SimpleNamespace(content=[]))
        row = ledger.get_breakdown()["by_model"]["claude-sonnet"]
        self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"], row["cost_usd"]), (1, 0, 0, 0.0))

    def test_the_switch_reads_only_the_on_values_on_every_call(self):
        for value, expected in (("true", True), ("ON", True), ("1", True), (" yes ", True), ("false", False), ("", False), ("enabled", False), ("2", False)):
            os.environ[FLAG] = value
            self.assertEqual(ol.cost_tracking_enabled(), expected, value)
        os.environ.pop(FLAG)
        self.assertFalse(ol.cost_tracking_enabled())


class RecordingHooksTests(TrackingCase):
    def test_the_router_records_one_haiku_call_with_its_real_tokens(self):
        router = SyncClient("factual", 120, 5)
        with ol.run_ledger() as ledger, mock.patch.object(cos, "_client", router):
            self.assertEqual(cos.classify("What does RAS stand for?").query_type, "factual")
        row = ledger.get_breakdown()["by_phase"]["router"]
        self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"]), (1, 120, 5))
        self.assertAlmostEqual(row["cost_usd"], haiku_cost(120, 5), delta=DELTA)

    def test_the_decomposer_records_one_sonnet_call(self):
        fake = SyncClient(json.dumps(SPLIT_PLAN), 300, 120)
        with ol.run_ledger() as ledger, mock.patch.object(cos, "_decomposer_client", fake):
            self.assertEqual(len(cos.decompose_query(COMPLEX_QUERY, "consultation")), 2)
        row = ledger.get_breakdown()["by_phase"]["decomposer"]
        self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"]), (1, 300, 120))
        self.assertAlmostEqual(row["cost_usd"], sonnet_cost(300, 120), delta=DELTA)

    def test_a_failed_router_call_records_nothing(self):
        class Down:
            messages = SimpleNamespace(create=mock.Mock(side_effect=TimeoutError("slow")))

        with ol.run_ledger() as ledger, mock.patch.object(cos, "_client", Down()), self.assertLogs("app.orchestration.chief_of_staff", level="WARNING"):
            cos.classify("What does RAS stand for?")
        self.assertEqual(ledger.get_breakdown()["calls"], 0)  # no reply, no usage to record

    def test_llm_cache_create_records_a_specialist_call_and_only_inside_a_run(self):
        client = AsyncClient(tokens_in=500, tokens_out=200)
        params = {"model": tier_model("sonnet"), "max_tokens": 10, "system": "s", "messages": []}
        asyncio.run(llm_cache.create(client, **params))  # no ledger bound: nothing to record, nothing raised
        with ol.run_ledger() as ledger:
            asyncio.run(llm_cache.create(client, **params))
        row = ledger.get_breakdown()["by_phase"]["specialist"]
        self.assertEqual((row["calls"], row["tokens_in"], row["tokens_out"]), (1, 500, 200))
        self.assertAlmostEqual(row["cost_usd"], sonnet_cost(500, 200), delta=DELTA)

    def test_a_specialist_call_that_raises_records_nothing_and_the_error_still_propagates(self):
        class Broken:
            messages = SimpleNamespace(create=mock.AsyncMock(side_effect=RuntimeError("api down")))

        with ol.run_ledger() as ledger:
            with self.assertRaises(RuntimeError):
                asyncio.run(llm_cache.create(Broken(), model=tier_model("sonnet"), max_tokens=1, system="s", messages=[]))
        self.assertEqual(ledger.get_breakdown()["calls"], 0)

    def test_the_synthesizer_records_one_sonnet_call_from_its_worker_thread(self):
        fake = SyncClient("text", 900, 300)
        with ol.run_ledger() as ledger:  # synthesize() runs _ask_model in asyncio.to_thread, which carries the context along
            raw, _ = asyncio.run(asyncio.to_thread(synth_module._ask_model, "prompt", fake))
        row = ledger.get_breakdown()["by_phase"]["synthesizer"]
        self.assertEqual((raw, row["calls"], row["tokens_in"], row["tokens_out"]), ("text", 1, 900, 300))
        self.assertAlmostEqual(row["cost_usd"], sonnet_cost(900, 300), delta=DELTA)

    def test_with_no_ledger_the_call_sites_behave_as_before(self):
        self.assertEqual(synth_module._ask_model("prompt", SyncClient("text"))[0], "text")
        with mock.patch.object(cos, "_client", SyncClient("factual")):
            self.assertEqual(cos.classify("What does RAS stand for?").query_type, "factual")
        self.assertIsNone(ol.current_ledger())


class FakeAgents:
    """The specialists' answer functions, each going through llm_cache.create like the real ones, so the ledger sees real-shaped usage. Also the kill switch."""

    def __init__(self, killed=None, unreadable=False):
        self.calls, self.killed, self.unreadable = [], killed or {}, unreadable
        self.client = AsyncClient(tokens_in=500, tokens_out=200)

    def answer_for(self, agent):
        async def answer(prompt, history=None, use_rag=True, audit=True, user_id="x"):
            self.calls.append(agent)
            await llm_cache.create(self.client, model=tier_model("sonnet"), max_tokens=100, system="s", messages=[{"role": "user", "content": prompt}])
            return f"{agent.upper()} analysis"
        return answer

    async def kill_state(self, agent_ids):
        return {a: v for a, v in self.killed.items() if a in agent_ids}

    async def killed_among(self, agent_ids):
        if self.unreadable:
            return {a: {"killed_at": None, "reason": "kill_switch_unreadable"} for a in agent_ids}
        return {a: {"killed_at": "t", "reason": pe.BLOCKED} for a, v in self.killed.items() if a in agent_ids}


class PlanRun:
    """orchestrate_request end to end with every model a scripted fake. ``audit`` is the stubbed plan-audit writer."""

    def __init__(self, agents=None, audit_id="77", audit_error=None):
        self.agents = agents or FakeAgents()
        self.audit = mock.AsyncMock(return_value=audit_id, side_effect=audit_error)
        self.created = mock.AsyncMock(return_value="55")  # the plan_created writer (before the run): stubbed, so no test ever reaches a database
        self.router = SyncClient("strategic", 120, 5)
        self.split = SyncClient(json.dumps(SPLIT_PLAN), 300, 120)
        self.synth = SyncClient(SYNTHESIS, 900, 300)

    def __call__(self, query=COMPLEX_QUERY, tier="consultation", **kwargs):
        patches = (mock.patch.object(cos, "_client", self.router), mock.patch.object(cos, "_decomposer_client", self.split), mock.patch.object(synth_module, "_client", self.synth),
                   mock.patch.object(pe, "_answer_function", self.agents.answer_for), mock.patch.object(pe, "_killed_agents", self.agents.kill_state),
                   mock.patch.object(llm_executor, "killed_among", self.agents.killed_among), mock.patch.object(cos, "_record_plan_audit", self.audit),
                   mock.patch.object(cos, "_record_plan_created", self.created))
        for patch in patches:
            patch.start()
        try:
            return cos.orchestrate_request(query, tier, user_id="user-1", **kwargs)
        finally:
            for patch in reversed(patches):
                patch.stop()


class FlagOffTests(TrackingCase):
    def test_the_plan_has_exactly_the_keys_it_always_had_and_nothing_is_recorded_or_audited(self):
        run = PlanRun()
        plan = run()
        self.assertNotIn("cost", plan)
        self.assertNotIn("kill_switch", plan)
        self.assertEqual((plan["status"], plan["execution_mode"]), ("ready", "parallel"))
        run.audit.assert_not_called()
        self.assertEqual(sorted(run.agents.calls), ["cao", "cmo"])  # the run itself is unchanged
        self.assertIsNone(ol.current_ledger())

    def test_an_unrecognised_switch_value_is_off(self):
        for value in ("", "false", "enabled", "2"):
            self.switch(value)
            plan = PlanRun()()
            self.assertNotIn("cost", plan, value)

    def test_the_switch_is_read_on_every_call(self):
        run = PlanRun()
        self.assertNotIn("cost", run())
        self.switch()
        self.assertIn("cost", PlanRun()())
        os.environ.pop(FLAG)
        self.assertNotIn("cost", run())


class FlagOnTests(TrackingCase):
    def setUp(self):
        super().setUp()
        self.switch()

    def test_every_phase_is_recorded_with_real_tokens_and_the_plan_carries_the_cost(self):
        run = PlanRun()
        plan = run()
        cost = plan["cost"]
        breakdown = cost["breakdown"]
        phases = breakdown["by_phase"]
        self.assertEqual({p: v["calls"] for p, v in phases.items()}, {"router": 1, "decomposer": 1, "specialist": 2, "synthesizer": 1})
        self.assertEqual((phases["router"]["tokens_in"], phases["router"]["tokens_out"]), (120, 5))
        self.assertEqual((phases["decomposer"]["tokens_in"], phases["decomposer"]["tokens_out"]), (300, 120))
        self.assertEqual((phases["specialist"]["tokens_in"], phases["specialist"]["tokens_out"]), (1000, 400))  # two specialists, 500 in and 200 out each
        self.assertEqual((phases["synthesizer"]["tokens_in"], phases["synthesizer"]["tokens_out"]), (900, 300))
        expected = haiku_cost(120, 5) + sonnet_cost(300, 120) + sonnet_cost(1000, 400) + sonnet_cost(900, 300)
        self.assertAlmostEqual(cost["total_usd"], expected, delta=DELTA)
        self.assertEqual(cost["total_usd"], breakdown["total_cost_usd"])
        self.assertEqual((cost["audit_id"], breakdown["unpriced_models"], breakdown["rejected_calls"]), ("77", [], 0))
        self.assertEqual((plan["status"], plan["execution_mode"]), ("ready", "parallel"))  # the plan itself is what it was

    def test_the_other_plan_keys_are_exactly_those_of_a_run_with_the_switch_off(self):
        on = set(PlanRun()())
        del os.environ[FLAG]
        off = set(PlanRun()())
        self.assertEqual(on - off, {"cost", "kill_switch"})
        self.assertEqual(off - on, set())

    def test_the_kill_switch_is_read_at_routing_time_for_the_plans_agents_and_the_cos(self):
        plan = PlanRun()()
        self.assertEqual((plan["kill_switch"]["status"], plan["kill_switch"]["killed"]), ("ok", []))
        self.assertIn("cos", plan["kill_switch"]["checked"])
        self.assertTrue(set(plan["selected_agents"]) <= set(plan["kill_switch"]["checked"]))

    def test_a_killed_agent_is_reported_in_the_plan_and_its_notes_but_the_plan_is_not_blocked(self):
        run = PlanRun(FakeAgents(killed={"cao": {"killed_at": "t"}}))
        plan = run()
        self.assertEqual(plan["kill_switch"]["killed"], ["cao"])
        self.assertTrue(any("CAO switched off" in note for note in plan["notes"]))
        self.assertEqual(plan["status"], "ready")  # it REPORTS: the executor blocks the agent itself (and does, below)
        self.assertEqual(run.agents.calls, ["cmo"])

    def test_an_unreadable_kill_state_is_reported_not_raised(self):
        plan = PlanRun(FakeAgents(unreadable=True))()
        self.assertEqual((plan["kill_switch"]["status"], plan["kill_switch"]["killed"]), ("unreadable", []))
        self.assertTrue(any("could not be read" in note for note in plan["notes"]))
        self.assertIn("cost", plan)

    def test_one_audit_row_is_written_with_ids_counts_and_dollars_and_never_the_question(self):
        run = PlanRun()
        plan = run("SECRET-QUESTION " + COMPLEX_QUERY)
        run.audit.assert_awaited_once()
        details, run_id = run.audit.await_args.args
        self.assertEqual(run_id, plan["cost"]["breakdown"]["run_id"])
        self.assertEqual((details["query_type"], details["status"], details["execution_mode"], details["calls"]), ("strategic", "ready", "parallel", 5))
        self.assertEqual(details["cost_total_usd"], plan["cost"]["total_usd"])
        self.assertEqual((set(details["cost_by_phase"]), set(details["cost_by_model"])), (set(ol.PHASES), set(ol.MODELS)))
        self.assertEqual(details["kill_switch"], {"status": "ok", "killed": []})
        self.assertEqual((details["message_chars"], len(details["message_hash"])), (len("SECRET-QUESTION " + COMPLEX_QUERY), 16))
        self.assertNotIn("SECRET", json.dumps(details, default=str))

    def test_an_audit_row_that_cannot_be_written_never_costs_the_plan_its_cost(self):
        plan = PlanRun(audit_id=None)()
        self.assertIsNone(plan["cost"]["audit_id"])
        self.assertGreater(plan["cost"]["total_usd"], 0)
        with self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            plan = PlanRun(audit_error=RuntimeError("db down"))()
        self.assertIsNone(plan["cost"]["audit_id"])
        self.assertGreater(plan["cost"]["total_usd"], 0)

    def test_a_failing_kill_switch_read_costs_the_plan_only_its_two_new_keys(self):
        with mock.patch.object(cos, "_kill_switch_report", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            plan = PlanRun()()
        self.assertEqual(plan["status"], "ready")
        self.assertNotIn("cost", plan)  # the summary failed as a whole, and the plan came back without its two keys

    def test_a_plan_only_call_records_the_router_and_decomposer_but_no_specialist_or_synthesis(self):
        plan = PlanRun()(execute=False)
        phases = plan["cost"]["breakdown"]["by_phase"]
        self.assertEqual({p: v["calls"] for p, v in phases.items()}, {"router": 1, "decomposer": 1, "specialist": 0, "synthesizer": 0})
        self.assertEqual(plan["execution_mode"], "plan_only")

    def test_no_ledger_is_left_bound_afterwards_and_a_nested_call_does_not_start_a_second_one(self):
        PlanRun()()
        self.assertIsNone(ol.current_ledger())
        with ol.run_ledger("outer") as outer:
            plan = PlanRun()()  # a caller that already bound a ledger: the plan is made on THAT ledger, no second one, no cost key
            self.assertNotIn("cost", plan)
            self.assertGreater(outer.get_breakdown()["calls"], 0)

    def test_two_runs_on_two_threads_keep_their_own_ledgers(self):
        results, errors = {}, []

        def work(tag):
            try:
                results[tag] = PlanRun()()["cost"]["breakdown"]
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(tag,)) for tag in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertNotEqual(results["a"]["run_id"], results["b"]["run_id"])
        self.assertEqual((results["a"]["calls"], results["b"]["calls"]), (5, 5))  # neither saw the other's calls

    def test_a_run_started_from_inside_a_running_event_loop_still_records_its_specialists(self):
        # orchestrate_request is synchronous; an async caller reaches the executor through _run_sync's worker thread, which must carry the run's ledger along (a ContextVar)
        async def caller():
            return PlanRun()()

        plan = asyncio.run(caller())
        phases = plan["cost"]["breakdown"]["by_phase"]
        self.assertEqual((phases["specialist"]["calls"], phases["synthesizer"]["calls"]), (2, 1))

    def test_nothing_is_synced_to_the_cost_governor(self):
        with mock.patch.object(cg.CostGovernor, "record_spend") as record_spend:
            PlanRun()()
        record_spend.assert_not_called()


# ------------------------------------------------------------------------------------------------ the CoS's read-only cost-report tool loop
COST_QUESTION = "How much budget is left and what did the model tiers cost today?"
PLAIN_QUESTION = "How should I think about our runway versus the next hire?"


def tool_reply(*calls):
    blocks = [SimpleNamespace(type="tool_use", id=f"tu_{i}", name=name, input=args) for i, (name, args) in enumerate(calls)]
    return SimpleNamespace(content=blocks, stop_reason="tool_use", usage=usage())


async def no_knowledge(system, agent_name, query, top_k=3):
    return system, []


class CosLoopCase(TrackingCase):
    def ask(self, query=COST_QUESTION, replies=None, tier=None, report=None):
        client = AsyncClient(replies or [reply("It is within budget. Confidence: 70%.\n\nRecommendation for human review: none.")])
        record = mock.AsyncMock(return_value=(33, Score(score=95)))
        report = report or mock.AsyncMock(return_value={"ok": True, "message": "Everything is within budget.", "spend": {"total": {"spend_today": 0.001}}})
        with mock.patch.object(cos_agent, "_client", client), mock.patch.object(cos_agent.audit_module, "record_response", record), \
                mock.patch.object(cos_agent, "with_cross_domain_knowledge", no_knowledge), mock.patch.object(cos_cost_tools, "get_routing_cost_report", report):
            answer = asyncio.run(cos_agent.get_cos_result(query, None, None, user_id="founder", user_tier=tier))
        return answer, client, report

    @staticmethod
    def tool_names(client, call=0):
        return [t["name"] for t in client.calls[call].get("tools", [])]


class CosLoopOffTests(CosLoopCase):
    def test_with_the_switch_off_a_cost_question_is_one_plain_call_with_no_tool(self):
        answer, client, report = self.ask()
        self.assertEqual((len(client.calls), self.tool_names(client)), (1, []))
        self.assertNotIn("cost_report_tool", answer.execution_meta)
        report.assert_not_called()

    def test_the_trigger_is_the_question_itself_and_only_with_the_switch_on(self):
        self.assertFalse(cos_agent.cost_tool_wanted(COST_QUESTION))
        self.switch()
        for text in ("What is our cost per kg?", "the BUDGET for Q3", "costs", "budgeting"):
            self.assertTrue(cos_agent.cost_tool_wanted(text), text)
        for text in ("How should I think about our runway?", "a costume party", "accost", "", None, 7):
            self.assertFalse(cos_agent.cost_tool_wanted(text), text)

    def test_a_question_without_cost_or_budget_gets_no_tool_even_with_the_switch_on(self):
        self.switch()
        answer, client, report = self.ask(PLAIN_QUESTION)
        self.assertEqual((len(client.calls), self.tool_names(client)), (1, []))
        self.assertNotIn("cost_report_tool", answer.execution_meta)
        report.assert_not_called()

    def test_the_context_block_alone_cannot_trigger_the_tool(self):
        self.switch()
        client = AsyncClient([reply("ok")])
        with mock.patch.object(cos_agent, "_client", client), mock.patch.object(cos_agent.audit_module, "record_response", mock.AsyncMock(return_value=(1, Score(score=90)))), \
                mock.patch.object(cos_agent, "with_cross_domain_knowledge", no_knowledge):
            asyncio.run(cos_agent.get_cos_result(PLAIN_QUESTION, None, {"note": "cost and budget everywhere"}, user_id="f"))
        self.assertEqual(self.tool_names(client), [])


class CosLoopOnTests(CosLoopCase):
    def setUp(self):
        super().setUp()
        self.switch()

    def test_only_the_read_only_report_tool_is_offered_never_the_budget_or_switch_tools(self):
        answer, client, _ = self.ask()
        self.assertEqual(self.tool_names(client), [cos_cost_tools.REPORT_TOOL, *cos_cost_tools.PLANNING_TOOL_NAMES])  # the report, then the two read-only planning tools (Law 3 wiring)
        for write_tool in (cos_cost_tools.BUDGET_TOOL, cos_cost_tools.DISABLE_TOOL):
            self.assertNotIn(write_tool, self.tool_names(client))
        self.assertIn("COST REPORT TOOL", llm_cache.text_of(client.calls[0]["system"]))
        self.assertEqual(answer.execution_meta["cost_report_tool"], {"reads": 0, "timed_out": False})

    def test_the_internal_tier_keeps_its_own_tools_beside_the_report_tool(self):
        _, client, _ = self.ask(tier="internal")
        self.assertEqual(self.tool_names(client), ["query_internal_rag", cos_cost_tools.REPORT_TOOL, *cos_cost_tools.PLANNING_TOOL_NAMES])

    def test_the_model_calling_the_report_gets_the_report_and_then_answers(self):
        replies = [tool_reply((cos_cost_tools.REPORT_TOOL, {})), reply("Within budget. Confidence: 70%.\n\nRecommendation for human review: none.")]
        answer, client, report = self.ask(replies=replies)
        report.assert_awaited_once_with(caller="cos")
        self.assertEqual(len(client.calls), 2)
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((result["tool_use_id"], result["is_error"]), ("tu_0", False))
        self.assertIn("Everything is within budget", result["content"])
        self.assertEqual(answer.execution_meta["cost_report_tool"], {"reads": 1, "timed_out": False})

    def test_a_call_to_a_write_tool_is_refused_and_never_run(self):
        spy = mock.AsyncMock(return_value={"ok": True})
        replies = [tool_reply((cos_cost_tools.BUDGET_TOOL, {"model": "qwen", "new_daily_limit": 0}), (cos_cost_tools.DISABLE_TOOL, {"tier": "claude", "reason": "x"})), reply("Done.")]
        with mock.patch.object(cos_cost_tools, "adjust_routing_budget", spy), mock.patch.object(cos_cost_tools, "disable_routing_tier", spy), \
                mock.patch.object(cos_cost_tools, "handle", spy):
            _, client, report = self.ask(replies=replies)
        spy.assert_not_called()
        report.assert_not_called()
        results = client.calls[1]["messages"][-1]["content"]
        self.assertEqual([r["is_error"] for r in results], [True, True])
        self.assertTrue(all("not one of your tools" in r["content"] for r in results))

    def test_the_loop_is_bounded_by_rounds_then_one_last_call_with_the_tools_off(self):
        rounds = [tool_reply((cos_cost_tools.REPORT_TOOL, {})) for _ in range(1 + cos_agent.COST_LOOP_MAX_ROUNDS)]  # the first call and every round ask for the tool again
        _, client, report = self.ask(replies=rounds + [reply("Final answer. Confidence: 70%.\n\nRecommendation for human review: none.")])
        self.assertEqual(len(client.calls), 1 + cos_agent.COST_LOOP_MAX_ROUNDS + 1)  # the first call, three rounds, one final call
        self.assertEqual(client.calls[-1].get("tool_choice"), {"type": "none"})
        self.assertEqual(report.await_count, cos_agent.COST_LOOP_MAX_ROUNDS)

    def test_the_report_is_read_at_most_three_times_however_many_the_model_asks_for(self):
        replies = [tool_reply(*[(cos_cost_tools.REPORT_TOOL, {})] * 5), reply("done")]
        answer, client, report = self.ask(replies=replies)
        self.assertEqual(report.await_count, cos_agent.MAX_REPORT_READS)
        results = client.calls[1]["messages"][-1]["content"]
        self.assertEqual([r["is_error"] for r in results], [False] * 3 + [True] * 2)
        self.assertEqual(answer.execution_meta["cost_report_tool"]["reads"], 3)

    def test_a_failed_report_is_handed_to_the_model_as_an_error_not_raised(self):
        failing = mock.AsyncMock(return_value={"ok": False, "message": "The report failed unexpectedly (RuntimeError).", "error": "unavailable"})
        _, client, _ = self.ask(replies=[tool_reply((cos_cost_tools.REPORT_TOOL, {})), reply("Could not read it.")], report=failing)
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_a_loop_that_passes_the_timeout_is_dropped_and_the_question_is_answered_by_one_plain_call(self):
        calls = []

        async def slow_then_plain(client, **params):
            calls.append(params)
            if "tools" in params:
                await asyncio.sleep(5)
            return reply("Plain answer. Confidence: 70%.\n\nRecommendation for human review: none.")

        with mock.patch.object(cos_agent, "COST_LOOP_TIMEOUT_SECONDS", 0.05), mock.patch.object(llm_cache, "create", slow_then_plain), \
                mock.patch.object(cos_agent.audit_module, "record_response", mock.AsyncMock(return_value=(1, Score(score=90)))), \
                mock.patch.object(cos_agent, "with_cross_domain_knowledge", no_knowledge), self.assertLogs("app.agents.cos_agent", level="WARNING"):
            answer = asyncio.run(cos_agent.get_cos_result(COST_QUESTION, None, None, user_id="founder"))
        self.assertEqual((len(calls), "tools" in calls[0], "tools" in calls[1]), (2, True, False))
        self.assertNotIn("COST REPORT TOOL", llm_cache.text_of(calls[1]["system"]))  # the note is left out of the call that has no tool
        self.assertEqual(answer.execution_meta["cost_report_tool"], {"reads": 0, "timed_out": True})
        self.assertIn("Plain answer", answer.reply)

    def test_the_tool_list_is_the_read_only_report_and_never_a_tool_that_changes_anything(self):
        self.assertEqual([s["name"] for s in cos_agent.COST_TOOL_SPECS], [cos_cost_tools.REPORT_TOOL])
        self.assertEqual(cos_agent.COST_TOOL_SPECS[0]["input_schema"]["properties"], {})  # it takes no arguments: nothing a model writes can reach the governor


if __name__ == "__main__":
    unittest.main()
