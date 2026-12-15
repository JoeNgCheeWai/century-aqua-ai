"""
THE CHIEF OF STAFF PILOT ON THE CTO (api/cto.py + agents/cto_agent.py): the CoS's constraints are enforced on the live CTO path, behind a feature flag, and the CoS can never break the CTO.

No real model, database or network: the CTO's model is a SCRIPTED client, the CoS's Haiku router is a fake, and the audit write is a recorder.

What is proven:
  * a plan's max_tool_rounds replaces the CTO's own cap (3 stops a NON-routine task at 3, not 6) but can never lift it above the ceiling of 6;
  * disabled_tools are removed from the tool list BEFORE the first model call, and a model that calls one anyway is refused in code (nothing reaches the memory controller);
  * allowed_tools is an INTERSECTION with the CTO's own tools; a cap of 0 offers no tool at all;
  * model_override and max_output_tokens are LOGGED ONLY: the model and CTO_MAX_TOKENS are unchanged;
  * with no plan (or one that is not "ready", or garbage) the CTO behaves exactly as before: same tools, same caps, same telemetry keys;
  * the endpoint: ENABLE_CHIEF_OF_STAFF off (the default) never calls the CoS; on, the plan reaches the CTO and is written to the audit record next to what the CTO did;
    a CoS that raises or times out is logged as a warning and the CTO still answers 200 with its normal logic.

    python -m unittest tests.test_cto_cos_integration   (from backend/)
"""

import asyncio
import contextlib
import inspect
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
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, cto_agent, memory_tools  # noqa: E402
from app.api import cto as cto_api  # noqa: E402
from app.memory import controller as memory_controller  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from tests.test_chief_of_staff import FakeRouter  # noqa: E402
from tests.test_cto_constraints import COMMENT_TASK, save_memory_reply  # noqa: E402
from tests.test_cto_plan_tool import plain_answer  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, text_reply, tool_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX")
CTO_KEY = "test-internal-cto-key"
COMPLEX_TASK = "Design a retry policy for the fetch queue"  # NOT a routine edit by the CTO's own check
ALL_TOOLS = ["github_read_file", "diagnose_boardroom_session", "submit_plan_for_approval", "get_rejection_feedback", "research_tech_literature", "emergency_fetch", "propose_hotfix", "run_sandbox_tests", "create_emergency_pr", "rollback_hotfix", "save_memory", "search_memory"]
ENDPOINT_TOOLS = [*ALL_TOOLS, "query_internal_rag"]  # POST /api/cto passes the INTERNAL tier (Tier 4), which adds the Century Internal RAG query tool after the CTO's own tools
SEVEN_KEYS = {"tool_rounds", "max_tool_rounds", "hit_round_cap", "duration_seconds", "stop_reason", "format_findings", "is_routine_task"}


def run(coro):
    return asyncio.run(coro)


def make_plan(rounds=3, allowed=None, disabled=(), status="ready", model="haiku", tokens=800, query_type="routine_code"):
    """A plan in the real shape (chief_of_staff.orchestrate_request), with the constraints a test wants."""
    return {"status": status, "query_type": query_type, "classification_source": "llm", "user_tier": "internal", "selected_agents": ["cto"],
            "constraints": {"max_tool_rounds": rounds, "max_output_tokens": tokens, "allowed_tools": allowed if allowed is not None else [t for t in ALL_TOOLS if t not in disabled],
                            "disabled_tools": list(disabled), "model_override": model, "tools_by_agent": {}},
            "estimated_cost_weight": 8, "high_risk": False, "router": {"model": "haiku", "llm_calls": 1}, "notes": []}


def endless(n=10):
    return [tool_reply("README.md") for _ in range(n)] + [text_reply(plain_answer())]


