"""
THE CSO'S MEMORY TOOLS AND THE COO-TO-CEO REVIEW OF ITS NOTES (backlog B-079).

    python -m unittest tests.test_cso_memory_tools   (from backend/)

  1. REGISTRATION  the CSO is a memory role, has a write-policy row, and both tools are in the router's table. The COO can merge only the roles it decides for.
  2. THE LOOP      a real CSO answer, run for REAL against a scripted model: it is offered search_memory and save_memory, a call reaches memory_controller.handle with the CSO's role (code's),
                   the request's user id and tier (code's, never the model's), and the prompt tells it to use them. When they are NOT offered: a cross-check or sub-task, memory off, the
                   controller "off", a plan that switches a tool off (and the handler refuses it if the model calls it anyway).
  3. THE GATES     the REAL controller, enforce mode: a routine note is refused, a borderline note goes to probation and names the COO, a real lesson passes; the kill switch holds in every mode.
  4. THE REVIEW    the COO's promote_memory on a CSO note ESCALATES it to the CEO: it promotes nothing, needs no COO_AUTO_APPROVAL, needs the COO's reasoning, fails closed if the audit row
                   cannot be written, and writes the AdminAuditLog row ``cso_note_escalated_to_ceo``. The CEO's own endpoint then decides. The CAO/CTO/CMO path is unchanged.

HONEST LIMITS: a scripted model proves code routes a call correctly, not that a real model chooses to call a tool. No test here reaches the real database; the SQL is checked on a recording connection.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import coo_tools, cso_agent, exec_tools, internal_rag_tools, llm_cache, memory_tools, operational_approval as oa  # noqa: E402
from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.orchestration import agent_registry, chief_of_staff  # noqa: E402
from app.prompts import exec_tools_prompt as prompts  # noqa: E402
from tests.test_cso_agent import GOOD, VACCINE_QUERY, CsoCase  # noqa: E402
from tests.test_prediction_tools import Scripted, text_reply, tool_reply  # noqa: E402

USER, TIER = "user-42", "enterprise"
SEARCH_Q = "oral vaccine antigen stability in tilapia"
GOOD_NOTE = {"title": "Quarantine rule after a TiLV signal", "context": "The CEO set this rule after the pond 3 incident.",
             "insight": "When TiLV is suspected, isolate the affected tank immediately and stop all movement of fish and water, because the virus spreads through shared water."}
ROUTINE_NOTE = {"title": "Fixed a typo", "insight": "Fixed a typo in a comment.", "context": ""}
BORDERLINE_NOTE = {"title": "belts", "insight": "Always check the belts weekly", "context": ""}  # salience 0.45: probation in enforce mode
SIG = "mem-" + "c" * 32
MODES = ("off", "shadow", "enforce")


def run(coro):
    return asyncio.run(coro)


def env(**extra):
    """No database or vector-store keys, the strategic layer and the Chief of Staff OFF (a developer's .env may turn them on), plus ``extra``."""
    drop = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "COO_AUTO_APPROVAL")
    kept = {k: v for k, v in os.environ.items() if k not in drop}
    kept.update({"ENABLE_STRATEGIC_LAYER": "off", "ENABLE_CHIEF_OF_STAFF": "off", "ANTHROPIC_API_KEY": "test"})
    kept.update(extra)
    return mock.patch.dict(os.environ, kept, clear=True)


def memory_call(name, **args):
    return SimpleNamespace(type="tool_use", id="tu_" + name, name=name, input=args)


def sent_back(client, call=1):
    return client.calls[call]["messages"][-1]["content"][0]


def tool_names(client, call=0):
    return [t["name"] for t in client.calls[call].get("tools", [])]


# ================================================================================================ 1. REGISTRATION
class RegistrationTests(unittest.TestCase):
    def test_the_cso_is_a_memory_role_and_both_lists_name_it(self):
        self.assertIn("cso", memory_tools.ROLES)
        self.assertIn("CSO", memory_tools.MEMORY_ROLES)
        self.assertEqual(set(ctl.POLICY["roles"]), set(memory_tools.MEMORY_ROLES))  # the write gate knows every role a memory may have

    def test_the_policy_row_is_the_coos_review_then_the_ceos_decision_with_the_salience_floor_on(self):
        self.assertEqual(ctl.POLICY["roles"]["CSO"], {"review": "coo", "escalate_to": "ceo", "bypass_salience": False})
        for other in ("CAO", "CTO", "CMO"):
            self.assertNotIn("escalate_to", ctl.POLICY["roles"][other], other)  # the others are unchanged: the COO alone decides for them

    def test_the_router_table_lists_both_tools_for_the_cso_and_the_live_executive_list_does_not(self):
        self.assertEqual(agent_registry.get_agent("cso").tools, ("save_memory", "search_memory"))
        self.assertEqual(exec_tools.tool_names("cso"), [])  # the CSO is not one of exec_tools' read-tool roles: its loop is cso_agent's own

    def test_the_coo_may_merge_only_the_roles_it_decides_for_the_csos_notes_are_not_among_them(self):
        self.assertEqual(ctl._coo_roles(), ["CAO", "CMO", "CTO"])

    def test_the_search_tool_can_filter_on_the_cso(self):
        self.assertIn("CSO", memory_tools.SEARCH_SPEC["input_schema"]["properties"]["role_filter"]["enum"])
        self.assertNotIn("role", memory_tools.SAVE_SPEC["input_schema"]["properties"])  # the model still cannot name the role it saves under

    def test_the_decision_not_to_give_memory_to_the_other_two_is_unchanged(self):
        self.assertNotIn("dr_aqua", memory_tools.ROLES)  # B-080: stateless
        self.assertNotIn("DR_AQUA", ctl.POLICY["roles"])


