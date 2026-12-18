"""
The GREAT WIRING: POST /api/cao, /api/coo and /api/cmo call the Chief of Staff (app/api/cos_gateway.py) and hand the plan, and the caller's tier, to their agent.

    cd backend; python -m unittest tests.test_api_wiring

Groups:
  1. THE REQUEST MODEL and THE GATEWAY'S PURE RULES: optional user_tier (default "pro"), the two flags per endpoint, the timeout, slice selection.
  2. PLAN-ONLY: orchestrate_request(execute=False) decomposes but runs NO specialist, creates NO whiteboard and makes NO synthesis call; execute=True is unchanged.
  3. TOOLS: a plan's disabled tools (and the memory gate's save_memory) are not offered and not accepted, in the shared tool loop.
  4. THE ENDPOINTS, end to end through HTTP with a scripted model: flag-off is the old behaviour; the tier reaches the CoS and the agent; a Consultation user gets a decomposed plan
     and a Pro user a standard single-agent one; the slice; timeouts and errors fall back; the audit record carries the plan; record_prediction is offered by tier.

No network, database or real model. The Chief of Staff's router and decomposer are the scripted stand-ins of tests/test_chief_of_staff.py and the agents' model is the scripted client of
tests/test_prediction_tools.py. HONEST LIMITS: nothing here measures a real model's speed or whether a real decomposer proposes a slice an agent can answer well.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import cao_agent, cmo_agent, coo_agent, exec_tools, memory_tools  # noqa: E402
from app.api import cao as cao_api  # noqa: E402
from app.api import cmo as cmo_api  # noqa: E402
from app.api import coo as coo_api  # noqa: E402
from app.api import cos_gateway as gw  # noqa: E402
from app.api import cto as cto_api  # noqa: E402
from app.memory import controller as memory_controller  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration import synthesizer as synth_module  # noqa: E402
from tests.test_chief_of_staff import COMPLEX_QUERY, SPLIT_PLAN, FakeAgents, FakeRouter, decomposer  # noqa: E402
from tests.test_prediction_tools import Scripted, final_answer, text_reply, tool_reply  # noqa: E402

NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY")
FLAGS = ("ENABLE_CHIEF_OF_STAFF", "ENABLE_CHIEF_OF_STAFF_CAO", "ENABLE_CHIEF_OF_STAFF_COO", "ENABLE_CHIEF_OF_STAFF_CMO", "ENABLE_CHIEF_OF_STAFF_CSO", "COS_TIMEOUT_SECONDS")
LIVE_FLAGS = FLAGS[:5]  # the five that are now "true" in render.yaml (2026-12-11); ENABLE_CHIEF_OF_STAFF_DR_AQUA (not in this tuple) stays "false"
KEYS = {"cao": ("/api/cao", "INTERNAL_CAO_KEY", "X-Internal-CAO-Key"), "coo": ("/api/coo", "INTERNAL_COO_KEY", "X-Internal-COO-Key"),
        "cmo": ("/api/cmo", "INTERNAL_CMO_KEY", "X-Internal-CMO-Key")}
KEY = "test-wiring-key"
MODULES = {"cao": (cao_agent, cao_api, "get_cao_result"), "coo": (coo_agent, coo_api, "get_coo_result"), "cmo": (cmo_agent, cmo_api, "get_cmo_result")}
STRATEGIC = "Assess the 5-year viability of a marine tilapia RAS farm in Vietnam, including costs"


def run(coro):
    return asyncio.run(coro)


def use_tool(name, **args):
    return SimpleNamespace(type="tool_use", id="tu_" + name, name=name, input=args)


def on(agent):
    """The two switches the gateway needs for ``agent``."""
    return {"ENABLE_CHIEF_OF_STAFF": "on", f"ENABLE_CHIEF_OF_STAFF_{agent.upper()}": "on"}


def make_plan(*, status="ready", query_type="strategic", agents=("cao", "coo"), disabled=(), gate="allowed", mode="single", sub_tasks=None, tier="enterprise"):
    """A plan in the real shape (chief_of_staff.orchestrate_request), with only the parts a test cares about."""
    return {"execution_mode": mode, "status": status, "query_type": query_type, "classification_source": "llm", "user_tier": tier, "selected_agents": list(agents),
            "constraints": {"max_tool_rounds": 6, "max_output_tokens": 4000, "allowed_tools": [], "disabled_tools": list(disabled), "tools_by_agent": {}, "model_override": "sonnet"},
            "confidence_score": 0.5, "optimization": {"decision": "skipped"}, "memory_gate": {"decision": gate, "mode": "on", "gated_agents": [], "reason": "test", "rules": []},
            "estimated_cost_weight": 9, "high_risk": False, "router": {"model": "haiku", "llm_calls": 1}, "notes": [], "synthesis": None, "final_response": None,
            "parallel_execution": None,
            "decomposition": {"decomposed": bool(sub_tasks and len(sub_tasks) > 1), "reason": "test", "sub_task_count": len(sub_tasks or [1]), "sub_tasks": sub_tasks or [], "llm_calls": 0}}


def sub(task_id, agent, text, deps=(), rounds=3, tokens=1500):
    return {"sub_task_id": task_id, "description": text, "assigned_agent": agent, "dependencies": list(deps), "constraints": {"max_tool_rounds": rounds, "max_output_tokens": tokens}}



# ================================================================================================ 1. THE REQUEST MODEL AND THE GATEWAY'S PURE RULES
class RequestModelTests(unittest.TestCase):
    def test_user_tier_is_optional_and_the_gateway_reads_none_as_pro(self):
        for model in (cao_api.ExecutiveRequest, coo_api.COORequest, cmo_api.CMORequest):
            self.assertIs(model, cao_api.ExecutiveRequest)  # one shared model: the three endpoints cannot drift
            self.assertIsNone(model(message="hi").user_tier)
            self.assertEqual(model(message="hi", user_tier="enterprise").user_tier, "enterprise")
        self.assertEqual(gw.effective_tier(None), "pro")

    def test_the_cto_keeps_the_plain_request_because_it_has_no_tier(self):
        self.assertIs(cto_api.CTORequest, cao_api.CAORequest)
        self.assertNotIn("user_tier", cao_api.CAORequest.model_fields)

    def test_an_over_long_tier_is_refused_by_validation(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            cao_api.ExecutiveRequest(message="hi", user_tier="x" * 33)

    def test_the_tier_rules(self):
        for given, expected in ((None, "pro"), ("", "pro"), ("   ", "pro"), ("Enterprise", "enterprise"), (" CONSULTATION ", "consultation"), ("free", "free"), ("pro", "pro"),
                                ("platinum", "free"), ("admin", "free"), (5, "pro"), (["enterprise"], "pro")):
            self.assertEqual(gw.effective_tier(given), expected, repr(given))


class FlagTests(unittest.TestCase):
    def check(self, env, agent):
        with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in FLAGS} | env, clear=True):
            return gw.enabled(agent)

    def test_both_the_master_and_the_endpoints_own_flag_must_be_on(self):
        self.assertFalse(self.check({}, "cao"))
        self.assertFalse(self.check({"ENABLE_CHIEF_OF_STAFF": "on"}, "cao"))
        self.assertFalse(self.check({"ENABLE_CHIEF_OF_STAFF_CAO": "on"}, "cao"))
        self.assertTrue(self.check(on("cao"), "cao"))

    def test_each_endpoint_has_its_own_flag(self):
        env = {"ENABLE_CHIEF_OF_STAFF": "true", "ENABLE_CHIEF_OF_STAFF_COO": "true"}
        self.assertEqual([self.check(env, a) for a in ("cao", "coo", "cmo")], [False, True, False])

    def test_only_the_exact_on_values_count_and_the_master_rule_is_the_cto_pilots(self):
        for value, expected in (("on", True), ("TRUE", True), ("1", True), (" Yes ", True), ("false", False), ("", False), ("2", False), ("enabled", False), ("of", False)):
            self.assertEqual(self.check({"ENABLE_CHIEF_OF_STAFF": value, "ENABLE_CHIEF_OF_STAFF_CAO": value}, "cao"), expected, value)
            with mock.patch.dict(os.environ, {"ENABLE_CHIEF_OF_STAFF": value}):
                self.assertEqual(cto_api.chief_of_staff_enabled(), gw._on("ENABLE_CHIEF_OF_STAFF"), value)

    def test_an_agent_that_is_not_wired_is_never_enabled(self):
        for agent in ("cto", "cso", "dr_aqua", "", None):
            self.assertFalse(self.check({"ENABLE_CHIEF_OF_STAFF": "on"}, agent))

    def test_the_live_flags_are_true_in_render_yaml_and_dr_aqua_stays_false(self):
        import yaml
        # Enabled 2026-12-11 (see PROJECT_CONTEXT.md, "What's Next"): CAO, COO, CMO and CSO go live on both services; the PUBLIC Dr. Aqua endpoint stays off.
        # Only the web services run the FastAPI app these flags gate; a Cron Job (e.g. caip-sustainable-fetcher) runs a standalone script and carries none of them.
        for service in yaml.safe_load((BACKEND_DIR.parent / "render.yaml").read_text(encoding="utf-8"))["services"]:
            if service.get("type") != "web":
                continue
            for name in LIVE_FLAGS:
                values = [str(e.get("value")).lower() for e in service["envVars"] if e["key"] == name]
                self.assertEqual(values, ["true"], (service["name"], name))
            dr_aqua = [str(e.get("value")).lower() for e in service["envVars"] if e["key"] == "ENABLE_CHIEF_OF_STAFF_DR_AQUA"]
            self.assertEqual(dr_aqua, ["false"], service["name"])
        # .env.example is the project's safe-default TEMPLATE for a fresh checkout, not a record of any one deployment's live state: it is deliberately left at "false".
        example = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for name in (*FLAGS[1:5], "ENABLE_CHIEF_OF_STAFF"):
            self.assertIn(f"{name}=false", example, name)


class TimeoutTests(unittest.TestCase):
    def test_the_default_is_the_cto_pilots(self):
        self.assertEqual(gw.DEFAULT_TIMEOUT_SECONDS, cto_api.COS_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "COS_TIMEOUT_SECONDS"}, clear=True):
            self.assertEqual(gw.timeout_seconds(), 10.0)

    def test_it_is_read_from_the_environment_and_a_bad_value_is_the_default_never_unbounded(self):
        for raw, expected in (("45", 45.0), ("0.5", 0.5), ("9999", gw.MAX_TIMEOUT_SECONDS), ("", 10.0), ("abc", 10.0), ("-5", 10.0), ("0", 10.0), ("nan", 10.0), ("inf", 10.0)):
            with mock.patch.dict(os.environ, {"COS_TIMEOUT_SECONDS": raw}):
                self.assertEqual(gw.timeout_seconds(), expected, raw)


class SliceTests(unittest.TestCase):
    TASKS = [sub("st-1", "cao", "Assess the biology."), sub("st-2", "cmo", "Assess the market."), sub("st-3", "coo", "Assess the costs.", deps=["st-1"])]

    def plan(self, **kw):
        return make_plan(mode="plan_only", sub_tasks=self.TASKS, **kw)

    def test_each_agent_gets_its_own_sub_task(self):
        self.assertEqual(gw.select_slice(self.plan(), "cao")[0]["description"], "Assess the biology.")
        self.assertEqual(gw.select_slice(self.plan(), "cmo")[0]["description"], "Assess the market.")

    def test_a_sub_task_that_depends_on_another_agents_findings_is_not_taken(self):
        task, why = gw.select_slice(self.plan(), "coo")
        self.assertIsNone(task)
        self.assertIn("depends", why)

    def test_an_agent_with_no_sub_task_or_two_gets_the_baseline(self):
        self.assertIsNone(gw.select_slice(self.plan(), "cto")[0])
        two = make_plan(mode="plan_only", sub_tasks=[sub("st-1", "cao", "A one."), sub("st-2", "cao", "A two."), sub("st-3", "cmo", "B.")])
        task, why = gw.select_slice(two, "cao")
        self.assertIsNone(task)
        self.assertIn("2 sub-tasks", why)

    def test_only_a_ready_plan_only_decomposition_has_a_slice(self):
        for plan in (make_plan(mode="single", sub_tasks=self.TASKS), make_plan(mode="plan_only", status="refused", sub_tasks=self.TASKS), make_plan(mode="parallel", sub_tasks=self.TASKS)):
            self.assertIsNone(gw.select_slice(plan, "cao")[0])

    def test_garbage_never_raises_and_gives_the_baseline(self):
        for bad in (None, "plan", 5, [], {}, {"execution_mode": "plan_only", "status": "ready"}, {"execution_mode": "plan_only", "status": "ready", "decomposition": {"sub_tasks": "x"}},
                    {"execution_mode": "plan_only", "status": "ready", "decomposition": {"sub_tasks": [None, 5, {"assigned_agent": "cao", "description": "  "}]}}):
            self.assertIsNone(gw.select_slice(bad, "cao")[0], repr(bad))


class DegradationIsAuditedTests(unittest.TestCase):
    """A Chief of Staff failure or timeout does not just log to stdout: it writes ONE AdminAuditLog row (action cos_degraded), so the fallback is itself auditable."""

    def no_db(self):
        return mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ("GOVERNANCE_DATABASE_URL", "DATABASE_URL")}, clear=True)

    def test_no_database_configured_is_a_quiet_no_op(self):
        with self.no_db():
            run(gw._record_degradation("cao", "RuntimeError", False))  # never raises, nothing to write to

    def test_a_write_failure_never_raises_and_is_only_logged(self):
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": "postgres://u:p@localhost:1/db"}), \
                mock.patch.object(gw, "_write_degradation_sync", side_effect=RuntimeError("db is down")), self.assertLogs("app.api.cos_gateway", level="ERROR"):
            run(gw._record_degradation("coo", "TimeoutError", True))

    def test_the_row_carries_the_agent_the_error_type_and_whether_it_timed_out(self):
        calls = []

        def fake_write(agent_id, error_type, timed_out, now):
            calls.append((agent_id, error_type, timed_out))
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": "postgres://u:p@localhost:1/db"}), mock.patch.object(gw, "_write_degradation_sync", fake_write):
            run(gw._record_degradation("cmo", "ConnectionError", False))
        self.assertEqual(calls, [("cmo", "ConnectionError", False)])

    def test_ask_chief_of_staff_records_the_degradation_on_any_failure(self):
        recorded = mock.AsyncMock()
        with mock.patch.object(cos, "orchestrate_request", side_effect=RuntimeError("boom")), mock.patch.object(gw, "_record_degradation", recorded), \
                self.assertLogs("app.api.cos_gateway", level="WARNING"):
            plan = run(gw._ask_chief_of_staff("cao", "hi", "pro", [], "u1"))
        self.assertIsNone(plan)
        recorded.assert_awaited_once_with("cao", "RuntimeError", False)

    def test_a_timeout_is_recorded_as_timed_out_true(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(10)
        recorded = mock.AsyncMock()
        with mock.patch.object(gw, "timeout_seconds", return_value=0.01), mock.patch("asyncio.to_thread", slow), mock.patch.object(gw, "_record_degradation", recorded), \
                self.assertLogs("app.api.cos_gateway", level="WARNING"):
            plan = run(gw._ask_chief_of_staff("cao", "hi", "pro", [], "u1"))
        self.assertIsNone(plan)
        recorded.assert_awaited_once_with("cao", "TimeoutError", True)

    def test_a_successful_plan_records_nothing(self):
        recorded = mock.AsyncMock()
        with mock.patch.object(cos, "orchestrate_request", return_value={"status": "ready"}), mock.patch.object(gw, "_record_degradation", recorded):
            plan = run(gw._ask_chief_of_staff("cao", "hi", "pro", [], "u1"))
        self.assertEqual(plan, {"status": "ready"})
        recorded.assert_not_called()


# ================================================================================================ 2. PLAN-ONLY: no specialist, no whiteboard, no synthesis
class Spies:
    """Wraps (does not replace) every door to a specialist, a whiteboard and the synthesizer, so a test can PROVE none was opened."""

    def __init__(self, tier_for_router="strategic", split=SPLIT_PLAN):
        self.agents, self.synth_model = FakeAgents(), FakeRouter("Bottom line: scripted.\n\n## Confidence & Evidence\nx.\n\nRecommendation for human review: decide.")
        self.router, self.splitter = FakeRouter(tier_for_router), decomposer(split)
        self.contexts, self.executions, self.syntheses = [], [], []

    def __enter__(self):
        real_context, real_execute, real_synth = cos.SharedContext, cos.execute_plan, cos.synthesize

        def context(*args, **kwargs):
            self.contexts.append(args)
            return real_context(*args, **kwargs)

        async def execute(*args, **kwargs):
            self.executions.append(args)
            return await real_execute(*args, **kwargs)

        async def synthesize(*args, **kwargs):
            self.syntheses.append(args)
            return await real_synth(*args, **kwargs)
        self.patchers = [mock.patch.object(cos, "_client", self.router), mock.patch.object(cos, "_decomposer_client", self.splitter), mock.patch.object(synth_module, "_client", self.synth_model),
                         mock.patch.object(pe, "_answer_function", self.agents.answer_for), mock.patch.object(pe, "_killed_agents", self.agents.kill_state),
                         mock.patch.object(cos, "SharedContext", context), mock.patch.object(cos, "execute_plan", execute), mock.patch.object(cos, "synthesize", synthesize)]
        for patcher in self.patchers:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in reversed(self.patchers):
            patcher.stop()


class PlanOnlyTests(unittest.TestCase):
    def test_a_plan_only_decomposition_runs_no_specialist_creates_no_whiteboard_and_makes_no_synthesis_call(self):
        with Spies() as spy:
            plan = cos.orchestrate_request(COMPLEX_QUERY, "consultation", [], "alice", execute=False)
        self.assertEqual((spy.agents.calls, spy.contexts, spy.executions, spy.syntheses, spy.synth_model.calls), ([], [], [], [], []))  # zero of each
        self.assertEqual(len(spy.splitter.calls), 1)  # the decomposition itself DID run: that is the plan
        self.assertEqual((plan["execution_mode"], plan["status"]), ("plan_only", "ready"))
        self.assertEqual([t["assigned_agent"] for t in plan["decomposition"]["sub_tasks"]], ["cao", "cmo"])
        self.assertEqual((plan["parallel_execution"], plan["synthesis"], plan["final_response"]), (None, None, None))
        self.assertTrue(any("plan only: no specialist was run" in n for n in plan["notes"]), plan["notes"])
        json.dumps(plan)

    def test_the_default_still_executes_exactly_as_before(self):
        with Spies() as spy:
            plan = cos.orchestrate_request(COMPLEX_QUERY, "consultation", [], "alice")
        self.assertEqual(plan["execution_mode"], "parallel")
        self.assertEqual(sorted(c["agent"] for c in spy.agents.calls), ["cao", "cmo"])
        self.assertEqual((len(spy.contexts), len(spy.executions)), (1, 1))
        self.assertEqual(len(spy.synth_model.calls), 1)
        self.assertIsNotNone(plan["parallel_execution"])

    def test_every_other_part_of_the_plan_is_the_same_with_or_without_execution(self):
        with Spies():
            planned = cos.orchestrate_request(COMPLEX_QUERY, "consultation", [], "alice", execute=False)
        with Spies():
            executed = cos.orchestrate_request(COMPLEX_QUERY, "consultation", [], "alice")
        for key in ("status", "query_type", "selected_agents", "constraints", "memory_gate", "high_risk", "user_tier", "confidence_score"):
            self.assertEqual(planned[key], executed[key], key)
        self.assertEqual(planned["decomposition"]["sub_tasks"], executed["decomposition"]["sub_tasks"])

    def test_a_single_task_plan_only_is_single_and_a_refused_plan_stays_refused(self):
        with Spies(tier_for_router="factual", split={"simple": True}) as spy:
            plan = cos.orchestrate_request("What is the ideal dissolved oxygen for tilapia ponds?", "enterprise", [], "u", execute=False)
        self.assertEqual((plan["execution_mode"], plan["selected_agents"], spy.agents.calls, spy.contexts), ("single", ["dr_aqua"], [], []))
        with Spies() as spy:
            refused = cos.orchestrate_request(COMPLEX_QUERY, "pro", [], "u", execute=False)
        self.assertEqual((refused["status"], refused["execution_mode"], spy.splitter.calls), ("refused", "single", []))  # pro: no decomposition, a strategic request is refused

    def test_pro_and_free_are_never_decomposed_in_either_mode(self):
        for tier in ("free", "pro"):
            with Spies() as spy:
                plan = cos.orchestrate_request(COMPLEX_QUERY, tier, [], "u", execute=False)
            self.assertEqual((plan["decomposition"]["decomposed"], spy.splitter.calls, plan["decomposition"]["llm_calls"]), (False, [], 0), tier)

    def test_a_refused_decomposition_is_not_called_plan_only(self):
        with Spies() as spy, mock.patch.object(cos, "_route", return_value=([], ["refused for the test"], True)):
            plan = cos.orchestrate_request(COMPLEX_QUERY, "enterprise", [], "u", execute=False)
        self.assertEqual((plan["status"], plan["execution_mode"], spy.agents.calls), ("refused", "single", []))

    def test_the_default_signature_is_unchanged_for_every_existing_caller(self):
        import inspect
        parameters = inspect.signature(cos.orchestrate_request).parameters
        self.assertEqual(list(parameters), ["query", "user_tier", "history", "user_id", "execute"])
        self.assertIs(parameters["execute"].default, True)


# ================================================================================================ 3. TOOLS: what the plan switched off is neither offered nor accepted
def loop(role, replies, plan=None, tier=None):
    client = Scripted(replies)
    with contextlib.redirect_stdout(io.StringIO()):
        response, outcome = run(exec_tools.tool_loop(client, role, model="m", max_tokens=100, system="s", messages=[{"role": "user", "content": "q"}], user_tier=tier, execution_plan=plan))
    return client, response, outcome


def offered(client, call=0):
    return [t["name"] for t in client.calls[call].get("tools", [])]


class PlanDisabledToolsTests(unittest.TestCase):
    def test_no_plan_means_exactly_the_roles_tools_as_before(self):
        for role in ("cao", "coo", "cmo"):
            client, _, outcome = loop(role, [text_reply("{}")])
            self.assertEqual(offered(client), exec_tools.tool_names(role), role)
            self.assertEqual((outcome.plan_tools_offered, outcome.plan_tools_removed), ([], []))

    def test_the_tools_a_plan_disables_are_removed_from_what_the_model_is_offered(self):
        client, _, outcome = loop("cao", [text_reply("{}")], make_plan(agents=("cao",), disabled=["save_memory", "search_memory"]))
        self.assertEqual(offered(client), [t for t in exec_tools.tool_names("cao") if t not in ("save_memory", "search_memory")])
        self.assertEqual(outcome.plan_tools_removed, ["save_memory", "search_memory"])
        self.assertNotIn("save_memory", outcome.plan_tools_offered)

    def test_a_disabled_tool_the_model_calls_anyway_is_refused_and_never_runs(self):
        plan = make_plan(agents=("cao",), disabled=["save_memory"])
        spy = mock.AsyncMock()
        with mock.patch.object(memory_controller, "handle", spy), mock.patch.object(memory_tools, "save", spy):
            client, _, outcome = loop("cao", [tool_reply(use_tool("save_memory", title="t", insight="never feed after dark", context="")), text_reply("{}")], plan)
        spy.assert_not_called()
        result = client.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("switched off for this request", result["content"])
        self.assertEqual((outcome.plan_refused_calls, outcome.memory_saves), (["save_memory"], 0))

    def test_without_a_plan_the_same_call_reaches_the_memory_controller(self):
        handled = mock.AsyncMock(return_value=("saved", True, "memory:save", 1))
        with mock.patch.object(memory_controller, "handle", handled):
            loop("cao", [tool_reply(use_tool("save_memory", title="t", insight="x", context="")), text_reply("{}")])
        handled.assert_awaited_once()

    def test_the_memory_gate_alone_removes_save_memory_but_leaves_search(self):
        for decision in ("gated", "already_off"):
            client, _, _ = loop("coo", [text_reply("{}")], make_plan(agents=("coo",), gate=decision))
            self.assertNotIn("save_memory", offered(client), decision)
            self.assertIn("search_memory", offered(client), decision)

    def test_allowed_and_shadow_memory_decisions_remove_nothing(self):
        for decision in ("allowed", "shadow", "skipped"):
            client, _, _ = loop("coo", [text_reply("{}")], make_plan(agents=("coo",), gate=decision))
            self.assertIn("save_memory", offered(client), decision)

    def test_a_plan_that_is_not_ready_constrains_nothing(self):
        for plan in (make_plan(status="refused", disabled=["save_memory"], gate="gated"), make_plan(status="failed", disabled=["save_memory"]), {"status": "ready"}, "plan", 5, []):
            client, _, _ = loop("cao", [text_reply("{}")], plan)
            self.assertEqual(offered(client), exec_tools.tool_names("cao"), repr(plan)[:40])


class PlanScopeTests(unittest.TestCase):
    def test_a_plan_only_constrains_the_agents_it_selected(self):
        plan = make_plan(agents=("dr_aqua",), disabled=["read_farm_records"])  # a factual question given to Dr. Aqua: the CAO is not selected
        client, _, _ = loop("cao", [text_reply("{}")], plan)
        self.assertIn("read_farm_records", offered(client))

    def test_one_agents_switch_off_is_not_anothers_when_the_plans_own_per_agent_list_allows_it(self):
        plan = make_plan(agents=("cao", "coo"), disabled=["save_memory"])
        plan["constraints"]["tools_by_agent"] = {"cao": exec_tools.tool_names("cao"), "coo": [t for t in exec_tools.tool_names("coo") if t != "save_memory"]}
        cao_client, _, _ = loop("cao", [text_reply("{}")], plan)
        coo_client, _, _ = loop("coo", [text_reply("{}")], plan)
        self.assertIn("save_memory", offered(cao_client))
        self.assertNotIn("save_memory", offered(coo_client))

    def test_a_malformed_plan_costs_only_itself(self):
        plan = make_plan(agents=("cao",))
        plan["constraints"] = {"disabled_tools": ["save_memory", 7, None]}
        client, _, _ = loop("cao", [text_reply("{}")], plan)
        self.assertNotIn("save_memory", offered(client))
        self.assertIn("search_memory", offered(client))

    def test_the_prediction_tool_is_still_offered_by_tier_and_a_plan_can_remove_it_too(self):
        client, _, _ = loop("cao", [text_reply("{}")], make_plan(agents=("cao",)), tier="enterprise")
        self.assertIn("record_prediction", offered(client))
        client, _, outcome = loop("cao", [text_reply("{}")], make_plan(agents=("cao",), disabled=["record_prediction"]), tier="enterprise")
        self.assertNotIn("record_prediction", offered(client))
        self.assertEqual(outcome.plan_tools_removed, ["record_prediction"])
        client, _, _ = loop("cao", [text_reply("{}")], make_plan(agents=("cao",)), tier="pro")
        self.assertNotIn("record_prediction", offered(client))

    def test_when_every_tool_is_switched_off_no_tool_list_is_sent_at_all(self):
        client, _, _ = loop("cao", [text_reply("{}")], make_plan(agents=("cao",), disabled=exec_tools.tool_names("cao")))
        self.assertNotIn("tools", client.calls[0])

    def test_the_cmos_extra_image_tool_can_be_removed_by_a_plan_too(self):
        client = Scripted([text_reply("{}")])
        extra = [{"name": "generate_image", "input_schema": {}}]
        with contextlib.redirect_stdout(io.StringIO()):
            run(exec_tools.tool_loop(client, "cmo", model="m", max_tokens=1, system="s", messages=[{"role": "user", "content": "q"}], extra_tools=extra,
                                     execution_plan=make_plan(agents=("cmo",), disabled=["generate_image"])))
        self.assertNotIn("generate_image", offered(client))
        self.assertIn("read_brand_file", offered(client))


# ================================================================================================ 4. THE ENDPOINTS, through HTTP
UNSET = object()


class Outcome(SimpleNamespace):
    """What one POST did: the response, the agent's scripted model (every call it made), the kwargs the endpoint gave the agent function, the CoS spy and the audit record."""


