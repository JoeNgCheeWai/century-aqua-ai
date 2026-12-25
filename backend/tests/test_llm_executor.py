"""
The Orchestrator's LLM execution loop (app/orchestration/llm_executor.py) and POST /api/orchestrate/execute.

    cd backend; python -m unittest tests.test_llm_executor

The Anthropic API is replaced by FakeAnthropic: a scripted stand-in that records every call's parameters (model, max_tokens, system, messages,
output_config) and answers with a response shaped like the SDK's (content blocks, stop_reason, usage.input_tokens / output_tokens). No network
is reached and no real model is called; a tripwire fails any test that would build the real client.
"""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents.llm_cache import text_of as system_text  # noqa: E402
from app.agents.registry import AGENTS, PUBLIC_AGENTS, spec  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402

KEY = "orchestration-key-aaaa"
URL = "/api/orchestrate/execute"
HEADERS = {"X-Internal-Orchestration-Key": KEY}

CODE_EDIT = "Add a comment to enforce brevity in cto_prompt.py"
STRATEGIC = "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones"
ANALYTICAL = "Analyze the risks of switching to Brand X feed"
FACTUAL = "What is the optimal salinity for marine tilapia?"

VALID_CTO_JSON = json.dumps({
    "task_id": "t1", "risk_level": "low", "action_type": "write", "target_files": ["backend/app/prompts/cto_prompt.py"],
    "summary": "Add a brevity comment.", "justification": "Keeps answers short.", "estimated_tokens": 300,
})


def reply(text="ok", stop="end_turn", tokens_in=100, tokens_out=50):
    """A response shaped like the SDK's Message."""
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], stop_reason=stop,
        usage=SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out),
    )


class FakeAnthropic:
    """
    Scripted stand-in for AsyncAnthropic. ``script`` maps a system-prompt marker (an agent) to the list of replies it returns in turn; an item
    that is an Exception is raised instead. Every call is recorded in ``calls`` as the keyword arguments of messages.create.
    """

    def __init__(self, script=None, default=None):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.default = default if default is not None else reply()
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def agent_of(self, params):
        # The JSON-mode prompt is the base prompt plus an appended format instruction, so the base is always a prefix.
        for agent, base in BASE_PROMPTS.items():
            if system_text(params["system"]).startswith(base):
                return agent
        raise AssertionError("a call whose system prompt belongs to no known agent")

    async def _create(self, **params):
        agent = self.agent_of(params)
        self.calls.append({"agent": agent, **params})
        queue = self.script.get(agent)
        item = queue.pop(0) if queue else self.default
        if isinstance(item, Exception):
            raise item
        return item

    def calls_for(self, agent):
        return [c for c in self.calls if c["agent"] == agent]


BASE_PROMPTS = {a: lx.system_prompt_for(a) for a in ("cao", "coo", "cto", "cmo", "dr_aqua")}


def run(coro):
    return asyncio.run(coro)


def make_plan(query, tier, orch=None):
    """A REAL plan from the real planner (so the tests cover the planner/executor contract), on a fresh orchestrator."""
    orch = orch or oa.OrchestratorV1()
    return orch.plan_orchestration(query, tier), orch


def execute(query, tier, client, orch=None, **plan_edits):
    plan, orch = make_plan(query, tier, orch)
    for path, value in plan_edits.items():  # e.g. max_retries=0 edits execution_plan.constraints
        plan["execution_plan"]["constraints"][path] = value
    return run(lx.execute_plan(plan, query, client=client, cost_tracker=orch.cost_tracker)), plan, orch


class ExecutorTestCase(unittest.TestCase):
    def setUp(self):
        # Tripwire: nothing in these tests may build the real client (and so reach the network).
        patcher = mock.patch.object(lx, "AsyncAnthropic", side_effect=AssertionError("the real Anthropic client was built"))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Governance is covered by test_llm_executor_governance. Here it is stubbed so these tests never touch a database: backend/.env points
        # the governance database at a local server, and without this every kill check and audit write would try to connect to it.
        for target, replacement in ((lx.kill_switch, "killed_agents"), (lx.audit, "record_execution")):
            stub = mock.patch.object(target, replacement, mock.AsyncMock(return_value={} if replacement == "killed_agents" else 1))
            stub.start()
            self.addCleanup(stub.stop)
        self.addCleanup(setattr, lx, "_client", None)
        lx._client = None