# ================================================================================================ 2. THE CSO'S LOOP, RUN FOR REAL AGAINST A SCRIPTED MODEL
class Drive(CsoCase):
    """The REAL get_cso_result with a scripted model. CsoCase already removes the database and vector-store keys."""

    def drive(self, replies, *, query=VACCINE_QUERY, tier=TIER, user=USER, mode=None, **kwargs):
        client = Scripted(replies)
        kwargs.setdefault("use_rag", False)
        kwargs.setdefault("audit", False)
        kwargs.setdefault("memory", True)
        with mock.patch.object(cso_agent, "_client", client), env(**({ctl.MODE_ENV: mode} if mode else {})), mock.patch("builtins.print"):
            result = run(cso_agent.get_cso_result(query, user_id=user, user_tier=tier, **kwargs))
        return result, client

    def final(self):
        return text_reply(GOOD)


class OfferedToolsTests(Drive):
    def test_a_real_conversation_is_offered_both_memory_tools_and_nothing_else(self):
        _, client = self.drive([self.final()])
        self.assertEqual(tool_names(client), ["save_memory", "search_memory"])

    def test_the_prompt_tells_it_to_use_them_after_the_cached_prefix_and_the_role_prompt_is_untouched(self):
        _, client = self.drive([self.final()])
        system = llm_cache.text_of(client.calls[0]["system"])
        self.assertTrue(system.startswith(cso_agent.BASE_SYSTEM_PROMPT))  # the constitution and the role prompt are still the cached prefix
        self.assertIn(prompts.CSO_MEMORY_PROMPT, system)
        self.assertIn("search_memory", prompts.CSO_MEMORY_PROMPT)
        self.assertIn("save_memory", prompts.CSO_MEMORY_PROMPT)
        self.assertNotIn(prompts.CSO_MEMORY_PROMPT, cso_agent.BASE_SYSTEM_PROMPT)

    def test_the_prompt_says_a_note_is_never_evidence_and_a_borderline_note_waits_for_review(self):
        text = prompts.CSO_MEMORY_PROMPT.lower()
        for needle in ("never evidence", "must come from the literature", "coo reviews it and the ceo decides", "never tell the user it is already remembered"):
            self.assertIn(needle, text, needle)

    def test_the_role_prompt_no_longer_claims_the_cso_has_no_tools_at_all(self):
        from app.prompts import cso_prompt

        self.assertIn("search_memory and save_memory", cso_prompt.CSO_SYSTEM_PROMPT)
        self.assertIn("You only advise", cso_prompt.CSO_SYSTEM_PROMPT)  # the rest of the rule stands

    def test_a_cross_check_or_sub_task_call_is_offered_none(self):
        client = Scripted([self.final()])
        with mock.patch.object(cso_agent, "_client", client), env(), mock.patch("builtins.print"):
            run(cso_agent.get_cso_answer(VACCINE_QUERY, None, use_rag=False, audit=True, user_id=USER, memory=True))  # even with memory forced on: B-081
        self.assertNotIn("tools", client.calls[0])

    def test_audit_false_memory_default_and_memory_false_are_offered_none(self):
        for kwargs in ({"audit": False, "memory": None}, {"memory": False}):
            _, client = self.drive([self.final()], **kwargs)
            self.assertNotIn("tools", client.calls[0], kwargs)

    def test_the_memory_tools_can_be_switched_off_by_the_caller(self):
        _, client = self.drive([self.final()], memory_tools_on=False)
        self.assertNotIn("tools", client.calls[0])

    def test_with_the_controller_off_nothing_can_be_gated_so_no_tool_is_offered(self):
        _, client = self.drive([self.final()], mode="off")
        self.assertNotIn("tools", client.calls[0])

    def test_an_engineering_redirect_makes_no_model_call_at_all(self):
        _, client = self.drive([], query="Size my RAS biofilter for 20 tonnes of tilapia")
        self.assertEqual(client.calls, [])

    def test_at_the_internal_tier_the_memory_tools_come_first_then_the_internal_knowledge_tools(self):
        with mock.patch.object(internal_rag_tools.ingestor, "enabled", return_value=True), \
                mock.patch.object(cso_agent.audit_module, "record_response", mock.AsyncMock(return_value=(1, None))):
            _, client = self.drive([self.final()], tier="internal", audit=None)  # audit=None is a real conversation: audit=False marks an internal call, which never gets the Tier 4 tools
        self.assertEqual(tool_names(client), ["save_memory", "search_memory", "query_internal_rag", "propose_internal_document", "receive_human_document"])


