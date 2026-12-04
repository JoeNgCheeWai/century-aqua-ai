"""
CODE-LEVEL ENFORCEMENT OF THE CTO'S RESPONSE FORMAT (fix/cto-format-enforcement).

The prompt asked the model for three short parts and no Assumptions, What to check, Confidence or Recommendation sections. The live logs showed it filling all
4000 output tokens anyway, so code now checks the answer and, if it breaks the format, sends the model its own answer back with the correction, ONCE.

Proven here with a scripted model (no network):
  1. a verbose or boilerplate-laden answer is rejected and the model is asked again;
  2. the retry message is exactly the text asked for, and the retry is made without tools and under the same 4000-token cap;
  3. the model eventually complies (the retry is used) or hits the retry limit (one retry, then the first answer stands and the stripper cleans it);
  4. what must NOT be rejected: the required lines in "response", the "Assumptions:" entry in the reasoning chain, and a confidence below 60%.

    python -m unittest tests.test_cto_format_enforcement   (from backend/)
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.llm_cache import text_of as system_text  # noqa: E402
from app.agents import cto_agent, cto_response_validator as v  # noqa: E402
from app.governance.scoring import score_response  # noqa: E402
from tests.test_cto_reads_before_writing import QUERY, ScriptedClient, answer, text_reply, tool_reply  # noqa: E402
from tests.test_read_file_tool import GuardedTestCase  # noqa: E402

NEW_FILE = "frontend/src/components/mc/Note.tsx"
SHORT = "Yes, I can add this comment. It is safe because it is documentation only. Here is the plan. Ready for your approval."
FORBIDDEN_CHAT = {
    "assumptions": SHORT + "\n\n### Assumptions\n- Two-space indents.",
    "what_to_check": SHORT + "\n\n### What to check\n- The comment sits above the function.",
    "confidence": SHORT + " Confidence: 88%.",
    "review_line": SHORT + "\n\nRecommendation for human review: approve the comment.",
}
LONG = "Yes, I can do it. " + "It is safe and small. " * 200  # about 4,400 characters, over the limit


def payload(chat_reply, **overrides):
    data = answer({NEW_FILE: "export default function Note() { return null; }\n"})
    data["chat_reply"] = chat_reply
    data.update(overrides)
    return data


def reply(chat_reply, stop="end_turn", **overrides):
    out = text_reply(payload(chat_reply, **overrides))
    out.stop_reason = stop
    return out

class ValidatorTests(unittest.TestCase):
    def inspect(self, chat_reply, stop="end_turn", **overrides):
        return v.inspect(json.dumps(payload(chat_reply, **overrides)), stop)

    def test_each_forbidden_section_is_found_in_the_chat_reply(self):
        for name, text in FORBIDDEN_CHAT.items():
            verdict = self.inspect(text)
            self.assertEqual(verdict.forbidden, [name], name)
            self.assertFalse(verdict.ok, name)

    def test_a_clean_short_reply_passes_and_the_required_elsewhere_lines_are_not_violations(self):
        # answer() puts "Confidence: 80%" and "Recommendation for human review:" in response and "Assumptions: none." in the chain: all required there.
        verdict = self.inspect(SHORT)
        self.assertTrue(verdict.ok, verdict.reasons)
        self.assertEqual(verdict.forbidden, [])

    def test_a_confidence_below_60_is_allowed_because_the_ceo_must_be_told_when_an_answer_is_shaky(self):
        self.assertTrue(self.inspect(SHORT + " Confidence: 45%. Worth your own judgement.").ok)
        self.assertEqual(self.inspect(SHORT + " Confidence: 60%.").forbidden, ["confidence"])  # 60 is the first rejected value

    def test_a_reply_over_3000_characters_is_too_long_and_one_at_the_limit_is_not(self):
        self.assertTrue(self.inspect(LONG).too_long)
        self.assertFalse(self.inspect("x" * v.MAX_VISIBLE_CHARS).too_long)
        self.assertTrue(self.inspect("x" * (v.MAX_VISIBLE_CHARS + 1)).too_long)

    def test_with_no_chat_reply_the_response_is_what_the_ceo_reads_so_it_is_what_is_measured(self):
        data = payload(None)
        data.pop("chat_reply")
        data["response"] = "y" * 3500
        self.assertTrue(v.inspect(json.dumps(data), "end_turn").too_long)

    def test_an_answer_cut_off_at_the_token_limit_is_a_violation_even_when_nothing_else_is_wrong(self):
        verdict = v.inspect('{"response": "Plan...", "chat_reply": "' + SHORT, "max_tokens")
        self.assertTrue(verdict.truncated and not verdict.ok)
        self.assertIn("cut off at the token limit", verdict.reasons)

    def test_garbage_and_empty_input_never_raise(self):
        for raw in (None, "", "not json at all", "{", "[]", "null"):
            v.inspect(raw, None)
            v.inspect(raw, "max_tokens")

    def test_the_retry_message_is_the_one_that_was_asked_for(self):
        forbidden = v.retry_message(v.Verdict(forbidden=["assumptions"]))
        self.assertTrue(forbidden.startswith("Your response must follow the RESPONSE FORMAT: Can I do it? Is it sound? How I'll do it? "
                                             "Remove all Assumptions, What to check, Confidence, and Recommendation sections. Regenerate now."))
        self.assertTrue(v.retry_message(v.Verdict(too_long=True)).startswith(
            "Your response is too verbose. Follow the RESPONSE FORMAT and keep it under 3000 characters. Regenerate now."))
        both = v.retry_message(v.Verdict(forbidden=["confidence"], too_long=True))
        self.assertIn("Remove all Assumptions", both)
        self.assertIn("too verbose", both)
        self.assertEqual(v.retry_message(v.Verdict(truncated=True)).split(" Answer with")[0], v.LENGTH_MESSAGE)

    def test_the_retry_message_protects_the_constitutions_required_lines(self):
        # "Remove all ... Recommendation sections" read literally would strip them from response too and drop the score. This sentence prevents that.
        for message in (v.retry_message(v.Verdict(forbidden=["review_line"])), v.retry_message(v.Verdict(too_long=True))):
            self.assertIn('only inside "response", never in "chat_reply"', message)

    def test_a_better_answer_replaces_the_first_and_a_tie_does_not(self):
        bad, fewer, same = v.Verdict(forbidden=["assumptions", "confidence"]), v.Verdict(forbidden=["confidence"]), v.Verdict(forbidden=["review_line", "confidence"])
        cut = v.Verdict(truncated=True)
        self.assertTrue(v.better(v.Verdict(), bad))
        self.assertTrue(v.better(fewer, bad))
        self.assertFalse(v.better(same, bad))
        self.assertTrue(v.better(bad, cut))  # a complete answer with problems beats a cut-off one: the cut-off one lost its plan
        self.assertFalse(v.better(cut, bad))

class ThroughTheRealCtoTests(GuardedTestCase):
    def ask(self, replies, **kwargs):
        client = ScriptedClient(replies)
        env = {k: v2 for k, v2 in os.environ.items() if k not in ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX")}
        with mock.patch.object(cto_agent, "_client", client), mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
            result = asyncio.run(cto_agent.get_cto_result(QUERY, use_rag=False, audit=False, memory=False, **kwargs))
        return result, client

    def test_a_verbose_answer_is_rejected_and_the_model_is_asked_again_with_the_exact_message(self):
        result, client = self.ask([reply(FORBIDDEN_CHAT["assumptions"]), reply(SHORT)])
        self.assertEqual(len(client.calls), 2)  # the first answer and exactly one retry
        sent = client.calls[1]["messages"]
        self.assertEqual(sent[-1]["role"], "user")
        self.assertTrue(sent[-1]["content"].startswith("Your response must follow the RESPONSE FORMAT: Can I do it? Is it sound? How I'll do it? "
                                                       "Remove all Assumptions, What to check, Confidence, and Recommendation sections. Regenerate now."))
        self.assertEqual(sent[-2]["role"], "assistant")  # the model is shown its own rejected answer
        self.assertIn("### Assumptions", sent[-2]["content"])
        self.assertEqual(sent[:-2], client.calls[0]["messages"])  # and the conversation before it is unchanged

    def test_the_retry_is_made_without_tools_and_under_the_same_4000_token_cap(self):
        _, client = self.ask([reply(FORBIDDEN_CHAT["confidence"]), reply(SHORT)])
        retry = client.calls[1]
        self.assertNotIn("tools", retry)  # it cannot start a read or a plan submission
        self.assertEqual(retry["max_tokens"], cto_agent.CTO_MAX_TOKENS)
        self.assertEqual(system_text(retry["system"]), system_text(client.calls[0]["system"]))

    def test_a_too_long_answer_gets_the_length_message(self):
        _, client = self.ask([reply(LONG), reply(SHORT)])
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(client.calls[1]["messages"][-1]["content"].startswith(
            "Your response is too verbose. Follow the RESPONSE FORMAT and keep it under 3000 characters. Regenerate now."))

    def test_an_answer_cut_off_at_the_token_limit_is_retried_and_the_complete_retry_is_used(self):
        cut = text_reply('{"response": "Here is the plan. Step 1 is long and goes on and on')
        cut.stop_reason = "max_tokens"
        result, client = self.ask([cut, reply(SHORT)])
        self.assertEqual(len(client.calls), 2)
        self.assertIn("too verbose", client.calls[1]["messages"][-1]["content"])
        self.assertEqual(result.chat_reply[:len(SHORT)], SHORT)
        self.assertNotIn("length limit", result.reply)  # the complete retry has no cut-off note
        self.assertIsNotNone(result.authorization_request)  # and the plan the cut-off answer lost is back

    def test_the_model_complies_on_the_retry_so_the_ceo_reads_the_retry(self):
        result, client = self.ask([reply(FORBIDDEN_CHAT["review_line"]), reply(SHORT)])
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(result.chat_reply.startswith(SHORT))
        self.assertTrue(any("retried once and used the retry" in f for f in result.format_findings), result.format_findings)
        self.assertNotIn("Recommendation for human review", result.chat_reply)

    def test_it_never_retries_more_than_once_and_when_the_retry_is_no_better_the_first_stands_cleaned(self):
        result, client = self.ask([reply(FORBIDDEN_CHAT["assumptions"]), reply(FORBIDDEN_CHAT["assumptions"]), reply(SHORT)])
        self.assertEqual(len(client.calls), 2)  # the third scripted reply is never asked for
        self.assertEqual(len(client.replies), 1)
        self.assertNotIn("Assumptions", result.chat_reply)  # the stripper still removed the section from what the CEO reads
        self.assertTrue(result.chat_reply.startswith(SHORT))
        self.assertTrue(any("no better" in f for f in result.format_findings), result.format_findings)

    def test_a_clean_answer_costs_no_retry(self):
        result, client = self.ask([reply(SHORT)])
        self.assertEqual(len(client.calls), 1)
        self.assertFalse(any("format enforcement" in f for f in result.format_findings))

    def test_a_failed_retry_keeps_the_first_answer_and_never_raises(self):
        class Boom(ScriptedClient):
            async def _create(self, **kwargs):
                if len(self.calls) >= 1:
                    self.calls.append(kwargs)
                    raise RuntimeError("the model is down")
                return await super()._create(**kwargs)

        client = Boom([reply(FORBIDDEN_CHAT["confidence"])])
        with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            result = asyncio.run(cto_agent.get_cto_result(QUERY, use_rag=False, audit=False, memory=False))
        self.assertTrue(result.chat_reply.startswith(SHORT))
        self.assertTrue(any("the retry failed" in f for f in result.format_findings), result.format_findings)

    def test_a_late_request_gets_no_retry_because_a_retry_could_push_it_past_the_hosts_timeout(self):
        with mock.patch.object(cto_agent, "FORMAT_RETRY_DEADLINE_SECONDS", -1.0):
            result, client = self.ask([reply(FORBIDDEN_CHAT["assumptions"]), reply(SHORT)])
        self.assertEqual(len(client.calls), 1)
        self.assertTrue(any("no retry was made" in f for f in result.format_findings), result.format_findings)
        self.assertNotIn("Assumptions", result.chat_reply)