class AutoRetryTests(ExecutorTestCase):
    def test_a_max_tokens_stop_is_retried_and_the_retry_can_succeed(self):
        fake = FakeAnthropic({"cao": [reply("cut off", stop="max_tokens"), reply("complete answer")]})
        result, _, _ = execute(ANALYTICAL, "enterprise", fake)
        cao = next(a for a in result["agents"] if a["name"] == "cao")
        self.assertEqual((cao["status"], cao["response"]), ("completed", "complete answer"))
        self.assertEqual(len(fake.calls_for("cao")), 2)
        self.assertEqual([a["problem"] for a in cao["attempts"]], ["max_tokens", None])

    def test_each_retry_takes_20_percent_off_that_agents_max_output_tokens(self):
        fake = FakeAnthropic({"cao": [reply("x", stop="max_tokens")] * 3})
        execute(ANALYTICAL, "enterprise", fake)
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("cao")], [4000, 3200, 2560])  # -20%, then -20% again

    def test_the_cto_retries_go_800_640_512(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens")] * 3})
        execute(CODE_EDIT, "internal", fake)
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("cto")], [800, 640, 512])

    def test_the_retry_note_is_appended_to_the_prompt_on_every_retry_but_not_the_first_call(self):
        fake = FakeAnthropic({"cto": [reply("{", stop="max_tokens")] * 3})
        execute(CODE_EDIT, "internal", fake)
        prompts = [c["messages"][0]["content"] for c in fake.calls_for("cto")]
        self.assertEqual(prompts[0], CODE_EDIT)
        for retry in prompts[1:]:
            self.assertTrue(retry.startswith(CODE_EDIT))
            self.assertTrue(retry.endswith(lx.RETRY_NOTE))
        self.assertEqual(
            lx.RETRY_NOTE,
            "ERROR: Previous output was truncated or invalid JSON. Output ONLY valid JSON matching the schema. No markdown, no explanations. Reduce length.",
        )

    def test_invalid_json_is_retried_when_json_is_enforced(self):
        fake = FakeAnthropic({"cto": [reply("here you go: {oops"), reply(VALID_CTO_JSON)]})
        result, _, _ = execute(CODE_EDIT, "internal", fake)
        self.assertEqual(result["agents"][0]["status"], "completed")
        self.assertEqual([a["problem"] for a in result["agents"][0]["attempts"]], ["invalid_json", None])
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("cto")], [800, 640])

    def test_valid_json_that_breaks_the_agents_schema_is_retried(self):
        wrong = json.dumps({"task_id": "t1", "risk_level": "catastrophic"})
        fake = FakeAnthropic({"cto": [reply(wrong), reply(VALID_CTO_JSON)]})
        result, _, _ = execute(CODE_EDIT, "internal", fake)
        self.assertEqual([a["problem"] for a in result["agents"][0]["attempts"]], ["schema_mismatch", None])

    def test_a_max_tokens_stop_whose_json_happens_to_parse_is_still_retried(self):
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON, stop="max_tokens"), reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake)
        self.assertEqual(len(fake.calls_for("cto")), 2)

    def test_an_empty_answer_is_retried(self):
        fake = FakeAnthropic({"dr_aqua": [reply("   "), reply("a real answer")]})
        result, _, _ = execute(FACTUAL, "free", fake)
        self.assertEqual(result["agents"][0]["response"], "a real answer")

    def test_prose_agents_get_the_prose_retry_note_and_are_not_json_checked(self):
        fake = FakeAnthropic({"cao": [reply("cut", stop="max_tokens"), reply("plain prose, not JSON")]})
        result, _, _ = execute(ANALYTICAL, "enterprise", fake)
        cao = next(a for a in result["agents"] if a["name"] == "cao")
        self.assertEqual(cao["status"], "completed")
        self.assertTrue(fake.calls_for("cao")[1]["messages"][0]["content"].endswith(lx.RETRY_NOTE_PROSE))
        self.assertNotIn("valid JSON", lx.RETRY_NOTE_PROSE)

    def test_retries_stop_after_max_retries_default_2_so_three_calls_in_all(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens")] * 10})
        result, plan, _ = execute(CODE_EDIT, "internal", fake)
        self.assertEqual(plan["execution_plan"]["constraints"]["max_retries"], 2)
        self.assertEqual(len(fake.calls_for("cto")), 3)
        self.assertEqual(result["agents"][0]["status"], "failed")

    def test_max_retries_comes_from_the_plan_and_is_capped(self):
        for requested, expected_calls in ((0, 1), (1, 2), (4, 5), (50, 1 + lx.MAX_RETRIES_CEILING), ("two", 3), (None, 3), (True, 3)):
            with self.subTest(max_retries=requested):
                fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens")] * 20})
                execute(CODE_EDIT, "internal", fake, max_retries=requested)
                self.assertEqual(len(fake.calls_for("cto")), expected_calls)

    def test_the_20_percent_cut_never_goes_below_the_floor(self):
        self.assertEqual(lx.reduce_tokens(100), 80)
        value = 800
        for _ in range(40):
            value = lx.reduce_tokens(value)
        self.assertEqual(value, lx.MIN_OUTPUT_TOKENS)

    def test_one_agents_retries_do_not_change_another_agents_token_cap(self):
        fake = FakeAnthropic({"cao": [reply("x", stop="max_tokens")] * 3})
        execute(STRATEGIC, "consultation", fake)  # cao, cmo, coo
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("cao")], [4000, 3200, 2560])
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("cmo")], [4000])
        self.assertEqual([c["max_tokens"] for c in fake.calls_for("coo")], [2000])


