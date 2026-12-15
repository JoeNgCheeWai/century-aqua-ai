"""
Integration tests for the STRATEGIC LAYER (app/orchestration/strategic_layer.py): the Strategic Framework and the Universal Tone Polisher wired into the CTO, COO, CoS, CAO and CMO.

    cd backend; python -m unittest tests.test_strategic_integration

The REAL agent functions run (get_cto_result, get_coo_result, get_cao_result, get_cmo_result, get_cos_result), with fakes only at the boundaries: the Anthropic client (one fake per agent, recording every call), the
strategic-principles lookup (get_strategic_framework, so a test controls what is "found") and the polisher's Haiku (a scripted client). No network, no real model, no database. What is proven:
  1. a strategy or planning question calls get_strategic_framework with the question and the agent's own role, and the principles reach the agent's system prompt AFTER the cached prefix; a routine code edit and a
     plain factual question do not;
  2. the agent's raw output is what the polisher is given, and the polished text is what the user gets;
  3. the polisher runs ONCE per final answer, however many tool rounds the agent used (the CTO's real tool loop is exercised);
  4. is_report=True (a report, a cross-check, a consultation sub-task, a review) bypasses the lookup AND the polish;
  5. the final text is plain, friendly and passes validate_tone, and code-written notes (the review line, the authorization summary) are never rewritten;
  6. with ENABLE_STRATEGIC_LAYER off (the default) NOTHING changes: no prompt text, no lookup, no polish;
  7. any failure leaves the answer as the agent wrote it.
NOT proven here: a real model. The polished text is SCRIPTED, so these tests show the wiring and the safeguards, not that real Haiku writes friendly text.
"""

import asyncio
import contextlib
import io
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

from app.agents import cao_agent, cmo_agent, coo_agent, cos_agent, cto_agent, exec_checks, llm_cache  # noqa: E402
from app.governance import strategic_framework, tone_polisher  # noqa: E402
from app.orchestration import strategic_layer as sl  # noqa: E402
from tests.test_cmo_agent import PUBLISH_ANSWER, PUBLISH_QUERY  # noqa: E402
from tests.test_cos_endpoint import no_knowledge  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, text_reply, tool_reply  # noqa: E402

REAL_POLISH = tone_polisher.polish_to_universal_tone  # captured at import, before any test replaces it
ON = {"ENABLE_STRATEGIC_LAYER": "true"}
STRATEGIC_QUESTION = "How can we reduce operational costs next year without hurting fish welfare?"
CODE_EDIT = "Add a comment above the reset handler"
FACTUAL = "What does RAS stand for?"
CLIPPED = ("Per the CTO analysis we must leverage the four-layer architecture to defend against attacks and optimize our posture. The enemy cannot predict a rule that keeps moving, "
           "so unpredictability is our victory condition. Confidence: 80%.")
PLAIN = "Good news. Your messages go through four separate checks, and the checks quietly change over time, so nobody can learn a pattern to slip past. I'm 80% confident in this."
RAW_CHAT = CLIPPED
STRIPPED_CHAT = CLIPPED.replace(" Confidence: 80%.", "")  # the CTO and CoS strip the confidence tail from the chat reply (existing code) before the polisher sees it
PRINCIPLES = [{"id": "sun_tzu_ch6_expert_defense", "principle": "善攻者", "source": "Sun Tzu, The Art of War, Chapter 6", "core_wisdom": "True security comes from unpredictability.",
               "business_mapping": {"CTO": "Layer the defenses so no single fixed rule decides alone."}, "communication_rule": "Explain this in plain, friendly language.", "domain": ["cybersecurity"], "score": 0.6}]


def run(coro):
    return asyncio.run(coro)


def answer_json(response="A solid plan: start with feed efficiency.\n\nRecommendation for human review: your decision. Confidence: 80%.", chat_reply=RAW_CHAT, **extra):
    return json.dumps({"response": response, "reasoning_chain": ["Step 1: look at feed.", "Data and sources: general knowledge.", "Assumptions: none.", "Limitations: not measured."], "scenarios": None,
                       "pre_consultation_requests": {"coo_query": None, "cto_query": None}, "chat_reply": chat_reply, "authorization_request": None, **extra})