class EndpointCase(unittest.TestCase):
    def post(self, agent, *, flags=None, tier=UNSET, replies=None, spy=None, plan=None, cos_error=None, cos_delay=0.0, message=COMPLEX_QUERY, history=None, extra_env=None):
        from app.main import app

        module, api_module, name = MODULES[agent]
        path, key_env, header = KEYS[agent]
        client, spy, out = Scripted(replies or [text_reply(final_answer())]), spy or Spies(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in NO_DB and k not in FLAGS}
        env.update({key_env: KEY, **(flags or {}), **(extra_env or {})})
        real_orchestrate, real_agent = cos.orchestrate_request, getattr(api_module, name)

        def orchestrate_side_effect(*args, **kwargs):
            if cos_delay:
                time.sleep(cos_delay)
            if cos_error is not None:
                raise cos_error
            return plan if plan is not None else real_orchestrate(*args, **kwargs)
        orchestrate = mock.Mock(side_effect=orchestrate_side_effect)
        recorded = mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[])))
        seen, seen_args = {}, []

        async def watch(*args, **kwargs):
            seen_args.append(args)
            seen.update(kwargs)
            return await real_agent(*args, **kwargs)
        no_rag = mock.AsyncMock(return_value=SimpleNamespace(context="", sources=[]))
        body = {"message": message, "history": history or [], **({} if tier is UNSET else {"user_tier": tier})}
        with spy, mock.patch.object(module, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(cos, "orchestrate_request", orchestrate), mock.patch.object(api_module, name, watch), mock.patch("app.rag.retrieval.retrieve_context_with_sources", no_rag), \
                mock.patch.object(module.audit_module, "record_response", recorded), mock.patch.object(api_module.audit, "current_epoch", mock.AsyncMock(return_value=0)):
            started = time.perf_counter()
            response = TestClient(app).post(path, headers={header: KEY}, json=body)
            elapsed = time.perf_counter() - started
        meta = recorded.await_args.kwargs.get("execution_meta") if recorded.await_args else None
        return Outcome(response=response, client=client, seen=seen, args=seen_args, orchestrate=orchestrate, spy=spy, meta=meta, recorded=recorded, out=out.getvalue(), elapsed=elapsed)

    def tools(self, result, call=0):
        return [t["name"] for t in result.client.calls[call].get("tools", [])]

    def system(self, result, call=0):
        from app.agents.llm_cache import text_of
        return text_of(result.client.calls[call]["system"])

    def asked(self, result, call=0):
        """What the agent's model was asked: the last user message of its first call."""
        last = result.client.calls[call]["messages"][-1]["content"]
        return last if isinstance(last, str) else str(last)


class FlagOffTests(EndpointCase):
    """With either switch off the endpoint is what it was: the CoS is never called, the agent gets the same keywords (plus the tier), and the audit row has no plan."""

    def test_unset_or_off_the_cos_is_never_called_for_any_endpoint(self):
        for agent in ("cao", "coo", "cmo"):
            for flags in ({}, {"ENABLE_CHIEF_OF_STAFF": "false"}, {"ENABLE_CHIEF_OF_STAFF": "on"}, {f"ENABLE_CHIEF_OF_STAFF_{agent.upper()}": "on"},
                          {"ENABLE_CHIEF_OF_STAFF": "on", "ENABLE_CHIEF_OF_STAFF_CAO" if agent != "cao" else "ENABLE_CHIEF_OF_STAFF_COO": "on"}):
                result = self.post(agent, flags=flags)
                self.assertEqual(result.response.status_code, 200, (agent, flags, result.response.text))
                result.orchestrate.assert_not_called()
                self.assertNotIn("execution_plan", result.seen, (agent, flags))  # the keyword is not even passed
                self.assertEqual(result.args[0][0], COMPLEX_QUERY, (agent, flags))  # the user's own message, untouched
                self.assertIsNone(result.meta, (agent, flags))  # the audit row is recorded exactly as before: no executionMeta
                self.assertNotIn("CoS", result.out)

    def test_the_flag_is_read_on_every_request_so_flipping_it_needs_no_restart(self):
        on_result, off_result = self.post("cao", flags=on("cao")), self.post("cao")
        self.assertEqual((on_result.orchestrate.call_count, off_result.orchestrate.call_count), (1, 0))
        self.assertIn("execution_plan", on_result.seen)
        self.assertNotIn("execution_plan", off_result.seen)

    def test_the_chief_of_staff_module_is_not_imported_by_the_gateway_at_module_level(self):
        import inspect
        top = [line for line in inspect.getsource(gw).splitlines() if line.startswith(("import ", "from "))]
        self.assertFalse(any("chief_of_staff" in line for line in top), top)
        for module in (cao_api, coo_api, cmo_api):
            self.assertFalse(any("chief_of_staff" in line for line in inspect.getsource(module).splitlines() if line.startswith(("import ", "from "))))

    def test_the_response_shape_is_unchanged_by_the_wiring(self):
        for agent in ("cao", "coo", "cmo"):
            without = self.post(agent)
            with_cos = self.post(agent, flags=on(agent), tier="pro", plan=make_plan(agents=(agent,)))
            self.assertEqual(set(with_cos.response.json()), set(without.response.json()), agent)  # no new field: the plan lives in the audit record only

    def test_without_a_tier_the_agent_is_called_as_pro_and_the_default_changes_nothing(self):
        for agent in ("cao", "coo"):
            result = self.post(agent)
            self.assertEqual(result.seen.get("user_tier"), "pro", agent)
            self.assertNotIn("record_prediction", self.tools(result), agent)
            self.assertNotIn("PREDICTION TRACKING", self.system(result), agent)


class TierReachesTheCosAndTheAgentTests(EndpointCase):
    """The brief's check: a high-tier user gets a DECOMPOSED plan, a low-tier user a STANDARD single-agent one, and the tier travels API -> CoS -> agent."""

    def test_a_consultation_user_gets_a_decomposed_plan_and_the_tier_reaches_the_cos_and_the_cao(self):
        result = self.post("cao", flags=on("cao"), tier="consultation")
        self.assertEqual(result.response.status_code, 200, result.response.text)
        (args, _), = [(c.args, c.kwargs) for c in result.orchestrate.call_args_list]
        self.assertEqual((args[0], args[1], args[4] if len(args) > 4 else None), (COMPLEX_QUERY, "consultation", False))  # message, TIER, execute=False
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["execution_mode"], plan["user_tier"], plan["decomposition"]["decomposed"], plan["decomposition"]["sub_task_count"]), ("plan_only", "consultation", True, 2))
        self.assertEqual(result.seen["user_tier"], "consultation")  # and on to the agent, where it decides record_prediction
        self.assertIn("record_prediction", self.tools(result))

    def test_a_pro_user_gets_a_standard_single_agent_plan_with_no_decomposition(self):
        result = self.post("cao", flags=on("cao"), tier="pro", spy=Spies(tier_for_router="factual", split={"simple": True}), message="What is the ideal dissolved oxygen for tilapia?")
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["execution_mode"], plan["user_tier"], plan["decomposition"]["decomposed"], plan["selected_agents"]), ("single", "pro", False, ["dr_aqua"]))
        self.assertEqual(result.spy.splitter.calls, [])  # the decomposer was never even called for a pro user
        self.assertEqual(result.seen["user_tier"], "pro")
        self.assertNotIn("record_prediction", self.tools(result))
        self.assertEqual(self.asked(result).strip()[:60], "What is the ideal dissolved oxygen for tilapia?"[:60])  # the user's own message

    def test_a_pro_user_asking_a_strategic_question_is_not_decomposed_and_still_gets_the_agent(self):
        result = self.post("coo", flags=on("coo"), tier="pro")
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["status"], plan["execution_mode"], result.spy.splitter.calls), ("refused", "single", []))  # the CoS refuses it for the tier ...
        self.assertEqual(result.response.status_code, 200)  # ... but, as in the CTO pilot, a refusal constrains nothing: the endpoint still answers
        self.assertEqual(self.tools(result), exec_tools.tool_names("coo"))
        self.assertFalse(result.meta["chief_of_staff"]["enforced"])

    def test_an_enterprise_user_is_decomposed_and_offered_the_prediction_tool(self):
        result = self.post("coo", flags=on("coo"), tier="enterprise", spy=Spies(split={"simple": False, "sub_tasks": [
            {"key": "bio", "agent": "cao", "description": "Assess the biology of the farm site."}, {"key": "ops", "agent": "coo", "description": "Estimate the operating cost of the farm."}]}))
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["execution_mode"], plan["user_tier"]), ("plan_only", "enterprise"))
        self.assertIn("record_prediction", self.tools(result))

    def test_the_tier_is_normalised_before_it_reaches_the_cos_and_the_agent(self):
        for given, expected in ((" Enterprise ", "enterprise"), ("CONSULTATION", "consultation"), ("platinum", "free"), ("", "pro")):
            result = self.post("cao", flags=on("cao"), tier=given, plan=make_plan(agents=("cao",)))
            self.assertEqual(result.orchestrate.call_args.args[1], expected, given)
            self.assertEqual(result.seen["user_tier"], expected, given)

    def test_an_unknown_tier_never_gets_more_than_free_and_so_never_the_prediction_tool(self):
        result = self.post("cao", flags=on("cao"), tier="platinum", plan=make_plan(agents=("cao",)))
        self.assertNotIn("record_prediction", self.tools(result))

    def test_the_tier_reaches_the_agent_even_with_the_cos_off_so_prediction_tracking_does_not_depend_on_it(self):
        for agent in ("cao", "coo"):
            result = self.post(agent, tier="enterprise")
            result.orchestrate.assert_not_called()
            self.assertEqual(result.seen["user_tier"], "enterprise", agent)
            self.assertIn("record_prediction", self.tools(result), agent)
            self.assertIn("PREDICTION TRACKING", self.system(result), agent)

    def test_the_cmo_gets_the_plan_and_the_callers_tier_so_the_memory_gate_judges_the_user_not_the_agent(self):
        # CHANGED (2026-12-18). This test used to pin the opposite: "the CMO gets the plan but no tier". The tier now reaches the CMO for every tier, so the memory controller can judge
        # the END USER's tier (a free user gets no episodic memory once it enforces) instead of the CMO's own minimum. It still adds NO tool: the CMO has no prediction or scenario tool.
        result = self.post("cmo", flags=on("cmo"), tier="enterprise", plan=make_plan(agents=("cmo",)))
        self.assertEqual(result.seen["user_tier"], "enterprise")
        self.assertIn("execution_plan", result.seen)
        self.assertEqual(result.orchestrate.call_args.args[1], "enterprise")  # the CoS still sees the tier
        self.assertNotIn("record_prediction", self.tools(result))
        pro = self.post("cmo", flags=on("cmo"), tier="pro", plan=make_plan(agents=("cmo",)))
        self.assertEqual(self.tools(result), self.tools(pro))  # the tier changed what the memory gate sees, not what the CMO is offered


