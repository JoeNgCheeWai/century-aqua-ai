"""
AGENT MEMORY TOOL USAGE (Item 2 of 6 of the 2026-12-23 audit, backlog B-078): which executives really reach the memory tools, and with whose user id and tier.

    python -m unittest tests.test_agent_memory_tool_usage   (from backend/)

  agent    pre-loaded read                        memory TOOLS (search_memory, save_memory)       user_id and tier reach the tool
  CAO      ctl.with_memory                        offered by exec_tools, run by ctl.handle         ExecOutcome(user_id, user_tier)
  COO      ctl.with_memory                        same                                             same
  CMO      ctl.with_memory                        same (its image loop is exec_tools.tool_loop)    same
  CTO      ctl.with_memory                        offered by cto_agent._create_with_reader         SimpleNamespace(user_id, user_tier)
  CSO      cso_agent._memory_block (notes)        offered by cso_agent's loop, run by ctl.handle   ExecOutcome(user_id, user_tier)   (B-079, resolved)
  Dr.Aqua  none                                   NONE: public, one plain call, takes no user      not applicable

Sections 1 to 5 prove the executives with a tool loop (the CSO's own proof is tests/test_cso_memory_tools.py). Section 6 PINS the two decisions the owner kept: Dr. Aqua stays stateless (B-080)
and consultation sub-tasks run with memory off (B-081). The CSO's gap (B-079) is closed: it holds both tools, and its borderline notes are reviewed by the COO and decided by the CEO.
HONEST LIMIT: a scripted model proves code routes a tool call correctly; it cannot prove that a real model chooses to call a memory tool (a prompt is an instruction, not a gate).
"""

import asyncio
import contextlib
import inspect
import io
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, cto_agent, dr_aqua, dr_aqua_guards, exec_tools, memory_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.orchestration import agent_registry  # noqa: E402
from app.prompts import exec_tools_prompt as prompts  # noqa: E402
from tests.test_cso_agent import VACCINE_QUERY, CsoCase, fake_client  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, answer, text_reply as cto_text_reply  # noqa: E402
from tests.test_prediction_tools import Scripted, final_answer, text_reply, tool_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

NO_KEYS = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "COO_AUTO_APPROVAL")
QUESTION = "Will ammonia stay under control in pond 3 this month?"
USER, TIER = "user-42", "enterprise"
SEARCH_Q = "ammonia spikes in pond 3"
GOOD_NOTE = {"title": "DO below 4.0 means no feed increase", "context": "The CEO set this rule after the pond 3 incident.",
             "insight": "When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration: fish cannot use it and the water gets worse."}
ROUTINE_NOTE = {"title": "Fixed a typo", "insight": "Fixed a typo in a comment.", "context": ""}
EXECUTIVES = {"cao": (cao_agent, "get_cao_result"), "coo": (coo_agent, "get_coo_result"), "cmo": (cmo_agent, "get_cmo_result")}
MODES = ("off", "shadow", "enforce")


def run(coro):
    return asyncio.run(coro)


def env(**extra):
    """The environment without the database and vector-store keys (nothing can reach a network service), plus ``extra``. The strategic layer is switched OFF: a developer's .env may
    turn it on, and its tone polisher would then try a real model call (it fails open, so a test would still pass, but a unit test must not attempt the network)."""
    kept = {k: v for k, v in os.environ.items() if k not in NO_KEYS}
    kept["ENABLE_STRATEGIC_LAYER"] = "off"
    kept.update(extra)
    return mock.patch.dict(os.environ, kept, clear=True)


def memory_call(name, **args):
    return SimpleNamespace(type="tool_use", id="tu_" + name, name=name, input=args)


def sent_back(client, call=1):
    """The first tool_result the model was shown on its ``call``-th request."""
    return client.calls[call]["messages"][-1]["content"][0]


class Drive(unittest.TestCase):
    """Runs a REAL executive answer function (CAO, COO or CMO) against a scripted model."""

    def drive(self, role, replies, *, memory=False, tier=TIER, user=USER, mode=None):
        module, function = EXECUTIVES[role]
        client = Scripted(replies)
        with mock.patch.object(module, "_client", client), env(**({ctl.MODE_ENV: mode} if mode else {})), mock.patch("builtins.print"):
            result = run(getattr(module, function)(QUESTION, use_rag=False, audit=False, memory=memory, user_id=user, user_tier=tier))
        return result, client

    def offered(self, role):
        _, client = self.drive(role, [text_reply(final_answer())])
        return [t["name"] for t in client.calls[0]["tools"]]


