"""
Two blocking fixes before the memory controller's prerequisites merge.

    cd backend; python -m unittest tests.test_memory_endpoint_tiers

1B. api/cto.py::_with_distilled_rules is now ASYNC. The lookup (which can read Postgres through the orchestration layer's PgParamStore) runs in a worker thread and is given
    RULES_TIMEOUT_SECONDS (2 s): a slow or unreachable database costs the CTO's answer at most that, never the event loop and never the 10 s connect timeout. On a timeout or ANY
    error the plan comes back UNCHANGED and ONE warning names the exception's TYPE (never its text, which can carry a connection string or the question).
    Timing is measured INSIDE the event loop: a worker thread cannot be cancelled, so asyncio's own shutdown (and the TestClient's) waits for a still-sleeping thread after the
    request has already been answered. That wait is real, and it is exactly the LIMIT the function's docstring states.

1C. /api/cmo and /api/cso now hand the caller's tier to their agent for EVERY tier (before, only for "internal"), so the memory controller judges the END USER's tier (a free user
    gets no episodic memory once it enforces) instead of the agent's own minimum. /api/cto has no tier input at all (it is internal-only and passes the constant "internal"), so
    it needed no change: a test pins that, and that a tier in the body is dropped. A direct agent call with no tier still falls back to the agent's own minimum.

What these tests cannot show: how a real Postgres outage behaves (the store is stubbed here), or how many real requests carry a tier.
"""

import asyncio
import logging
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import cmo_agent, cso_agent  # noqa: E402
from app.api import cmo as cmo_api  # noqa: E402
from app.api import cso as cso_api  # noqa: E402
from app.api import cto as cto_api  # noqa: E402
from app.api import security  # noqa: E402
from app.governance import rate_limit, strategy_store  # noqa: E402
from app.main import app  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests import test_api_wiring as wiring  # noqa: E402
from tests import test_cto_cos_integration as ctoi  # noqa: E402

RULE = {"id": "rule-1", "rule": "Retry the fetch queue three times with backoff", "episodes": 3, "role": "CTO"}


def ready_plan(**over):
    plan = ctoi.make_plan()  # status ready, user_tier internal, no memory_gate
    plan.update(over)
    return plan


async def timed(plan, query="retry policy for the fetch queue"):
    started = time.perf_counter()
    result = await cto_api._with_distilled_rules(plan, query)
    return result, time.perf_counter() - started