class SliceOverHttpTests(EndpointCase):
    def test_the_cao_is_asked_its_own_sub_task_not_the_whole_request(self):
        result = self.post("cao", flags=on("cao"), tier="consultation")
        asked = self.asked(result)
        self.assertIn("Assess the biological impact of streptococcosis", asked)  # the CAO's sub-task from SPLIT_PLAN
        self.assertNotIn("marketing strategy", asked)  # ... and not the CMO's part
        self.assertEqual(result.args[0][0], SPLIT_PLAN["sub_tasks"][0]["description"])
        record = result.meta["chief_of_staff"]["plan"]["endpoint_sub_task"]
        self.assertEqual((record["sub_task_id"], record["instruction_replaced"], record["original_query_chars"]), ("st-1", True, len(COMPLEX_QUERY)))
        self.assertEqual((record["max_tool_rounds"], record["max_output_tokens"]), (3, 1500))  # the sub-task's limits are recorded

    def test_the_cmo_gets_its_slice_and_an_agent_with_no_sub_task_gets_the_whole_request(self):
        cmo = self.post("cmo", flags=on("cmo"), tier="consultation")
        self.assertIn("affects our Q3 marketing strategy", self.asked(cmo))
        coo = self.post("coo", flags=on("coo"), tier="consultation")  # SPLIT_PLAN has no COO task
        self.assertEqual(coo.args[0][0], COMPLEX_QUERY)
        self.assertIsNone(coo.meta["chief_of_staff"]["plan"]["endpoint_sub_task"])
        self.assertEqual(coo.meta["chief_of_staff"]["plan"]["execution_mode"], "plan_only")

    def test_the_other_agents_sub_tasks_are_not_run_by_this_endpoint(self):
        result = self.post("cao", flags=on("cao"), tier="consultation")
        self.assertEqual((result.spy.agents.calls, result.spy.contexts, result.spy.executions, result.spy.syntheses), ([], [], [], []))
        self.assertEqual(len(result.client.calls), 1)  # exactly ONE model call by the CAO itself: no double run
        self.assertEqual(result.spy.synth_model.calls, [])

    def test_a_sub_task_that_depends_on_another_agents_output_is_not_used_so_the_user_message_stands(self):
        dependent = {"simple": False, "sub_tasks": [{"key": "bio", "agent": "cao", "description": "Assess the biology of the outbreak."},
                                                    {"key": "mkt", "agent": "cmo", "description": "Plan the customer messaging from the biology findings.", "depends_on": ["bio"]}]}
        result = self.post("cmo", flags=on("cmo"), tier="consultation", spy=Spies(split=dependent))
        self.assertEqual(result.args[0][0], COMPLEX_QUERY)

    def test_the_history_the_agent_sees_is_what_the_cos_planned_from(self):
        history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
        result = self.post("cao", flags=on("cao"), tier="consultation", history=history)
        self.assertEqual(result.orchestrate.call_args.args[2], history)
        self.assertEqual(result.args[0][1], history)