class SimpleClient:
    """An Anthropic-style async client for the CAO, COO and CMO: always answers ``text``; every call is recorded."""

    def __init__(self, text=None):
        self.text, self.calls = text if text is not None else answer_json(), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=0))


class FakePolisher:
    """Stands in for polish_to_universal_tone: records every call and answers with ``reply`` (a str, or a function of the text, or an Exception to raise)."""

    def __init__(self, reply=PLAIN):
        self.reply, self.calls = reply, []

    async def __call__(self, response, agent_role, context=None, *, is_report=False, client=None):
        self.calls.append({"response": response, "role": agent_role, "context": context, "is_report": is_report})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply(response) if callable(self.reply) else self.reply


class Lookup:
    """Stands in for get_strategic_framework: records every call and returns ``found`` (or raises)."""

    def __init__(self, found=None):
        self.found, self.calls = PRINCIPLES if found is None else found, []

    async def __call__(self, context, agent_role, top_k=2):
        self.calls.append({"context": context, "role": agent_role, "top_k": top_k})
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


AGENTS = {
    "cao": (cao_agent, cao_agent.get_cao_result, {"use_rag": False, "audit": False}),
    "coo": (coo_agent, coo_agent.get_coo_result, {"use_rag": False, "audit": False}),
    "cmo": (cmo_agent, cmo_agent.get_cmo_result, {"use_rag": False, "audit": False}),
}


class LayerCase(unittest.TestCase):
    """The layer ON by default, a fake polisher and lookup, and a fake Anthropic client per agent; everything undone after each test."""

    env = ON

    def setUp(self):
        self.polisher, self.lookup = FakePolisher(), Lookup()
        env = {k: v for k, v in os.environ.items() if k not in ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "ENABLE_STRATEGIC_LAYER")}
        for patcher in (mock.patch.dict(os.environ, {**env, **self.env}, clear=True), mock.patch.object(tone_polisher, "polish_to_universal_tone", self.polisher),
                        mock.patch.object(strategic_framework, "get_strategic_framework", self.lookup)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, agent, query=STRATEGIC_QUESTION, text=None, **kwargs):
        """(result, client) after one REAL answer from ``agent`` (cao, coo, cmo)."""
        module, function, base = AGENTS[agent]
        client = SimpleClient(text)
        with mock.patch.object(module, "_client", client):
            return run(function(query, **{**base, **kwargs})), client

    def ask_cto(self, replies, query=STRATEGIC_QUESTION, **kwargs):
        client = ScriptedClient(replies)
        with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            return run(cto_agent.get_cto_result(query, use_rag=False, audit=False, **kwargs)), client

    def ask_cos(self, query=STRATEGIC_QUESTION, text="Hold the hire for now. Confidence: 70%.", **kwargs):
        client = SimpleClient(text)
        with mock.patch.object(cos_agent, "_client", client), mock.patch.object(cos_agent, "with_cross_domain_knowledge", no_knowledge):
            return run(cos_agent.get_cos_result(query, user_id="u", audit=False, **kwargs)), client

    @staticmethod
    def system_of(client, index=0):
        return llm_cache.text_of(client.calls[index]["system"])