# ================================================================================================ 1B. THE EVENT LOOP IS NEVER BLOCKED
class DirectTimeoutTests(unittest.TestCase):
    def test_the_function_is_async_and_the_timeout_is_two_seconds(self):
        import inspect

        self.assertTrue(inspect.iscoroutinefunction(cto_api._with_distilled_rules))
        self.assertEqual(cto_api.RULES_TIMEOUT_SECONDS, 2.0)

    def test_a_lookup_that_sleeps_three_seconds_is_cut_off_at_two_and_the_plan_is_unchanged(self):
        def slow(query):
            time.sleep(3.0)
            return [RULE]

        plan = ready_plan()
        with mock.patch.object(cto_api, "_fetch_distilled_rules", slow), self.assertLogs("app.api.cto", level="WARNING") as logs:
            result, elapsed = asyncio.run(timed(plan))
        self.assertIs(result, plan)  # the SAME object: nothing was added
        self.assertGreaterEqual(elapsed, 1.9)
        self.assertLess(elapsed, 2.5)  # not 3, and nowhere near the 10 s connect timeout
        self.assertEqual(len([line for line in logs.output if "distilled rules could not be fetched" in line]), 1)
        self.assertIn("TimeoutError", " ".join(logs.output))

    def test_any_error_leaves_the_plan_unchanged_and_logs_only_the_exception_type(self):
        plan = ready_plan()
        boom = RuntimeError("SECRET postgres://admin:secretpw@db.example.com/app the question was: retry policy")
        with mock.patch.object(cto_api, "_fetch_distilled_rules", side_effect=boom), self.assertLogs("app.api.cto", level="WARNING") as logs:
            result, _ = asyncio.run(timed(plan))
        self.assertIs(result, plan)
        text = " ".join(logs.output)
        self.assertIn("RuntimeError", text)
        for leak in ("SECRET", "secretpw", "postgres://", "retry policy"):
            self.assertNotIn(leak, text)

    def test_the_lookup_runs_off_the_event_loop_thread(self):
        seen = {}

        def fetch(query):
            seen["worker"] = threading.get_ident()
            return [RULE]

        async def go():
            seen["loop"] = threading.get_ident()
            return await cto_api._with_distilled_rules(ready_plan(), "q")

        with mock.patch.object(cto_api, "_fetch_distilled_rules", fetch):
            result = asyncio.run(go())
        self.assertNotEqual(seen["worker"], seen["loop"])
        self.assertEqual(result["distilled_rules"], [RULE])

    def test_the_event_loop_keeps_running_while_the_lookup_is_slow(self):
        def slow(query):
            time.sleep(0.6)
            return [RULE]

        async def go():
            ticks = []

            async def ticker():
                while True:
                    ticks.append(time.perf_counter())
                    await asyncio.sleep(0.05)

            task = asyncio.create_task(ticker())
            result = await cto_api._with_distilled_rules(ready_plan(), "q")
            task.cancel()
            return result, ticks

        with mock.patch.object(cto_api, "_fetch_distilled_rules", slow):
            result, ticks = asyncio.run(go())
        self.assertEqual(result["distilled_rules"], [RULE])
        self.assertGreaterEqual(len(ticks), 8)  # a blocked loop would have ticked once and then stood still for 0.6 s
        self.assertLess(max(b - a for a, b in zip(ticks, ticks[1:])), 0.3)

    def test_no_rules_gives_back_the_same_plan_and_rules_are_added_to_a_copy_when_there_are_some(self):
        plan = ready_plan()
        with mock.patch.object(cto_api, "_fetch_distilled_rules", return_value=[]):
            self.assertIs(asyncio.run(timed(plan))[0], plan)
        with mock.patch.object(cto_api, "_fetch_distilled_rules", return_value=[RULE]):
            added = asyncio.run(timed(plan))[0]
        self.assertEqual((added["distilled_rules"], "distilled_rules" in plan), ([RULE], False))  # a new dict: the original is not edited

    def test_a_plan_that_is_not_internal_or_not_ready_or_already_has_rules_never_looks_anything_up(self):
        for plan in (ready_plan(status="refused"), ready_plan(user_tier="enterprise"), ready_plan(distilled_rules=[RULE])):
            with mock.patch.object(cto_api, "_fetch_distilled_rules", side_effect=AssertionError("looked up")):
                self.assertIs(asyncio.run(timed(plan))[0], plan)

    def test_the_plans_own_rules_are_used_as_they_are_without_a_lookup(self):
        plan = ready_plan(memory_gate={"decision": "allowed", "rules": [RULE]})
        with mock.patch.object(cto_api, "_fetch_distilled_rules", side_effect=AssertionError("looked up")):
            self.assertEqual(asyncio.run(timed(plan))[0]["distilled_rules"], [RULE])

    def test_a_cancelled_request_is_still_cancelled_not_swallowed(self):
        def slow(query):
            time.sleep(0.5)
            return [RULE]

        async def go():
            task = asyncio.create_task(cto_api._with_distilled_rules(ready_plan(), "q"))
            await asyncio.sleep(0.1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with mock.patch.object(cto_api, "_fetch_distilled_rules", slow):
            asyncio.run(go())


class CtoEndpointTimeoutTests(ctoi.EndpointCase):
    """The real POST /api/cto (scripted model, fake Chief of Staff) with the controller's ``rules_for`` replaced by one that sleeps 3 s."""

    def post_with_slow_rules(self, sleep_for, rules=None, error=None):
        controller = mc_controller_stub(sleep_for, rules, error)
        marks, lines = {}, []
        real_cto = ctoi.cto_agent.get_cto_result  # EndpointCase.post wraps THIS (cto_agent's) function, so the watcher goes here, not on the API module

        async def watch(*args, **kwargs):  # the moment the CTO's own work starts = the moment the rules lookup was over
            marks["agent_started"] = time.perf_counter()
            marks["plan_seen"] = kwargs.get("execution_plan")
            return await real_cto(*args, **kwargs)

        class Capture(logging.Handler):  # not assertLogs: that FAILS when nothing is logged, which is the right outcome for a fast lookup
            def emit(self, record):
                lines.append(f"{record.levelname}:{record.name}:{record.getMessage()}")

        handler, logger = Capture(level=logging.WARNING), logging.getLogger("app.api.cto")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        from app.orchestration import memory_controller as mc

        with mock.patch.object(mc, "get_controller", return_value=controller), mock.patch.object(ctoi.cto_agent, "get_cto_result", watch):
            started = time.perf_counter()
            response, client, seen, orchestrate, meta, out = self.post([ctoi.text_reply(ctoi.plain_answer())], flag="on", plan=ctoi.make_plan(query_type="strategic"))
        return SimpleNamespace(response=response, seen=seen, marks=marks, started=started, logs=lines, out=out)

    def test_a_three_second_lookup_costs_the_request_about_two_seconds_not_three_and_the_plan_is_unchanged(self):
        result = self.post_with_slow_rules(3.0)
        waited = result.marks["agent_started"] - result.started
        self.assertEqual(result.response.status_code, 200, result.response.text)
        self.assertLess(waited, 2.5)  # the request reached the CTO within the bound (measured inside the loop, up to the agent call)
        self.assertGreaterEqual(waited, 1.9)  # ... and it did wait the 2 s it was given
        self.assertNotIn("distilled_rules", result.marks["plan_seen"])  # the CTO got the plan UNCHANGED: no rules, nothing else touched
        self.assertEqual(result.marks["plan_seen"]["constraints"]["max_tool_rounds"], 3)

    def test_the_timeout_is_logged_once_with_its_type_only(self):
        result = self.post_with_slow_rules(3.0)
        lines = [line for line in result.logs if "distilled rules could not be fetched" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("TimeoutError", lines[0])
        self.assertTrue(lines[0].startswith("WARNING:app.api.cto"))

    def test_a_fast_lookup_adds_the_rules_to_the_plan_the_cto_receives(self):
        result = self.post_with_slow_rules(0.0, rules=[RULE])
        self.assertEqual(result.response.status_code, 200)
        self.assertEqual(result.marks["plan_seen"]["distilled_rules"], [RULE])

    def test_an_erroring_lookup_never_fails_the_request(self):
        result = self.post_with_slow_rules(0.0, error=RuntimeError("SECRET postgres://admin:secretpw@h/d"))
        self.assertEqual(result.response.status_code, 200)
        self.assertNotIn("distilled_rules", result.marks["plan_seen"])
        text = " ".join(result.logs) + result.out
        self.assertIn("RuntimeError", text)
        for leak in ("secretpw", "postgres://", "SECRET"):
            self.assertNotIn(leak, text)


def mc_controller_stub(sleep_for, rules, error):
    """A stand-in for orchestration.memory_controller.MemoryController: only ``rules_for``, which sleeps, then answers (or raises)."""

    class Stub:
        def rules_for(self, tier, owner=None, query_words=None, limit=3):
            time.sleep(sleep_for)
            if error is not None:
                raise error
            return list(rules or [])

    return Stub()


# ================================================================================================ 1C. THE ENDPOINTS HAND THE CALLERS TIER TO THEIR AGENT
CMO_KEY = "test-cmo-tier-key"
CSO_KEY = "a" * 64  # /api/cso is STRICT: exactly 64 hex characters
CTO_KEY = "test-cto-tier-key"


class EndpointTierBase(unittest.TestCase):
    """The agent function each endpoint calls is replaced by a recorder, so the test sees EXACTLY what the endpoint handed it. No model, no database, no network."""

    def setUp(self):
        self.calls = {"cmo": [], "cso": [], "cto": []}

        def recorder(name, result):
            async def fake(*args, **kwargs):
                self.calls[name].append(kwargs)
                return result

            return fake

        cmo_result = cmo_agent.CMOResult(reply="ok", reasoning_chain=[], scenarios=None, pre_consultation_requests={}, authorization_request=None, constitutional_score=90, needs_review=False, audit_id=1, sources=[], chat_reply=None, model="m")
        cso_result = cso_agent.CSOResult(reply="ok", constitutional_score=90, needs_review=False, audit_id=1, model="m")
        cto_result = ctoi.cto_agent.CTOResult(reply="ok", reasoning_chain=[], scenarios=None, pre_consultation_requests={}, authorization_request=None, constitutional_score=90, needs_review=False, audit_id=1, sources=[], chat_reply=None, model="m")
        rate_limit.cso_limiter.reset()
        self.addCleanup(rate_limit.cso_limiter.reset)
        env = {k: v for k, v in os.environ.items() if k not in wiring.FLAGS}
        env.update({"INTERNAL_CMO_KEY": CMO_KEY, "INTERNAL_CSO_KEY": CSO_KEY, "INTERNAL_CTO_KEY": CTO_KEY})
        for patcher in (mock.patch.dict(os.environ, env, clear=True), mock.patch("builtins.print"),
                        mock.patch.object(cmo_api, "get_cmo_result", recorder("cmo", cmo_result)), mock.patch.object(cso_api, "get_cso_result", recorder("cso", cso_result)),
                        mock.patch.object(cto_api, "get_cto_result", recorder("cto", cto_result)),
                        mock.patch.object(cmo_api, "require_agent_active", mock.AsyncMock()), mock.patch.object(cso_api, "require_agent_active", mock.AsyncMock()),
                        mock.patch.object(cto_api, "require_agent_active", mock.AsyncMock()),
                        mock.patch.object(cmo_api.audit, "current_epoch", mock.AsyncMock(return_value=0)), mock.patch.object(cto_api.audit, "current_epoch", mock.AsyncMock(return_value=0))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def cmo(self, tier="__none__"):
        body = {"message": "Plan a campaign for the new feed", **({} if tier == "__none__" else {"user_tier": tier})}
        response = self.client.post("/api/cmo", json=body, headers={security.CMO_KEY_HEADER: CMO_KEY})
        self.assertEqual(response.status_code, 200, response.text)
        return self.calls["cmo"][-1]

    def cso(self, tier):
        response = self.client.post("/api/cso", json={"query": "What is TiLV?", "user_tier": tier}, headers={security.CSO_KEY_HEADER: CSO_KEY})
        return response, (self.calls["cso"][-1] if self.calls["cso"] else None)

    def cto(self, **body):
        response = self.client.post("/api/cto", json={"message": "Design a retry policy", **body}, headers={security.CTO_KEY_HEADER: CTO_KEY})
        self.assertEqual(response.status_code, 200, response.text)
        return self.calls["cto"][-1]


class CmoHandsOverTheTierTests(EndpointTierBase):
    def test_every_tier_the_caller_names_reaches_the_agent_normalised(self):
        for given, expected in (("free", "free"), ("pro", "pro"), ("enterprise", "enterprise"), ("consultation", "consultation"), ("internal", "internal"),
                                (" Enterprise ", "enterprise"), ("CONSULTATION", "consultation")):
            self.assertEqual(self.cmo(given)["user_tier"], expected, given)

    def test_a_missing_tier_is_pro_and_an_unknown_one_is_free_exactly_like_the_cao_and_coo(self):
        self.assertEqual(self.cmo()["user_tier"], "pro")
        self.assertEqual(self.cmo("")["user_tier"], "pro")
        self.assertEqual(self.cmo("platinum")["user_tier"], "free")  # never higher than free

    def test_the_plan_is_still_handed_over_exactly_as_before(self):
        plan = SimpleNamespace(message="m", tier="enterprise", plan_kwargs={"execution_plan": {"p": 1}})
        with mock.patch.object(cmo_api.cos_gateway, "prepare", mock.AsyncMock(return_value=plan)):
            kwargs = self.cmo("enterprise")
        self.assertEqual((kwargs["user_tier"], kwargs["execution_plan"]), ("enterprise", {"p": 1}))


class CsoHandsOverTheTierTests(EndpointTierBase):
    def test_every_tier_the_cso_accepts_reaches_the_agent_normalised(self):
        for given, expected in (("enterprise", "enterprise"), ("consultation", "consultation"), ("internal", "internal"), (" ENTERPRISE ", "enterprise")):
            response, kwargs = self.cso(given)
            self.assertEqual(response.status_code, 200, (given, response.text))
            self.assertEqual(kwargs["user_tier"], expected, given)

    def test_a_tier_below_the_csos_minimum_is_refused_at_the_door_and_never_reaches_the_agent(self):
        for given in ("free", "pro", "platinum", "admin"):
            response, kwargs = self.cso(given)
            self.assertEqual(response.status_code, 403, given)
            self.assertIsNone(kwargs, given)
        self.assertEqual(self.calls["cso"], [])


class CtoNeedsNoChangeTests(EndpointTierBase):
    """/api/cto is internal-only and has no tier input: it passes the constant "internal", and a tier in the body is dropped, so a caller cannot choose one."""

    def test_the_cto_always_gets_the_internal_tier(self):
        self.assertEqual(self.cto()["user_tier"], "internal")

    def test_a_tier_in_the_body_is_ignored(self):
        for sent in ("free", "pro", "platinum", "enterprise"):
            self.assertEqual(self.cto(user_tier=sent)["user_tier"], "internal", sent)

    def test_the_request_model_has_no_tier_field(self):
        self.assertNotIn("user_tier", cto_api.CTORequest.model_fields)


# ================================================================================================ 1C. WHAT THE MEMORY GATE DOES WITH THAT TIER (the real agents, a scripted model)
from tests.test_cao_reasoning import fake_client as plain_client  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient as CtoScripted  # noqa: E402
from app.agents import llm_cache, memory_tools  # noqa: E402

MARK = "LEARNED-MEMORY-MARK"
QUESTION = "ammonia is rising in the nursery tanks again"


def search_call(name="search_memory"):
    block = SimpleNamespace(type="tool_use", id="tu_mem", name=name, input={"query": QUESTION})
    return SimpleNamespace(content=[block], stop_reason="tool_use")


class AgentGateBase(unittest.TestCase):
    """MEMORY_CONTROLLER_MODE=enforce, the learning loop's read stubbed to append a MARK (so a test sees whether it ran), and memory_tools.handle stubbed (so a test sees whether a memory TOOL ran)."""

    def setUp(self):
        self.loop = mock.AsyncMock(side_effect=lambda system, role, query: (f"{system}\n{MARK}", 1))
        self.tool = mock.AsyncMock(return_value=("a note", True, "memory:search", 1))
        env = {k: v for k, v in os.environ.items() if k not in ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
        env.update({ctl.MODE_ENV: "enforce", "ENABLE_STRATEGIC_LAYER": "off", "ENABLE_CONSCIOUS_LAYER": "off"})
        for patcher in (mock.patch.dict(os.environ, env, clear=True), mock.patch("builtins.print"), mock.patch.object(strategy_store, "with_memory", self.loop),
                        mock.patch.object(memory_tools, "handle", self.tool), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None))):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def system_of(calls, index=0):
        return llm_cache.text_of(calls[index]["system"])


class CmoGateTests(AgentGateBase):
    def ask(self, tier="__none__", replies=None):
        calls, kwargs = [], ({} if tier == "__none__" else {"user_tier": tier})
        client = plain_client("A plain answer. Recommendation for human review: your call.", calls)
        with mock.patch.object(cmo_agent, "_client", client):
            asyncio.run(cmo_agent.get_cmo_result(QUESTION, use_rag=False, audit=False, images=False, **kwargs))
        return calls

    def test_a_free_user_gets_no_learned_memory_from_the_cmo(self):
        calls = self.ask("free")
        self.loop.assert_not_awaited()
        self.assertNotIn(MARK, self.system_of(calls))

    def test_an_enterprise_user_gets_it(self):
        calls = self.ask("enterprise")
        self.loop.assert_awaited_once()
        self.assertIn(MARK, self.system_of(calls))

    def test_a_pro_and_a_consultation_and_an_internal_user_get_it_too(self):
        for tier in ("pro", "consultation", "internal"):
            self.loop.reset_mock()
            self.assertIn(MARK, self.system_of(self.ask(tier)), tier)

    def test_an_unknown_tier_is_free_and_gets_none(self):
        self.assertNotIn(MARK, self.system_of(self.ask("platinum")))

    def test_with_no_tier_at_all_the_agents_own_minimum_decides_as_before(self):
        self.assertEqual(cmo_agent.registry.spec("cmo").min_tier, "consultation") if hasattr(cmo_agent, "registry") else None
        self.assertIn(MARK, self.system_of(self.ask()))  # the CMO's minimum (consultation) clears the episodic need (pro): served, exactly as before this change
        self.loop.assert_awaited_once()

    def test_in_shadow_mode_a_free_user_still_gets_it_and_the_would_block_is_only_logged(self):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "shadow"}):
            calls = self.ask("free")
        self.loop.assert_awaited_once()
        self.assertIn(MARK, self.system_of(calls))