class LoopInvocationTests(Drive):
    def test_a_search_reaches_the_controller_with_the_csos_role_the_users_id_and_tier(self):
        handle = mock.AsyncMock(return_value=("1 note(s) from the executives' memory", True, "memory:search", 1))
        with mock.patch.object(ctl, "handle", handle):
            _, client = self.drive([tool_reply(memory_call("search_memory", query=SEARCH_Q)), self.final()])
        handle.assert_awaited_once()
        who, name, args, outcome = handle.await_args.args
        self.assertEqual((who, name, args), ("cso", "search_memory", {"query": SEARCH_Q}))
        self.assertEqual((outcome.user_id, outcome.user_tier), (USER, TIER))  # set by code from the request
        self.assertFalse(sent_back(client)["is_error"])
        self.assertIn("1 note(s)", sent_back(client)["content"])

    def test_a_save_reaches_the_controller_too(self):
        handle = mock.AsyncMock(return_value=("Saved to memory: 'x'.", True, "memory:save", 1))
        with mock.patch.object(ctl, "handle", handle):
            self.drive([tool_reply(memory_call("save_memory", **GOOD_NOTE)), self.final()])
        handle.assert_awaited_once()
        self.assertEqual(handle.await_args.args[:3], ("cso", "save_memory", GOOD_NOTE))

    def test_the_role_comes_from_code_and_the_user_from_the_request_not_from_the_models_arguments(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            self.drive([tool_reply(memory_call("search_memory", query=SEARCH_Q, role="ceo", user_id="someone-else", role_filter="CEO")), self.final()])
        who, _, _, outcome = handle.await_args.args
        self.assertEqual((who, outcome.user_id), ("cso", USER))

    def test_without_a_tier_the_outcome_carries_none_and_the_agents_own_min_tier_decides(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            self.drive([tool_reply(memory_call("search_memory", query=SEARCH_Q)), self.final()], tier=None)
        self.assertIsNone(handle.await_args.args[3].user_tier)

    def test_a_tool_that_is_not_a_memory_tool_is_not_run_by_the_memory_handler(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            _, client = self.drive([tool_reply(memory_call("run_shell", cmd="ls")), self.final()])
        handle.assert_not_awaited()
        self.assertTrue(sent_back(client)["is_error"])  # the internal-RAG handler refuses a tool the CSO does not own

    def test_a_crash_inside_the_controller_is_a_tool_error_and_never_costs_the_answer(self):
        with mock.patch.object(ctl, "handle", mock.AsyncMock(side_effect=RuntimeError("boom"))), self.assertLogs("app.agents.cso_agent", level="ERROR"):
            result, client = self.drive([tool_reply(memory_call("search_memory", query=SEARCH_Q)), self.final()])
        self.assertTrue(sent_back(client)["is_error"])
        self.assertIn("RuntimeError", sent_back(client)["content"])
        self.assertIn("**Required Human Review**", result.reply)  # the answer was still given, still in the five sections

    def test_the_loop_is_bounded_and_ends_with_a_call_with_the_tools_off(self):
        endless = [tool_reply(memory_call("search_memory", query=f"{SEARCH_Q} {i}")) for i in range(internal_rag_tools.MAX_TOOL_ROUNDS + 1)] + [self.final()]
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            _, client = self.drive(endless)
        self.assertEqual(len(client.calls), internal_rag_tools.MAX_TOOL_ROUNDS + 2)
        self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})

    def test_a_handle_numbering_never_repeats_when_a_note_was_dropped_before_a_later_search(self):
        outcome = SimpleNamespace(memory_handles={"M1": {"memory_id": "a", "vector_id": "mem-a"}, "M2": {"memory_id": "b", "vector_id": "mem-b"}, "M3": {"memory_id": "c", "vector_id": "mem-c"}})
        shown = [{"handle": "M1"}]
        cso_agent._prune_handles(outcome, shown, keep_numbering=True)
        self.assertEqual(sorted(outcome.memory_handles), ["M1", "M2", "M3"])  # the next handle (M4) cannot collide with one the model saw
        self.assertIsNone(outcome.memory_handles["M2"]["memory_id"])  # and a dropped note can never be counted as cited
        self.assertEqual(outcome.memory_handles["M1"]["memory_id"], "a")
        plain = SimpleNamespace(memory_handles={"M1": {"memory_id": "a"}, "M2": {"memory_id": "b"}})
        cso_agent._prune_handles(plain, shown)
        self.assertEqual(sorted(plain.memory_handles), ["M1"])  # with the tools off it is deleted, exactly as before


class PlanTests(Drive):
    """The Chief of Staff's plan may switch a tool off: it leaves the list AND the handler refuses it if the model calls it anyway (a prompt is not a gate)."""

    def plan(self, disabled):
        return {"status": "ready", "query_type": "scientific", "selected_agents": ["cso"], "user_tier": TIER,
                "constraints": {"max_tool_rounds": 0, "max_output_tokens": 4000, "allowed_tools": [], "disabled_tools": list(disabled), "tools_by_agent": {}, "model_override": "sonnet"},
                "memory_gate": {"decision": "allowed", "mode": "on", "gated_agents": [], "reason": "test", "rules": []}}

    def test_a_plan_that_switches_save_off_leaves_search_and_the_prompt_stops_asking_it_to_save(self):
        _, client = self.drive([self.final()], execution_plan=self.plan(["save_memory"]))
        self.assertEqual(tool_names(client), ["search_memory"])
        system = llm_cache.text_of(client.calls[0]["system"])
        self.assertIn(prompts.CSO_MEMORY_READ_ONLY_PROMPT, system)
        self.assertNotIn("use save_memory to record it", system)

    def test_a_plan_whose_memory_gate_says_gated_takes_save_away_too(self):
        plan = self.plan([])
        plan["memory_gate"] = {"decision": "gated", "mode": "on", "gated_agents": ["cso"], "reason": "test", "rules": []}
        _, client = self.drive([self.final()], execution_plan=plan)
        self.assertEqual(tool_names(client), ["search_memory"])

    def test_a_save_the_plan_switched_off_is_refused_by_the_handler_and_never_reaches_the_controller(self):
        handle = mock.AsyncMock(return_value=("Saved.", True, "memory:save", 1))
        with mock.patch.object(ctl, "handle", handle):
            _, client = self.drive([tool_reply(memory_call("save_memory", **GOOD_NOTE)), self.final()], execution_plan=self.plan(["save_memory"]))
        handle.assert_not_awaited()
        self.assertTrue(sent_back(client)["is_error"])
        self.assertIn("switched off", sent_back(client)["content"])

    def test_the_audit_row_records_what_was_offered_and_what_the_plan_removed(self):
        recorded = mock.AsyncMock(return_value=(1, None))
        with mock.patch.object(cso_agent.audit_module, "record_response", recorded):
            self.drive([self.final()], audit=None, execution_plan=self.plan(["save_memory"]))
        applied = recorded.await_args.kwargs["execution_meta"]["chief_of_staff"]["applied"]
        self.assertEqual((applied["tools_offered"], applied["tools_removed"]), (["search_memory"], ["save_memory"]))

    def test_the_router_takes_save_away_for_a_scientific_request_and_keeps_search(self):
        constraints = chief_of_staff.generate_execution_constraints("scientific", ["cso"])
        self.assertEqual((constraints["allowed_tools"], constraints["disabled_tools"]), (["search_memory"], ["save_memory"]))
        strategic = chief_of_staff.generate_execution_constraints("strategic", ["cso"])
        self.assertEqual(strategic["allowed_tools"], ["save_memory", "search_memory"])  # only a strategic request may write


# ================================================================================================ 3. THE REAL GATES, INSIDE THE CSO'S LOOP
class GateTests(Drive):
    """The REAL memory controller runs; only the layer below it (memory_tools.handle), the kill-switch read and the decision log are replaced."""

    def setUp(self):
        super().setUp()
        self.below = mock.AsyncMock(return_value=("Saved to memory: 'x'.", True, "memory:save", 1))
        for patcher in (mock.patch.object(memory_tools, "handle", self.below), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)),
                        mock.patch.object(ctl, "_log", mock.AsyncMock()), mock.patch.object(db, "is_configured", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_in_enforce_mode_a_routine_note_is_refused_in_the_loop_and_never_reaches_memory(self):
        _, client = self.drive([tool_reply(memory_call("save_memory", **ROUTINE_NOTE)), self.final()], mode="enforce")
        self.below.assert_not_awaited()
        self.assertTrue(sent_back(client)["is_error"])
        self.assertTrue(sent_back(client)["content"].startswith("Memory not saved"))

    def test_in_enforce_mode_a_real_lesson_gets_through_with_the_same_user_and_tier_and_the_csos_role(self):
        _, client = self.drive([tool_reply(memory_call("save_memory", **GOOD_NOTE)), self.final()], mode="enforce")
        self.below.assert_awaited_once()
        outcome = self.below.await_args.args[3]
        self.assertEqual((self.below.await_args.args[:2], outcome.user_id, outcome.user_tier), (("cso", "save_memory"), USER, TIER))
        self.assertFalse(sent_back(client)["is_error"])

    def test_a_borderline_csos_note_is_judged_by_the_policy_row_and_names_the_coo_as_reviewer(self):
        decision = run(ctl.decide_write("cso", BORDERLINE_NOTE["title"], BORDERLINE_NOTE["insight"], "", user_tier=TIER, user_id=USER, check_duplicates=False))
        self.assertEqual((decision.action, decision.review_by), ("probation", "coo"))  # held back from readers, and the COO reviews it first

    def test_a_csos_write_is_no_longer_an_unknown_role(self):
        decision = run(ctl.decide_write("cso", GOOD_NOTE["title"], GOOD_NOTE["insight"], "", user_tier=TIER, user_id=USER, check_duplicates=False))
        self.assertEqual((decision.action, decision.reasons), ("accept", []))

    def test_in_shadow_mode_the_same_routine_note_is_only_logged_not_refused(self):
        _, client = self.drive([tool_reply(memory_call("save_memory", **ROUTINE_NOTE)), self.final()], mode="shadow")
        self.below.assert_awaited_once()
        self.assertFalse(sent_back(client)["is_error"])

    def test_a_search_with_too_few_words_is_refused_in_enforce_mode_before_any_search_runs(self):
        _, client = self.drive([tool_reply(memory_call("search_memory", query="hi")), self.final()], mode="enforce")
        self.below.assert_not_awaited()
        self.assertTrue(sent_back(client)["content"].startswith("Memory was not searched"))

    def test_a_per_user_tier_cannot_save_without_a_signed_in_user(self):
        _, client = self.drive([tool_reply(memory_call("save_memory", **GOOD_NOTE)), self.final()], user="unknown", mode="enforce")
        self.below.assert_not_awaited()
        self.assertIn("no signed-in user", sent_back(client)["content"])

    def test_the_end_users_tier_decides_not_the_csos_own_minimum(self):
        self.assertEqual(ctl.decide_read("cso", SEARCH_Q, user_tier="free").action, "block")  # episodic memory needs pro: the END USER's tier decides
        self.assertEqual(ctl.decide_read("cso", SEARCH_Q, user_tier="enterprise").action, "allow")


class KillSwitchTests(Drive):
    """A switched-off CSO has no memory, read or write. memory_tools.handle checks it itself, so only the layers below that are replaced."""

    def test_a_killed_cso_neither_reads_nor_writes_when_the_tools_are_offered(self):
        for mode in ("shadow", "enforce"):  # in "off" the CSO is offered no memory tool at all (tested above)
            save, search = mock.AsyncMock(), mock.AsyncMock()
            with mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=memory_tools.SWITCHED_OFF)), mock.patch.object(memory_tools, "save", save), \
                    mock.patch.object(memory_tools, "search", search), mock.patch.object(ctl, "_log", mock.AsyncMock()), mock.patch.object(db, "is_configured", return_value=False):
                for call in (memory_call("save_memory", **GOOD_NOTE), memory_call("search_memory", query=SEARCH_Q)):
                    _, client = self.drive([tool_reply(call), self.final()], mode=mode)
                    self.assertEqual((sent_back(client)["is_error"], sent_back(client)["content"]), (True, memory_tools.SWITCHED_OFF), (mode, call.name))
            save.assert_not_awaited()
            search.assert_not_awaited()

    def test_the_handler_itself_refuses_a_killed_cso_in_every_mode_including_off(self):
        outcome = exec_tools.ExecOutcome("cso", user_tier=TIER, user_id=USER)
        for mode in MODES:
            with env(**{ctl.MODE_ENV: mode}), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=memory_tools.SWITCHED_OFF)), mock.patch.object(ctl, "_log", mock.AsyncMock()):
                text, ok, _, _ = run(ctl.handle("cso", "save_memory", dict(GOOD_NOTE), outcome))
            self.assertEqual((ok, text), (False, memory_tools.SWITCHED_OFF), mode)