class CtoPilotCase(GuardedTestCase):
    """A scripted CTO model, the fake repository, spies on every memory entry point, and a recorder standing in for audit.record_response."""

    def setUp(self):
        super().setUp()
        self.handle = mock.AsyncMock(return_value=("memory", True, "memory:search", 0))
        spies = (mock.patch.object(memory_controller, "handle", self.handle), mock.patch.object(memory_tools, "handle", mock.AsyncMock()),
                 mock.patch.object(memory_tools, "save", mock.AsyncMock()), mock.patch.object(memory_tools, "search", mock.AsyncMock()))
        for spy in spies:
            spy.start()
            self.addCleanup(spy.stop)

    def ask(self, query, replies, plan=None, *, reader=True):
        """-> (result, the scripted client, what was printed, the recorded execution_meta or None)."""
        client, out = ScriptedClient(replies), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in NO_DB}
        recorded = mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[])))
        kwargs = {} if plan is None else {"execution_plan": plan}
        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(cto_agent, "CTO_MODEL", "claude-sonnet-5-5"), mock.patch.object(cto_agent.audit_module, "record_response", recorded):
            result = run(cto_agent.get_cto_result(query, use_rag=False, audit=True, reader=reader, **kwargs))
        return result, client, out.getvalue(), recorded.await_args.kwargs.get("execution_meta")

    def offered(self, client, call=0):
        return [t["name"] for t in client.calls[call].get("tools", [])]


class TheRoundCapIsEnforcedTests(CtoPilotCase):
    def test_a_plan_with_three_rounds_stops_a_non_routine_task_at_three(self):
        self.assertFalse(cto_agent.is_routine_edit_task(COMPLEX_TASK))  # on its own it would get the full 6
        _, client, out, _ = self.ask(COMPLEX_TASK, endless(), make_plan(rounds=3))
        self.assertEqual(len(client.calls), 3 + 2)  # the first call, 3 tool rounds, then the final call with tools off
        self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
        self.assertIn("call=tool-round-3", out)
        self.assertNotIn("call=tool-round-4", out)

    def test_without_a_plan_the_same_task_still_gets_the_full_six(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, endless())
        self.assertEqual(len(client.calls), 6 + 2)

    def test_the_plan_replaces_the_routine_cap_too_up_or_down(self):
        self.assertTrue(cto_agent.is_routine_edit_task(COMMENT_TASK))
        _, client, _, _ = self.ask(COMMENT_TASK, endless(), make_plan(rounds=1))
        self.assertEqual(len(client.calls), 1 + 2)
        _, client, _, _ = self.ask(COMMENT_TASK, endless(), make_plan(rounds=5))
        self.assertEqual(len(client.calls), 5 + 2)  # the plan, not tool_round_limit(is_routine_edit_task(...)), decides

    def test_a_plan_can_tighten_the_loop_but_never_lift_the_ceiling(self):
        for asked in (7, 99, 10 ** 9):
            _, client, _, _ = self.ask(COMPLEX_TASK, endless(12), make_plan(rounds=asked))
            self.assertEqual(len(client.calls), cto_agent.MAX_TOOL_ROUNDS + 2, asked)

    def test_a_task_that_finishes_early_is_not_affected_by_a_low_cap(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, [tool_reply("README.md"), text_reply(plain_answer())], make_plan(rounds=3))
        self.assertEqual(len(client.calls), 2)

    def test_zero_rounds_offers_no_tool_at_all(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(rounds=0))
        self.assertEqual(len(client.calls), 1)
        self.assertNotIn("tools", client.calls[0])

    def test_the_cto_limits_themselves_are_unchanged(self):
        self.assertEqual((cto_agent.MAX_FILE_READS, cto_agent.MAX_TOOL_ROUNDS, cto_agent.ROUTINE_MAX_TOOL_ROUNDS), (6, 6, 3))