# ================================================================================================ 1. THE TOOLS ARE REGISTERED, OFFERED AND ASKED FOR
class RegistrationTests(Drive):
    def test_the_handler_serves_exactly_the_five_executives_that_have_a_tool_loop(self):
        self.assertEqual(memory_tools.ROLES, ("cao", "coo", "cmo", "cto", "cso"))  # the CSO joined with B-079
        self.assertEqual(memory_tools.TOOL_NAMES, ("save_memory", "search_memory"))

    def test_cao_coo_and_cmo_list_both_memory_tools_once_and_last(self):
        for role in EXECUTIVES:
            names = exec_tools.tool_names(role)
            self.assertEqual([n for n in names if n in memory_tools.TOOL_NAMES], ["save_memory", "search_memory"], role)
            self.assertEqual(names[-2:], ["save_memory", "search_memory"], role)

    def test_the_model_is_really_shown_both_tools_on_its_first_request(self):
        for role in EXECUTIVES:
            self.assertTrue(set(memory_tools.TOOL_NAMES) <= set(self.offered(role)), role)

    def test_the_routers_table_lists_them_for_the_five_loop_executives(self):
        for role in ("cao", "coo", "cmo", "cto", "cso"):
            self.assertTrue(set(memory_tools.TOOL_NAMES) <= set(agent_registry.get_agent(role).tools), role)

    def test_each_executives_prompt_tells_it_to_use_them(self):
        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertIn(prompts.MEMORY_PROMPT, module.BASE_SYSTEM_PROMPT, module.__name__)
        self.assertIn(prompts.CTO_MEMORY_PROMPT, cto_agent.BASE_SYSTEM_PROMPT)  # the CTO's narrower wording: routine edits never touch memory
        for text in (prompts.MEMORY_PROMPT, prompts.CTO_MEMORY_PROMPT):
            self.assertIn("save_memory", text)
            self.assertIn("search_memory", text)