class PartialFailureTests(ExecutorTestCase):
    def test_one_agent_failing_after_retries_does_not_stop_the_others(self):
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens")] * 3})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        by_name = {a["name"]: a for a in result["agents"]}
        self.assertEqual(result["status"], "partial")
        self.assertEqual([by_name[n]["status"] for n in ("cao", "cmo", "coo")], ["completed", "failed", "completed"])
        self.assertEqual(by_name["cmo"]["response"], "Agent failed after retries")
        self.assertEqual(by_name["cao"]["response"], "ok")
        self.assertEqual(by_name["coo"]["response"], "ok")

    def test_a_failed_agent_is_still_in_the_labelled_response(self):
        fake = FakeAnthropic({"coo": [reply("x", stop="max_tokens")] * 3})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["response"], "## CAO Analysis\nok\n\n## CMO Analysis\nok\n\n## COO Analysis\nAgent failed after retries\n\n## CTO Analysis\nok")

    def test_an_api_error_fails_only_that_agent_and_is_not_retried(self):
        fake = FakeAnthropic({"cao": [RuntimeError("boom: sk-secret-123")]})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        by_name = {a["name"]: a for a in result["agents"]}
        self.assertEqual((result["status"], by_name["cao"]["status"], by_name["cmo"]["status"]), ("partial", "failed", "completed"))
        self.assertEqual(len(fake.calls_for("cao")), 1)  # an API error is not a truncation
        self.assertEqual(by_name["cao"]["cost_usd"], 0.0)  # nothing was billed
        self.assertNotIn("sk-secret-123", json.dumps(result))  # the error text (it can hold a key) is never returned

    def test_every_agent_failing_is_status_failed_and_still_returns_a_result(self):
        fake = FakeAnthropic({a: [reply("x", stop="max_tokens")] * 3 for a in ("cao", "cmo", "coo", "cto")})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "failed")
        self.assertEqual({a["status"] for a in result["agents"]}, {"failed"})

    def test_failed_agents_tokens_and_cost_are_still_counted_because_the_calls_were_made(self):
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens", tokens_in=10, tokens_out=7)] * 3})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        cmo = next(a for a in result["agents"] if a["name"] == "cmo")
        self.assertEqual((cmo["input_tokens"], cmo["output_tokens"]), (30, 21))  # three billable attempts
        self.assertEqual(cmo["cost_usd"], 0.03)

    def test_the_agents_really_run_independently_not_chained(self):
        fake = FakeAnthropic({"cao": [reply("CAO SECRET ANSWER")]})
        execute(STRATEGIC, "consultation", fake)
        for call in fake.calls:
            self.assertEqual(call["messages"], [{"role": "user", "content": STRATEGIC}])
        self.assertEqual(len(fake.calls), 4)  # one call each (cao, cmo, coo, cto), and no synthesis call

    def test_agents_run_concurrently(self):
        async def go():
            arrived, release = [], asyncio.Event()

            async def create(**params):
                arrived.append(1)
                if len(arrived) == 3:
                    release.set()  # only the third arrival frees them: this would time out if the calls were sequential
                await asyncio.wait_for(release.wait(), timeout=2)
                return reply()

            fake = SimpleNamespace(messages=SimpleNamespace(create=create))
            plan, orch = make_plan(STRATEGIC, "consultation")
            return await lx.execute_plan(plan, STRATEGIC, client=fake, cost_tracker=orch.cost_tracker)

        self.assertEqual(run(go())["status"], "completed")


class PerAgentTokenCapTests(ExecutorTestCase):
    def test_the_cto_stays_at_800_not_the_plans_global_cap(self):
        plan, orch = make_plan(STRATEGIC, "internal")  # cao, cmo, coo, cto; the plan's global cap is 4000
        self.assertEqual(plan["execution_plan"]["constraints"]["max_output_tokens"], 4000)
        fake = FakeAnthropic()
        run(lx.execute_plan(plan, STRATEGIC, client=fake, cost_tracker=orch.cost_tracker))
        self.assertEqual(fake.calls_for("cto")[0]["max_tokens"], 800)

    def test_every_agent_uses_its_own_registry_cap(self):
        plan, orch = make_plan(STRATEGIC, "internal")
        fake = FakeAnthropic()
        run(lx.execute_plan(plan, STRATEGIC, client=fake, cost_tracker=orch.cost_tracker))
        caps = {c["agent"]: c["max_tokens"] for c in fake.calls}
        self.assertEqual(caps, {"cao": 4000, "cmo": 4000, "coo": 2000, "cto": 800})
        for agent, cap in caps.items():
            self.assertEqual(cap, spec(agent).max_output_tokens)

    def test_a_cap_changed_in_the_registry_is_followed(self):
        import dataclasses
        from app.agents import registry
        small = dataclasses.replace(registry.AGENTS["cao"], max_output_tokens=1234)
        with mock.patch.dict(registry.AGENTS, {"cao": small}):
            fake = FakeAnthropic()
            execute(ANALYTICAL, "enterprise", fake)
        self.assertEqual(fake.calls_for("cao")[0]["max_tokens"], 1234)

    def test_dr_aqua_uses_its_public_agent_cap(self):
        fake = FakeAnthropic()
        execute(FACTUAL, "free", fake)
        self.assertEqual(fake.calls[0]["max_tokens"], PUBLIC_AGENTS["dr_aqua"].max_output_tokens)