class WhenTheCosFailsTests(EndpointCase):
    def test_any_error_is_logged_and_the_endpoint_answers_as_before(self):
        for agent in ("cao", "coo", "cmo"):
            for error in (RuntimeError("boom"), TimeoutError("slow"), ValueError("bad"), KeyError("x"), OSError("net")):
                with self.assertLogs("app.api.cos_gateway", level="WARNING") as logs:
                    result = self.post(agent, flags=on(agent), tier="consultation", cos_error=error)
                self.assertEqual(result.response.status_code, 200, (agent, error, result.response.text))
                self.assertTrue(any("CoS failed" in line and type(error).__name__ in line for line in logs.output), logs.output)
                self.assertNotIn("execution_plan", result.seen)
                self.assertEqual(result.args[0][0], COMPLEX_QUERY)
                self.assertIsNone(result.meta)
                self.assertIn("CoS failed", result.out)

    def test_the_error_text_is_never_logged_because_it_can_carry_the_request(self):
        with self.assertLogs("app.api.cos_gateway", level="WARNING") as logs:
            result = self.post("cao", flags=on("cao"), cos_error=RuntimeError("SECRET-QUERY-TEXT"))
        self.assertNotIn("SECRET-QUERY-TEXT", " ".join(logs.output) + result.out)

    def test_something_that_is_not_a_plan_is_a_failure(self):
        for bad in ("a string", ["list"], 7):
            with self.assertLogs("app.api.cos_gateway", level="WARNING"):
                result = self.post("cao", flags=on("cao"), plan=bad)
            self.assertEqual(result.response.status_code, 200)
            self.assertNotIn("execution_plan", result.seen)

    def test_a_cos_that_hangs_is_cut_off_at_the_timeout_and_the_agent_answers(self):
        with self.assertLogs("app.api.cos_gateway", level="WARNING") as logs:
            result = self.post("cao", flags=on("cao"), tier="consultation", cos_delay=1.5, extra_env={"COS_TIMEOUT_SECONDS": "0.2"})
        self.assertEqual(result.response.status_code, 200)
        self.assertNotIn("execution_plan", result.seen)
        self.assertTrue(any("TimeoutError" in line for line in logs.output), logs.output)
        self.assertEqual(result.args[0][0], COMPLEX_QUERY)
        self.assertLess(result.elapsed, 4.0)

    def test_the_timeout_comes_from_the_environment_and_a_slow_cos_inside_it_still_gives_a_plan(self):
        result = self.post("cao", flags=on("cao"), tier="consultation", plan=make_plan(agents=("cao",)), cos_delay=0.3, extra_env={"COS_TIMEOUT_SECONDS": "5"})
        self.assertIn("execution_plan", result.seen)

    def test_a_cos_that_raises_never_costs_the_answer_its_audit_row(self):
        result = self.post("coo", flags=on("coo"), cos_error=RuntimeError("x"))
        result.recorded.assert_awaited_once()

    def test_the_gateway_never_raises_even_if_it_is_itself_broken(self):
        with mock.patch.object(gw, "select_slice", side_effect=RuntimeError("bug")), self.assertLogs("app.api.cos_gateway", level="ERROR"):
            result = self.post("cao", flags=on("cao"), tier="consultation")
        self.assertEqual(result.response.status_code, 200)
        self.assertNotIn("execution_plan", result.seen)
        self.assertEqual(result.args[0][0], COMPLEX_QUERY)


