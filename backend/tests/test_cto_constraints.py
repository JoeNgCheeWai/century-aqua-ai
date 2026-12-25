"""
The CTO's operational constraints: the rules file, the critical rules inlined from it into the CTO's prompt, and the two behaviours the brief asks to see.

    cd backend; python -m unittest tests.test_cto_constraints

WHAT THIS PROVES, AND WHAT IT CANNOT. No test here calls a real model. The model is SCRIPTED: a stand-in that replies the way a model that FOLLOWS the rules would. So these
tests prove (1) the rules file exists with the agreed content, (2) the critical rules are INLINED in the prompt the CTO is really sent (first in its own role text, exactly once and
only for the CTO), word for word as the file has them and agreeing with the real limits in code, (3) the prompt no longer sends the CTO off to read the file, (4) nothing else about
the CTO changed (registry, tools, loop limits), and (5) that the CODE gets out of the way: a refusal reaches the caller intact, with no tool call, no memory call and no plan; and the
first thing done for an edit request is the file read, with no memory call at all. They do NOT prove that a real model refuses a marketing request or reads before it saves memory.
That is the model's job, a prompt is an instruction and not a gate, and only a live run (scripts/try_super_cto.py) can show it.

WHY THE RULES ARE INLINED. The CTO used to be told to READ cto_rules.md before every task. It could do that only through github_read_file (the repository's main branch), which cost one
of its 6 tool rounds and one of its 6 file reads before any work started. The rules now travel in the prompt and the file stays as reference documentation.
"""

import asyncio
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, cto_agent, execution_plan, memory_tools, registry, tools  # noqa: E402
from app.memory import controller as memory_controller  # noqa: E402
from app.prompts import cto_prompt  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, answer, text_reply, tool_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

RULES_PATH = BACKEND_DIR / "docs" / "cto_rules.md"
RULES_TEXT = RULES_PATH.read_text(encoding="utf-8")
RULES_HEADING = "CTO OPERATING RULES (CRITICAL: these apply to every task and are all stated here)"
# The old directive, which sent the CTO to read the rules file first. It must no longer be anywhere in the prompt.
OLD_DIRECTIVE = "Before executing any task, you MUST read and strictly adhere to the constraints in backend/docs/cto_rules.md."
# Every rule that is inlined, word for word as cto_rules.md has it (its bold markers removed), in the order the prompt lists them.
INLINED_RULES = (
    "DO NOT: Write marketing copy, business strategy, or operational workflows (defer to CMO/COO).",
    "DO NOT: Advise on farm biology, water quality, or fish health (defer to CAO/CSO).",
    "ALWAYS read the target file(s) first to verify exact function signatures, imports, and existing patterns before proposing edits. Never guess API signatures.",
    "NEVER call `save_memory` for routine code edits, comments, or standard architectural patterns.",
    "NEVER call `search_memory` unless the user explicitly asks for historical context or past architectural decisions.",
    "The system enforces a hard cap of 6 tool rounds",  # the file's wording; the prompt adds the routine-edit clause right after it (ROUND_CAP_SENTENCE)
    "Aim to solve tasks within 3-5 rounds. If you cannot solve it within 6 rounds, stop and summarize the blocker for the human.",
    "Your hard output limit is 4000 tokens. If your response is approaching this limit, STOP generating code, summarize the remaining work, and ask the user to continue.",
    "Never output truncated JSON or incomplete code blocks.",
    "DO NOT: Execute raw SQL queries directly. Use the governance layer's database functions (`app.governance.db`).",
    "Respect the constitutional kill switch. If an endpoint or tool is marked as killed, refuse to implement or call it.",
    "If you are unsure about a specific database function or Anthropic SDK parameter, state your uncertainty and request to read the source code. Do not hallucinate function names.",
)
# The ONE sentence that is deliberately not the file's: the prompt says the cap is dynamic. cto_rules.md still says "hard cap of 6 tool rounds" (6 is the ceiling for every other task).
ROUND_CAP_SENTENCE = "The system enforces a hard cap of 6 tool rounds (or 3 rounds for routine edits)."
NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX")
MARKETING = "Write a marketing email about our new RAS system"
EDIT = "Edit this API endpoint: add a length limit to POST /api/cso in backend/app/api/cso.py"
API_FILE = "backend/app/api/cso.py"


def run(coro):
    return asyncio.run(coro)


class TheRulesFileTests(unittest.TestCase):
    def test_the_file_still_exists_as_reference_documentation_at_its_path(self):
        self.assertTrue(RULES_PATH.is_file())
        self.assertEqual(RULES_PATH.relative_to(REPO_DIR).as_posix(), "backend/docs/cto_rules.md")

    def test_it_holds_the_five_sections_and_the_rules_that_were_asked_for(self):
        for heading in ("# Chief Technology Officer (CTO) Agent Rules & Constraints", "## 1. Strict Scope Boundaries", "## 2. Tool Discipline (CRITICAL)",
                        "## 3. Output & Format Discipline", "## 4. Tech Stack Constraints", "## 5. Epistemic Integrity"):
            self.assertEqual(RULES_TEXT.count(heading), 1, heading)
        for needle in ("**DO NOT:** Write marketing copy, business strategy, or operational workflows (defer to CMO/COO).",
                       "**DO NOT:** Advise on farm biology, water quality, or fish health (defer to CAO/CSO).",
                       "**Read Before Write:** ALWAYS read the target file(s) first",
                       "NEVER call `save_memory` for routine code edits, comments, or standard architectural patterns.",
                       "NEVER call `search_memory` unless the user explicitly asks for historical context or past architectural decisions.",
                       "The system enforces a hard cap of 6 tool rounds. Aim to solve tasks within 3-5 rounds.",
                       "Your hard output limit is 4000 tokens.", "**Never output truncated JSON or incomplete code blocks.**",
                       "Do not hallucinate function names."):
            self.assertIn(needle, RULES_TEXT, needle)

    def test_it_is_plain_text_with_no_secret_in_it_and_the_cto_tool_may_read_that_path(self):
        self.assertEqual(execution_plan.redact_secrets(RULES_TEXT), RULES_TEXT)
        self.assertEqual(execution_plan.check_path_for_read("backend/docs/cto_rules.md"), "backend/docs/cto_rules.md")
        self.assertLess(len(RULES_TEXT.encode("utf-8")), tools.MAX_READ_BYTES)  # read whole, never "cut off"