class ModelSelectionTests(ExecutorTestCase):
    def models(self, query, tier):
        fake = FakeAnthropic()
        execute(query, tier, fake)
        return {c["model"] for c in fake.calls}

    def test_factual_uses_haiku(self):
        self.assertEqual(self.models(FACTUAL, "free"), {lx.tier_model("haiku")})

    def test_analytical_strategic_and_code_edit_use_sonnet(self):
        for query, tier in ((ANALYTICAL, "enterprise"), (STRATEGIC, "consultation"), (CODE_EDIT, "internal")):
            self.assertEqual(self.models(query, tier), {lx.tier_model("sonnet")}, query)

    def test_a_downgraded_analytical_query_still_gets_sonnet_because_the_query_type_decides(self):
        self.assertEqual(self.models(ANALYTICAL, "pro"), {lx.tier_model("sonnet")})

    def test_the_tier_mapping(self):
        for qt in ("factual", "chitchat", "routing"):
            self.assertEqual(lx.select_model_tier(qt), "haiku")
        for qt in ("analytical", "strategic", "code_edit", "something_new", ""):
            self.assertEqual(lx.select_model_tier(qt), "sonnet")  # unknown types never get the cheap model by accident

    def test_the_model_ids_come_from_the_tier_config(self):
        with mock.patch.dict(os.environ, {"HAIKU_MODEL": "haiku-test-id", "SONNET_MODEL": "sonnet-test-id"}):
            self.assertEqual(self.models(FACTUAL, "free"), {"haiku-test-id"})
            self.assertEqual(self.models(ANALYTICAL, "enterprise"), {"sonnet-test-id"})


class SystemPromptTests(ExecutorTestCase):
    def test_each_agent_gets_its_own_role_prompt_from_its_prompt_module(self):
        from app.prompts.cao_prompt import CAO_SYSTEM_PROMPT
        from app.prompts.cmo_prompt import CMO_SYSTEM_PROMPT
        from app.prompts.coo_prompt import COO_SYSTEM_PROMPT
        from app.prompts.cto_prompt import CTO_SYSTEM_PROMPT
        for agent, prompt in (("cao", CAO_SYSTEM_PROMPT), ("coo", COO_SYSTEM_PROMPT), ("cto", CTO_SYSTEM_PROMPT), ("cmo", CMO_SYSTEM_PROMPT)):
            self.assertIn(prompt.strip(), lx.system_prompt_for(agent))  # build_system_prompt strips the role prompt's edges
        self.assertEqual(len(set(BASE_PROMPTS.values())), 5)  # all different

    def test_executives_get_the_constitution_first_and_dr_aqua_does_not(self):
        for agent in ("cao", "coo", "cto", "cmo"):
            self.assertTrue(lx.system_prompt_for(agent).startswith("EXECUTIVE CONSTITUTION"), agent)
        self.assertFalse(lx.system_prompt_for("dr_aqua").startswith("EXECUTIVE CONSTITUTION"))

    def test_the_call_carries_that_agents_prompt(self):
        fake = FakeAnthropic()
        execute(STRATEGIC, "consultation", fake)
        for call in fake.calls:
            self.assertEqual(system_text(call["system"]), BASE_PROMPTS[call["agent"]])  # no JSON note: enforce_json_schema is False here
        self.assertEqual({c["agent"] for c in fake.calls}, {"cao", "cmo", "coo", "cto"})

    def test_an_agent_without_a_prompt_module_fails_alone_with_no_api_call(self):
        with mock.patch.object(lx, "system_prompt_for", side_effect=lambda a, j=False: (_ for _ in ()).throw(ModuleNotFoundError("x"))
                               if a == "cmo" else BASE_PROMPTS[a]):
            fake = FakeAnthropic()
            result, _, _ = execute(STRATEGIC, "consultation", fake)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(fake.calls_for("cmo"), [])