class StepATests(LayerCase):
    """A strategy or planning question calls get_strategic_framework, with the question and the agent's own role."""

    def test_each_agent_asks_for_its_own_roles_principles(self):
        for agent in ("cao", "coo", "cmo"):
            self.lookup.calls.clear()
            self.ask(agent)
            self.assertEqual([(c["role"], c["context"]) for c in self.lookup.calls], [(agent, STRATEGIC_QUESTION)], agent)
        self.lookup.calls.clear()
        self.ask_cto([text_reply(answer_json())])
        self.ask_cos()
        self.assertEqual([c["role"] for c in self.lookup.calls], ["cto", "cos"])

    def test_the_lookup_asks_for_two_principles(self):
        self.ask("cao")
        self.assertEqual(self.lookup.calls[0]["top_k"], 2)

    def test_a_routine_code_edit_and_a_plain_factual_question_do_not_call_it(self):
        for query in (CODE_EDIT, FACTUAL, "Refactor the script", "hi"):
            self.lookup.calls.clear()
            self.ask("coo", query)
            self.assertEqual(self.lookup.calls, [], query)

    def test_the_orchestrators_strategic_and_analytical_classes_call_it(self):
        for query in ("Evaluate the 5-year market expansion viability for tilapia", "Compare the risks of RAS and flow-through", "Assess our biosecurity"):
            self.lookup.calls.clear()
            self.ask("cao", query)
            self.assertEqual(len(self.lookup.calls), 1, query)

    def test_needs_strategic_context_is_free_deterministic_and_never_raises(self):
        for query, expected in ((STRATEGIC_QUESTION, True), (CODE_EDIT, False), (FACTUAL, False), ("Should we expand?", True), ("", False), (None, False), (5, False), ("   ", False)):
            self.assertIs(sl.needs_strategic_context(query), expected, repr(query))
        with mock.patch("app.orchestration.orchestrator_agent.classify_query", side_effect=RuntimeError("boom")):
            self.assertTrue(sl.needs_strategic_context("How can we reduce costs?"))
            self.assertFalse(sl.needs_strategic_context(FACTUAL))


class StepBTests(LayerCase):
    """The principles' plain text is appended to THIS turn's system prompt, after the cached prefix, and never the classical wording."""

    def test_the_principles_and_the_instruction_reach_the_system_prompt_of_every_agent(self):
        clients = [self.ask(agent)[1] for agent in ("cao", "coo", "cmo")] + [self.ask_cto([text_reply(answer_json())])[1], self.ask_cos()[1]]
        for client in clients:
            system = self.system_of(client)
            self.assertIn(sl.INSTRUCTION, system)
            self.assertIn(sl.BLOCK_HEADER, system)
            self.assertIn("True security comes from unpredictability.", system)
            self.assertIn("Layer the defenses so no single fixed rule decides alone.", system)

    def test_the_brief_instruction_is_word_for_word(self):
        self.assertEqual(sl.INSTRUCTION, "You have access to strategic frameworks. Use them to inform your reasoning. Your final output to the user will be automatically polished into plain, friendly language. "
                                         "Do not attempt to use jargon or complex metaphors in your raw output, as they will be stripped.")

    def test_the_classical_wording_and_the_source_never_reach_the_agent(self):
        system = self.system_of(self.ask("cao")[1])
        for left_out in ("善攻者", "Sun Tzu", "Art of War", "Chapter 6"):
            self.assertNotIn(left_out, system)

    def test_the_block_comes_after_the_cached_prefix_so_the_prompt_cache_is_untouched(self):
        for agent_module, client in ((cao_agent, self.ask("cao")[1]), (coo_agent, self.ask("coo")[1]), (cmo_agent, self.ask("cmo")[1])):
            system = self.system_of(client)
            self.assertTrue(system.startswith(agent_module.BASE_SYSTEM_PROMPT), agent_module.__name__)
            self.assertLess(len(agent_module.BASE_SYSTEM_PROMPT), system.index(sl.BLOCK_HEADER))
        self.assertTrue(self.system_of(self.ask_cos()[1]).startswith(cos_agent.BASE_SYSTEM_PROMPT))

    def test_the_instruction_is_not_in_the_static_prompt_the_cache_keys_on(self):
        for module in (cao_agent, coo_agent, cmo_agent, cto_agent, cos_agent):
            self.assertNotIn(sl.INSTRUCTION, module.BASE_SYSTEM_PROMPT, module.__name__)

    def test_a_question_that_needs_no_strategy_still_gets_the_instruction_but_no_principles(self):
        system = self.system_of(self.ask("cao", FACTUAL)[1])
        self.assertIn(sl.INSTRUCTION, system)
        self.assertNotIn(sl.BLOCK_HEADER, system)
        self.assertEqual(self.lookup.calls, [])

    def test_when_nothing_is_found_the_instruction_is_still_there_and_the_block_is_not(self):
        self.lookup.found = []
        system = self.system_of(self.ask("cao")[1])
        self.assertIn(sl.INSTRUCTION, system)
        self.assertNotIn(sl.BLOCK_HEADER, system)

    def test_the_agent_still_gets_the_constitution_first_and_its_own_prompt(self):
        system = self.system_of(self.ask("coo")[1])
        self.assertTrue(system.startswith("EXECUTIVE CONSTITUTION"))
        self.assertIn(coo_agent.COO_SYSTEM_PROMPT[:80], system)