# ================================================================================================ 4. THE REVIEW: THE COO ESCALATES A CSO NOTE, THE CEO DECIDES
class FakeStore:
    """The ExecutiveMemory rows and the AdminAuditLog rows the COO's tool touches, in memory, behind the same functions the tool reaches the database through."""

    def __init__(self):
        self.rows, self.audit, self.promote_calls, self.fail_note = {}, [], [], False

    def add(self, signature=SIG, role="CSO", status="probation", title="Quarantine rule after a TiLV signal"):
        self.rows[signature] = {"role": role, "title": title, "status": status}

    def read(self, signature):
        return dict(self.rows[signature]) if signature in self.rows else None

    def escalation_note(self, signature, entry):
        if self.fail_note:
            raise RuntimeError("audit down")
        self.audit.append({"action": coo_tools.ESCALATE_LOG_ACTION, "actorId": coo_tools.PROMOTE_ACTOR, "targetId": signature, "details": entry})

    def promotion_note(self, signature, entry):
        self.audit.append({"action": coo_tools.PROMOTE_LOG_ACTION, "actorId": coo_tools.PROMOTE_ACTOR, "targetId": signature, "details": entry})

    async def promote(self, key, actor, reason="", *, by_vector_id=False):
        self.promote_calls.append({"key": key, "actor": actor, "reason": reason})
        row = self.rows.get(key)
        if row is None:
            return {"ok": False, "reason": "not_found"}
        previous, row["status"] = row["status"], "active"
        self.audit.append({"action": "memory_status_change", "actorId": actor, "targetId": key, "details": {"from": previous, "to": "active", "reason": reason}})
        return {"ok": True, "changed": previous != "active", "previous": previous, "status": "active"}