class JsonSchemaEnforcementTests(ExecutorTestCase):
    def test_the_cto_call_carries_the_json_schema_output_format_when_enforce_json_schema_is_true(self):
        plan, orch = make_plan(CODE_EDIT, "internal")
        self.assertTrue(plan["execution_plan"]["constraints"]["enforce_json_schema"])
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]})
        run(lx.execute_plan(plan, CODE_EDIT, client=fake, cost_tracker=orch.cost_tracker))
        (call,) = fake.calls
        fmt = call["output_config"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertEqual(set(fmt["schema"]["properties"]), {"task_id", "risk_level", "action_type", "target_files", "summary", "justification",
                                                            "estimated_tokens"})

    def test_the_spec_wording_response_format_is_not_sent_because_the_sdk_rejects_it(self):
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake)
        self.assertNotIn("response_format", fake.calls[0])
        import inspect
        from anthropic.resources.messages import AsyncMessages
        self.assertNotIn("response_format", inspect.signature(AsyncMessages.create).parameters)  # the real SDK has no such parameter
        self.assertIn("output_config", inspect.signature(AsyncMessages.create).parameters)

    def test_every_parameter_sent_is_one_the_real_sdk_accepts(self):
        import inspect
        from anthropic.resources.messages import AsyncMessages
        accepted = set(inspect.signature(AsyncMessages.create).parameters)
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake)
        execute(STRATEGIC, "consultation", fake)
        for call in fake.calls:
            self.assertLessEqual(set(call) - {"agent"}, accepted)

    def test_the_json_instruction_is_added_to_the_system_prompt_when_enforced(self):
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake)
        system = system_text(fake.calls[0]["system"])
        self.assertTrue(system.startswith(BASE_PROMPTS["cto"]))
        self.assertIn(lx.JSON_INSTRUCTION, system)
        self.assertIn('"risk_level"', system)  # the schema text is in the prompt too

    def test_nothing_json_related_is_sent_when_enforce_json_schema_is_false(self):
        fake = FakeAnthropic()
        execute(STRATEGIC, "consultation", fake)
        for call in fake.calls:
            self.assertNotIn("output_config", call)
            self.assertNotIn(lx.JSON_INSTRUCTION, system_text(call["system"]))

    def test_the_flag_in_the_plan_is_what_decides(self):
        fake = FakeAnthropic({"cto": [reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake, enforce_json_schema=False)
        self.assertNotIn("output_config", fake.calls[0])
        fake = FakeAnthropic()
        execute(FACTUAL, "free", fake, enforce_json_schema=True)
        self.assertNotIn("output_config", fake.calls[0])  # no schema exists for dr_aqua: it is instructed and checked by parsing
        self.assertIn(lx.JSON_INSTRUCTION, system_text(fake.calls[0]["system"]))

    def test_a_non_cto_agent_is_json_checked_by_parsing_when_enforced(self):
        fake = FakeAnthropic({"dr_aqua": [reply("not json at all"), reply('{"answer": "ok"}')]})
        result, _, _ = execute(FACTUAL, "free", fake, enforce_json_schema=True)
        self.assertEqual([a["problem"] for a in result["agents"][0]["attempts"]], ["invalid_json", None])

    def test_the_retry_keeps_the_schema_and_only_changes_the_prompt_and_the_cap(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens"), reply(VALID_CTO_JSON)]})
        execute(CODE_EDIT, "internal", fake)
        first, second = fake.calls
        self.assertEqual(first["output_config"], second["output_config"])
        self.assertEqual(system_text(first["system"]), system_text(second["system"]))
        self.assertEqual(first["model"], second["model"])
        self.assertNotEqual(first["max_tokens"], second["max_tokens"])


class ActualCostTrackingTests(ExecutorTestCase):
    def test_actual_tokens_are_read_from_each_response_and_summed_across_agents(self):
        fake = FakeAnthropic({"cao": [reply(tokens_in=1000, tokens_out=700)], "cmo": [reply(tokens_in=900, tokens_out=500)],
                              "coo": [reply(tokens_in=800, tokens_out=300)]})
        result, _, _ = execute(STRATEGIC, "consultation", fake)
        by_name = {a["name"]: a for a in result["agents"]}
        self.assertEqual((by_name["cao"]["input_tokens"], by_name["cao"]["output_tokens"]), (1000, 700))
        self.assertEqual((result["total_input_tokens"], result["total_output_tokens"]), (2800, 1550))  # the three scripted replies plus the CTO's default reply (100 in, 50 out)

    def test_the_cost_tracker_is_updated_with_the_actuals_and_keeps_the_estimate(self):
        fake = FakeAnthropic({"cao": [reply(tokens_in=1000, tokens_out=700)], "cmo": [reply(tokens_in=900, tokens_out=500)],
                              "coo": [reply(tokens_in=800, tokens_out=300)]})
        result, plan, orch = execute(STRATEGIC, "consultation", fake)
        (record,) = orch.cost_tracker.orchestrations
        self.assertTrue(result["cost_tracked"])
        self.assertEqual(record.orchestration_id, plan["orchestration_id"])
        self.assertEqual((record.actual_input_tokens, record.actual_output_tokens), (2800, 1550))  # the three scripted replies plus the CTO's default reply (100 in, 50 out)
        self.assertEqual(record.actual_cost_usd, result["total_cost_usd"])
        self.assertEqual(record.status, "completed")
        self.assertEqual(record.estimated_tokens, 10800)  # 4000 + 4000 + 2000 + the CTO's 800  # the estimate is still there to compare against
        self.assertEqual(record.estimated_cost_usd, 0.035)  # cao 0.01 + cmo 0.01 + coo 0.005 + cto 0.01

    def test_actual_spend_replaces_the_estimate_in_get_total_spend(self):
        orch = oa.OrchestratorV1()
        plan = orch.plan_orchestration(STRATEGIC, "consultation")
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.035)  # not run yet: the estimate
        # cmo needs two calls (one truncation), so the actual cost is above the estimate
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens"), reply()]})
        result = run(lx.execute_plan(plan, STRATEGIC, client=fake, cost_tracker=orch.cost_tracker))
        self.assertEqual(result["total_cost_usd"], 0.045)  # cao 0.01 + cmo 2 x 0.01 + coo 0.005 + cto 0.01
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.045)  # replaced, not added to the 0.035

    def test_each_agents_actuals_are_stored_per_agent(self):
        fake = FakeAnthropic({"cao": [reply(tokens_in=11, tokens_out=22)], "cmo": [reply(tokens_in=33, tokens_out=44)]})
        _, _, orch = execute(STRATEGIC, "consultation", fake)
        by_agent = orch.cost_tracker.orchestrations[0].actual_by_agent
        self.assertEqual(by_agent["cao"], {"status": "completed", "input_tokens": 11, "output_tokens": 22, "cost_usd": 0.01})
        self.assertEqual(by_agent["cmo"]["input_tokens"], 33)
        self.assertEqual(by_agent["coo"]["cost_usd"], 0.005)

    def test_per_agent_cost_uses_the_registrys_cost_per_query_for_each_call_made(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens"), reply(VALID_CTO_JSON)]})
        result, _, _ = execute(CODE_EDIT, "internal", fake)
        (cto,) = result["agents"]
        self.assertEqual(cto["cost_usd"], 2 * spec("cto").cost_per_query_usd)  # a retry is another billable call
        self.assertEqual(result["total_cost_usd"], 0.02)

    def test_retry_tokens_are_counted_in_the_actuals(self):
        fake = FakeAnthropic({"cto": [reply("x", stop="max_tokens", tokens_in=500, tokens_out=800), reply(VALID_CTO_JSON, tokens_in=520, tokens_out=300)]})
        result, _, orch = execute(CODE_EDIT, "internal", fake)
        self.assertEqual((result["total_input_tokens"], result["total_output_tokens"]), (1020, 1100))
        self.assertEqual(orch.cost_tracker.orchestrations[0].actual_output_tokens, 1100)

    def test_a_partial_run_is_recorded_as_partial_and_a_total_failure_as_failed(self):
        fake = FakeAnthropic({"cmo": [reply("x", stop="max_tokens")] * 3})
        _, _, orch = execute(STRATEGIC, "consultation", fake)
        self.assertEqual(orch.cost_tracker.orchestrations[0].status, "partial")
        fake = FakeAnthropic({a: [reply("x", stop="max_tokens")] * 3 for a in ("cao", "cmo", "coo", "cto")})
        _, _, orch = execute(STRATEGIC, "consultation", fake)
        self.assertEqual(orch.cost_tracker.orchestrations[0].status, "failed")

    def test_the_default_tracker_is_the_orchestrators_own_when_none_is_passed(self):
        plan = oa.orchestrator.plan_orchestration(FACTUAL, "free")
        run(lx.execute_plan(plan, FACTUAL, client=FakeAnthropic(default=reply(tokens_in=5, tokens_out=6))))
        record = next(r for r in oa.orchestrator.cost_tracker.orchestrations if r.orchestration_id == plan["orchestration_id"])
        self.assertEqual((record.actual_input_tokens, record.actual_output_tokens), (5, 6))

    def test_an_unknown_orchestration_id_is_reported_not_raised(self):
        plan, orch = make_plan(FACTUAL, "free")
        plan["orchestration_id"] = "not-in-the-tracker"
        result = run(lx.execute_plan(plan, FACTUAL, client=FakeAnthropic(), cost_tracker=orch.cost_tracker))
        self.assertFalse(result["cost_tracked"])
        self.assertEqual(result["status"], "completed")

    def test_a_response_without_usage_counts_as_zero_tokens(self):
        bare = SimpleNamespace(content=[SimpleNamespace(type="text", text="hi")], stop_reason="end_turn")
        result, _, _ = execute(FACTUAL, "free", FakeAnthropic(default=bare))
        self.assertEqual((result["total_input_tokens"], result["total_output_tokens"]), (0, 0))


class ZeroCallTests(ExecutorTestCase):
    def assert_no_call(self, result, status):
        self.assertEqual(result["status"], status)
        self.assertEqual((result["agents"], result["response"]), ([], ""))
        self.assertEqual((result["total_input_tokens"], result["total_output_tokens"], result["total_cost_usd"]), (0, 0, 0.0))
        self.assertEqual(result["api_calls"], 0)

    def test_a_refused_plan_makes_zero_api_calls_and_costs_nothing(self):
        fake = FakeAnthropic()
        result, plan, orch = execute(STRATEGIC, "free", fake)  # a free user asking a strategic question is refused
        self.assertEqual(plan["status"], "refused")
        self.assert_no_call(result, "refused")
        self.assertEqual(fake.calls, [])
        self.assertEqual(orch.cost_tracker.get_total_spend(), 0.0)

    def test_a_blocked_plan_makes_zero_api_calls_and_costs_nothing(self):
        fake, orch = FakeAnthropic(), oa.OrchestratorV1()
        plan = orch.plan_orchestration(CODE_EDIT, "internal", graphify_command="GRAPHIFY_BACKEND=anthropic graphify update .")
        self.assertEqual((plan["status"], plan["reason"]), ("blocked", "Graphify egress violation"))
        result = run(lx.execute_plan(plan, CODE_EDIT, client=fake, cost_tracker=orch.cost_tracker))
        self.assert_no_call(result, "blocked")
        self.assertEqual(result["reason"], "Graphify egress violation")
        self.assertEqual(fake.calls, [])

    def test_a_tampered_blocked_plan_that_still_lists_an_agent_does_not_run_it(self):
        plan, orch = make_plan(CODE_EDIT, "internal")
        plan["status"] = "blocked"
        fake = FakeAnthropic()
        result = run(lx.execute_plan(plan, CODE_EDIT, client=fake, cost_tracker=orch.cost_tracker))
        self.assertEqual((result["status"], fake.calls), ("blocked", []))

    def test_the_refused_flag_alone_also_stops_execution(self):
        plan, orch = make_plan(FACTUAL, "free")
        plan["refused"] = True
        fake = FakeAnthropic()
        self.assertEqual(run(lx.execute_plan(plan, FACTUAL, client=fake, cost_tracker=orch.cost_tracker))["status"], "refused")
        self.assertEqual(fake.calls, [])

    def test_a_data_donation_has_no_agent_and_makes_no_call(self):
        fake, orch = FakeAnthropic(), oa.OrchestratorV1()
        plan = orch.plan_orchestration("here is my data", "free", donation_payload={"x": 1})
        result = run(lx.execute_plan(plan, "here is my data", client=fake, cost_tracker=orch.cost_tracker))
        self.assert_no_call(result, "skipped")
        self.assertEqual(fake.calls, [])

    def test_a_zero_call_result_does_not_touch_the_cost_tracker(self):
        _, _, orch = execute(STRATEGIC, "free", FakeAnthropic())
        record = orch.cost_tracker.orchestrations[0]
        self.assertIsNone(record.actual_cost_usd)
        self.assertEqual(record.status, "refused")

    def test_the_real_client_is_never_built_for_a_zero_call_plan(self):
        plan, orch = make_plan(STRATEGIC, "free")
        run(lx.execute_plan(plan, STRATEGIC, cost_tracker=orch.cost_tracker))  # no client passed: the tripwire fires if one is built


class EndpointTestCase(ExecutorTestCase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"INTERNAL_ORCHESTRATION_KEY": KEY, "ANTHROPIC_API_KEY": "test-key-not-real"})
        env.start()
        self.addCleanup(env.stop)
        self.fake = FakeAnthropic()
        patcher = mock.patch.object(lx, "_client", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, query, tier, headers=HEADERS):
        return self.client.post(URL, json={"query": query, "user_tier": tier}, headers=headers)


class EndpointTests(EndpointTestCase):
    def test_it_plans_then_executes_and_returns_the_result_with_the_plan(self):
        response = self.post(ANALYTICAL, "enterprise")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["plan"]["execution_plan"]["agents_in_order"], ["cao", "coo"])
        self.assertEqual([a["name"] for a in body["agents"]], ["cao", "coo"])
        self.assertEqual(body["response"], "## CAO Analysis\nok\n\n## COO Analysis\nok")
        self.assertEqual((body["total_input_tokens"], body["total_output_tokens"], body["total_cost_usd"]), (200, 100, 0.015))
        self.assertEqual(len(self.fake.calls), 2)

    def test_the_actuals_land_in_the_orchestrators_cost_tracker(self):
        body = self.post(FACTUAL, "free").json()
        record = next(r for r in oa.orchestrator.cost_tracker.orchestrations if r.orchestration_id == body["orchestration_id"])
        self.assertEqual((record.actual_input_tokens, record.actual_output_tokens), (100, 50))

    def test_a_refused_request_is_200_with_status_refused_and_no_model_call(self):
        response = self.post(STRATEGIC, "free")
        self.assertEqual((response.status_code, response.json()["status"]), (200, "refused"))
        self.assertEqual(self.fake.calls, [])

    def test_a_blocked_request_never_reaches_the_model(self):
        response = self.post("Add a comment: run graphify with GRAPHIFY_BACKEND=anthropic", "internal")
        self.assertEqual(response.json()["status"], "blocked")
        self.assertEqual(self.fake.calls, [])

    def test_every_agent_failing_is_a_502_that_still_carries_the_result(self):
        self.fake.default = reply("x", stop="max_tokens", tokens_in=7, tokens_out=9)
        response = self.post(FACTUAL, "free")
        self.assertEqual(response.status_code, 502)
        self.assertEqual((response.json()["status"], response.json()["total_input_tokens"]), ("failed", 21))

    def test_a_partial_failure_is_still_a_200(self):
        self.fake.script = {"cmo": [reply("x", stop="max_tokens")] * 3}
        response = self.post(STRATEGIC, "consultation")
        self.assertEqual((response.status_code, response.json()["status"]), (200, "partial"))

    def test_an_unknown_tier_fails_closed_to_free(self):
        body = self.post(FACTUAL, "unknown_tier").json()
        self.assertEqual(body["plan"]["classification"]["user_tier"], "free")
        self.assertEqual([a["name"] for a in body["agents"]], ["dr_aqua"])