class StepCTests(LayerCase):
    """The agent's raw output goes to polish_to_universal_tone, and the polished text is what the user gets."""

    def test_the_raw_chat_reply_is_what_the_polisher_is_given_for_every_agent(self):
        for agent in ("cao", "coo", "cmo"):
            self.polisher.calls.clear()
            self.ask(agent)
            (call,) = self.polisher.calls
            self.assertEqual((call["response"], call["role"], call["is_report"]), (RAW_CHAT, agent, False), agent)
            self.assertIn(STRATEGIC_QUESTION, call["context"])
            self.assertIn("True security comes from unpredictability.", call["context"])
        self.polisher.calls.clear()
        self.ask_cto([text_reply(answer_json())])
        self.assertEqual([(c["response"], c["role"]) for c in self.polisher.calls], [(STRIPPED_CHAT, "cto")])

    def test_the_polished_text_is_what_the_user_gets_as_the_chat_reply(self):
        for agent in ("cao", "coo", "cmo"):
            result, _ = self.ask(agent)
            self.assertEqual(result.chat_reply, PLAIN, agent)
        self.assertEqual(self.ask_cto([text_reply(answer_json())])[0].chat_reply, PLAIN)

    def test_the_audited_full_response_is_left_as_the_model_wrote_it(self):
        result, _ = self.ask("cao")
        self.assertIn("A solid plan: start with feed efficiency.", result.reply)
        self.assertNotIn(PLAIN, result.reply)

    def test_with_no_chat_reply_the_body_is_polished_instead(self):
        for agent in ("cao", "coo", "cmo"):
            self.polisher.calls.clear()
            self.polisher.reply = lambda text: "Plain body. " + text.split(".")[0]
            result, _ = self.ask(agent, text=answer_json(response="We must leverage the plan.\n\nRecommendation for human review: yours.", chat_reply=""))
            self.assertEqual(len(self.polisher.calls), 1, agent)
            self.assertTrue(self.polisher.calls[0]["response"].startswith("We must leverage the plan."), agent)
            self.assertTrue(result.reply.startswith("Plain body."), agent)

    def test_the_polisher_runs_after_the_model_so_it_never_sees_a_prompt(self):
        self.ask("cao")
        self.assertNotIn("EXECUTIVE CONSTITUTION", self.polisher.calls[0]["response"])

    def test_the_cos_chat_text_is_polished_and_its_audited_text_is_not(self):
        result, _ = self.ask_cos(text="We must leverage the plan. Confidence: 70%.")
        self.assertEqual(self.polisher.calls[0]["role"], "cos")
        self.assertEqual(result.chat_reply, PLAIN)
        self.assertIn("We must leverage the plan.", result.reply)


class OncePerAnswerTests(LayerCase):
    """The polisher is called once per FINAL answer, never per tool call, so Haiku is not paid for every round."""

    READ = "frontend/src/components/mc/AgentChat.tsx"

    def test_a_cto_answer_with_tool_rounds_polishes_exactly_once(self):
        result, client = self.ask_cto([tool_reply(self.READ), tool_reply(self.READ), text_reply(answer_json())])
        self.assertGreaterEqual(len(client.calls), 3)  # two tool rounds and the final answer: the real loop ran
        self.assertEqual(len(self.polisher.calls), 1)
        self.assertEqual(self.polisher.calls[0]["response"], STRIPPED_CHAT)
        self.assertEqual(result.chat_reply, PLAIN)

    def test_the_lookup_is_also_asked_once_per_answer_not_per_round(self):
        self.ask_cto([tool_reply(self.READ), text_reply(answer_json())])
        self.assertEqual(len(self.lookup.calls), 1)

    def test_the_system_prompt_is_the_same_on_every_round_so_the_cache_prefix_holds(self):
        _, client = self.ask_cto([tool_reply(self.READ), text_reply(answer_json())])
        self.assertEqual(self.system_of(client, 0), self.system_of(client, 1))

    def test_a_format_retry_inside_the_cto_does_not_add_a_second_polish(self):
        self.ask_cto([text_reply(answer_json(chat_reply="word " * 400)), text_reply(answer_json())])
        self.assertEqual(len(self.polisher.calls), 1)

    def test_the_tool_loop_code_never_touches_the_layer(self):
        for name in ("exec_tools.py", "cto_tools.py", "tools.py"):
            source = (BACKEND_DIR / "app" / "agents" / name).read_text(encoding="utf-8")
            self.assertNotIn("strategic_layer", source, name)
            self.assertNotIn("polish_", source, name)