# ================================================================================================ 2. A TOOL CALL IN THE LOOP REACHES THE MEMORY CONTROLLER, WITH THE USER AND THE TIER
class LoopInvocationTests(Drive):
    def test_a_search_in_each_executives_loop_reaches_the_controller_with_the_users_id_and_tier(self):
        for role in EXECUTIVES:
            handle = mock.AsyncMock(return_value=("1 note(s) from the executives' memory", True, "memory:search", 1))
            with mock.patch.object(ctl, "handle", handle):
                _, client = self.drive(role, [tool_reply(memory_call("search_memory", query=SEARCH_Q)), text_reply(final_answer())])
            handle.assert_awaited_once()
            who, name, args, outcome = handle.await_args.args
            self.assertEqual((who, name, args), (role, "search_memory", {"query": SEARCH_Q}), role)
            self.assertEqual((outcome.user_id, outcome.user_tier), (USER, TIER), role)  # set by code from the request
            self.assertFalse(sent_back(client)["is_error"], role)
            self.assertIn("1 note(s)", sent_back(client)["content"], role)

    def test_a_save_in_each_executives_loop_reaches_the_controller_too(self):
        for role in EXECUTIVES:
            handle = mock.AsyncMock(return_value=("Saved to memory: 'x'.", True, "memory:save", 1))
            with mock.patch.object(ctl, "handle", handle):
                self.drive(role, [tool_reply(memory_call("save_memory", **GOOD_NOTE)), text_reply(final_answer())])
            handle.assert_awaited_once()
            self.assertEqual(handle.await_args.args[:3], (role, "save_memory", GOOD_NOTE), role)

    def test_the_role_comes_from_code_and_the_user_from_the_request_not_from_the_models_arguments(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            self.drive("cao", [tool_reply(memory_call("search_memory", query=SEARCH_Q, role="ceo", user_id="someone-else")), text_reply(final_answer())])
        who, _, _, outcome = handle.await_args.args
        self.assertEqual((who, outcome.user_id), ("cao", USER))

    def test_without_a_tier_the_outcome_carries_none_and_the_agents_own_min_tier_decides(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            self.drive("coo", [tool_reply(memory_call("search_memory", query=SEARCH_Q)), text_reply(final_answer())], tier=None)
        self.assertIsNone(handle.await_args.args[3].user_tier)

    def test_a_tool_the_role_does_not_own_never_reaches_the_controller(self):
        handle = mock.AsyncMock(return_value=("ok", True, "memory:search", 0))
        with mock.patch.object(ctl, "handle", handle):
            _, client = self.drive("cao", [tool_reply(memory_call("not_a_memory_tool", query="x")), text_reply(final_answer())])
        handle.assert_not_awaited()
        self.assertTrue(sent_back(client)["is_error"])


# ================================================================================================ 3. THE PRE-LOADED READ (approved strategies in the prompt)
class PreloadedReadTests(Drive):
    def test_with_memory_runs_for_each_executive_with_its_role_after_the_users_tier_is_set(self):
        for role in EXECUTIVES:
            order = []
            with_memory = mock.AsyncMock(side_effect=lambda system, who, query: order.append("read") or (system, 0))
            set_tier = mock.Mock(side_effect=lambda tier: order.append("tier"))
            with mock.patch.object(ctl, "with_memory", with_memory), mock.patch.object(ctl, "set_user_tier", set_tier):
                self.drive(role, [text_reply(final_answer())], memory=True)
            with_memory.assert_awaited_once()
            self.assertEqual(with_memory.await_args.args[1:], (role, QUESTION), role)
            set_tier.assert_called_once_with(TIER)
            self.assertEqual(order, ["tier", "read"], role)  # the read gate judges the END USER's tier, so it is set first

    def test_an_internal_call_with_memory_off_reads_nothing(self):
        for role in EXECUTIVES:
            with_memory = mock.AsyncMock(side_effect=lambda system, who, query: (system, 0))
            with mock.patch.object(ctl, "with_memory", with_memory):
                self.drive(role, [text_reply(final_answer())], memory=False)
            with_memory.assert_not_awaited()


# ================================================================================================ 4. THE GATES ARE ENFORCED INSIDE THE AGENT LOOP
class GateTests(Drive):
    """The REAL memory controller runs; only the layer below it (memory_tools.handle), the kill-switch read and the decision log are replaced."""

    def setUp(self):
        self.below = mock.AsyncMock(return_value=("Saved to memory: 'x'.", True, "memory:save", 1))
        for patcher in (mock.patch.object(memory_tools, "handle", self.below), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)),
                        mock.patch.object(ctl, "_log", mock.AsyncMock()), mock.patch.object(db, "is_configured", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_in_enforce_mode_a_routine_note_is_refused_in_the_loop_and_never_reaches_memory(self):
        for role in EXECUTIVES:
            self.below.reset_mock()
            _, client = self.drive(role, [tool_reply(memory_call("save_memory", **ROUTINE_NOTE)), text_reply(final_answer())], mode="enforce")
            self.below.assert_not_awaited()
            self.assertTrue(sent_back(client)["is_error"], role)
            self.assertTrue(sent_back(client)["content"].startswith("Memory not saved"), role)

    def test_in_enforce_mode_a_real_lesson_gets_through_with_the_same_user_and_tier(self):
        _, client = self.drive("cao", [tool_reply(memory_call("save_memory", **GOOD_NOTE)), text_reply(final_answer())], mode="enforce")
        self.below.assert_awaited_once()
        outcome = self.below.await_args.args[3]
        self.assertEqual((self.below.await_args.args[:2], outcome.user_id, outcome.user_tier), (("cao", "save_memory"), USER, TIER))
        self.assertFalse(sent_back(client)["is_error"])

    def test_in_shadow_mode_the_same_routine_note_is_only_logged_not_refused(self):
        _, client = self.drive("cao", [tool_reply(memory_call("save_memory", **ROUTINE_NOTE)), text_reply(final_answer())], mode="shadow")
        self.below.assert_awaited_once()
        self.assertFalse(sent_back(client)["is_error"])

    def test_a_search_with_too_few_words_is_refused_in_enforce_mode_before_any_search_runs(self):
        _, client = self.drive("coo", [tool_reply(memory_call("search_memory", query="hi")), text_reply(final_answer())], mode="enforce")
        self.below.assert_not_awaited()
        self.assertTrue(sent_back(client)["content"].startswith("Memory was not searched"))

    def test_a_per_user_tier_cannot_save_without_a_signed_in_user(self):
        _, client = self.drive("cao", [tool_reply(memory_call("save_memory", **GOOD_NOTE)), text_reply(final_answer())], user="unknown", mode="enforce")
        self.below.assert_not_awaited()
        self.assertIn("no signed-in user", sent_back(client)["content"])


class KillSwitchTests(Drive):
    """A switched-off agent has no memory, read or write, in EVERY mode (memory_tools.handle checks it itself, so only the layers below that are replaced)."""

    def test_a_killed_agent_neither_reads_nor_writes_in_any_mode(self):
        for mode in MODES:
            save, search = mock.AsyncMock(), mock.AsyncMock()
            with mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=memory_tools.SWITCHED_OFF)), mock.patch.object(memory_tools, "save", save), \
                    mock.patch.object(memory_tools, "search", search), mock.patch.object(ctl, "_log", mock.AsyncMock()), mock.patch.object(db, "is_configured", return_value=False):
                for call in (memory_call("save_memory", **GOOD_NOTE), memory_call("search_memory", query=SEARCH_Q)):
                    _, client = self.drive("cao", [tool_reply(call), text_reply(final_answer())], mode=mode)
                    self.assertEqual((sent_back(client)["is_error"], sent_back(client)["content"]), (True, memory_tools.SWITCHED_OFF), (mode, call.name))
            save.assert_not_awaited()
            search.assert_not_awaited()