class ReviewCase(unittest.TestCase):
    """Env, database and controller replaced. COO_AUTO_APPROVAL is OFF (its shipped value) unless a test says otherwise: an escalation must not need it."""

    switch = "off"
    REASON = "A sourced biosecurity rule the CEO stated; worth keeping."

    def setUp(self):
        self.store = FakeStore()
        patches = [mock.patch.dict(os.environ, {oa.ENV_SWITCH: self.switch}), mock.patch.object(db, "is_configured", return_value=True),
                   mock.patch.object(coo_tools, "_memory_row_sync", self.store.read), mock.patch.object(coo_tools, "_escalation_note_sync", self.store.escalation_note),
                   mock.patch.object(coo_tools, "_promotion_note_sync", self.store.promotion_note), mock.patch.object(ctl, "promote", self.store.promote),
                   mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)), mock.patch("builtins.print")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def review(self, signature=SIG, reasoning=REASON):
        return run(coo_tools.promote_memory(signature, reasoning))

    def actions(self):
        return [a["action"] for a in self.store.audit]


class EscalationTests(ReviewCase):
    def test_a_csos_note_is_escalated_to_the_ceo_and_not_promoted(self):
        self.store.add()
        text, ok, target, rows = self.review()
        self.assertEqual((ok, target, rows), (True, f"memory:{SIG}", 1))
        self.assertIn("NOT active", text)
        self.assertIn("CEO", text)
        self.assertEqual(self.store.rows[SIG]["status"], "probation")  # still held back from every reader
        self.assertEqual(self.store.promote_calls, [])  # the COO's promote path was never called

    def test_the_escalation_is_written_to_the_audit_log_with_who_what_and_the_coos_reasoning(self):
        self.store.add(title="A SECRET-LOOKING TITLE THAT MUST NOT BE LOGGED")
        self.review()
        self.assertEqual(self.actions(), ["cso_note_escalated_to_ceo"])
        row = self.store.audit[0]
        self.assertEqual((row["actorId"], row["targetId"]), ("ai_coo", SIG))
        self.assertEqual(row["details"], {"signature": SIG, "role": "CSO", "previous_status": "probation", "escalated_to": "ceo", "status": "pending_ceo_approval",
                                          "reasoning": self.REASON, "by": "ai_coo"})
        self.assertNotIn("SECRET", json.dumps(self.store.audit))  # the memory's text is never logged

    def test_the_audit_action_is_the_one_the_brief_names(self):
        self.assertEqual(coo_tools.ESCALATE_LOG_ACTION, "cso_note_escalated_to_ceo")

    def test_an_escalation_needs_no_approval_switch_because_it_approves_nothing(self):
        self.store.add()
        self.assertTrue(self.review()[1])  # COO_AUTO_APPROVAL is "off" in this case, and it still escalates

    def test_the_reasoning_is_required_and_nothing_is_recorded_without_it(self):
        self.store.add()
        for bad in (None, "", "   ", 42, ["x"]):
            text, ok, _, _ = self.review(reasoning=bad)
            self.assertFalse(ok, repr(bad))
            self.assertIn("give your reasoning", text)
        self.assertEqual((self.store.audit, self.store.rows[SIG]["status"]), ([], "probation"))

    def test_a_secret_in_the_reasoning_is_masked_before_it_is_stored(self):
        self.store.add()
        self.review(reasoning="Keep it. Key sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA was in the chat.")
        self.assertNotIn("AAAAAAAAAAAAAAAAAAAA", json.dumps(self.store.audit))

    def test_it_fails_closed_when_the_audit_row_cannot_be_written(self):
        self.store.add()
        self.store.fail_note = True
        with self.assertLogs("app.agents.coo_tools", level="ERROR"):
            text, ok, _, _ = self.review()
        self.assertFalse(ok)
        self.assertIn("NOT ESCALATED", text)
        self.assertIn("Do not say it was escalated", text)
        self.assertEqual(self.store.rows[SIG]["status"], "probation")

    def test_without_a_database_nothing_is_escalated(self):
        self.store.add()
        with mock.patch.object(db, "is_configured", return_value=False):
            text, ok, _, _ = self.review()
        self.assertEqual((ok, text.startswith("ERROR:")), (False, True))

    def test_an_active_or_archived_csos_note_is_not_escalated(self):
        self.store.add(status="active")
        text, ok, _, rows = self.review()
        self.assertEqual((ok, rows), (True, 0))
        self.assertIn("already active", text)
        self.store.add(SIG, status="archived")
        text, ok, _, _ = self.review()
        self.assertFalse(ok)
        self.assertIn("ARCHIVED", text)
        self.assertEqual(self.actions(), ["coo_memory_promotion"])  # the existing refusal row, written before the escalation branch is reached
        self.assertEqual(self.store.audit[0]["details"]["outcome"], "refused_archived")

    def test_a_killed_coo_cannot_escalate(self):
        self.store.add()
        with mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=memory_tools.SWITCHED_OFF)):
            text, ok, _, _ = self.review()
        self.assertFalse(ok)
        self.assertIn(memory_tools.SWITCHED_OFF, text)
        self.assertEqual(self.store.audit, [])

    def test_the_same_signature_can_be_escalated_again_each_one_is_its_own_row(self):
        self.store.add()
        self.review()
        self.review(reasoning="Second look: still worth keeping.")
        self.assertEqual(self.actions(), ["cso_note_escalated_to_ceo"] * 2)
        self.assertEqual(self.store.rows[SIG]["status"], "probation")