class CsoGateTests(AgentGateBase):
    """The CSO reads memory through its own block (cso_agent._memory_block): the read gate, then memory_tools.search with the controller's hooks. The search is stubbed to see whether it ran."""

    def setUp(self):
        super().setUp()
        self.search = mock.AsyncMock(return_value=SimpleNamespace(ok=True, hits=[], message="", step="", reason=""))
        patcher = mock.patch.object(memory_tools, "search", self.search)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, tier="__none__"):
        calls, kwargs = [], ({} if tier == "__none__" else {"user_tier": tier})
        with mock.patch.object(cso_agent, "_client", plain_client("A plain answer. Recommendation for human review: your call.", calls)):
            asyncio.run(cso_agent.get_cso_result(QUESTION, use_rag=False, audit=False, memory=True, **kwargs))
        return calls

    def test_a_free_user_never_reaches_the_cso_memory_search(self):
        self.ask("free")
        self.search.assert_not_awaited()

    def test_an_unknown_tier_is_free_and_never_reaches_it(self):
        self.ask("platinum")
        self.search.assert_not_awaited()

    def test_enterprise_consultation_and_internal_users_reach_it(self):
        for tier in ("enterprise", "consultation", "internal"):
            self.search.reset_mock()
            self.ask(tier)
            self.search.assert_awaited_once()

    def test_with_no_tier_the_csos_own_minimum_decides_as_before(self):
        self.ask()
        self.search.assert_awaited_once()  # the CSO's minimum (enterprise) clears the episodic need (pro): exactly what it did before this change