class IsReportTests(LayerCase):
    """is_report=True bypasses the lookup AND the polish: a report, a cross-check, a consultation sub-task, a review."""

    def test_the_layer_functions_do_nothing_for_a_report(self):
        system, principles = run(sl.with_strategic_context("SYSTEM", STRATEGIC_QUESTION, "cto", is_report=True))
        self.assertEqual((system, principles, self.lookup.calls), ("SYSTEM", "", []))
        self.assertEqual(run(sl.polish_reply("We must leverage it.", "cto", STRATEGIC_QUESTION, is_report=True)), "We must leverage it.")
        self.assertEqual(run(sl.polish_answer("body", "chat", "cto", "q", is_report=True)), ("body", "chat", ""))
        self.assertEqual(self.polisher.calls, [])

    def test_an_agent_called_without_its_tools_is_never_polished_and_gets_no_principles(self):
        for agent, kwargs in (("cao", {"tools": False}), ("coo", {"tools": False}), ("cmo", {"images": False})):
            self.polisher.calls.clear()
            self.lookup.calls.clear()
            result, client = self.ask(agent, **kwargs)
            self.assertEqual((self.polisher.calls, self.lookup.calls), ([], []), agent)
            self.assertNotIn(sl.INSTRUCTION, self.system_of(client), agent)
            self.assertEqual(result.chat_reply, RAW_CHAT, agent)

    def test_a_cross_check_review_through_the_answer_functions_is_never_polished(self):
        verdict = json.dumps({"valid": True, "reasoning": "Operationally feasible.", "confidence": 0.9, "constitutional_alignment": "aligned"})
        for module, function in ((cao_agent, cao_agent.get_cao_answer), (coo_agent, coo_agent.get_coo_answer), (cmo_agent, cmo_agent.get_cmo_answer)):
            with mock.patch.object(module, "_client", SimpleClient(verdict)):
                reply = run(function(STRATEGIC_QUESTION, use_rag=False, audit=False))
            self.assertIs(json.JSONDecoder().raw_decode(reply)[0]["valid"], True, module.__name__)  # the verdict is still the first JSON object, untouched (the framing note follows it: existing behaviour)
        with mock.patch.object(cto_agent, "_client", ScriptedClient([text_reply(verdict)])), contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(json.JSONDecoder().raw_decode(run(cto_agent.get_cto_answer(STRATEGIC_QUESTION, use_rag=False, audit=False)))[0]["valid"], True)
        self.assertEqual((self.polisher.calls, self.lookup.calls), ([], []))

    def test_the_real_polisher_given_is_report_makes_no_model_call_at_all(self):
        class Trap:
            calls = []
            messages = SimpleNamespace(create=lambda **kw: Trap.calls.append(kw))

        text = "EXECUTIVE SUMMARY. We must leverage it."
        self.assertEqual(run(REAL_POLISH(text, "cto", None, is_report=True, client=Trap())), text)
        self.assertEqual(Trap.calls, [])