class EndpointAccessTests(EndpointTestCase):
    def test_no_key_configured_on_the_server_is_a_503_and_no_model_call(self):
        with mock.patch.dict(os.environ, {"INTERNAL_ORCHESTRATION_KEY": ""}):
            self.assertEqual(self.post(FACTUAL, "free").status_code, 503)
        self.assertEqual(self.fake.calls, [])

    def test_a_missing_or_wrong_key_is_a_401_and_no_model_call(self):
        self.assertEqual(self.post(FACTUAL, "free", headers={}).status_code, 401)
        self.assertEqual(self.post(FACTUAL, "free", headers={"X-Internal-Orchestration-Key": "wrong"}).status_code, 401)
        self.assertEqual(self.fake.calls, [])

    def test_no_other_internal_key_opens_it(self):
        env = {"INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_DONATIONS_KEY": "don-key-aaaa"}
        with mock.patch.dict(os.environ, env):
            for header, value in (("X-Internal-COO-Key", "coo-key-aaaa"), ("X-Internal-Donations-Key", "don-key-aaaa"),
                                  ("X-Internal-Orchestration-Key", "coo-key-aaaa")):
                self.assertEqual(self.post(FACTUAL, "free", headers={header: value}).status_code, 401, header)
        self.assertEqual(self.fake.calls, [])

    def test_without_the_key_a_valid_body_is_a_401_and_an_invalid_one_never_reaches_a_model(self):
        # FastAPI validates the body before the handler (where the key is checked) runs, exactly as on /api/donations/negative, so a bad body
        # is a 422 even without a key. What must hold is that nobody without the key can cause a model call, whatever they send.
        self.assertEqual(self.client.post(URL, json={"query": FACTUAL, "user_tier": "free"}).status_code, 401)
        self.assertEqual(self.client.post(URL, json={"junk": 1}).status_code, 422)
        self.assertEqual(self.fake.calls, [])

    def test_a_bad_body_is_a_422(self):
        for body in ({}, {"query": "x"}, {"user_tier": "free"}, {"query": "", "user_tier": "free"}, {"query": "x" * 4001, "user_tier": "free"}):
            self.assertEqual(self.client.post(URL, json=body, headers=HEADERS).status_code, 422, body)

    def test_a_bad_user_id_header_is_a_400(self):
        response = self.client.post(URL, json={"query": FACTUAL, "user_tier": "free"}, headers={**HEADERS, "X-User-Id": "bad id!"})
        self.assertEqual(response.status_code, 400)

    def test_a_missing_anthropic_key_is_a_503_before_any_call_but_a_refusal_needs_none(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.assertEqual(self.post(FACTUAL, "free").status_code, 503)
            self.assertEqual(self.post(STRATEGIC, "free").status_code, 200)  # refused: nothing to call, so no key is needed
        self.assertEqual(self.fake.calls, [])

    def test_the_query_and_the_answers_are_never_logged(self):
        self.fake.default = reply("SECRET ANSWER TEXT")
        with self.assertLogs(level="INFO") as logs:
            self.post("Tell me about confidential farm Zeta", "free")
        text = "\n".join(logs.output)
        self.assertNotIn("confidential farm Zeta", text)
        self.assertNotIn("SECRET ANSWER TEXT", text)

    def test_the_wiring_is_registered_and_documented(self):
        self.assertIn(URL, app.openapi()["paths"])  # app.routes nests included routers in this Starlette version
        for path in ("render.yaml", "backend/.env.example"):
            self.assertIn("INTERNAL_ORCHESTRATION_KEY", (BACKEND_DIR.parent / path).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