class DisabledAndAllowedToolsAreEnforcedTests(CtoPilotCase):
    SAVE = {"title": "Retry policy", "insight": "Retry the fetch queue three times with backoff.", "context": ""}

    def test_a_disabled_tool_is_not_offered_to_the_model_at_all(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(disabled=["save_memory"]))
        self.assertEqual(self.offered(client), [t for t in ALL_TOOLS if t != "save_memory"])

    def test_a_model_that_calls_a_disabled_tool_anyway_is_refused_and_nothing_reaches_memory(self):
        replies = [save_memory_reply(self.SAVE), text_reply(plain_answer())]
        with self.assertLogs("app.agents.cto_agent", level="WARNING") as logs:
            _, client, _, _ = self.ask(COMPLEX_TASK, replies, make_plan(disabled=["save_memory"]))
        self.handle.assert_not_awaited()  # not the memory controller, and not the tool underneath it
        shown = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((shown["tool_use_id"], shown["is_error"]), ("tu_mem", True))
        self.assertEqual(shown["content"], cto_agent.COS_TOOL_DISABLED.format(name="save_memory"))
        self.assertTrue(any("save_memory refused" in line and "Chief of Staff" in line for line in logs.output), logs.output)
        self.assertNotIn(self.SAVE["insight"], " ".join(logs.output))  # nothing the model wrote is logged

    def test_the_same_save_memory_call_still_works_with_no_plan(self):
        self.ask(COMPLEX_TASK, [save_memory_reply(self.SAVE), text_reply(plain_answer())])
        self.handle.assert_awaited_once()
        self.assertEqual(self.handle.await_args.args[:2], ("cto", "save_memory"))

    def test_a_disabled_search_tool_is_refused_the_same_way(self):
        replies = [save_memory_reply({"query": "past retry decisions"}, name="search_memory"), text_reply(plain_answer())]
        with self.assertLogs("app.agents.cto_agent", level="WARNING"):
            self.ask(COMPLEX_TASK, replies, make_plan(disabled=["search_memory"]))
        self.handle.assert_not_awaited()

    def test_the_real_routine_plan_switches_both_memory_tools_and_the_diagnostic_off(self):
        plan = {**make_plan(), "constraints": cos.generate_execution_constraints("routine_code", ["cto"])}
        _, client, _, _ = self.ask(COMMENT_TASK, [text_reply(plain_answer())], plan)
        self.assertEqual(self.offered(client), ["github_read_file", "submit_plan_for_approval", "get_rejection_feedback"])

    def test_allowed_tools_is_an_intersection_with_the_ctos_own_tools(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(allowed=["github_read_file", "search_memory", "read_audit_log", "no_such_tool"]))
        self.assertEqual(self.offered(client), ["github_read_file", "search_memory"])  # a name the CTO does not own adds nothing

    def test_disabled_wins_over_allowed_and_an_empty_allowed_list_offers_nothing(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(allowed=["github_read_file", "save_memory"], disabled=["save_memory"]))
        self.assertEqual(self.offered(client), ["github_read_file"])
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(allowed=[]))
        self.assertNotIn("tools", client.calls[0])

    def test_an_allowed_list_that_leaves_out_a_tool_refuses_it_if_called(self):
        with self.assertLogs("app.agents.cto_agent", level="WARNING"):
            _, client, _, _ = self.ask(COMPLEX_TASK, [save_memory_reply(self.SAVE), text_reply(plain_answer())], make_plan(allowed=["github_read_file"]))
        self.handle.assert_not_awaited()
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_the_routine_memory_guard_still_runs_on_top_of_a_plan_that_allows_the_tool(self):
        with self.assertLogs("app.agents.cto_agent", level="WARNING") as logs:
            _, client, _, _ = self.ask(COMMENT_TASK, [save_memory_reply(), text_reply(plain_answer())], make_plan(allowed=ALL_TOOLS))
        self.handle.assert_not_awaited()  # the plan allowed it, the existing routine-edit guard refused it
        self.assertEqual(client.calls[1]["messages"][-1]["content"][0]["content"], cto_agent.ROUTINE_EDIT_SAVE_REFUSED)
        self.assertTrue(any("routine edit" in line for line in logs.output))