class ToneTests(LayerCase):
    """The final returned string is friendly, plain and free of flagged jargon and metaphors."""

    def test_the_final_chat_reply_of_every_agent_passes_validate_tone(self):
        self.assertFalse(tone_polisher.validate_tone(RAW_CHAT)["is_appropriate"])  # the raw output is full of both
        for agent in ("cao", "coo", "cmo"):
            check = tone_polisher.validate_tone(self.ask(agent)[0].chat_reply)
            self.assertTrue(check["is_appropriate"], (agent, check["issues"]))
            self.assertEqual(check["score"], 1.0)
        check = tone_polisher.validate_tone(self.ask_cto([text_reply(answer_json())])[0].chat_reply)
        self.assertTrue(check["is_appropriate"], check["issues"])

    def test_the_final_string_is_free_of_every_flagged_word_from_the_raw_output(self):
        final = self.ask("coo")[0].chat_reply.lower()
        for word in ("leverage", "optimize", "defend", "attack", "enemy", "victory", "must"):
            self.assertNotIn(word, final)

    def test_a_polished_text_that_still_scores_under_point_eight_is_returned_with_one_warning(self):
        self.polisher.reply = "We must leverage this paradigm to optimize and streamline the battle plan."
        with self.assertLogs(sl.logger, level="WARNING") as logged:
            result, _ = self.ask("cao")
        self.assertEqual(result.chat_reply, self.polisher.reply)  # still returned: the model-based polisher is the primary guard
        warnings = [r for r in logged.records if "tone issue" in r.getMessage()]
        self.assertEqual(len(warnings), 1)
        self.assertNotIn("paradigm", warnings[0].getMessage())  # counts only, never the text
        self.assertIn("score 0.", warnings[0].getMessage())

    def test_a_polished_text_that_scores_at_or_above_point_eight_logs_nothing(self):
        self.polisher.reply = "We must plan this together."  # one issue: 0.8 exactly
        self.assertEqual(tone_polisher.validate_tone(self.polisher.reply)["score"], 0.8)
        with self.assertNoLogs(sl.logger, level="WARNING"):
            self.ask("cao")

    def test_the_threshold_is_point_eight(self):
        self.assertEqual(sl.MIN_TONE_SCORE, 0.8)


class CodeWrittenNotesTests(LayerCase):
    """What CODE adds (the review line, the authorization summary, the diagnostic block) is appended AFTER the polish and is never handed to a model."""

    def test_the_review_line_added_by_code_is_not_in_the_polished_text_and_is_still_on_the_reply(self):
        result, _ = self.ask("cao", text=answer_json(response="Build three new ponds.", chat_reply=RAW_CHAT))
        self.assertIn("Recommendation for human review:", result.reply)  # code added it (the model left it out)
        for call in self.polisher.calls:
            self.assertNotIn("Recommendation for human review", call["response"])

    def test_when_the_body_is_polished_the_review_line_is_looked_for_in_the_polished_words(self):
        self.polisher.reply = "A plain body that the model rewrote."  # the rewrite dropped the review line
        result, _ = self.ask("cao", text=answer_json(response="Build ponds.\n\nRecommendation for human review: yours.", chat_reply=""))
        self.assertEqual(result.reply.count("Recommendation for human review:"), 1)  # code put it back: the reader always sees it
        self.assertTrue(result.reply.startswith("A plain body"))

    def test_an_authorization_summary_written_by_code_is_never_given_to_the_polisher(self):
        # the CMO's real publishing answer (tests/test_cmo_agent.PUBLISH_ANSWER): the model writes a request, CODE hardens it and writes the plain-text summary appended to the reply
        no_self_check = mock.patch.dict(exec_checks.CHECKS, {"cmo": lambda request, outcome: exec_checks.Check(True, ["(self-check off in this test)"], [], [])})  # as test_cmo_agent does: it is not what is tested here
        with no_self_check:
            result, _ = self.ask("cmo", query=PUBLISH_QUERY, text=json.dumps({**PUBLISH_ANSWER, "chat_reply": RAW_CHAT}))
        self.assertIsNotNone(result.authorization_request)
        self.assertEqual(result.authorization_request["status"], "pending_human_approval")  # hardened by code, not the model's "approved"
        self.assertEqual(self.polisher.calls[0]["response"], RAW_CHAT)
        for call in self.polisher.calls:
            self.assertNotIn("pending_human_approval", call["response"])
            self.assertNotIn("authorization request", call["response"].lower())
        self.assertIn("AUTHORIZATION REQUEST (pending human approval; nothing has been published or executed)", result.reply)  # the code-written summary is on the reply, untouched by any rewrite
        self.assertNotIn("AUTHORIZATION REQUEST", self.polisher.calls[0]["response"])