class CtoGateTests(AgentGateBase):
    """The CTO has TWO memory paths: the learning-loop read (with_memory) and the two memory tools in its own tool loop. Its tool loop has no ExecOutcome, so the tier reaches the tool gate through the request's context."""

    def ask(self, tier="__none__", replies=None):
        client = CtoScripted(replies or [ctoi.text_reply(ctoi.plain_answer())])
        kwargs = {} if tier == "__none__" else {"user_tier": tier}
        with mock.patch.object(ctoi.cto_agent, "_client", client):
            asyncio.run(ctoi.cto_agent.get_cto_result(QUESTION, use_rag=False, audit=False, **kwargs))
        return client

    def test_a_free_user_gets_no_learned_memory_from_the_cto(self):
        client = self.ask("free")
        self.loop.assert_not_awaited()
        self.assertNotIn(MARK, llm_cache.text_of(client.calls[0]["system"]))

    def test_an_enterprise_user_gets_it(self):
        client = self.ask("enterprise")
        self.loop.assert_awaited_once()
        self.assertIn(MARK, llm_cache.text_of(client.calls[0]["system"]))

    def test_with_no_tier_the_ctos_own_minimum_decides_as_before(self):
        client = self.ask()
        self.loop.assert_awaited_once()  # the CTO's minimum is "internal": it clears every need, exactly as before
        self.assertIn(MARK, llm_cache.text_of(client.calls[0]["system"]))

    def test_a_free_users_memory_tool_call_is_refused_by_the_gate_and_never_reaches_the_tool(self):
        client = self.ask("free", [search_call(), ctoi.text_reply(ctoi.plain_answer())])
        self.tool.assert_not_awaited()
        shown = client.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(shown["is_error"])
        self.assertIn("tier", shown["content"])

    def test_an_enterprise_users_memory_tool_call_reaches_the_tool(self):
        client = self.ask("enterprise", [search_call(), ctoi.text_reply(ctoi.plain_answer())])
        self.tool.assert_awaited_once()
        self.assertFalse(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_with_no_tier_a_memory_tool_call_reaches_the_tool_as_before(self):
        self.ask("__none__", [search_call(), ctoi.text_reply(ctoi.plain_answer())])
        self.tool.assert_awaited_once()


class TheGateComparesTheUsersTierWithEveryKindOfMemoryTests(unittest.TestCase):
    """The pure gate. Only EPISODIC memory is wired to a call site today (POLICY["tiers"] says so); epistemic and predictive are in the table for when they are, and this pins what the table
    means for each user tier, for each agent."""

    KINDS = ("episodic", "epistemic", "predictive")

    def allowed(self, role, kind, tier):
        return ctl.decide_read(role, QUESTION, kind, user_tier=tier).action == "allow"

    def test_an_enterprise_user_clears_episodic_epistemic_and_predictive_through_every_executive(self):
        for role in ("cao", "coo", "cmo", "cso", "cto"):
            for kind in self.KINDS:
                self.assertTrue(self.allowed(role, kind, "enterprise"), (role, kind))

    def test_a_pro_user_clears_only_episodic(self):
        for role in ("cao", "coo", "cmo"):
            self.assertEqual([self.allowed(role, kind, "pro") for kind in self.KINDS], [True, False, False], role)

    def test_a_free_user_clears_none_of_them_whatever_the_agent(self):
        for role in ("cao", "coo", "cmo", "cso", "cto"):
            for kind in self.KINDS:
                self.assertFalse(self.allowed(role, kind, "free"), (role, kind))

    def test_with_no_tier_each_agents_own_minimum_decides_exactly_as_before(self):
        # The COO is a "pro" agent: episodic yes, the enterprise kinds no. Every other executive's minimum is enterprise or higher: all three yes.
        self.assertEqual([self.allowed("coo", kind, None) for kind in self.KINDS], [True, False, False])
        for role in ("cao", "cmo", "cso", "cto"):
            self.assertEqual([self.allowed(role, kind, None) for kind in self.KINDS], [True, True, True], role)

    def test_the_policy_table_is_what_these_expectations_assume(self):
        self.assertEqual(ctl.POLICY["tiers"], {"semantic": "free", "episodic": "pro", "epistemic": "enterprise", "predictive": "enterprise"})


if __name__ == "__main__":
    unittest.main()
