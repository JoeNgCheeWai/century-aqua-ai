"""
The specialists' [CAO DEBUG] / [COO DEBUG] / [CMO DEBUG] / [CSO DEBUG] diagnostic lines (app/agents/specialist_debug.py): LOGGING ONLY.

    cd backend; python -m unittest tests.test_specialist_debug_logging

Why they exist: a specialist answer that fails its format check could be cut off at max_tokens, could be spending its cap on hidden thinking (the ``thinking`` setting
was not sent), or could be a complete answer in the wrong shape. One line per model call (stop_reason, usage, thinking_tokens, what was really sent, seconds) tells them apart.

No network and no real model: each agent is driven with a scripted client. What is proven:
  * every call of every agent prints ONE line, with its stop_reason, input, output and thinking tokens, the call label, the model, the max_tokens and the thinking setting sent, and seconds;
  * the tool loop labels its calls initial / tool-round-N / final-tools-off, a plain call is review-no-tools or no-tools;
  * the lines never contain the question, a prompt or an answer;
  * LOGGING ONLY: the request each agent sends is exactly what it was (same keys, model, max_tokens, thinking, system, messages: no ``call`` leaks into the API request);
  * a call that fails prints a "Call failed" line with the exception TYPE and raises the same exception; a diagnostic that itself breaks never costs the answer.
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
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, exec_tools, llm_cache, specialist_debug  # noqa: E402
from tests.test_specialist_thinking import BETWEEN_TOOLS, QUERY, SONNET, agent_env, tool_reply  # noqa: E402

SECRET = "SECRET-QUESTION-TEXT-12345"
ANSWER = "THE-ANSWER-TEXT-98765"
AGENTS = (("cao", cao_agent, "get_cao_result", cao_agent.CAO_MAX_TOKENS), ("coo", coo_agent, "get_coo_result", coo_agent.COO_MAX_TOKENS),
          ("cmo", cmo_agent, "get_cmo_result", cmo_agent.CMO_MAX_TOKENS), ("cso", cso_agent, "get_cso_result", cso_agent.CSO_MAX_TOKENS))


def run(coro):
    return asyncio.run(coro)


def reply(text="An answer.", stop="end_turn", thinking=0, tokens_in=1234, tokens_out=567, details=True):
    usage = SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)
    if details:
        usage.output_tokens_details = SimpleNamespace(thinking_tokens=thinking)
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=usage)


def with_usage(response, thinking=0):
    response.usage = SimpleNamespace(input_tokens=1234, output_tokens=567, output_tokens_details=SimpleNamespace(thinking_tokens=thinking))
    return response


class Client:
    def __init__(self, *responses, error=None):
        self.calls, self._responses, self._error = [], list(responses) or [reply()], error
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]


def lines_of(out, tag):
    return [line for line in out.getvalue().splitlines() if f"[{tag} DEBUG]" in line]


class EveryAgentLogsItsCallTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(agent_env().stop)

    def ask(self, module, function, client, query=QUERY, **kwargs):
        out = io.StringIO()
        with mock.patch.object(module, "_client", client), contextlib.redirect_stdout(out):
            result = run(getattr(module, function)(query, None, use_rag=False, audit=False, **kwargs))
        return result, out

    def test_each_agent_prints_one_complete_line_for_its_call(self):
        for tag, module, function, cap in AGENTS:
            client = Client(reply(stop="max_tokens", thinking=3429, tokens_in=1234, tokens_out=4000))
            _, out = self.ask(module, function, client)
            lines = lines_of(out, tag.upper())
            self.assertEqual(len(lines), 1, (tag, lines))
            for needle in ("Response complete.", "stop_reason=max_tokens", "input_tokens=1234", "output_tokens=4000", "thinking_tokens=3429", "call=initial",
                           f"model={SONNET}", f"max_tokens={cap}", f"thinking_sent={BETWEEN_TOOLS}", "seconds=", "usage="):
                self.assertIn(needle, lines[0], (tag, needle))
            self.assertEqual(len(client.calls), 1, tag)

    def test_the_stop_reason_and_thinking_tokens_distinguish_the_causes(self):
        for tag, module, function, _ in AGENTS:
            _, out = self.ask(module, function, Client(reply(stop="end_turn", thinking=0)))
            self.assertRegex(lines_of(out, tag.upper())[0], r"stop_reason=end_turn,.*thinking_tokens=0 ", tag)

    def test_no_thinking_setting_sent_shows_as_none_which_is_the_model_id_mismatch_signature(self):
        for tag, module, function, _ in AGENTS:
            with mock.patch.object(module, tag.upper() + "_MODEL", "some-other-model"):  # a *_MODEL that is not exactly the tier's model id: specialist_thinking_kwargs sends nothing
                client = Client(reply(thinking=2000))
                _, out = self.ask(module, function, client, **({"model_tier": None} if tag == "cso" else {}))  # the CSO takes the tier's model unless told not to
            self.assertNotIn("thinking", client.calls[0], tag)
            self.assertEqual(client.calls[0]["model"], "some-other-model", tag)
            line = lines_of(out, tag.upper())[0]
            self.assertIn("thinking_sent=None", line, tag)
            self.assertIn("thinking_tokens=2000", line, tag)

    def test_a_response_that_does_not_report_thinking_prints_none_instead_of_failing(self):
        for tag, module, function, _ in AGENTS:
            _, out = self.ask(module, function, Client(reply(details=False)))
            self.assertIn("thinking_tokens=None", lines_of(out, tag.upper())[0], tag)
        bare = SimpleNamespace(content=[SimpleNamespace(type="text", text="x")], stop_reason="end_turn")  # no usage at all
        _, out = self.ask(cao_agent, "get_cao_result", Client(bare))
        self.assertIn("usage=None", lines_of(out, "CAO")[0])

    def test_the_lines_never_contain_the_question_or_the_answer(self):
        for tag, module, function, _ in AGENTS:
            _, out = self.ask(module, function, Client(reply(text=ANSWER)), query=SECRET)
            joined = "\n".join(lines_of(out, tag.upper()))
            self.assertTrue(joined, tag)
            for forbidden in (SECRET, ANSWER, "ANTHROPIC_API_KEY"):
                self.assertNotIn(forbidden, joined, (tag, forbidden))

    def test_the_path_without_tools_is_labelled_review_no_tools(self):
        for tag, module, function, kwargs in (("cao", cao_agent, "get_cao_result", {"tools": False}), ("coo", coo_agent, "get_coo_result", {"tools": False}),
                                              ("cmo", cmo_agent, "get_cmo_result", {"images": False})):
            client = Client(reply())
            _, out = self.ask(module, function, client, **kwargs)
            lines = lines_of(out, tag.upper())
            self.assertEqual(len(lines), 1, tag)
            self.assertIn("call=review-no-tools", lines[0], tag)
            self.assertNotIn("tools", client.calls[0], tag)


class ToolLoopLabelsTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(agent_env().stop)

    def loop(self, role, client):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run(exec_tools.tool_loop(client, role, model=SONNET, max_tokens=500, system="sys", messages=[{"role": "user", "content": "q"}]))
        return out

    def test_every_round_of_the_tool_loop_is_labelled_and_the_last_call_with_tools_off_too(self):
        for role in ("cao", "coo", "cmo"):
            client = Client(*[with_usage(tool_reply()) for _ in range(exec_tools.MAX_TOOL_ROUNDS + 1)], reply("Final answer."))
            lines = lines_of(self.loop(role, client), role.upper())
            self.assertEqual(len(lines), len(client.calls), role)
            self.assertEqual(len(lines), exec_tools.MAX_TOOL_ROUNDS + 2, role)
            self.assertIn("call=initial", lines[0], role)
            self.assertIn("stop_reason=tool_use", lines[0], role)
            for n in range(1, exec_tools.MAX_TOOL_ROUNDS + 1):
                self.assertIn(f"call=tool-round-{n}", lines[n], (role, n))
            self.assertIn("call=final-tools-off", lines[-1], role)
            self.assertIn("stop_reason=end_turn", lines[-1], role)
            self.assertEqual(client.calls[-1].get("tool_choice"), {"type": "none"}, role)

    def test_a_role_with_no_tools_is_one_line_labelled_no_tools(self):
        lines = lines_of(self.loop("nobody", Client(reply())), "NOBODY")
        self.assertEqual(len(lines), 1)
        self.assertIn("call=no-tools", lines[0])

    def test_the_count_starts_again_for_the_next_answer(self):
        for _ in range(2):
            lines = lines_of(self.loop("cao", Client(with_usage(tool_reply()), reply("Final."))), "CAO")
            self.assertIn("call=initial", lines[0])
            self.assertIn("call=tool-round-1", lines[1])



class LoggingOnlyTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(agent_env().stop)

    def sent(self, module, function, **kwargs):
        client = Client(reply())
        with mock.patch.object(module, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            run(getattr(module, function)(QUERY, None, use_rag=False, audit=False, **kwargs))
        return client.calls

    def test_the_request_each_agent_sends_is_exactly_what_it_was_and_no_label_leaks_into_it(self):
        for tag, module, function, cap in AGENTS:
            calls = self.sent(module, function)
            self.assertTrue(calls, tag)
            for call in calls:
                self.assertEqual((call["model"], call["max_tokens"], call.get("thinking")), (SONNET, cap, BETWEEN_TOOLS), tag)
                self.assertEqual(set(call) - {"model", "max_tokens", "system", "messages", "thinking", "tools"}, set(), tag)  # no "call", no "agent"
                self.assertTrue(call["system"] and call["messages"], tag)

    def test_a_patched_llm_cache_create_still_sees_every_call(self):
        seen = []

        async def spy(client, **params):
            seen.append(params)
            return reply()

        for tag, module, function, _ in AGENTS:
            seen.clear()
            with mock.patch.object(llm_cache, "create", spy), mock.patch.object(module, "_client", object()), contextlib.redirect_stdout(io.StringIO()):
                run(getattr(module, function)(QUERY, None, use_rag=False, audit=False))
            self.assertEqual(len(seen), 1, tag)
            self.assertNotIn("call", seen[0], tag)

    def test_a_failing_call_prints_the_exception_type_only_and_raises_the_same_exception(self):
        class Boom(Exception):
            pass

        for tag, module, function, _ in AGENTS:
            out = io.StringIO()
            with mock.patch.object(module, "_client", Client(error=Boom("SECRET-DETAIL-777"))), contextlib.redirect_stdout(out):
                with self.assertRaises(Boom):
                    run(getattr(module, function)(QUERY, None, use_rag=False, audit=False))
            lines = lines_of(out, tag.upper())
            self.assertEqual(len(lines), 1, tag)
            self.assertIn("Call failed: Boom", lines[0], tag)
            self.assertNotIn("SECRET-DETAIL-777", lines[0], tag)

    def test_a_diagnostic_that_breaks_never_costs_the_answer(self):
        with mock.patch.object(specialist_debug, "response_line", side_effect=RuntimeError("diagnostic broke")):
            for tag, module, function, _ in AGENTS:
                with mock.patch.object(module, "_client", Client(reply(text="Still answered."))), contextlib.redirect_stdout(io.StringIO()):
                    result = run(getattr(module, function)(QUERY, None, use_rag=False, audit=False))
                self.assertIn("Still answered.", result.reply, tag)

    def test_a_usage_object_that_raises_when_read_still_gives_a_line(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError("no")

        response = SimpleNamespace(content=[], stop_reason="end_turn", usage=Hostile())
        line = specialist_debug.response_line("cao", response, call="initial", params={"model": "m"}, seconds=1.0)
        self.assertIn("[CAO DEBUG] Response complete", line)

    def test_the_cto_keeps_its_own_lines_and_does_not_use_this_module(self):
        source = (BACKEND_DIR / "app" / "agents" / "cto_agent.py").read_text(encoding="utf-8")
        self.assertNotIn("specialist_debug", source)
        self.assertIn("[CTO DEBUG]", source)


if __name__ == "__main__":
    unittest.main()

