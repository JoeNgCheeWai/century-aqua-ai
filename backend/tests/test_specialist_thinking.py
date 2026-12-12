"""
The specialists (CAO, COO, CMO, CSO) must not let hidden THINKING spend their answer's token cap.

    cd backend; python -m unittest tests.test_specialist_thinking

THE BUG. claude-sonnet-5-5 thinks by default and thinking tokens count against max_tokens. The specialists sent no ``thinking`` parameter, so measured on 2026-12-12 (the decomposer's real sub-tasks,
the real executor): the CSO spent 100% of its 4000-token cap thinking and wrote ZERO visible characters in 2 of 2 runs; the CAO spent 85% and 100% of 8192 and was cut off or empty. The detector
and the synthesizer then saw empty answers. A probe of one CSO prompt: no parameter -> 4000/4000 thinking, 0 visible; "between_tools" -> 0 thinking, 10112 visible; "adaptive" -> still 4000/4000;
"enabled" and "disabled" -> HTTP 400.

No network and no real model: each agent is driven with a scripted fake client that records exactly what it was sent. What is proven:
  * every specialist sends ``thinking`` = the Sonnet setting (between_tools) on EVERY model call it makes: the no-tool call, each round of the tool loop and the last call with tools switched off;
  * the setting is the one the council, the Chief of Staff and the executor already use (one table: llm_executor.THINKING_BY_TIER), never a second copy;
  * a model that is not a tier's model gets NO thinking parameter (a wrong value is an HTTP 400 on every call), and Haiku gets its own measured setting;
  * SPECIALIST_THINKING=default puts the old behaviour back (nothing sent) with no code change;
  * nothing else about the request changed: model, max_tokens, system and messages are what they were.
"""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, exec_tools  # noqa: E402
from app.agents.model_tiers import tier_model  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402

SONNET, HAIKU = tier_model("sonnet"), tier_model("haiku")
BETWEEN_TOOLS = {"type": "between_tools"}


class RecordingClient:
    """Stands in for AsyncAnthropic: records every messages.create call and answers with a scripted sequence of responses."""

    def __init__(self, *responses):
        self.calls, self._responses = [], list(responses) or [reply("An answer.")]
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]


def reply(text="An answer.", stop="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=SimpleNamespace(input_tokens=10, output_tokens=10))


def tool_reply(name="read_farm_records", tool_input=None):
    block = SimpleNamespace(type="tool_use", id="tu_1", name=name, input=tool_input or {"target": "sampling"})
    return SimpleNamespace(content=[block], stop_reason="tool_use", usage=SimpleNamespace(input_tokens=10, output_tokens=10))


def run(coro):
    return asyncio.run(coro)


class TheSettingTests(unittest.TestCase):
    def test_sonnet_gets_between_tools_from_the_one_table_the_council_also_uses(self):
        self.assertEqual(lx.specialist_thinking_kwargs(SONNET), {"thinking": BETWEEN_TOOLS})
        self.assertEqual(lx.thinking_for("sonnet"), BETWEEN_TOOLS)
        self.assertIs(lx.THINKING_BY_TIER["sonnet"] is not None, True)

    def test_haiku_gets_its_own_measured_setting(self):
        self.assertEqual(lx.specialist_thinking_kwargs(HAIKU), {"thinking": {"type": "disabled"}})

    def test_a_model_that_is_not_a_tiers_model_gets_nothing_never_a_guess(self):
        for model in ("some-other-model", "claude-opus-5-5", "", None):
            self.assertEqual(lx.specialist_thinking_kwargs(model), {}, model)

    def test_the_tier_override_variable_is_followed(self):
        with mock.patch.dict(os.environ, {"SONNET_MODEL": "claude-sonnet-custom"}):
            self.assertEqual(lx.specialist_thinking_kwargs("claude-sonnet-custom"), {"thinking": BETWEEN_TOOLS})
            self.assertEqual(lx.specialist_thinking_kwargs("claude-sonnet-5-5"), {})  # no longer the Sonnet model

    def test_the_switch_puts_the_old_behaviour_back(self):
        for value in ("default", "omit", " DEFAULT "):
            with mock.patch.dict(os.environ, {lx.SPECIALIST_THINKING_ENV: value}):
                self.assertEqual(lx.specialist_thinking_kwargs(SONNET), {}, value)
        for value in ("", "on", "anything else"):
            with mock.patch.dict(os.environ, {lx.SPECIALIST_THINKING_ENV: value}):
                self.assertEqual(lx.specialist_thinking_kwargs(SONNET), {"thinking": BETWEEN_TOOLS}, value)

    def test_the_council_setting_switch_still_applies_because_the_table_is_shared(self):
        with mock.patch.dict(lx.THINKING_BY_TIER, {"sonnet": {"type": "omit"}}):
            self.assertEqual(lx.specialist_thinking_kwargs(SONNET), {})


def agent_env():
    """No database and no RAG/embedding keys, so nothing can reach a network service; the model is always the fake."""
    patcher = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"})
    patcher.start()
    for name in ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "OPENAI_API_KEY", "PINECONE_INDEX", lx.SPECIALIST_THINKING_ENV):
        os.environ.pop(name, None)
    return patcher


QUERY = "Assess the viability of expanding marine tilapia biofloc systems to Vietnam."


class EverySpecialistSendsThinkingTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(agent_env().stop)

    def ask(self, module, function, **kwargs):
        client = RecordingClient()
        with mock.patch.object(module, "_client", client):
            run(getattr(module, function)(QUERY, None, use_rag=False, audit=False, **kwargs))
        return client.calls

    def test_the_cso_sends_it_on_its_one_call(self):
        calls = self.ask(cso_agent, "get_cso_result")
        self.assertEqual([c.get("thinking") for c in calls], [BETWEEN_TOOLS])
        self.assertEqual(calls[0]["model"], SONNET)

    def test_the_cao_the_coo_and_the_cmo_send_it_on_every_call_of_their_tool_loop(self):
        for module, function in ((cao_agent, "get_cao_result"), (coo_agent, "get_coo_result"), (cmo_agent, "get_cmo_result")):
            calls = self.ask(module, function)
            self.assertTrue(calls, module.__name__)
            self.assertTrue(all(c.get("thinking") == BETWEEN_TOOLS for c in calls), (module.__name__, [c.get("thinking") for c in calls]))

    def test_the_cao_the_coo_and_the_cmo_send_it_on_the_calls_without_tools_too(self):
        # tools=False is the path a cross-check review takes: one plain call
        for module, function in ((cao_agent, "get_cao_result"), (coo_agent, "get_coo_result"), (cmo_agent, "get_cmo_result")):
            calls = self.ask(module, function, tools=False) if module is not cmo_agent else self.ask(module, function, images=False)
            self.assertEqual([c.get("thinking") for c in calls], [BETWEEN_TOOLS], module.__name__)
            self.assertNotIn("tools", calls[0], module.__name__)

    def test_nothing_else_about_the_request_changed(self):
        for module, function, cap in ((cso_agent, "get_cso_result", cso_agent.CSO_MAX_TOKENS), (cao_agent, "get_cao_result", cao_agent.CAO_MAX_TOKENS),
                                      (coo_agent, "get_coo_result", coo_agent.COO_MAX_TOKENS)):
            call = self.ask(module, function)[0]
            self.assertEqual((call["model"], call["max_tokens"]), (SONNET, cap), module.__name__)  # the caps are untouched: this fix is thinking, not a bigger budget
            self.assertTrue(call["messages"] and call["system"], module.__name__)
            self.assertEqual(set(call) - {"model", "max_tokens", "system", "messages", "thinking", "tools"}, set(), module.__name__)


class TheToolLoopSendsItOnEveryRoundTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(agent_env().stop)

    def loop(self, client, **extra):
        outcome_response = run(exec_tools.tool_loop(client, "cao", model=SONNET, max_tokens=8192, system="sys", messages=[{"role": "user", "content": "q"}], **extra))
        return outcome_response

    def test_every_round_and_the_final_call_without_tools_carry_it(self):
        # tool_use on every round, so the loop runs all its rounds and then makes the last call with tool_choice none
        client = RecordingClient(*([tool_reply()] * (exec_tools.MAX_TOOL_ROUNDS + 1)), reply("Final answer."))
        with mock.patch.object(exec_tools, "handle_block", mock.AsyncMock(return_value={"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"})):
            self.loop(client)
        self.assertGreater(len(client.calls), 3)
        self.assertEqual({c["thinking"]["type"] for c in client.calls}, {"between_tools"})
        self.assertEqual(client.calls[-1].get("tool_choice"), {"type": "none"})  # the last call, with tools off, carries it too

    def test_a_role_with_no_tools_gets_a_plain_call_that_carries_it(self):
        client = RecordingClient()
        run(exec_tools.tool_loop(client, "nobody", model=SONNET, max_tokens=500, system="s", messages=[{"role": "user", "content": "q"}]))
        self.assertEqual([c["thinking"] for c in client.calls], [BETWEEN_TOOLS])

    def test_a_model_that_is_not_a_tiers_model_is_sent_no_thinking_at_all(self):
        client = RecordingClient()
        run(exec_tools.tool_loop(client, "cao", model="some-other-model", max_tokens=500, system="s", messages=[{"role": "user", "content": "q"}]))
        self.assertTrue(all("thinking" not in c for c in client.calls))

    def test_the_switch_sends_nothing_on_any_call(self):
        client = RecordingClient()
        with mock.patch.dict(os.environ, {lx.SPECIALIST_THINKING_ENV: "default"}):
            run(exec_tools.tool_loop(client, "cao", model=SONNET, max_tokens=500, system="s", messages=[{"role": "user", "content": "q"}]))
        self.assertTrue(client.calls and all("thinking" not in c for c in client.calls))


class TheHaikuAndSonnetSettingsMatchTheOtherCallersTests(unittest.TestCase):
    def test_the_specialists_use_the_same_setting_as_the_council_and_the_chief_of_staff(self):
        from app.agents import council
        from app.orchestration import chief_of_staff as cos

        self.assertEqual(council.THINKING_MODE, "between_tools")
        self.assertEqual(lx.thinking_for("sonnet"), {"type": council.THINKING_MODE})
        self.assertEqual(lx.thinking_for(cos.DECOMPOSER_TIER), lx.specialist_thinking_kwargs(SONNET)["thinking"])


if __name__ == "__main__":
    unittest.main()