class TheOtherRolesAreUnchangedTests(ReviewCase):
    switch = "on"

    def test_a_cao_cto_or_cmo_note_is_still_promoted_by_the_coo_and_never_escalated(self):
        for n, role in enumerate(("CAO", "CTO", "CMO")):
            sig = "mem-" + str(n) * 32
            self.store.add(sig, role)
            text, ok, _, _ = self.review(sig)
            self.assertTrue(ok, role)
            self.assertIn("is now active", text)
            self.assertEqual(self.store.rows[sig]["status"], "active")
        self.assertNotIn("cso_note_escalated_to_ceo", self.actions())

    def test_the_cao_path_still_needs_the_approval_switch_and_a_reasoning_argument_changes_nothing(self):
        self.store.add(role="CAO")
        with mock.patch.dict(os.environ, {oa.ENV_SWITCH: "off"}):
            text, ok, _, _ = self.review()
        self.assertFalse(ok)
        self.assertIn("switched OFF", text)
        self.assertEqual(self.store.rows[SIG]["status"], "probation")

    def test_the_coos_own_note_is_still_the_ceos_to_review(self):
        self.store.add(role="COO")
        text, ok, _, _ = self.review()
        self.assertEqual((ok, "reviewed by the CEO" in text), (False, True))


class CooToolWiringTests(ReviewCase):
    def test_the_tool_schema_takes_a_reasoning_and_the_description_names_the_csos_escalation(self):
        spec = next(s for s in coo_tools.SPECS if s["name"] == "promote_memory")
        self.assertEqual(spec["input_schema"]["required"], ["signature"])  # reasoning stays optional: every other role needs none
        self.assertIn("reasoning", spec["input_schema"]["properties"])
        self.assertIn("CSO memory", spec["description"])
        self.assertIn("escalated to the CEO", spec["description"])

    def test_the_prompt_for_the_coo_says_a_cso_memory_goes_to_the_ceo(self):
        self.assertIn("A CSO memory is not yours to release", prompts.COO_TOOLS_PROMPT)
        self.assertIn("escalates it to the CEO", prompts.COO_TOOLS_PROMPT)

    def test_the_handler_passes_the_models_reasoning_through_and_still_ignores_a_model_written_role(self):
        self.store.add()
        text, ok, _, _ = run(coo_tools.handle("coo", "promote_memory", {"signature": SIG, "reasoning": self.REASON, "role": "CEO", "actor": "joe"}, exec_tools.ExecOutcome("coo")))
        self.assertTrue(ok, text)
        self.assertEqual(self.store.audit[0]["details"]["by"], "ai_coo")  # the actor is code's
        self.assertEqual(self.store.audit[0]["details"]["role"], "CSO")  # the role is the memory's own, read from the table

    def test_it_is_still_only_the_coos_tool_and_it_still_has_a_per_answer_bound(self):
        for role in ("cao", "cmo", "cto", "cso", "ceo"):
            self.assertNotIn("promote_memory", exec_tools.tool_names(role), role)
            text, ok, _, _ = run(coo_tools.handle(role, "promote_memory", {"signature": SIG, "reasoning": self.REASON}, exec_tools.ExecOutcome(role)))
            self.assertEqual((ok, text), (False, "promote_memory is not one of your tools"), role)
        self.store.add()
        outcome = exec_tools.ExecOutcome("coo")
        results = [run(coo_tools.handle("coo", "promote_memory", {"signature": SIG, "reasoning": self.REASON}, outcome)) for _ in range(coo_tools.MAX_PROMOTIONS_PER_TURN + 1)]
        self.assertEqual([r[1] for r in results], [True] * coo_tools.MAX_PROMOTIONS_PER_TURN + [False])

    def test_the_review_queue_shows_who_decides_after_the_coo_only_for_the_cso(self):
        rows = [{"vectorId": "mem-" + "1" * 32, "role": "CSO", "title": "t", "insight": "Always check the belts weekly", "context": "", "createdAt": datetime(2026, 12, 3)},
                {"vectorId": "mem-" + "2" * 32, "role": "CAO", "title": "t", "insight": "Always check the belts weekly", "context": "", "createdAt": datetime(2026, 12, 4)}]
        with mock.patch.object(db, "run", mock.AsyncMock(return_value=(rows, 2))):
            items, _ = run(ctl.list_held())
        by_role = {i["agent_name"]: i for i in items}
        self.assertEqual((by_role["cso"]["review_by"], by_role["cso"]["escalate_to"]), ("coo", "ceo"))
        self.assertEqual(by_role["cao"]["review_by"], "coo")
        self.assertNotIn("escalate_to", by_role["cao"])  # the CAO's item has exactly the fields it always had


