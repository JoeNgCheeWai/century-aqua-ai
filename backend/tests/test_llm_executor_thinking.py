"""
Hidden-thinking tokens in the Orchestrator's LLM executor: they are READ from every response, LOGGED in the audit row's executionMeta, and
the executor sends each model the thinking setting it was measured to accept.

    cd backend; python -m unittest tests.test_llm_executor_thinking

WHY THIS EXISTS. On the first real smoke run claude-haiku-5-5 spent 676 of its 1000 output tokens on hidden thinking and was cut off in the
middle of a correct answer (stop_reason max_tokens), three times in a row. Every earlier mock-based test passed, because a fake model never thinks.
These tests use responses shaped like the real ones (a `thinking` block, usage.output_tokens_details.thinking_tokens) so that cannot hide again.

No network, no real model, no real database: FakeAnthropic from test_llm_executor, FakePg from test_llm_executor_governance.
"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import audit  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402
from tests.test_llm_executor import ANALYTICAL, CODE_EDIT, FACTUAL, STRATEGIC, VALID_CTO_JSON, FakeAnthropic, run  # noqa: E402
from tests.test_llm_executor_governance import GovernanceTestCase  # noqa: E402


def thinking_reply(text="A complete answer.", *, stop="end_turn", tokens_in=1986, tokens_out=459, thinking=0):
    """A response shaped like the REAL one: usage.output_tokens_details.thinking_tokens, and a `thinking` content block when it thinks."""
    blocks = []
    if thinking:
        blocks.append(SimpleNamespace(type="thinking", thinking=""))  # the real block's text is empty
    blocks.append(SimpleNamespace(type="text", text=text))
    usage = SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out, output_tokens_details=SimpleNamespace(thinking_tokens=thinking))
    return SimpleNamespace(content=blocks, stop_reason=stop, usage=usage)


class ReadingThinkingTokensTests(unittest.TestCase):
    def test_thinking_tokens_are_read_from_output_tokens_details(self):
        self.assertEqual(lx._thinking_tokens_of(thinking_reply(thinking=676, tokens_out=1000)), 676)

    def test_no_thinking_is_zero(self):
        self.assertEqual(lx._thinking_tokens_of(thinking_reply(thinking=0)), 0)

    def test_a_response_without_the_field_counts_as_zero_and_never_raises(self):
        bare = SimpleNamespace(content=[], stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1, output_tokens=1))
        no_usage = SimpleNamespace(content=[], stop_reason="end_turn")
        none_details = SimpleNamespace(content=[], usage=SimpleNamespace(input_tokens=1, output_tokens=1, output_tokens_details=None))
        for response in (bare, no_usage, none_details, SimpleNamespace()):
            self.assertEqual(lx._thinking_tokens_of(response), 0)

    def test_nonsense_values_count_as_zero(self):
        for value in (None, "676", -5, 3.5, True, [1]):
            response = SimpleNamespace(usage=SimpleNamespace(output_tokens_details=SimpleNamespace(thinking_tokens=value)))
            self.assertEqual(lx._thinking_tokens_of(response), 0, value)

    def test_a_real_sdk_usage_object_is_read_too(self):
        from anthropic.types import Usage
        real = Usage(input_tokens=1986, output_tokens=1000, output_tokens_details={"thinking_tokens": 676})
        self.assertEqual(lx._thinking_tokens_of(SimpleNamespace(usage=real)), 676)


class ExecutorRecordsThinkingTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(lx, "AsyncAnthropic", side_effect=AssertionError("the real Anthropic client was built"))
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, name, value in ((lx.kill_switch, "killed_agents", mock.AsyncMock(return_value={})),
                                    (lx.audit, "record_execution", mock.AsyncMock(return_value=1))):
            stub = mock.patch.object(target, name, value)
            stub.start()
            self.addCleanup(stub.stop)

    def execute(self, query, tier, fake):
        orch = oa.OrchestratorV1()
        plan = orch.plan_orchestration(query, tier)
        return run(lx.execute_plan(plan, query, client=fake, cost_tracker=orch.cost_tracker))

    def test_the_agent_entry_carries_the_thinking_tokens(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply(thinking=120, tokens_out=500)]})
        (agent,) = self.execute(FACTUAL, "free", fake)["agents"]
        self.assertEqual((agent["thinking_tokens"], agent["output_tokens"]), (120, 500))
        self.assertEqual(agent["attempts"][0]["thinking_tokens"], 120)

    def test_thinking_tokens_are_summed_across_retries(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply("cut", stop="max_tokens", thinking=676, tokens_out=1000),
                                          thinking_reply("done", thinking=40, tokens_out=300)]})
        (agent,) = self.execute(FACTUAL, "free", fake)["agents"]
        self.assertEqual(agent["thinking_tokens"], 716)
        self.assertEqual([a["thinking_tokens"] for a in agent["attempts"]], [676, 40])

    def test_a_thinking_block_does_not_leak_into_the_visible_answer(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply("The visible answer.", thinking=50)]})
        (agent,) = self.execute(FACTUAL, "free", fake)["agents"]
        self.assertEqual(agent["response"], "The visible answer.")

    def test_the_real_failure_is_reproduced_and_now_explained(self):
        # The smoke run: every attempt spent most of its cap on thinking and hit max_tokens. The agent fails, and the numbers show WHY.
        replies = [thinking_reply("cut off", stop="max_tokens", thinking=t, tokens_out=cap) for t, cap in ((676, 1000), (610, 800), (500, 640))]
        with self.assertLogs("app.orchestration.llm_executor", level="WARNING") as logs:
            (agent,) = self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": replies}))["agents"]
        self.assertEqual((agent["status"], agent["error"], agent["thinking_tokens"]), ("failed", "max_tokens", 1786))
        self.assertIn("hidden thinking", "\n".join(logs.output))
        self.assertIn("676", "\n".join(logs.output))

    def test_no_thinking_log_line_when_a_truncation_had_no_thinking(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply("cut", stop="max_tokens", thinking=0, tokens_out=1000), thinking_reply("ok")]})
        with self.assertLogs("app.orchestration.llm_executor", level="WARNING") as logs:
            self.execute(FACTUAL, "free", fake)
        self.assertNotIn("hidden thinking", "\n".join(logs.output))


class AuditRowLogsThinkingTests(GovernanceTestCase):
    """The audit row's executionMeta, written by the REAL audit.py on the in-memory database."""

    def test_the_execution_meta_logs_the_thinking_token_count(self):
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": [thinking_reply(thinking=120, tokens_out=500)]}))
        meta = self.pg.meta("dr_aqua")
        self.assertEqual((meta["thinking_tokens"], meta["output_tokens"], meta["status"]), (120, 500, "success"))

    def test_a_failure_caused_by_thinking_is_visible_in_the_audit_row(self):
        replies = [thinking_reply("cut", stop="max_tokens", thinking=t, tokens_out=cap) for t, cap in ((676, 1000), (610, 800), (500, 640))]
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": replies}))
        meta = self.pg.meta("dr_aqua")
        self.assertEqual((meta["status"], meta["error"], meta["attempts"], meta["thinking_tokens"]), ("failed", "max_tokens", 3, 1786))
        self.assertEqual([a["thinking_tokens"] for a in meta["attempt_log"]], [676, 610, 500])
        self.assertGreater(meta["thinking_tokens"] / meta["output_tokens"], 0.5)  # most of the spend was thinking: the clue that used to hide

    def test_no_thinking_is_logged_as_an_explicit_zero_not_a_missing_field(self):
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": [thinking_reply(thinking=0)]}))
        meta = self.pg.meta("dr_aqua")
        self.assertIn("thinking_tokens", meta)
        self.assertEqual(meta["thinking_tokens"], 0)

    def test_the_meta_is_plain_json_with_an_int_thinking_count(self):
        self.execute(FACTUAL, "free", FakeAnthropic({"dr_aqua": [thinking_reply(thinking=33)]}))
        meta = self.pg.meta("dr_aqua")
        self.assertEqual(json.loads(json.dumps(meta)), meta)
        self.assertIsInstance(meta["thinking_tokens"], int)

    def test_each_agent_of_a_multi_agent_run_logs_its_own_thinking(self):
        fake = FakeAnthropic({"cao": [thinking_reply(thinking=300, tokens_out=900)], "cmo": [thinking_reply(thinking=0, tokens_out=400)],
                              "coo": [thinking_reply(thinking=50, tokens_out=200)]})
        self.execute(STRATEGIC, "consultation", fake)
        self.assertEqual({r["agentId"]: r["executionMeta"]["thinking_tokens"] for r in self.pg.audit_rows}, {"cao": 300, "cmo": 0, "coo": 50, "cto": 0})

    def test_execution_meta_defaults_the_field_to_zero_for_older_callers(self):
        base = dict(orchestration_id="o", status="success", input_tokens=1, output_tokens=2, cost_usd=0.1, attempts=1, error=None,
                    user_tier="free", query_preview="q")
        self.assertEqual(audit.execution_meta(**base)["thinking_tokens"], 0)
        self.assertEqual(audit.execution_meta(**base, thinking_tokens=None)["thinking_tokens"], 0)

    def test_a_blocked_agent_logs_zero_thinking(self):
        self.kill("dr_aqua")
        self.execute(FACTUAL, "free", FakeAnthropic())
        self.assertEqual(self.pg.meta("dr_aqua")["thinking_tokens"], 0)