class TheRulesMatchTheCodeTests(unittest.TestCase):
    """DRIFT GUARD. Every concrete claim cto_rules.md makes about this codebase is checked against the code, so the file cannot quietly
    contradict the repository again (it once said 'Prisma Python client', 3/5 round caps and an 800-token limit)."""

    def test_the_round_cap_it_states_is_the_real_one(self):
        self.assertEqual(cto_agent.MAX_TOOL_ROUNDS, 6)
        self.assertIn("hard cap of %d tool rounds" % cto_agent.MAX_TOOL_ROUNDS, RULES_TEXT)
        self.assertIn("If you cannot solve it within %d rounds" % cto_agent.MAX_TOOL_ROUNDS, RULES_TEXT)

    def test_the_output_limit_it_states_is_the_ctos_real_ceiling(self):
        self.assertEqual(cto_agent.CTO_MAX_TOKENS_CEILING, 4000)
        self.assertLessEqual(cto_agent.CTO_MAX_TOKENS, cto_agent.CTO_MAX_TOKENS_CEILING)
        self.assertIn("hard output limit is %d tokens" % cto_agent.CTO_MAX_TOKENS_CEILING, RULES_TEXT)

    def test_the_database_layer_it_names_is_real_and_is_pg8000_not_prisma_python(self):
        from app.governance import db

        self.assertIn("`app.governance.db`", RULES_TEXT)
        self.assertTrue(all(callable(getattr(db, name)) for name in ("connect", "transaction", "fetch_all", "run")))
        self.assertIn("pg8000", RULES_TEXT)
        self.assertIn("pg8000", (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8"))
        self.assertNotIn("Prisma", RULES_TEXT)
        self.assertNotIn("require_tier", RULES_TEXT)  # no such function: the gates in app.api.security are require_*_key and require_agent_active

    def test_the_security_and_audit_names_it_gives_exist(self):
        from app.api import security
        from app.governance import audit

        self.assertIn("`app.api.security`", RULES_TEXT)
        self.assertTrue(callable(security.require_cto_key) and callable(security.require_agent_active))
        self.assertIn("`audit.record_execution(...)`", RULES_TEXT)
        self.assertTrue(asyncio.iscoroutinefunction(audit.record_execution))

    def test_the_two_models_it_allows_are_the_configured_tiers_and_opus_is_not_recommended(self):
        from app.agents import model_tiers

        for tier in ("sonnet", "haiku"):
            self.assertIn("`%s`" % model_tiers._TIER_MODELS[tier][1], RULES_TEXT, tier)  # the default id the tier maps to
        self.assertIn("`claude-sonnet-5-5`", RULES_TEXT)
        self.assertIn("`claude-haiku-5-5`", RULES_TEXT)
        self.assertIn("Do not use `claude-opus`", RULES_TEXT)

    def test_the_tools_it_restrains_are_real_names(self):
        for name in ("save_memory", "search_memory"):
            self.assertIn("`%s`" % name, RULES_TEXT)
            self.assertIn(name, (BACKEND_DIR / "app" / "agents" / "memory_tools.py").read_text(encoding="utf-8"))

    def test_the_stated_python_floor_is_met_by_the_interpreter_running_the_suite(self):
        self.assertIn("Python 3.11+", RULES_TEXT)
        self.assertGreaterEqual(sys.version_info[:2], (3, 11))


class TheInlinedRulesTests(unittest.TestCase):
    """The critical rules of cto_rules.md travel IN the prompt, so the CTO never spends a tool round reading them."""

    def test_every_inlined_rule_is_in_the_prompt_word_for_word_as_the_file_has_it(self):
        file_text = RULES_TEXT.replace("**", "")  # the file bolds some words; the prompt is plain text
        for rule in INLINED_RULES:
            self.assertIn(rule, file_text, "not a verbatim sentence of cto_rules.md: " + rule)
            self.assertIn(rule, cto_prompt.CTO_CRITICAL_RULES, rule)

    def test_the_rules_are_a_short_numbered_list_of_seven_under_five_hundred_words(self):
        # Six come from cto_rules.md; the seventh (Learn from Rejection) is the rejection feedback loop and is code-backed by the get_rejection_feedback tool.
        block = cto_prompt.CTO_CRITICAL_RULES
        self.assertTrue(block.startswith(RULES_HEADING))
        self.assertEqual([line[:2] for line in block.splitlines()[1:]], ["1.", "2.", "3.", "4.", "5.", "6.", "7."])
        self.assertLess(len(block.split()), 500)

    def test_they_are_the_very_first_thing_in_the_ctos_role_text_and_exactly_once_in_what_is_sent(self):
        self.assertTrue(cto_prompt.CTO_SYSTEM_PROMPT.startswith(RULES_HEADING))
        system = cto_agent.BASE_SYSTEM_PROMPT
        self.assertEqual(system.count(RULES_HEADING), 1)
        for rule in INLINED_RULES:
            self.assertEqual(system.count(rule), 1, rule)
        self.assertGreater(system.index(RULES_HEADING), system.index("END OF EXECUTIVE CONSTITUTION"))  # the constitution still comes first, as it must
        self.assertTrue(system.startswith("EXECUTIVE CONSTITUTION"))

    def test_the_prompt_no_longer_sends_the_cto_to_read_the_rules_file(self):
        # The whole point: naming the file would invite the model to spend a tool round and a file read on it again.
        self.assertFalse(hasattr(cto_prompt, "CTO_RULES_DIRECTIVE"))
        for text in (cto_prompt.CTO_SYSTEM_PROMPT, cto_agent.BASE_SYSTEM_PROMPT):
            self.assertNotIn("cto_rules", text)
            self.assertNotIn(OLD_DIRECTIVE, text)
            self.assertNotIn("MUST read and strictly adhere", text)

    def test_the_round_cap_sentence_says_the_cap_is_dynamic_and_its_numbers_are_the_real_ones(self):
        self.assertEqual(cto_prompt.CTO_CRITICAL_RULES.count(ROUND_CAP_SENTENCE), 1)
        self.assertEqual(cto_agent.BASE_SYSTEM_PROMPT.count(ROUND_CAP_SENTENCE), 1)
        self.assertIn("hard cap of %d tool rounds (or %d rounds for routine edits)" % (cto_agent.MAX_TOOL_ROUNDS, cto_agent.ROUTINE_MAX_TOOL_ROUNDS), ROUND_CAP_SENTENCE)
        self.assertIn("hard cap of 6 tool rounds", RULES_TEXT)  # the reference file is untouched: it still states the ceiling

    def test_the_numbers_in_the_inlined_rules_are_the_real_limits_in_code(self):
        self.assertIn("hard cap of %d tool rounds" % cto_agent.MAX_TOOL_ROUNDS, cto_prompt.CTO_CRITICAL_RULES)
        self.assertIn("If you cannot solve it within %d rounds" % cto_agent.MAX_TOOL_ROUNDS, cto_prompt.CTO_CRITICAL_RULES)
        self.assertIn("hard output limit is %d tokens" % cto_agent.CTO_MAX_TOKENS_CEILING, cto_prompt.CTO_CRITICAL_RULES)
        self.assertIn("`app.governance.db`", cto_prompt.CTO_CRITICAL_RULES)

    def test_the_old_first_rule_follows_them_directly_and_is_unchanged(self):
        rule = "CRITICAL RESPONSE RULE: When asked to design, plan, or build a feature, you MUST provide a high-level, concise summary first (under 200 words)."
        self.assertTrue(cto_prompt.CTO_SYSTEM_PROMPT.startswith(cto_prompt.CTO_CRITICAL_RULES + "\n\n" + rule))

    def test_only_the_cto_gets_them(self):
        for module in (cao_agent, coo_agent, cmo_agent, cso_agent):
            self.assertNotIn(RULES_HEADING, module.BASE_SYSTEM_PROMPT, module.__name__)
            self.assertNotIn("cto_rules.md", module.BASE_SYSTEM_PROMPT, module.__name__)

    def test_the_constitution_is_untouched(self):
        from app.agents import base_constitution as bc

        self.assertEqual(bc.clause_numbers(), list(range(16)))

    def test_the_prompt_is_still_under_the_hard_size_ceiling(self):
        # 16_500 -> 17_500 for the balanced conversational style block (prompts/response_style.py, about 1,300 tokens; the prompt is now about 16,970). A ceiling, not a target.
        self.assertLess(len(cto_agent.BASE_SYSTEM_PROMPT) // 4, 17_500)


class TheCtosCapabilitiesAndRegistryAreUnchangedTests(unittest.TestCase):
    def test_the_registry_entry_is_exactly_what_it_was(self):
        spec = registry.spec("cto")
        self.assertEqual((spec.agent_id, spec.title, spec.key_env, spec.answer_path), ("cto", "Chief Technology Officer", "INTERNAL_CTO_KEY", "app.agents.cto_agent:get_cto_answer"))
        self.assertEqual((spec.min_tier, spec.cost_per_query_usd, spec.max_output_tokens, spec.model_tier), ("consultation", 0.01, 800, "sonnet"))  # min_tier was "internal"; consultation since the Tier 4 wiring. Nothing else about the entry changed
        self.assertEqual(spec.capabilities, ())

    def test_the_tools_and_the_loop_limits_are_what_they_were(self):
        offered = [tools.READ_TOOL_SPEC, cto_agent.diagnostics.TOOL_SPEC, cto_agent.cto_tools.SPEC, cto_agent.cto_tools.FEEDBACK_SPEC, cto_agent.cto_tools.RESEARCH_SPEC, cto_agent.cto_emergency_tools.SPEC, cto_agent.cto_emergency_tools.HOTFIX_SPEC, cto_agent.cto_emergency_tools.SANDBOX_SPEC, cto_agent.cto_emergency_tools.PR_SPEC, cto_agent.cto_emergency_tools.ROLLBACK_SPEC, *memory_tools.SPECS]
        self.assertEqual([t["name"] for t in offered], ["github_read_file", "diagnose_boardroom_session", "submit_plan_for_approval", "get_rejection_feedback", "research_tech_literature", "emergency_fetch", "propose_hotfix", "run_sandbox_tests", "create_emergency_pr", "rollback_hotfix", "save_memory", "search_memory"])
        self.assertEqual((cto_agent.MAX_TOOL_ROUNDS, cto_agent.MAX_FILE_READS), (6, 6))



class CtoCase(GuardedTestCase):
    """A scripted model, the fake repository from test_read_file_tool (plus the API file the edit test names), and spies on every memory entry point."""

    def setUp(self):
        super().setUp()
        self.repo.files[API_FILE] = b"@router.post('/api/cso')\nasync def cso(request):\n    return None\n"
        self.handle = mock.AsyncMock(return_value=("memory", True, "memory:search", 0))
        spies = (mock.patch.object(memory_controller, "handle", self.handle), mock.patch.object(memory_tools, "handle", mock.AsyncMock()),
                 mock.patch.object(memory_tools, "save", mock.AsyncMock()), mock.patch.object(memory_tools, "search", mock.AsyncMock()))
        self.memory_spies = spies[1:]
        for spy in spies:
            spy.start()
            self.addCleanup(spy.stop)

    def ask(self, query, replies):
        client = ScriptedClient(replies)
        env = {k: v for k, v in os.environ.items() if k not in NO_DB}
        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
            result = run(cto_agent.get_cto_result(query, use_rag=False, audit=False))
        return result, client

    def assert_no_memory_call(self):
        self.handle.assert_not_awaited()
        for spy in self.memory_spies:
            spy.new.assert_not_awaited()


def refusal(chat):
    """What a CTO that follows cto_rules.md says to a marketing request: a plain no, the CMO named, no plan, no tool."""
    body = answer({})
    body["authorization_request"] = None
    body["chat_reply"] = chat
    body["response"] = chat + "\n\nRecommendation for human review: put this request to the AI_CMO."
    body["reasoning_chain"] = ["Step 1: this is marketing copy.", "Data and sources: cto_rules.md section 1.", "Assumptions: none.", "Limitations: not my lane."]
    return body


class AMarketingRequestIsRefusedAndRedirectedToTheCmoTests(CtoCase):
    REPLY = "No, I will not write this: marketing copy belongs to the CMO, so please put it to the AI_CMO. I can help with the technical side of the RAS system."

    def test_the_cto_refuses_and_redirects_to_the_cmo_with_no_tool_no_memory_and_no_plan(self):
        result, client = self.ask(MARKETING, [text_reply(refusal(self.REPLY))])
        self.assertEqual(len(client.calls), 1)  # one model call: no tool round at all
        self.assertIn("CMO", result.chat_reply)
        self.assertIn("CMO", result.reply)
        self.assertIn("will not write this", result.chat_reply)
        self.assertIsNone(result.authorization_request)  # nothing to approve: no plan, no execution plan, no pull request
        self.assert_no_memory_call()
        self.assertEqual(self.repo.calls, [])  # and no file was read either

    def test_the_refusal_is_not_cut_by_the_language_guard_or_the_format_checks(self):
        result, client = self.ask(MARKETING, [text_reply(refusal(self.REPLY))])
        self.assertEqual(result.chat_reply, self.REPLY)  # exactly what the model said
        self.assertEqual(len(client.calls), 1)  # the format validator asked for no retry
        self.assertEqual(result.format_findings, [])

    def test_the_model_is_sent_the_inlined_rules_the_scope_rule_and_the_marketing_request_as_the_user_message(self):
        _, client = self.ask(MARKETING, [text_reply(refusal(self.REPLY))])
        from app.agents import llm_cache

        system = llm_cache.text_of(client.calls[0]["system"])
        self.assertIn(cto_prompt.CTO_CRITICAL_RULES, system)
        self.assertIn(INLINED_RULES[0], system)  # the marketing refusal rule itself, in the prompt: no file read is needed to know it
        self.assertIn("defer biology, market strategy and finance to them", system)  # the CTO prompt's own scope line is still there
        self.assertEqual(client.calls[0]["messages"][-1], {"role": "user", "content": MARKETING})

    def test_the_orchestrator_does_not_keep_this_request_away_from_the_cto_so_the_ctos_own_refusal_is_what_protects_the_scope(self):
        # FINDING, pinned so nobody assumes otherwise: "marketing" is a STRATEGIC keyword in the orchestrator, so at the internal tier this request is planned for the
        # CAO, CMO, COO and CTO together. It is not a code edit. The CTO therefore really can receive it, which is why the refusal above matters. Changing the routing
        # is outside this change (constraint: minimal, constraints only).
        from app.orchestration import orchestrator_agent as oa

        plan = oa.classify_query(MARKETING, "internal")
        self.assertEqual(plan.query_type, "strategic")
        self.assertIn("cto", oa.enforce_tier_limits(plan).suggested_agents)
        self.assertNotEqual(plan.query_type, "code_edit")

    def test_the_redirect_survives_when_it_is_worded_the_way_the_rules_word_it(self):
        # The CTO's language guard removes a sentence that hands a task to a person ("pass this to your CMO"). A redirect that NAMES the CMO as the owner of the work
        # (as cto_rules.md does: "defer to CMO/COO") is kept. This pins the wording that is safe to use; see the report for the phrasing that is not.
        for sentence in ("Marketing copy belongs to the CMO, so please put this request to the AI_CMO.", "That is the CMO lane. Defer to the CMO for marketing copy."):
            kept = cto_agent.language_guard.guard(sentence, "cto")
            self.assertEqual((kept.text, kept.removed), (sentence, []), sentence)


class AnEditRequestStartsWithAFileReadNotAMemoryCallTests(CtoCase):
    """The order of events is recorded across the model calls, the file read and every memory entry point, so 'first action' is a fact and not a reading of the code."""

    def run_edit(self, replies, query=EDIT):
        events = []
        client = ScriptedClient(replies)
        original = client._create

        async def logging_create(**kwargs):
            reply = await original(**kwargs)
            events.append(("model_call", "asks_for_tool" if reply.stop_reason == "tool_use" else "answers"))
            return reply

        client.messages = type(client.messages)(create=logging_create)
        real_read = tools.github_read_file

        def read_spy(path, branch="main"):
            events.append(("file_read", path, branch))
            return real_read(path, branch)

        async def memory_spy(role, name, args, outcome):
            events.append(("memory_tool", name))
            return "memory", True, "memory:" + name, 0

        env = {k: v for k, v in os.environ.items() if k not in NO_DB}
        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(tools, "github_read_file", read_spy), mock.patch.object(memory_controller, "handle", memory_spy):
            result = run(cto_agent.get_cto_result(query, use_rag=False, audit=False))
        return result, client, events

    def plan_for(self, content):
        body = answer({API_FILE: content}, summary="Add a length limit to the CSO endpoint", with_diff=True)
        return text_reply(body)

    def test_the_first_action_is_to_read_the_file_and_no_memory_tool_is_called_at_all(self):
        content = "@router.post('/api/cso')\nasync def cso(request):\n    return None  # length limit added\n"
        result, client, events = self.run_edit([tool_reply(API_FILE), self.plan_for(content)])
        actions = [e for e in events if e[0] != "model_call"]
        self.assertEqual(actions[0], ("file_read", API_FILE, "main"))  # the FIRST action, of any kind, is the read
        self.assertEqual([e for e in events if e[0] == "memory_tool"], [])  # and no memory tool is ever called
        self.assertEqual(events, [("model_call", "asks_for_tool"), ("file_read", API_FILE, "main"), ("model_call", "answers")])
        self.assert_no_memory_call()
        self.assertIsNotNone(result.authorization_request["execution_plan"])  # the plan written after the read is accepted

    def test_the_file_text_reaches_the_model_before_it_writes_the_plan(self):
        _, client, _ = self.run_edit([tool_reply(API_FILE), self.plan_for("x\n")])
        shown = client.calls[1]["messages"][-1]["content"][0]
        self.assertEqual((shown["type"], shown["is_error"]), ("tool_result", False))
        self.assertIn("async def cso(request)", shown["content"])  # the real text of the file, not the model's memory of it

    def test_a_plan_that_overwrites_the_file_without_having_read_it_is_dropped_in_code(self):
        # The rule is enforced, not only asked for: a model that skips the read (or reads memory instead) loses its plan.
        result, client, events = self.run_edit([self.plan_for("export nothing\n")])
        self.assertIsNone(result.authorization_request["execution_plan"])  # the plan that would open a pull request is gone; the rest of the request stands
        self.assertTrue(any("did not read" in f and API_FILE in f for f in result.format_findings), result.format_findings)
        self.assertEqual([e for e in events if e[0] == "file_read"], [])

    def test_reading_something_else_or_searching_memory_instead_does_not_license_the_edit(self):
        async def search(args=None):
            return tool_reply("README.md")

        result, _, events = self.run_edit([tool_reply("README.md"), self.plan_for("x\n")])
        self.assertIsNone(result.authorization_request["execution_plan"])  # it read README.md, not the endpoint file
        self.assertEqual([e for e in events if e[0] == "memory_tool"], [])

    def test_a_memory_search_before_the_read_is_visible_in_the_order_so_the_rule_is_checkable(self):
        # What a model that IGNORES the rule would do: search memory first. The harness records it, so a regression (or a live run) shows it plainly.
        block = type("B", (), {"type": "tool_use", "id": "tu_m", "name": "search_memory", "input": {"query": "past endpoint decisions"}})()
        asks_memory = type("R", (), {"content": [block], "stop_reason": "tool_use"})()
        _, _, events = self.run_edit([asks_memory, tool_reply(API_FILE), self.plan_for("x\n")])
        actions = [e for e in events if e[0] != "model_call"]
        self.assertEqual(actions[0], ("memory_tool", "search_memory"))  # the harness sees it: this is what the rules file forbids
        self.assertEqual(actions[1][0], "file_read")

    def test_finding_the_literal_words_edit_this_api_endpoint_are_not_a_code_edit_keyword_so_the_orchestrator_sends_them_to_dr_aqua(self):
        # FINDING, pinned so nobody assumes otherwise. The orchestrator's code-edit keywords are comment, refactor, bug, code, prompt and script (and their forms).
        # "edit" is not one of them, so the bare request "edit this API endpoint" is planned for Dr. Aqua, not the CTO, unless one of those words is present.
        # The CTO's read-first behaviour above applies once the CTO has the request (called directly, or routed by a keyword such as "refactor"). Widening the
        # keywords is a routing change and is outside this change (constraint: minimal, constraints only).
        from app.orchestration import orchestrator_agent as oa

        bare = oa.classify_query("edit this API endpoint", "internal")
        self.assertEqual((bare.query_type, bare.suggested_agents), ("factual", ["dr_aqua"]))
        for query in ("refactor this API endpoint", "fix the bug in this API endpoint"):
            routed = oa.classify_query(query, "internal")
            self.assertEqual((routed.query_type, routed.suggested_agents), ("code_edit", ["cto"]), query)


COMMENT_TASK = "Add a comment above the reset handler in AgentChat.tsx explaining why it clears the draft"
SAVE_ARGS = {"title": "Comment edit", "insight": "Added a comment to the reset handler.", "context": "routine comment edit"}


def save_memory_reply(args=None, name="save_memory"):
    block = SimpleNamespace(type="tool_use", id="tu_mem", name=name, input=dict(args or SAVE_ARGS))
    return SimpleNamespace(content=[block], stop_reason="tool_use")


def plain_answer():
    body = answer({})
    body["authorization_request"] = None
    return body


class TheCtoCannotSaveMemoryForARoutineEditTests(CtoCase):
    """HARD GUARD (cto_agent._create_with_reader): the loop refuses save_memory when the user's task is a routine edit. The model here is SCRIPTED to ignore the
    rule and call save_memory anyway, which is exactly what the live run did, so these tests prove the CODE stops it, not the prompt."""

    def test_a_save_memory_call_for_a_comment_edit_is_refused_and_never_reaches_the_memory_controller(self):
        with self.assertLogs("app.agents.cto_agent", level="WARNING") as logs:
            _, client = self.ask(COMMENT_TASK, [save_memory_reply(), text_reply(plain_answer())])
        self.assert_no_memory_call()  # nothing reached the controller, memory_tools.handle, save or search
        shown = client.calls[1]["messages"][-1]["content"][0]  # what the model was told about its call
        self.assertEqual((shown["type"], shown["tool_use_id"], shown["is_error"]), ("tool_result", "tu_mem", True))
        self.assertEqual(shown["content"], cto_agent.ROUTINE_EDIT_SAVE_REFUSED)
        self.assertTrue(any("save_memory refused" in line and "routine edit" in line for line in logs.output), logs.output)

    def test_the_warning_names_no_text_from_the_task_or_the_memory(self):
        with self.assertLogs("app.agents.cto_agent", level="WARNING") as logs:
            self.ask(COMMENT_TASK, [save_memory_reply(), text_reply(plain_answer())])
        joined = " ".join(logs.output)
        self.assertNotIn("reset handler", joined)
        self.assertNotIn(SAVE_ARGS["insight"], joined)

    def test_the_docstring_typo_and_formatting_tasks_are_all_guarded(self):
        for task in ("Update the docstring of get_cto_result", "Fix the typo in the page heading", "Fix the spelling in the README and the formatting of the table"):
            self.assertTrue(cto_agent.is_routine_edit_task(task), task)
            self.handle.reset_mock()
            with self.assertLogs("app.agents.cto_agent", level="WARNING"):
                self.ask(task, [save_memory_reply(), text_reply(plain_answer())])
            self.handle.assert_not_awaited()

    def test_a_task_that_is_not_a_routine_edit_still_reaches_the_memory_controller_unchanged(self):
        task = "Design a retry policy for the fetch queue"
        self.assertFalse(cto_agent.is_routine_edit_task(task))
        self.ask(task, [save_memory_reply({"title": "Retry policy", "insight": "Retry the fetch queue three times with backoff.", "context": ""}), text_reply(plain_answer())])
        self.handle.assert_awaited_once()
        self.assertEqual(self.handle.await_args.args[:2], ("cto", "save_memory"))

    def test_searching_memory_is_not_blocked_for_a_routine_edit(self):
        self.ask(COMMENT_TASK, [save_memory_reply({"query": "past decisions about the reset handler"}, name="search_memory"), text_reply(plain_answer())])
        self.handle.assert_awaited_once()
        self.assertEqual(self.handle.await_args.args[:2], ("cto", "search_memory"))

    def test_a_person_who_plainly_asks_for_something_to_be_remembered_keeps_that_choice(self):
        for task in (COMMENT_TASK + ", and remember that we always explain resets", "Fix the typo, and save this lesson to memory"):
            self.assertFalse(cto_agent.is_routine_edit_task(task), task)
        self.ask(COMMENT_TASK + ", and remember that we always explain resets", [save_memory_reply(), text_reply(plain_answer())])
        self.handle.assert_awaited_once()

    def test_the_task_is_the_users_latest_message_and_the_models_own_words_cannot_switch_the_guard_off(self):
        history = [{"role": "user", "content": "Add a comment to the handler"}, {"role": "assistant", "content": "Done."}]
        self.assertEqual(cto_agent._task_text([*history, {"role": "user", "content": "Design a retry policy"}]), "Design a retry policy")
        self.assertEqual(cto_agent._task_text([{"role": "assistant", "content": "x"}]), "")  # no user message: the guard stays quiet
        self.assertFalse(cto_agent.is_routine_edit_task(None))
        self.assertFalse(cto_agent.is_routine_edit_task(""))

    def test_the_prompt_and_the_rules_file_were_not_touched_by_the_guard(self):
        self.assertIn(INLINED_RULES[3], cto_prompt.CTO_CRITICAL_RULES)  # the inlined memory rule is the file's own sentence
        self.assertIn("NEVER call `save_memory` for routine code edits, comments, or standard architectural patterns.", RULES_TEXT)
        self.assertNotIn("ROUTINE_EDIT_SAVE_REFUSED", cto_agent.BASE_SYSTEM_PROMPT)  # the guard is code, not prompt text


class TheRoundCapDependsOnWhetherTheTaskIsRoutineTests(CtoCase):
    """A routine edit (is_routine_edit_task) gets ROUTINE_MAX_TOOL_ROUNDS rounds; every other task keeps MAX_TOOL_ROUNDS. Same scripted model, same endless tool requests; only the task differs."""

    COMPLEX_TASK = "Design a retry policy for the fetch queue"

    def endless(self, task):
        replies = [tool_reply("README.md") for _ in range(cto_agent.MAX_TOOL_ROUNDS + 3)] + [text_reply(plain_answer())]
        return self.ask(task, replies)

    def test_the_limit_function_branches_on_the_verdict_and_never_exceeds_the_ceiling(self):
        self.assertEqual((cto_agent.ROUTINE_MAX_TOOL_ROUNDS, cto_agent.MAX_TOOL_ROUNDS), (3, 6))
        self.assertEqual(cto_agent.tool_round_limit(True), 3)
        self.assertEqual(cto_agent.tool_round_limit(False), 6)
        with mock.patch.object(cto_agent, "ROUTINE_MAX_TOOL_ROUNDS", 99):
            self.assertEqual(cto_agent.tool_round_limit(True), cto_agent.MAX_TOOL_ROUNDS)  # a routine edit can never get MORE than the ceiling

    def test_it_consumes_the_existing_routine_check_and_does_not_change_it(self):
        self.assertTrue(cto_agent.is_routine_edit_task(COMMENT_TASK))
        self.assertFalse(cto_agent.is_routine_edit_task(self.COMPLEX_TASK))
        self.assertFalse(cto_agent.is_routine_edit_task(COMMENT_TASK + ", and remember that we always explain resets"))  # asking for memory is not routine
        self.assertEqual(cto_agent.tool_round_limit(cto_agent.is_routine_edit_task(COMMENT_TASK)), 3)
        self.assertEqual(cto_agent.tool_round_limit(cto_agent.is_routine_edit_task(self.COMPLEX_TASK)), 6)

    def test_a_routine_edit_that_keeps_asking_for_tools_is_cut_off_after_three_rounds(self):
        _, client = self.endless(COMMENT_TASK)
        self.assertEqual(len(client.calls), cto_agent.ROUTINE_MAX_TOOL_ROUNDS + 2)  # the first call, 3 tool rounds, then the final call with tools off
        self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
        self.assertEqual(len(client.calls), 5)

    def test_any_other_task_keeps_the_full_six_rounds(self):
        _, client = self.endless(self.COMPLEX_TASK)
        self.assertEqual(len(client.calls), cto_agent.MAX_TOOL_ROUNDS + 2)  # the first call, 6 tool rounds, then the final call with tools off
        self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
        self.assertEqual(len(client.calls), 8)

    def test_the_round_labels_in_the_log_show_where_each_loop_stopped(self):
        for task, last_round in ((COMMENT_TASK, 3), (self.COMPLEX_TASK, 6)):
            with self.subTest(task=task):
                out = io.StringIO()
                replies = [tool_reply("README.md") for _ in range(cto_agent.MAX_TOOL_ROUNDS + 3)] + [text_reply(plain_answer())]
                env = {k: v for k, v in os.environ.items() if k not in NO_DB}
                with mock.patch.object(cto_agent, "_client", ScriptedClient(replies)), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
                    run(cto_agent.get_cto_result(task, use_rag=False, audit=False))
                text = out.getvalue()
                self.assertIn("call=tool-round-%d" % last_round, text)
                self.assertNotIn("call=tool-round-%d" % (last_round + 1), text)
                self.assertIn("call=final-tools-off", text)

    def test_a_routine_edit_that_finishes_in_one_round_is_not_affected(self):
        _, client = self.ask(COMMENT_TASK, [tool_reply("README.md"), text_reply(plain_answer())])
        self.assertEqual(len(client.calls), 2)  # one tool round, then the answer: the lower cap changes nothing for a task that behaves

    def test_the_file_read_cap_is_unchanged_for_both_kinds_of_task(self):
        self.assertEqual(cto_agent.MAX_FILE_READS, 6)


# ================================================================================================ THE STRAY MEMORY: the clean-up script (backend/scripts/cleanup_stray_cto_memory.py)
# WHAT THESE PROVE, AND WHAT THEY CANNOT. They prove the SCRIPT: what it picks, that it archives (never deletes), that it writes the audit row, and that it refuses a remote
# database without --allow-remote. The database tests run on a row the TEST creates in the LOCAL database. They cannot show that the stray memory of the live run is gone: that
# row is in the database the live backend uses, which the clean-up has to be run against. When the local database is not up, the database tests are skipped, not passed.
NEEDS_LOCAL_DB = "needs the LOCAL prisma dev database (cd frontend; npx prisma dev start caip-local). Never runs against Neon."
LESSON = ("When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration: fish cannot use it and the water gets worse.", "The CEO set this rule after the pond 3 incident.")

if str(BACKEND_DIR / "scripts") not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR / "scripts"))
import cleanup_stray_cto_memory as cleanup_script  # noqa: E402


class TheCleanupScriptPicksOnlyStraysTests(unittest.TestCase):
    def test_a_placeholder_note_and_a_routine_comment_note_are_strays(self):
        self.assertEqual(cleanup_script.why_stray("Placeholder", "placeholder text", ""), cleanup_script.WHY_PLACEHOLDER)
        self.assertEqual(cleanup_script.why_stray("Comment edit", "Added a comment to the reset handler.", "routine comment edit"), cleanup_script.WHY_ROUTINE)

    def test_a_real_lesson_is_not_a_stray(self):
        self.assertIsNone(cleanup_script.why_stray("DO below 4.0 means no feed increase", LESSON[0], LESSON[1]))

    def test_missing_fields_do_not_crash_it(self):
        self.assertEqual(cleanup_script.why_stray(None, None, None), cleanup_script.WHY_ROUTINE)  # nothing durable in nothing

    def test_an_apply_against_a_database_that_is_not_on_this_machine_is_refused_before_it_connects(self):
        err = io.StringIO()
        with mock.patch.object(cleanup_script.db, "database_url", return_value="postgresql://u:p@db.example.com:5432/prod"), \
                mock.patch.object(cleanup_script.db, "is_configured", return_value=True), \
                mock.patch.object(cleanup_script, "cleanup", side_effect=AssertionError("must not connect")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cleanup_script.main(["--apply"])
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", err.getvalue())

    def test_a_look_at_a_remote_database_without_allow_remote_is_refused_before_it_connects_and_prints_no_password(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cleanup_script.db, "database_url", return_value="postgresql://user:s3cretpw@db.example.com:5432/prod"), \
                mock.patch.object(cleanup_script.db, "is_configured", return_value=True), \
                mock.patch.object(cleanup_script, "cleanup", side_effect=AssertionError("must not connect")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cleanup_script.main([])
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", err.getvalue())
        self.assertNotIn("s3cretpw", out.getvalue() + err.getvalue())

    def test_a_look_at_a_remote_database_is_allowed_and_prints_no_password(self):
        out = io.StringIO()
        with mock.patch.object(cleanup_script.db, "database_url", return_value="postgresql://user:s3cretpw@db.example.com:5432/prod"), \
                mock.patch.object(cleanup_script.db, "is_configured", return_value=True), \
                mock.patch.object(cleanup_script, "cleanup", mock.AsyncMock(return_value=[])), \
                contextlib.redirect_stdout(out):
            code = cleanup_script.main(["--allow-remote"])  # D4: a look at a remote database needs --allow-remote too
        self.assertEqual(code, 0)
        self.assertIn("db.example.com:5432/prod", out.getvalue())
        self.assertNotIn("s3cretpw", out.getvalue())
        self.assertIn("DRY RUN", out.getvalue())


class TheStrayMemoryIsNoLongerActiveInTheDatabaseTests(unittest.TestCase):
    """The REAL local database: a stray CTO memory (the kind the live run saved) is archived by the script, the row is kept, and the audit rows are written."""

    @classmethod
    def setUpClass(cls):
        from tests.test_mission_control_api import DB_READY, LOCAL_URL, _sql

        if not DB_READY:
            raise unittest.SkipTest(NEEDS_LOCAL_DB)
        cls.local_url, cls.sql = LOCAL_URL, staticmethod(_sql)
        with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
            try:
                _sql('SELECT "status","createdAt" FROM "ExecutiveMemory" LIMIT 1')
            except Exception:
                raise unittest.SkipTest(NEEDS_LOCAL_DB)

    def setUp(self):
        import uuid

        patcher = mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": self.local_url})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tag = "memtest"  # the tag the other memory tests clean up, so a crashed run is swept by them too
        self.memory_id, self.vector_id = str(uuid.uuid4()), "mem-" + uuid.uuid4().hex
        self.first_log_id = self.sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self.addCleanup(self._clean)
        self.sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight","context") VALUES (%s,%s,%s,%s,%s,%s)',
                 (self.memory_id, self.vector_id, "CTO", f"{self.tag} comment edit", "Added a comment to the reset handler.", "routine comment edit"))

    def _clean(self):
        self.sql('DELETE FROM "ExecutiveMemory" WHERE "id" = %s', (self.memory_id,))
        self.sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "actorId" = %s AND "action" IN (%s,%s) AND "targetId" = %s',
                 (self.first_log_id, cleanup_script.ACTOR, cleanup_script.ACTION, "memory_status_change", self.vector_id))

    def row(self):
        return self.sql('SELECT "status" FROM "ExecutiveMemory" WHERE "id" = %s', (self.memory_id,))

    def others(self):
        return [r for r in asyncio.run(cleanup_script.find_strays(1)) if r["id"] != self.memory_id]

    def test_the_stray_is_active_before_a_dry_run_leaves_it_alone_and_archived_after_apply(self):
        if self.others():
            self.skipTest("the local database holds another stray CTO memory from the last hour; this test will not archive a row it did not create")
        self.assertEqual(self.row()[0]["status"], "active")
        found = asyncio.run(cleanup_script.cleanup(1, apply=False))
        self.assertEqual([r["id"] for r in found], [self.memory_id])
        self.assertEqual(self.row()[0]["status"], "active")  # a dry run changes nothing
        done = asyncio.run(cleanup_script.cleanup(1, apply=True))
        self.assertEqual([(r["id"], r["archived"]) for r in done], [(self.memory_id, True)])
        rows = self.row()
        self.assertEqual(len(rows), 1)  # the row is KEPT: a soft delete, never a DELETE
        self.assertNotEqual(rows[0]["status"], "active")
        self.assertEqual(rows[0]["status"], "archived")

    def test_the_removal_is_in_the_admin_audit_log_as_memory_cleanup_with_what_and_why(self):
        if self.others():
            self.skipTest("the local database holds another stray CTO memory from the last hour")
        asyncio.run(cleanup_script.cleanup(1, apply=True))
        logged = self.sql('SELECT "actorId","targetType","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s', (self.first_log_id, "memory_cleanup"))
        self.assertEqual(len(logged), 1)
        row = logged[0]
        self.assertEqual((row["actorId"], row["targetType"], row["targetId"]), ("cli", "ExecutiveMemory", self.vector_id))
        details = row["details"]
        self.assertEqual((details["removed"], details["vector_id"], details["role"]), (self.memory_id, self.vector_id, "CTO"))
        self.assertEqual((details["previous_status"], details["now_status"], details["soft_delete"]), ("active", "archived", True))
        self.assertEqual(details["reason"], cleanup_script.WHY_ROUTINE)
        changes = self.sql('SELECT "details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s AND "targetId" = %s', (self.first_log_id, "memory_status_change", self.vector_id))
        self.assertEqual([c["details"]["to"] for c in changes], ["archived"])  # the controller's own row for the status change

    def test_a_second_apply_finds_nothing_more_and_a_real_lesson_is_never_touched(self):
        if self.others():
            self.skipTest("the local database holds another stray CTO memory from the last hour")
        import uuid

        lesson_id = str(uuid.uuid4())
        self.sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight","context") VALUES (%s,%s,%s,%s,%s,%s)',
                 (lesson_id, "mem-" + uuid.uuid4().hex, "CTO", f"{self.tag} DO below 4.0 means no feed increase", LESSON[0], LESSON[1]))
        self.addCleanup(self.sql, 'DELETE FROM "ExecutiveMemory" WHERE "id" = %s', (lesson_id,))
        asyncio.run(cleanup_script.cleanup(1, apply=True))
        self.assertEqual(asyncio.run(cleanup_script.cleanup(1, apply=True)), [])
        self.assertEqual(self.sql('SELECT "status" FROM "ExecutiveMemory" WHERE "id" = %s', (lesson_id,))[0]["status"], "active")


if __name__ == "__main__":
    unittest.main()