class MemoryGateOverHttpTests(EndpointCase):
    """The REAL Chief of Staff (a scripted router) decides, the memory controller's write gate runs inside it, and the agent's tool loop enforces what comes back."""

    FACTUAL = "What is the ideal dissolved oxygen level for tilapia ponds in summer?"

    def factual(self, agent, **kw):
        return self.post(agent, flags=on(agent), tier="enterprise", message=self.FACTUAL, spy=Spies(tier_for_router="factual", split={"simple": True}), **kw)

    def test_a_request_type_that_may_not_write_memory_has_save_memory_neither_offered_nor_accepted(self):
        save = tool_reply(use_tool("save_memory", title="DO rule", insight="Keep dissolved oxygen above 4 mg/L in summer because fish stop feeding below it.", context=""))
        handled = mock.AsyncMock(return_value=("saved", True, "memory:save", 1))
        with mock.patch.object(memory_controller, "handle", handled):
            result = self.factual("cao", replies=[save, text_reply(final_answer())])
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["query_type"], plan["memory_gate"]["decision"]), ("factual", "already_off"))
        self.assertNotIn("save_memory", self.tools(result))  # not offered
        handled.assert_not_called()  # not accepted: the call the model made anyway never reached the memory controller
        refusal = result.client.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(refusal["is_error"])
        self.assertIn("switched off for this request", refusal["content"])
        applied = result.meta["chief_of_staff"]["applied"]
        self.assertIn("save_memory", applied["tools_removed"])
        self.assertEqual(applied["refused_calls"], ["save_memory"])

    def test_a_strategic_request_keeps_save_memory_because_the_gate_allows_it(self):
        result = self.post("cao", flags=on("cao"), tier="consultation")
        plan = result.seen["execution_plan"]
        self.assertEqual((plan["query_type"], plan["memory_gate"]["decision"]), ("strategic", "allowed"))
        self.assertIn("save_memory", self.tools(result))
        self.assertNotIn("save_memory", result.meta["chief_of_staff"]["applied"]["tools_removed"])

    def test_the_gate_is_logged_with_the_controllers_own_line(self):
        with self.assertLogs("app.orchestration.memory_controller", level="INFO") as logs:
            self.factual("coo")
        self.assertIn("Memory write gated by controller for query type: factual", "\n".join(logs.output))

    def test_with_the_cos_off_the_same_request_can_still_save_memory_as_before(self):
        result = self.post("cao", tier="enterprise", message=self.FACTUAL)
        self.assertIn("save_memory", self.tools(result))

    def test_the_gate_applies_to_all_three_endpoints(self):
        for agent in ("cao", "coo", "cmo"):
            result = self.factual(agent)
            self.assertNotIn("save_memory", self.tools(result), agent)
            self.assertIn("search_memory", self.tools(result), agent)  # reading is still allowed: only the write is gated