class SwitchOffTests(LayerCase):
    """With ENABLE_STRATEGIC_LAYER off (the default) NOTHING changes: no prompt text, no lookup, no polish."""

    env = {}

    def test_the_layer_is_off_by_default_and_for_anything_but_a_yes(self):
        self.assertFalse(sl.enabled())
        for value in ("", "false", "0", "no", "off", "maybe", "TRUEISH"):
            with mock.patch.dict(os.environ, {"ENABLE_STRATEGIC_LAYER": value}):
                self.assertFalse(sl.enabled(), value)
        for value in ("true", "TRUE", " on ", "1", "yes"):
            with mock.patch.dict(os.environ, {"ENABLE_STRATEGIC_LAYER": value}):
                self.assertTrue(sl.enabled(), value)

    def test_off_means_no_lookup_no_polish_and_a_prompt_exactly_as_before(self):
        for agent in ("cao", "coo", "cmo"):
            result, client = self.ask(agent)
            system = self.system_of(client)
            self.assertNotIn(sl.INSTRUCTION, system, agent)
            self.assertNotIn(sl.BLOCK_HEADER, system, agent)
            self.assertEqual(result.chat_reply, RAW_CHAT, agent)
        _, cto_client = self.ask_cto([text_reply(answer_json())])
        _, cos_client = self.ask_cos()
        for client in (cto_client, cos_client):
            self.assertNotIn(sl.INSTRUCTION, self.system_of(client))
        self.assertEqual((self.lookup.calls, self.polisher.calls), ([], []))

    def test_off_the_layer_functions_return_their_inputs_untouched(self):
        self.assertEqual(run(sl.with_strategic_context("SYSTEM", STRATEGIC_QUESTION, "cto")), ("SYSTEM", ""))
        self.assertEqual(run(sl.polish_reply("text", "cto", "q")), "text")
        self.assertEqual(run(sl.polish_answer("body", "chat", "cto", "q")), ("body", "chat", ""))

    def test_the_example_env_file_ships_it_off(self):
        self.assertIn("ENABLE_STRATEGIC_LAYER=false", (BACKEND_DIR / ".env.example").read_text(encoding="utf-8"))


class FailOpenTests(LayerCase):
    """Any failure leaves the answer as the agent wrote it: a lookup or a polisher problem never costs a user their answer."""

    def test_a_lookup_that_raises_leaves_the_agent_answering_without_principles(self):
        self.lookup.found = RuntimeError("pinecone down")
        with self.assertLogs(sl.logger, level="WARNING") as logged:
            result, client = self.ask("cao")
        self.assertNotIn(sl.BLOCK_HEADER, self.system_of(client))
        self.assertIn("RuntimeError", "\n".join(logged.output))
        self.assertTrue(result.reply)

    def test_a_lookup_that_hangs_is_cut_off_and_the_agent_still_answers(self):
        async def hang(*args, **kwargs):
            await asyncio.sleep(30)

        with mock.patch.object(strategic_framework, "get_strategic_framework", hang), mock.patch.object(sl, "CONTEXT_TIMEOUT_SECONDS", 0.05), self.assertLogs(sl.logger, level="WARNING"):
            result, client = self.ask("coo")
        self.assertNotIn(sl.BLOCK_HEADER, self.system_of(client))
        self.assertTrue(result.reply)

    def test_a_polisher_that_raises_leaves_the_original_chat_reply(self):
        self.polisher.reply = RuntimeError("SECRET haiku down")
        with self.assertLogs(sl.logger, level="WARNING") as logged:
            result, _ = self.ask("cao")
        self.assertEqual(result.chat_reply, RAW_CHAT)
        self.assertNotIn("SECRET", "\n".join(logged.output))

    def test_the_real_polisher_failing_returns_the_original_through_the_whole_agent(self):
        class Down:
            messages = SimpleNamespace(create=None)

        async def failing(response, agent_role, context=None, *, is_report=False, client=None):
            return await REAL_POLISH(response, agent_role, context, is_report=is_report, client=Down())

        with mock.patch.object(tone_polisher, "polish_to_universal_tone", failing), self.assertLogs(tone_polisher.logger, level="WARNING"):
            result, _ = self.ask("cmo")
        self.assertEqual(result.chat_reply, RAW_CHAT)
        self.assertTrue(result.reply)

    def test_the_answer_survives_when_the_whole_layer_blows_up(self):
        with mock.patch.object(sl, "needs_strategic_context", side_effect=RuntimeError("boom")), mock.patch.object(tone_polisher, "validate_tone", side_effect=RuntimeError("boom")), \
                self.assertLogs(sl.logger, level="WARNING"):
            result, _ = self.ask("coo")
        self.assertTrue(result.reply)
        self.assertEqual(result.chat_reply, RAW_CHAT)