class ModelAndTokenCapAreLoggedOnlyTests(CtoPilotCase):
    def test_the_model_recommendation_is_logged_and_the_model_is_not_switched(self):
        _, client, out, meta = self.ask(COMMENT_TASK, [text_reply(plain_answer())], make_plan(model="haiku"))
        self.assertIn("CoS recommended model: haiku, using: sonnet (current)", out)
        self.assertEqual(client.calls[0]["model"], "claude-sonnet-5-5")  # the CTO kept its own model
        self.assertFalse(meta["chief_of_staff"]["applied"]["model_switched"])
        self.assertEqual(meta["chief_of_staff"]["plan"]["constraints"]["model_override"], "haiku")

    def test_every_call_of_a_run_uses_the_same_model_even_the_retry_and_the_final_call(self):
        _, client, _, _ = self.ask(COMPLEX_TASK, endless(), make_plan(rounds=2, model="haiku"))
        self.assertEqual({c["model"] for c in client.calls}, {"claude-sonnet-5-5"})

    def test_the_token_cap_is_now_enforced_as_a_hard_limit(self):
        # Was "logged, not enforced" in Phase 1. The CTO expert upgrade enforces it: the plan can tighten the cap (never lift it above CTO_MAX_TOKENS).
        _, client, _, meta = self.ask(COMMENT_TASK, [text_reply(plain_answer())], make_plan(tokens=800))
        self.assertEqual(client.calls[0]["max_tokens"], 800)
        self.assertEqual(meta["chief_of_staff"]["plan"]["constraints"]["max_output_tokens"], 800)  # what the CoS decided...
        self.assertEqual(meta["chief_of_staff"]["applied"]["max_output_tokens"], 800)  # ...and what was used
        self.assertEqual(meta["chief_of_staff"]["applied"]["not_enforced"], ["model_override"])

    def test_no_recommendation_line_is_printed_when_there_is_no_plan(self):
        _, _, out, _ = self.ask(COMMENT_TASK, [text_reply(plain_answer())])
        self.assertNotIn("CoS recommended model", out)


class WithNoPlanTheCtoBehavesExactlyAsBeforeTests(CtoPilotCase):
    def test_a_none_plan_gives_the_old_tools_the_old_caps_and_the_old_telemetry_keys(self):
        _, client, out, meta = self.ask(COMPLEX_TASK, [text_reply(plain_answer())])
        self.assertEqual(self.offered(client), ALL_TOOLS)
        self.assertEqual(client.calls[0]["max_tokens"], cto_agent.CTO_MAX_TOKENS)
        self.assertEqual(set(meta), SEVEN_KEYS)  # no chief_of_staff key: the stored record is what it always was
        self.assertEqual((meta["max_tool_rounds"], meta["is_routine_task"]), (6, False))
        self.assertTrue(out.startswith("CTO tools available: " + str(ALL_TOOLS)), out)

    def test_a_routine_task_with_no_plan_keeps_its_own_cap_of_three(self):
        _, client, _, meta = self.ask(COMMENT_TASK, endless())
        self.assertEqual(len(client.calls), 3 + 2)
        self.assertEqual(meta["max_tool_rounds"], 3)

    def test_a_plan_that_is_not_ready_or_is_garbage_is_ignored_and_the_cto_is_unchanged(self):
        for bad in (make_plan(status="refused"), make_plan(status="failed"), {"status": "ready"}, {"status": "ready", "constraints": "x"},
                    {"status": "ready", "constraints": {}}, {"status": "ready", "constraints": {"max_tool_rounds": "3", "allowed_tools": "all", "disabled_tools": 7}},
                    {"constraints": {"max_tool_rounds": 1}}, [], "plan", 5):
            _, client, _, _ = self.ask(COMPLEX_TASK, endless(), bad)
            self.assertEqual(self.offered(client), ALL_TOOLS, bad)
            self.assertEqual(len(client.calls), 6 + 2, bad)

    def test_one_bad_field_costs_only_itself(self):
        plan = {"status": "ready", "constraints": {"max_tool_rounds": "three", "disabled_tools": ["save_memory", 7, None], "allowed_tools": None}}
        _, client, _, _ = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], plan)
        self.assertEqual(self.offered(client), [t for t in ALL_TOOLS if t != "save_memory"])  # the good field applied
        self.assertIsNone(cto_agent.cos_enforcement({"status": "ready", "constraints": {"max_tool_rounds": True}}))  # a bool is not a number of rounds

    def test_a_cross_check_review_ignores_a_plan_entirely(self):
        _, client, _, meta = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan(rounds=1), reader=False)
        self.assertNotIn("tools", client.calls[0])
        self.assertFalse(meta["chief_of_staff"]["enforced"])  # it was recorded, and honestly says nothing was enforced

    def test_the_signature_adds_one_optional_keyword_and_changes_no_default(self):
        sig = inspect.signature(cto_agent.get_cto_result)
        self.assertIsNone(sig.parameters["execution_plan"].default)
        self.assertEqual([p for p in sig.parameters][:8], ["query", "history", "use_rag", "audit", "user_id", "model_tier", "reader", "memory"])
        self.assertEqual((sig.parameters["use_rag"].default, sig.parameters["reader"].default, sig.parameters["memory"].default), (True, True, True))