class ThinkingSettingPerModelTests(unittest.TestCase):
    """What each model is SENT. The values were measured with real calls (see THINKING_BY_TIER): Haiku accepts disabled, rejects between_tools."""

    def setUp(self):
        patcher = mock.patch.object(lx, "AsyncAnthropic", side_effect=AssertionError("the real Anthropic client was built"))
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, name, value in ((lx.kill_switch, "killed_agents", mock.AsyncMock(return_value={})),
                                    (lx.audit, "record_execution", mock.AsyncMock(return_value=1))):
            stub = mock.patch.object(target, name, value)
            stub.start()
            self.addCleanup(stub.stop)

    def run_plan(self, query, tier, fake):
        orch = oa.OrchestratorV1()
        plan = orch.plan_orchestration(query, tier)
        return run(lx.execute_plan(plan, query, client=fake, cost_tracker=orch.cost_tracker))

    def test_haiku_is_sent_thinking_disabled(self):
        fake = FakeAnthropic()
        self.run_plan(FACTUAL, "free", fake)
        self.assertEqual(fake.calls[0]["thinking"], {"type": "disabled"})
        self.assertEqual(fake.calls[0]["model"], lx.tier_model("haiku"))

    def test_haiku_is_never_sent_the_setting_it_rejects(self):
        fake = FakeAnthropic()
        self.run_plan(FACTUAL, "free", fake)
        self.assertNotEqual(fake.calls[0]["thinking"]["type"], "between_tools")  # HTTP 400 on the real Haiku

    def test_sonnet_agents_are_sent_the_councils_between_tools(self):
        for query, tier in ((ANALYTICAL, "enterprise"), (STRATEGIC, "consultation"), (CODE_EDIT, "internal")):
            fake = FakeAnthropic({"cto": [thinking_reply(VALID_CTO_JSON)]})
            self.run_plan(query, tier, fake)
            for call in fake.calls:
                self.assertEqual(call["thinking"], {"type": "between_tools"}, (query, call["agent"]))
                self.assertEqual(call["model"], lx.tier_model("sonnet"))

    def test_every_agent_of_a_plan_gets_the_setting(self):
        fake = FakeAnthropic()
        self.run_plan(STRATEGIC, "internal", fake)  # cao, cmo, coo, cto
        self.assertEqual({c["agent"] for c in fake.calls}, {"cao", "cmo", "coo", "cto"})
        self.assertTrue(all("thinking" in c for c in fake.calls))

    def test_the_setting_is_kept_on_a_retry(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply("cut", stop="max_tokens"), thinking_reply("ok")]})
        self.run_plan(FACTUAL, "free", fake)
        self.assertEqual([c["thinking"] for c in fake.calls], [{"type": "disabled"}] * 2)

    def test_an_unknown_tier_sends_no_thinking_parameter_at_all(self):
        for tier in ("opus", "something_new", ""):
            self.assertIsNone(lx.thinking_for(tier))

    def test_a_call_without_a_tier_sends_no_thinking_parameter(self):
        fake = FakeAnthropic()
        run(lx.run_agent("dr_aqua", FACTUAL, model="m", enforce_json=False, max_retries=0, client=fake))
        self.assertNotIn("thinking", fake.calls[0])

    def test_sonnet_follows_council_thinking_and_omit_sends_nothing(self):
        with mock.patch.dict(lx.THINKING_BY_TIER, {"sonnet": {"type": "omit"}}):
            self.assertIsNone(lx.thinking_for("sonnet"))
        with mock.patch.dict(lx.THINKING_BY_TIER, {"sonnet": {"type": "adaptive"}}):
            self.assertEqual(lx.thinking_for("sonnet"), {"type": "adaptive"})

    def test_the_returned_setting_is_a_copy_so_a_caller_cannot_change_the_table(self):
        lx.thinking_for("haiku")["type"] = "tampered"
        self.assertEqual(lx.thinking_for("haiku"), {"type": "disabled"})

    def test_the_default_for_sonnet_is_the_councils_value(self):
        from app.agents import council
        self.assertEqual(lx.THINKING_BY_TIER["sonnet"]["type"], council.THINKING_MODE)

    def test_every_parameter_sent_is_one_the_real_sdk_accepts(self):
        import inspect
        from anthropic.resources.messages import AsyncMessages
        accepted = set(inspect.signature(AsyncMessages.create).parameters)
        self.assertIn("thinking", accepted)
        fake = FakeAnthropic({"cto": [thinking_reply(VALID_CTO_JSON)]})
        self.run_plan(CODE_EDIT, "internal", fake)
        self.run_plan(FACTUAL, "free", fake)
        for call in fake.calls:
            self.assertLessEqual(set(call) - {"agent"}, accepted)