class AuditTrailTests(EndpointCase):
    def test_the_plan_and_what_the_agent_did_are_in_the_audit_record_for_every_endpoint(self):
        for agent in ("cao", "coo", "cmo"):
            result = self.post(agent, flags=on(agent), tier="consultation")
            self.assertEqual(set(result.meta), {"chief_of_staff"}, agent)
            record = result.meta["chief_of_staff"]
            self.assertEqual((record["enforced"], record["role"]), (True, agent))
            self.assertEqual((record["plan"]["status"], record["plan"]["user_tier"], record["plan"]["execution_mode"]), ("ready", "consultation", "plan_only"))
            self.assertEqual(record["plan"]["decomposition"]["sub_task_count"], 2)
            self.assertEqual(record["plan"]["memory_gate"]["decision"], "allowed")
            self.assertEqual(record["applied"]["tools_offered"], self.tools(result), agent)  # what the audit says was offered is what the model was really offered
            self.assertEqual(record["applied"]["not_enforced"], ["max_tool_rounds", "max_output_tokens", "model_override"])  # honest about what is only recorded

    def test_the_record_is_plain_bounded_json_with_no_query_or_answer_text(self):
        result = self.post("cao", flags=on("cao"), tier="consultation", message=COMPLEX_QUERY + " SECRET-MARKER")
        text = json.dumps(result.meta, allow_nan=False)
        self.assertEqual(json.loads(text), result.meta)
        self.assertNotIn("SECRET-MARKER", text)
        self.assertNotIn("Bottom line", text)  # nothing the model answered
        self.assertLess(len(text), 8000)

    def test_a_malformed_plan_never_costs_the_answer_its_audit_row(self):
        for bad in ({"status": "ready", "constraints": None, "notes": 5, "selected_agents": 9}, {"status": "ready", "memory_gate": "x", "decomposition": 3}):
            result = self.post("cao", flags=on("cao"), plan=bad)
            self.assertEqual(result.response.status_code, 200, bad)
            result.recorded.assert_awaited_once()
            self.assertIsNotNone(result.meta, bad)

    def test_the_audit_row_is_still_written_exactly_once_per_answer(self):
        for agent in ("cao", "coo", "cmo"):
            self.assertEqual(self.post(agent, flags=on(agent), tier="enterprise").recorded.await_count, 1, agent)