class TheAuditRecordShowsWhatTheCosDecidedAndWhatTheCtoDidTests(CtoPilotCase):
    def test_the_record_carries_the_plan_and_the_applied_limits_side_by_side(self):
        plan = {**make_plan(), "constraints": cos.generate_execution_constraints("routine_code", ["cto"])}
        _, _, _, meta = self.ask(COMPLEX_TASK, endless(), plan)
        self.assertEqual(set(meta), SEVEN_KEYS | {"chief_of_staff"})  # the seven old keys are all still there
        record = meta["chief_of_staff"]
        self.assertTrue(record["enforced"])
        self.assertEqual((record["plan"]["status"], record["plan"]["query_type"], record["plan"]["selected_agents"]), ("ready", "routine_code", ["cto"]))
        self.assertEqual((record["plan"]["constraints"]["max_tool_rounds"], record["plan"]["constraints"]["disabled_tools"]),
                         (3, ["diagnose_boardroom_session", "research_tech_literature", "emergency_fetch", "propose_hotfix", "run_sandbox_tests", "create_emergency_pr", "rollback_hotfix", "save_memory", "search_memory"]))  # the registry's order
        self.assertEqual(record["applied"]["max_tool_rounds"], 3)
        self.assertEqual(record["applied"]["tools_offered"], ["github_read_file", "submit_plan_for_approval", "get_rejection_feedback"])
        self.assertEqual(record["applied"]["tools_removed"], ["create_emergency_pr", "diagnose_boardroom_session", "emergency_fetch", "propose_hotfix", "research_tech_literature", "rollback_hotfix", "run_sandbox_tests", "save_memory", "search_memory"])  # sorted by name
        self.assertEqual((meta["max_tool_rounds"], meta["tool_rounds"], meta["hit_round_cap"]), (3, 3, True))  # what the CTO really did

    def test_the_record_is_plain_json_and_holds_no_query_or_answer_text(self):
        _, _, _, meta = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], make_plan())
        text = json.dumps(meta, allow_nan=False)
        self.assertEqual(json.loads(text), meta)
        self.assertNotIn("retry policy", text.lower())

    def test_a_malformed_plan_never_costs_the_answer_its_audit_row(self):
        for bad in ({"status": "ready", "constraints": {"max_tool_rounds": 2}, "notes": 5, "selected_agents": 9}, {"status": "ready", "constraints": None}):
            result, _, _, meta = self.ask(COMPLEX_TASK, [text_reply(plain_answer())], bad)
            self.assertEqual(result.audit_id, 5)
            self.assertIsNotNone(meta)