# ================================================================================================ 5. THE CTO (its own loop, the same controller)
def _cto_answer():
    body = answer({})
    body["authorization_request"] = None
    return cto_text_reply(body)


class CtoTests(GuardedTestCase):
    def ask(self, replies, **kwargs):
        kwargs.setdefault("memory", False)
        client = ScriptedClient(replies)
        with mock.patch.object(cto_agent, "_client", client), env(), contextlib.redirect_stdout(io.StringIO()):
            result = run(cto_agent.get_cto_result("Why does the kill switch reset the epoch?", use_rag=False, audit=False, **kwargs))
        return result, client

    def test_the_cto_is_offered_both_memory_tools(self):
        _, client = self.ask([_cto_answer()])
        self.assertEqual([t["name"] for t in client.calls[0]["tools"]][-2:], ["save_memory", "search_memory"])

    def test_a_search_in_the_ctos_loop_reaches_the_controller_with_the_users_id_and_tier(self):
        call = SimpleNamespace(content=[memory_call("search_memory", query="how do we handle the reset epoch")], stop_reason="tool_use")
        handle = mock.AsyncMock(return_value=("1 note(s)", True, "memory:search", 1))
        with mock.patch.object(ctl, "handle", handle):
            self.ask([call, _cto_answer()], user_id="founder-9", user_tier="internal")
        handle.assert_awaited_once()
        who, name, _, counts = handle.await_args.args
        self.assertEqual((who, name, counts.user_id, counts.user_tier), ("cto", "search_memory", "founder-9", "internal"))
        self.assertEqual((counts.memory_searches, counts.memory_saves), (0, 0))  # the per-answer counters live on the object the controller reads

    def test_the_ctos_pre_loaded_read_runs_with_its_role_after_the_tier_is_set(self):
        order = []
        with_memory = mock.AsyncMock(side_effect=lambda system, who, query: order.append("read") or (system, 0))
        set_tier = mock.Mock(side_effect=lambda tier: order.append("tier"))
        with mock.patch.object(ctl, "with_memory", with_memory), mock.patch.object(ctl, "set_user_tier", set_tier):
            self.ask([_cto_answer()], memory=True, user_id="founder-9", user_tier="internal")
        self.assertEqual((with_memory.await_args.args[1], order), ("cto", ["tier", "read"]))
        set_tier.assert_called_once_with("internal")


# ================================================================================================ 6. THE TWO DECISIONS THE OWNER KEPT (SYSTEM_MANUAL 6.7, backlog B-080 and B-081)
class CsoMemoryToolsAreWiredTests(CsoCase):
    """B-079, RESOLVED. The CSO reads shared notes into its prompt (always enforcing) AND holds search_memory and save_memory (the full proof is tests/test_cso_memory_tools.py)."""

    def test_the_csos_read_is_its_own_memory_block_not_ctl_with_memory_and_it_carries_the_user_and_tier(self):
        block = mock.AsyncMock(return_value=("", 0))
        set_tier, with_memory = mock.Mock(), mock.AsyncMock(side_effect=lambda system, who, query: (system, 0))
        with mock.patch.object(cso_agent, "_memory_block", block), mock.patch.object(ctl, "set_user_tier", set_tier), mock.patch.object(ctl, "with_memory", with_memory):
            self.ask(VACCINE_QUERY, memory=True, audit=False, use_rag=False, user_id="u7", user_tier="enterprise")
        block.assert_awaited_once()
        self.assertEqual(block.await_args.args[1].user_id, "u7")  # the outcome the search is scoped by (B-054)
        set_tier.assert_called_once_with("enterprise")
        with_memory.assert_not_awaited()

    def test_the_cso_offers_no_tool_when_memory_is_off_even_when_asked_for_tools(self):
        _, calls = self.ask(VACCINE_QUERY, memory=False, audit=False, use_rag=False, user_id="u7", user_tier="enterprise", tools=True)
        self.assertNotIn("tools", calls[0])

    def test_a_real_conversation_offers_both_memory_tools_and_nothing_else(self):
        _, calls = self.ask(VACCINE_QUERY, use_rag=False, user_id="u7", user_tier="enterprise")
        self.assertEqual([t["name"] for t in calls[0]["tools"]], ["save_memory", "search_memory"])

    def test_the_cso_is_a_memory_role_with_a_write_policy_and_both_tools_in_the_routers_table(self):
        self.assertIn("cso", memory_tools.ROLES)
        self.assertIn("CSO", memory_tools.MEMORY_ROLES)
        self.assertEqual(exec_tools.tool_names("cso"), [])  # not one of exec_tools' three read-tool roles: its loop is cso_agent's own
        self.assertEqual(agent_registry.get_agent("cso").tools, ("save_memory", "search_memory"))
        self.assertEqual(ctl.POLICY["roles"]["CSO"], {"review": "coo", "escalate_to": "ceo", "bypass_salience": False})