class TruncationWithThinkingOffTests(unittest.TestCase):
    """The fixed behaviour, in the shape of the real measurement: with thinking disabled Haiku finished (459 of 1000 tokens, thinking 0)."""

    def setUp(self):
        for target, name, value in ((lx.kill_switch, "killed_agents", mock.AsyncMock(return_value={})),
                                    (lx.audit, "record_execution", mock.AsyncMock(return_value=1))):
            stub = mock.patch.object(target, name, value)
            stub.start()
            self.addCleanup(stub.stop)

    def test_a_response_with_no_thinking_completes_on_the_first_attempt_within_the_cap(self):
        fake = FakeAnthropic({"dr_aqua": [thinking_reply("A full answer " * 90, thinking=0, tokens_out=459)]})
        orch = oa.OrchestratorV1()
        result = run(lx.execute_plan(orch.plan_orchestration(FACTUAL, "free"), FACTUAL, client=fake, cost_tracker=orch.cost_tracker))
        (agent,) = result["agents"]
        self.assertEqual((result["status"], agent["status"], len(agent["attempts"])), ("completed", "completed", 1))
        self.assertEqual((agent["thinking_tokens"], agent["error"]), (0, None))
        self.assertLess(agent["output_tokens"], agent["attempts"][0]["max_tokens"])  # it fit: no truncation, no retry
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(result["total_cost_usd"], 0.001)


if __name__ == "__main__":
    unittest.main()