class EndpointCase(GuardedTestCase):
    """The real POST /api/cto with a scripted model. ``get_cto_result`` is wrapped (not replaced) so a test can see exactly what the endpoint passed to it."""

    def post(self, replies, *, flag=None, plan=None, cos_side_effect=None, message=COMPLEX_TASK, history=None):
        """-> (response, the scripted client, the kwargs get_cto_result got, the orchestrate_request mock, the recorded execution_meta, printed text)."""
        from app.main import app

        client, out = ScriptedClient(replies), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in NO_DB and k != "ENABLE_CHIEF_OF_STAFF"}
        env["INTERNAL_CTO_KEY"] = CTO_KEY
        if flag is not None:
            env["ENABLE_CHIEF_OF_STAFF"] = flag
        recorded = mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[])))
        orchestrate = mock.Mock(return_value=plan, side_effect=cos_side_effect)
        seen = {}
        real = cto_agent.get_cto_result

        async def spy(*args, **kwargs):
            seen.update(kwargs)
            return await real(*args, **kwargs)

        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(cos, "orchestrate_request", orchestrate), mock.patch.object(cto_api, "get_cto_result", spy), \
                mock.patch.object(cto_agent.audit_module, "record_response", recorded), mock.patch.object(cto_api.audit, "current_epoch", mock.AsyncMock(return_value=0)):
            response = TestClient(app).post("/api/cto", headers={"X-Internal-CTO-Key": CTO_KEY}, json={"message": message, "history": history or []})
        return response, client, seen, orchestrate, recorded.await_args.kwargs.get("execution_meta"), out.getvalue()


class TheFeatureFlagIsAnInstantKillSwitchTests(EndpointCase):
    def test_it_is_true_in_render_yaml_for_every_service_2026_12_11_and_the_env_example_template_stays_false(self):
        import yaml

        # Enabled 2026-12-11 (see PROJECT_CONTEXT.md, "What's Next"): the master switch is now "true" on both the production and staging web services.
        # The flag is still an INSTANT kill switch either way: setting it back to "false" in the Render dashboard needs no redeploy or restart (see the module docstring).
        services = [s for s in yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))["services"] if s.get("type") == "web"]
        self.assertGreaterEqual(len(services), 2)
        for service in services:
            flags = [e for e in service["envVars"] if e["key"] == "ENABLE_CHIEF_OF_STAFF"]
            self.assertEqual(len(flags), 1, service["name"])
            self.assertEqual(str(flags[0]["value"]).lower(), "true", service["name"])
        # .env.example is the project's safe-default TEMPLATE for a fresh checkout, not a record of any one deployment's live state: it is deliberately left at "false".
        self.assertIn("ENABLE_CHIEF_OF_STAFF=false", (BACKEND_DIR / ".env.example").read_text(encoding="utf-8"))

    def test_unset_or_off_the_cos_is_never_called_and_the_cto_is_called_exactly_as_before(self):
        for flag in (None, "", "false", "off", "0", "no", "enabled", "TRUE-ish"):
            response, client, seen, orchestrate, meta, out = self.post([text_reply(plain_answer())], flag=flag, plan=make_plan())
            self.assertEqual(response.status_code, 200, (flag, response.text))
            orchestrate.assert_not_called()
            self.assertNotIn("execution_plan", seen, flag)  # the keyword is not even passed
            self.assertEqual(self.names(client), ENDPOINT_TOOLS, flag)
            self.assertEqual(set(meta), SEVEN_KEYS, flag)
            self.assertNotIn("CoS", out, flag)

    def test_only_the_exact_on_values_turn_it_on_case_and_spaces_ignored(self):
        for flag, expected in (("on", True), ("TRUE", True), ("1", True), (" Yes ", True), ("false", False), ("", False), ("2", False)):
            with mock.patch.dict(os.environ, {"ENABLE_CHIEF_OF_STAFF": flag}):
                self.assertEqual(cto_api.chief_of_staff_enabled(), expected, flag)

    def test_the_flag_is_read_on_every_request_so_flipping_it_needs_no_restart(self):
        on, _, seen_on, orchestrate_on, _, _ = self.post([text_reply(plain_answer())], flag="on", plan=make_plan())
        off, _, seen_off, orchestrate_off, _, _ = self.post([text_reply(plain_answer())], flag="false", plan=make_plan())
        self.assertEqual((on.status_code, off.status_code), (200, 200))
        self.assertEqual((orchestrate_on.call_count, orchestrate_off.call_count), (1, 0))
        self.assertIn("execution_plan", seen_on)
        self.assertNotIn("execution_plan", seen_off)

    def names(self, client, call=0):
        return [t["name"] for t in client.calls[call].get("tools", [])]