class DrAquaHasNoMemoryTests(unittest.TestCase):
    """GAP 2. Dr. Aqua is the public agent: one plain call, no tool, and her answer function takes neither a user id nor a tier."""

    def test_the_answer_function_takes_no_user_and_no_tier(self):
        self.assertEqual(list(inspect.signature(dr_aqua.get_aquaculture_answer).parameters), ["query", "history", "airlock"])

    def test_the_model_is_called_with_no_tool_in_either_mode(self):
        for airlock in (True, False):
            calls = []
            with mock.patch.object(dr_aqua, "_client", fake_client("A short answer. Confidence: 90%", calls)), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(dr_aqua, "with_knowledge", mock.AsyncMock(side_effect=lambda system, who, query: (system, []))):
                run(dr_aqua.get_aquaculture_answer("What is a safe ammonia level for tilapia?", [], airlock=airlock))
            self.assertNotIn("tools", calls[0], airlock)

    def test_she_is_in_no_memory_list_and_the_free_tier_lock_names_the_two_tools_anyway(self):
        self.assertNotIn("dr_aqua", memory_tools.ROLES)
        self.assertEqual(exec_tools.tool_names("dr_aqua"), [])
        self.assertEqual(agent_registry.get_agent("dr_aqua").tools, ())
        self.assertEqual(dr_aqua_guards.MEMORY_TOOLS, memory_tools.TOOL_NAMES)  # the lock strips the same two names from a plan

    def test_episodic_memory_is_a_pro_tier_policy_and_she_has_no_write_role(self):
        self.assertEqual(ctl.POLICY["tiers"]["episodic"], "pro")
        self.assertNotIn("DR_AQUA", ctl.POLICY["roles"])


class ConsultationSubTasksRunWithoutMemoryTests(unittest.TestCase):
    """GAP 3. The answer functions the registry points at (consultations, the parallel executor, cross-checks) run with memory=False and take no tier."""

    CASES = ((cao_agent, "get_cao_result", "get_cao_answer"), (coo_agent, "get_coo_result", "get_coo_answer"),
             (cmo_agent, "get_cmo_result", "get_cmo_answer"), (cto_agent, "get_cto_result", "get_cto_answer"))

    def test_each_registry_answer_function_switches_memory_off_and_takes_no_tier_but_does_pass_the_user(self):
        for module, result_name, answer_name in self.CASES:
            result = mock.AsyncMock(return_value=SimpleNamespace(reply="x"))
            with mock.patch.object(module, result_name, result):
                run(getattr(module, answer_name)("a sub-task", None, use_rag=True, audit=True, user_id="u1"))
            self.assertIs(result.await_args.kwargs["memory"], False, answer_name)
            self.assertEqual(result.await_args.kwargs["user_id"], "u1", answer_name)
            self.assertNotIn("user_tier", inspect.signature(getattr(module, answer_name)).parameters, answer_name)

    def test_the_cao_and_coo_also_run_without_their_tools_on_that_path(self):
        for module, result_name, answer_name in self.CASES[:2]:
            result = mock.AsyncMock(return_value=SimpleNamespace(reply="x"))
            with mock.patch.object(module, result_name, result):
                run(getattr(module, answer_name)("a sub-task"))
            self.assertIs(result.await_args.kwargs["tools"], False, answer_name)


if __name__ == "__main__":
    unittest.main()