class TheCeoDecidesTests(unittest.TestCase):
    """After the COO's escalation the CEO releases the note through the existing endpoint (INTERNAL_CEO_KEY): the same path every held note has, unchanged."""

    def test_the_ceos_endpoint_promotes_a_csos_note_and_writes_the_memory_status_change_row_naming_the_ceo(self):
        from fastapi.testclient import TestClient

        from app.main import app
        from tests.test_memory_review_endpoints import CEO_KEY, FakeTable, row

        table = FakeTable([row(1, role="CSO", title="TiLV quarantine rule")])
        headers = {"X-Internal-CEO-Key": CEO_KEY, "X-Admin-Id": "joe"}
        patches = (mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO_KEY}), mock.patch.object(db, "is_configured", return_value=True),
                   mock.patch.object(ctl, "_held_sync", table.held), mock.patch.object(ctl, "_review_promote_sync", table.promote), mock.patch("builtins.print"))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        client = TestClient(app)
        listed = client.get("/api/memory/probation", headers=headers).json()["items"][0]
        self.assertEqual((listed["agent_name"], listed["review_by"], listed["escalate_to"]), ("cso", "coo", "ceo"))
        signature = listed["signature"]
        response = client.post(f"/api/memory/{signature}/promote", headers=headers)
        self.assertEqual((response.status_code, response.json()["status"]), (200, "active"))
        self.assertEqual(table.audit, [{"actor": "joe", "signature": signature, "from": "probation", "to": "active", "reason": "ceo_review"}])  # the CEO, by name

    def test_no_agent_key_opens_the_ceos_endpoint_so_the_coo_cannot_promote_a_cso_note_around_the_escalation(self):
        from fastapi.testclient import TestClient

        from app.main import app

        patches = (mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": "ceo-key-aaaaaaaa", "INTERNAL_COO_KEY": "coo-key-aaaa"}), mock.patch("builtins.print"))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        response = TestClient(app).post(f"/api/memory/{SIG}/promote", headers={"X-Internal-CEO-Key": "coo-key-aaaa", "X-Admin-Id": "ai_coo"})
        self.assertEqual(response.status_code, 401)

    def test_the_whole_flow_a_csos_note_goes_to_probation_then_to_the_coo_then_to_the_ceo(self):
        decision = run(ctl.decide_write("cso", BORDERLINE_NOTE["title"], BORDERLINE_NOTE["insight"], "", user_tier=TIER, user_id=USER, check_duplicates=False))
        self.assertEqual((decision.action, decision.review_by), ("probation", "coo"))  # 1-2: the CSO proposes, the gate holds it and names the COO
        policy = ctl.POLICY["roles"]["CSO"]
        self.assertEqual((policy["review"], policy["escalate_to"]), ("coo", "ceo"))  # 3-4: the COO reviews, and escalates rather than promoting
        self.assertEqual(coo_tools.ESCALATE_LOG_ACTION, "cso_note_escalated_to_ceo")  # the escalation is logged
        source = (BACKEND_DIR / "app" / "api" / "memory.py").read_text(encoding="utf-8")
        self.assertIn("/api/memory/{signature}/promote", source)  # 5-6: the CEO decides, through the existing endpoint


if __name__ == "__main__":
    unittest.main()