class WithTheFlagOnThePlanReachesTheCtoTests(EndpointCase):
    def test_the_plan_is_built_from_the_message_and_history_at_the_internal_tier_and_handed_to_the_cto(self):
        history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
        plan = make_plan(rounds=3, disabled=["save_memory", "search_memory"])
        response, client, seen, orchestrate, _, out = self.post(endless(), flag="on", plan=plan, history=history)
        self.assertEqual(response.status_code, 200, response.text)
        orchestrate.assert_called_once_with(COMPLEX_TASK, "internal", history)
        self.assertEqual(seen["execution_plan"], plan)
        self.assertEqual(len(client.calls), 3 + 2)  # a non-routine task, stopped at the plan's 3 rounds, through the real HTTP route
        self.assertEqual(self.names(client), [t for t in ENDPOINT_TOOLS if t not in ("save_memory", "search_memory")])  # the plan switched the memory tools off; the internal RAG tool rides along
        self.assertIn("CoS plan: status=ready", out)
        self.assertIn("CoS recommended model: haiku, using: sonnet (current)", out)

    def test_the_plan_and_what_the_cto_did_are_in_the_audit_record(self):
        _, _, _, _, meta, _ = self.post(endless(), flag="on", plan=make_plan(rounds=3))
        self.assertEqual(set(meta), SEVEN_KEYS | {"chief_of_staff"})
        self.assertEqual((meta["chief_of_staff"]["plan"]["constraints"]["max_tool_rounds"], meta["chief_of_staff"]["applied"]["max_tool_rounds"]), (3, 3))
        self.assertEqual((meta["tool_rounds"], meta["hit_round_cap"]), (3, True))

    def test_the_response_to_the_caller_is_unchanged_by_the_pilot(self):
        with_cos, _, _, _, _, _ = self.post([text_reply(plain_answer())], flag="on", plan=make_plan())
        without, _, _, _, _, _ = self.post([text_reply(plain_answer())], flag="false")
        self.assertEqual(set(with_cos.json()), set(without.json()))  # no new field: the plan lives in the audit record only

    def names(self, client, call=0):
        return [t["name"] for t in client.calls[call].get("tools", [])]