class WiringTests(unittest.TestCase):
    def test_every_agent_reaches_the_layer_through_the_one_module(self):
        for name in ("cao_agent.py", "coo_agent.py", "cmo_agent.py", "cto_agent.py", "cos_agent.py"):
            source = (BACKEND_DIR / "app" / "agents" / name).read_text(encoding="utf-8")
            self.assertEqual(source.count("strategic_layer.with_strategic_context("), 1, name)
            self.assertEqual(source.count("strategic_layer.polish_answer("), 1, name)
            self.assertNotIn("tone_polisher", source, name)  # an agent never calls the polisher directly
            self.assertNotIn("strategic_framework", source, name)

    def test_the_agent_signatures_did_not_change(self):
        import inspect

        self.assertEqual(list(inspect.signature(cto_agent.get_cto_result).parameters)[:8], ["query", "history", "use_rag", "audit", "user_id", "model_tier", "reader", "memory"])
        self.assertEqual(list(inspect.signature(cos_agent.get_cos_result).parameters)[:3], ["query", "history", "context"])

    def test_the_layer_has_no_model_of_its_own_and_is_async(self):
        import inspect

        source = (BACKEND_DIR / "app" / "orchestration" / "strategic_layer.py").read_text(encoding="utf-8")
        for banned in ("anthropic", "openai", "messages.create"):
            self.assertNotIn(banned, source.split('"""', 2)[2], banned)
        for function in (sl.with_strategic_context, sl.polish_reply, sl.polish_answer):
            self.assertTrue(inspect.iscoroutinefunction(function), function.__name__)


class ManualScriptTests(unittest.TestCase):
    """Task 1: test_api.py is a script now, and unittest discovery no longer trips over it."""

    def test_the_old_file_is_gone_and_the_script_is_in_scripts(self):
        self.assertFalse((BACKEND_DIR / "test_api.py").exists())
        self.assertTrue((BACKEND_DIR / "scripts" / "test_api_manual.py").is_file())

    def test_importing_the_script_makes_no_call_and_needs_no_key(self):
        import importlib.util

        trap = mock.MagicMock(side_effect=AssertionError("the network was touched on import"))
        with mock.patch.dict(sys.modules, {"anthropic": trap}):
            spec = importlib.util.spec_from_file_location("test_api_manual_probe", BACKEND_DIR / "scripts" / "test_api_manual.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        self.assertTrue(callable(module.main))
        self.assertEqual(module.diagnose("x authentication_error y")[0], "Your API key is invalid or expired.")
        self.assertIsNone(module.diagnose("some other error"))

    def test_the_script_is_guarded_by_main_and_has_no_emoji(self):
        source = (BACKEND_DIR / "scripts" / "test_api_manual.py").read_text(encoding="utf-8")
        self.assertIn('if __name__ == "__main__":', source)
        source.encode("ascii")  # plain ASCII: it prints on a cp1252 Windows console

    def test_no_python_file_in_the_backend_root_looks_like_a_test_to_discovery(self):
        self.assertEqual(sorted(p.name for p in BACKEND_DIR.glob("test*.py")), [])

    def test_the_docker_build_still_leaves_the_manual_script_out(self):
        self.assertIn("scripts/test_api_manual.py", (BACKEND_DIR / ".dockerignore").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