class NoOtherAgentIsWiredTests(unittest.TestCase):
    def test_only_the_gateway_the_cto_pilot_and_the_boardroom_import_the_chief_of_staff(self):
        import re
        pattern = re.compile(r"(?m)^\s*from\s+app\.orchestration\.chief_of_staff\s+import")
        found = sorted(str(p.relative_to(BACKEND_DIR)) for p in (BACKEND_DIR / "app").rglob("*.py") if pattern.search(p.read_text(encoding="utf-8", errors="ignore")))
        # app/api/boardroom.py is the Tier 4 Boardroom Execution Path (POST /api/boardroom): it runs orchestrate_request(execute=True) for the consultation tier. The one deliberate addition.
        self.assertEqual(found, sorted([os.path.join("app", "api", "cto.py"), os.path.join("app", "api", "cos_gateway.py"), os.path.join("app", "api", "boardroom.py")]))

    def test_no_agent_file_names_the_chief_of_staff_module_or_reads_its_flags(self):
        for module in (cao_agent, coo_agent, cmo_agent):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("chief_of_staff", source.replace("Chief of Staff", ""), module.__name__)
            self.assertNotIn("ENABLE_CHIEF_OF_STAFF", source, module.__name__)

    def test_the_plan_never_reaches_the_prompt_and_the_prompts_still_start_with_the_constitution(self):
        # ("execution_plan" already appears in the CMO's and CTO's prompts as the name of a different thing, the pull-request plan, so the word itself proves nothing.)
        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertTrue(module.BASE_SYSTEM_PROMPT.startswith("EXECUTIVE CONSTITUTION"))
        plan = make_plan(agents=("cao",), disabled=["save_memory"])
        plan["notes"] = ["PLAN-SENTINEL-TEXT"]
        result = EndpointCase().post("cao", flags=on("cao"), plan=plan)
        self.assertNotIn("PLAN-SENTINEL-TEXT", EndpointCase().system(result))  # nothing from the plan is written into what the model is told


if __name__ == "__main__":
    unittest.main()