class WhenTheCosFailsTheCtoStillAnswersAsBeforeTests(EndpointCase):
    def test_an_exception_from_the_cos_is_a_warning_and_the_cto_answers_with_its_normal_logic(self):
        for error in (RuntimeError("boom"), TimeoutError("slow"), ValueError("bad"), KeyError("x"), OSError("net"), Exception("anything")):
            with self.assertLogs("app.api.cto", level="WARNING") as logs:
                response, client, seen, _, meta, out = self.post(endless(), flag="on", cos_side_effect=error)
            self.assertEqual(response.status_code, 200, (error, response.text))
            self.assertTrue(any("CoS failed" in line and type(error).__name__ in line for line in logs.output), logs.output)
            self.assertNotIn("execution_plan", seen)  # no constraints
            self.assertEqual(len(client.calls), 6 + 2)  # the CTO's own full 6 rounds
            self.assertEqual(self.names(client), ENDPOINT_TOOLS)
            self.assertEqual(set(meta), SEVEN_KEYS)  # recorded exactly as it is with the flag off
            self.assertIn("CoS failed", out)

    def test_the_error_text_is_not_logged_because_it_can_carry_the_request(self):
        with self.assertLogs("app.api.cto", level="WARNING") as logs:
            self.post([text_reply(plain_answer())], flag="on", cos_side_effect=RuntimeError("SECRET-QUERY-TEXT"))
        self.assertNotIn("SECRET-QUERY-TEXT", " ".join(logs.output))

    def test_a_cos_that_returns_something_that_is_not_a_plan_is_treated_as_a_failure(self):
        for bad in ("a string", ["list"], 7):
            with self.assertLogs("app.api.cto", level="WARNING"):
                response, _, seen, _, _, _ = self.post([text_reply(plain_answer())], flag="on", plan=bad)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("execution_plan", seen)

    def test_a_cos_that_hangs_is_cut_off_and_the_cto_answers(self):
        def hang(*args):
            time.sleep(1.5)
            return make_plan()

        with mock.patch.object(cto_api, "COS_TIMEOUT_SECONDS", 0.2), self.assertLogs("app.api.cto", level="WARNING") as logs:
            started = time.perf_counter()
            response, _, seen, _, _, _ = self.post([text_reply(plain_answer())], flag="on", cos_side_effect=hang)
            elapsed = time.perf_counter() - started
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("execution_plan", seen)
        self.assertTrue(any("TimeoutError" in line for line in logs.output), logs.output)
        self.assertLess(elapsed, 4.0)

    def test_a_refused_plan_is_passed_on_and_recorded_but_enforces_nothing(self):
        response, client, _, _, meta, _ = self.post(endless(), flag="on", plan=make_plan(status="refused", rounds=0))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(client.calls), 6 + 2)  # the CoS has no authority to stop the CTO answering in this pilot
        self.assertFalse(meta["chief_of_staff"]["enforced"])
        self.assertEqual(meta["chief_of_staff"]["plan"]["status"], "refused")

    def test_the_cos_is_not_imported_at_module_level_only_behind_the_flag(self):
        top_level = [line for line in inspect.getsource(cto_api).splitlines() if line.startswith(("import ", "from "))]
        self.assertFalse(any("chief_of_staff" in line for line in top_level), top_level)

    def test_a_cos_failure_writes_one_degradation_row_in_addition_to_the_log_line(self):
        from app.api import cos_gateway as gw

        recorded = mock.AsyncMock()
        with mock.patch.object(gw, "_record_degradation", recorded), self.assertLogs("app.api.cto", level="WARNING"):
            response, *_ = self.post(endless(), flag="on", cos_side_effect=RuntimeError("boom"))
        self.assertEqual(response.status_code, 200)
        recorded.assert_awaited_once_with("cto", "RuntimeError", False)

    def test_a_cos_timeout_is_recorded_as_timed_out_true(self):
        from app.api import cos_gateway as gw

        def hang(*args):
            time.sleep(1.5)
            return make_plan()
        recorded = mock.AsyncMock()
        with mock.patch.object(cto_api, "COS_TIMEOUT_SECONDS", 0.2), mock.patch.object(gw, "_record_degradation", recorded), self.assertLogs("app.api.cto", level="WARNING"):
            response, *_ = self.post([text_reply(plain_answer())], flag="on", cos_side_effect=hang)
        self.assertEqual(response.status_code, 200)
        recorded.assert_awaited_once_with("cto", "TimeoutError", True)

    def names(self, client, call=0):
        return [t["name"] for t in client.calls[call].get("tools", [])]


class TheOtherAgentsAreNotTouchedTests(unittest.TestCase):
    def test_no_other_agent_or_endpoint_knows_about_the_cos(self):
        for module in (cao_agent, coo_agent, cmo_agent, cso_agent):
            self.assertNotIn("chief_of_staff", Path(module.__file__).read_text(encoding="utf-8"), module.__name__)
        for name in ("cao.py", "coo.py", "cmo.py", "cso.py", "chat.py", "dr_aqua.py"):
            path = BACKEND_DIR / "app" / "api" / name
            if path.exists():
                self.assertNotIn("chief_of_staff", path.read_text(encoding="utf-8"), name)
        agent_source = Path(cto_agent.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(agent_source, r"(?m)^\s*(?:from|import)\s+app\.orchestration[.\w ]*(?:chief_of_staff|agent_registry)")  # the agent never imports the CoS
        self.assertNotRegex(agent_source, r"(?:getenv|environ)[^\n]*ENABLE_CHIEF_OF_STAFF")  # and never reads the flag: only the endpoint does


if __name__ == "__main__":
    unittest.main()
