"""
Integration tests for Tier 4 routing: the complexity classifier wired into the consultation pipeline (app/agents/tier4_routing.py, consultation.run_consultation, council.call_model).

    cd backend; python -m unittest tests.test_tier4_integration

The REAL pipeline runs (plan given, decompose, gate, five domain sub-tasks, synthesis, COO quality gate) against two scripted fakes: the Anthropic client (council._client, which records the model and the thinking
setting of every request) and the OpenAI-style qwen4-max client (qwen_client._client, which answers each stage by its system prompt). No network, no real model, no database: the audit write is an in-memory recorder.
What is proven:
  * ENABLE_TIER4_ROUTING OFF (the default, and any value but on/true/1/yes): the classifier is NEVER called, every call goes to council.COUNCIL_MODEL with the same thinking setting as before, qwen4-max is never
    called, nothing is audited and the Tier 4 ledger stays empty;
  * ON: a simple query goes to qwen4-max, a complex one to claude-opus (the OPUS_MODEL id, no thinking parameter), a classifier failure of any kind to qwen4-max;
  * a failed qwen4-max call is a gap, never a silent fallback to Sonnet or Opus;
  * one tier4_routing_decision audit row per CONSULTATION (not per call), never the query, none for a declined consultation;
  * the cost governor meters each model's calls and dollars apart from the other and apart from the security screen's totals;
  * two consultations running at once keep their own models; the Council's own sessions are untouched.
NOT proven: the real Qwen and Anthropic services (no keys here).
"""

import asyncio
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

from app.agents import consult_quality_gate, consult_synthesis, consultation, council, tier4_routing  # noqa: E402
from app.agents import council_governance as gov  # noqa: E402
from app.agents.model_tiers import tier_model  # noqa: E402
from app.governance import cost_governance as cg  # noqa: E402
from app.governance import db, kill_switch  # noqa: E402
from app.governance import qwen_client as q  # noqa: E402
from app.governance import routing_audit as ra  # noqa: E402
from app.governance import tier4_classifier as t4  # noqa: E402
from tests.test_consultation_decomposition import PASS_VERDICT, SEATS, SynthAwareModel, derived_memo, subtask_reply  # noqa: E402
from tests.test_council_governance import Switch  # noqa: E402
from tests.test_council_protocol import FakeModel  # noqa: E402
from tests.test_qwen_routing import Recorder  # noqa: E402

SIMPLE_QUERY = "Summarize the Q3 report on tilapia hatchery performance"
COMPLEX_QUERY = "Design a novel multi-stakeholder partnership model for government grant application"
SECRET = "hunter2-SECRET-passphrase"
KEY_ENV = {"QWEN_API_KEY": "test-key", "QWEN_BASE_URL": "https://example.invalid/v1"}
CLEAN_ENV = {name: "" for name in ("ENABLE_TIER4_ROUTING", "ENABLE_TIER4_MODEL_CLASSIFIER", "TIER4_COMPLEXITY_THRESHOLD", "QWEN4_MAX_MODEL", "QWEN4_MAX_SPEND_CAP_USD", "ANTHROPIC_API_KEY",
                                "QWEN_API_KEY", "DASHSCOPE_API_KEY", "QWEN_BASE_URL", "OPUS_MODEL", "HAIKU_MODEL")}
PLAN = {"status": "planned", "refused": False, "required_approver": "coo", "classification": {"query_type": "strategic", "risk_level": "medium"},
        "execution_plan": {"agents_in_order": ["cao", "cmo", "coo", "cto"]}}  # the planner's own four: the consultation adds the CSO; the CTO is reachable at consultation (the full executive team)
CALLS = 5 + 1 + 1  # five domain sub-tasks (CAO, CMO, COO, CTO, CSO), one synthesis, one COO quality gate
QWEN_TOKENS = (1000, 500)
QWEN_COST_PER_CALL = (1000 * 1.50 + 500 * 4.50) / 1_000_000
# SynthAwareModel's default tokens: 4 sub-tasks of (100 in, 40 out) is NOT its default here: FakeModel's usage is (50, 50), the synthesis is (400, 150) and the gate (300, 60).
OPUS_INPUT, OPUS_OUTPUT = 5 * 50 + 400 + 300, 5 * 50 + 150 + 60
OPUS_COST = (OPUS_INPUT * 4.0 + OPUS_OUTPUT * 20.0) / 1_000_000  # Claude Opus at $4 / $20 per million input / output tokens (tier4_classifier.OPUS_USD_PER_MILLION)


class RecordingModel(SynthAwareModel):
    """The scripted Anthropic client, plus the model id and thinking setting of every request it receives."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.requests = []

    async def _create(self, **kw):
        self.requests.append({"model": kw.get("model"), "thinking": kw.get("thinking", "<not sent>")})
        return await super()._create(**kw)


class FakeQwenConsultant:
    """The OpenAI-style qwen4-max client: answers each consultation stage (a domain seat, the synthesis, the COO gate) from its system prompt. Every request is recorded."""

    def __init__(self, tokens=QWEN_TOKENS):
        self.calls, self.tokens = [], tokens
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    @staticmethod
    def _answer(system, user):
        if system == consult_synthesis.SYNTHESIS_SYSTEM_PROMPT.strip():
            return derived_memo(user)
        if system == consult_quality_gate.GATE_SYSTEM_PROMPT.strip():
            return PASS_VERDICT
        agent = next(a for a in SEATS if f"You are AI_{a.upper()}" in system)
        return subtask_reply(agent)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        system, user = kwargs["messages"][0]["content"], kwargs["messages"][-1]["content"]
        usage = SimpleNamespace(prompt_tokens=self.tokens[0], completion_tokens=self.tokens[1])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._answer(system, user)), finish_reason="stop")], usage=usage)


class Tier4IntegrationCase(unittest.IsolatedAsyncioTestCase):
    """A clean environment, an in-memory audit, a fresh governor and meters, and no database; undone after each test."""

    def setUp(self):
        self.audit = Recorder()
        self.sessions, self.agent_rows = mock.AsyncMock(return_value=True), mock.AsyncMock(return_value=99)
        patches = [mock.patch.object(gov, "record_session", self.sessions), mock.patch.object(gov, "record_agent_run", self.agent_rows),
                   mock.patch.object(ra, "BACKGROUND", False), mock.patch.object(db, "is_configured", return_value=True),
                   mock.patch.object(ra, "_write_tier4_sync", lambda *args: self.audit.write(*args)), mock.patch.object(t4, "_client", None)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        cg.reset_cost_governor()
        self.addCleanup(cg.reset_cost_governor)
        for reset in (q.reset_qwen4_max_spend, q.reset_coder_spend, q.reset_spend, t4.reset_spend):
            reset()
            self.addCleanup(reset)
        self.anthropic, self.qwen = RecordingModel(), FakeQwenConsultant()

    async def consult_many(self, *queries, flag="true", configured=True, env=None, plan=PLAN, tier="consultation"):
        """Run these consultations AT THE SAME TIME (one is just a normal run) against self.anthropic and self.qwen, with the flag set to ``flag`` ("" leaves it unset)."""
        values = {**CLEAN_ENV, **(KEY_ENV if configured else {}), "ENABLE_TIER4_ROUTING": flag, **(env or {})}
        with mock.patch.dict(os.environ, values), mock.patch.object(kill_switch, "killed_agents", Switch({})), mock.patch.object(council, "_client", self.anthropic), \
                mock.patch.object(q, "_client", self.qwen):
            return await asyncio.gather(*(consultation.run_consultation(query, tier, plan=plan) for query in queries))

    async def consult(self, query=SIMPLE_QUERY, **kw):
        return (await self.consult_many(query, **kw))[0]

    def tier4_report(self):
        return cg.get_cost_governor().get_tier4_report()


# ------------------------------------------------------------------------------------------------ 1. the flag is OFF
class RoutingOffTests(Tier4IntegrationCase):
    async def test_off_by_default_nothing_is_classified_and_every_call_uses_the_council_model(self):
        with mock.patch.object(t4, "aclassify_tier4_complexity", mock.AsyncMock()) as aclassify, mock.patch.object(t4, "classify_tier4_complexity", mock.Mock()) as classify:
            for flag in ("", "false"):  # unset, and explicitly off
                with self.subTest(flag=flag):
                    report = await self.consult(COMPLEX_QUERY, flag=flag)  # even a query the classifier would send to Opus
                    self.assertEqual((report["status"], report["delivery"]), (consultation.DONE, consultation.DELIVERY_SYNTHESISED))
            aclassify.assert_not_called()
            classify.assert_not_called()
        self.assertEqual(len(self.anthropic.requests), 2 * CALLS)
        self.assertEqual({r["model"] for r in self.anthropic.requests}, {council.COUNCIL_MODEL})  # Sonnet (COUNCIL_MODEL), not Opus and not qwen4-max
        self.assertNotIn(tier_model("opus"), {r["model"] for r in self.anthropic.requests})

    async def test_off_sends_exactly_the_request_it_always_sent_and_touches_nothing_tier_4(self):
        report = await self.consult(COMPLEX_QUERY, flag="false")
        self.assertEqual([r["thinking"] for r in self.anthropic.requests], [{"type": council.THINKING_MODE}] * CALLS)  # the thinking setting is unchanged
        self.assertEqual(self.qwen.calls, [])  # qwen4-max is never called
        self.assertIsNone(report["tier4_routing"])  # the report says routing was off
        self.assertEqual(self.audit.rows, [])  # no tier4_routing_decision row
        self.assertEqual({name: (m["calls_today"], m["spend_today"]) for name, m in self.tier4_report()["models"].items()}, {"qwen4-max": (0, 0.0), "claude-opus": (0, 0.0)})
        for call in self.agent_rows.await_args_list:  # the per-call audit rows name the council model, as before
            self.assertEqual(call.kwargs["model"], council.COUNCIL_MODEL)
        self.assertIsNone(tier4_routing.current_model())

    def test_any_value_but_on_true_1_yes_is_off(self):
        for value in ("false", "0", "off", "no", "enabled", "tru", " ", ""):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"ENABLE_TIER4_ROUTING": value}):
                self.assertFalse(tier4_routing.routing_enabled())
        for value in ("on", "true", "TRUE", "1", "yes", " Yes "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"ENABLE_TIER4_ROUTING": value}):
                self.assertTrue(tier4_routing.routing_enabled())

    def test_the_flag_defaults_to_false_in_env_example(self):
        lines = [line.strip() for line in (BACKEND_DIR / ".env.example").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line for line in lines if line.startswith("ENABLE_TIER4_ROUTING")], ["ENABLE_TIER4_ROUTING=false"])


# ------------------------------------------------------------------------------------------------ 2. the flag is ON
class RoutingOnTests(Tier4IntegrationCase):
    async def test_a_simple_query_is_routed_to_qwen4_max(self):
        report = await self.consult(SIMPLE_QUERY)
        self.assertEqual((report["status"], report["delivery"]), (consultation.DONE, consultation.DELIVERY_SYNTHESISED))  # the same outcome as the Anthropic run: every domain answered, no gap
        self.assertEqual(report["tier4_routing"]["model"], "qwen4-max")
        self.assertEqual(len(self.qwen.calls), CALLS)
        self.assertEqual(self.anthropic.requests, [])  # nothing went to Anthropic
        self.assertEqual({c["model"] for c in self.qwen.calls}, {"qwen4-max"})
        self.assertEqual({c["messages"][0]["role"] for c in self.qwen.calls}, {"system"})
        self.assertEqual([d["agent_id"] for d in report["domains"]], ["cao", "cmo", "coo", "cto", "cso"])
        for call in self.agent_rows.await_args_list:
            self.assertEqual(call.kwargs["model"], "qwen4-max")

    async def test_a_complex_query_is_routed_to_claude_opus_with_no_thinking_parameter(self):
        report = await self.consult(COMPLEX_QUERY)
        self.assertEqual((report["status"], report["delivery"]), (consultation.DONE, consultation.DELIVERY_SYNTHESISED))
        self.assertEqual(report["tier4_routing"]["model"], "claude-opus")
        self.assertEqual(self.qwen.calls, [])  # nothing went to qwen4-max
        self.assertEqual(len(self.anthropic.requests), CALLS)
        self.assertEqual({r["model"] for r in self.anthropic.requests}, {tier_model("opus")})  # the opus tier's id (OPUS_MODEL), for the sub-tasks, the synthesis and the gate alike
        self.assertEqual({r["thinking"] for r in self.anthropic.requests}, {"<not sent>"})  # no thinking value has been measured for Opus: none is sent
        for call in self.agent_rows.await_args_list:
            self.assertEqual(call.kwargs["model"], tier_model("opus"))

    async def test_the_opus_model_id_follows_OPUS_MODEL(self):
        await self.consult(COMPLEX_QUERY, env={"OPUS_MODEL": "claude-opus-test-id"})
        self.assertEqual({r["model"] for r in self.anthropic.requests}, {"claude-opus-test-id"})

    async def test_the_report_carries_numbers_and_fixed_words_only(self):
        report = await self.consult(COMPLEX_QUERY)
        view = report["tier4_routing"]
        self.assertEqual(set(view), set(tier4_routing.REPORT_KEYS))
        self.assertEqual((view["model"], view["source"], view["threshold"]), ("claude-opus", "heuristic", 0.7))
        self.assertGreaterEqual(view["complexity_score"], 0.7)
        self.assertNotIn(COMPLEX_QUERY, json.dumps(view))


class RoutingScopeTests(Tier4IntegrationCase):
    async def test_a_declined_consultation_is_neither_classified_nor_audited_nor_called(self):
        not_strategic = {**PLAN, "classification": {"query_type": "factual"}}
        with mock.patch.object(t4, "aclassify_tier4_complexity", mock.AsyncMock()) as aclassify:
            report = await self.consult(COMPLEX_QUERY, plan=not_strategic)
        self.assertEqual((report["status"], report["model_calls"]), (consultation.DECLINED, 0))
        aclassify.assert_not_called()
        self.assertEqual((self.audit.rows, self.anthropic.requests, self.qwen.calls), ([], [], []))

    async def test_two_consultations_at_once_each_keep_their_own_model(self):
        simple, complex_ = await self.consult_many(SIMPLE_QUERY, COMPLEX_QUERY)
        self.assertEqual((simple["tier4_routing"]["model"], complex_["tier4_routing"]["model"]), ("qwen4-max", "claude-opus"))
        self.assertEqual((len(self.qwen.calls), len(self.anthropic.requests)), (CALLS, CALLS))  # no call of one leaked into the other's model
        self.assertEqual({r["model"] for r in self.anthropic.requests}, {tier_model("opus")})
        self.assertEqual({c["model"] for c in self.qwen.calls}, {"qwen4-max"})
        self.assertIsNone(tier4_routing.current_model())  # and the scope ended with the run

    async def test_a_call_outside_a_consultation_is_unchanged_even_with_the_flag_on(self):
        """The Council's own sessions (and the boardroom's gate) call call_model outside a consultation: with the flag ON they still get COUNCIL_MODEL and the thinking setting, and nothing is metered."""
        model = FakeModel(text_override="plain answer")
        with mock.patch.dict(os.environ, {**CLEAN_ENV, "ENABLE_TIER4_ROUTING": "true", **KEY_ENV}), mock.patch.object(council, "_client", model), mock.patch.object(q, "_client", self.qwen):
            reply = await council.call_model("sys", "user", max_tokens=100, budget=council.Budget())
        self.assertEqual(reply.text, "plain answer")
        self.assertEqual((model.calls[0]["thinking"], self.qwen.calls), ({"type": council.THINKING_MODE}, []))
        self.assertEqual(self.tier4_report()["total"], {"spend_today": 0.0, "spend_month": 0.0})

    def test_a_label_that_is_not_a_tier_4_model_opens_no_route(self):
        for label in (None, "", "claude-sonnet-5-5", "gpt-9"):
            with self.subTest(label=label), tier4_routing.routed_to(label):
                self.assertIsNone(tier4_routing.current_model())
                self.assertEqual(tier4_routing.active_model("the-default"), "the-default")
        with tier4_routing.routed_to("qwen4-max"):
            self.assertEqual((tier4_routing.current_model(), tier4_routing.active_model("the-default")), ("qwen4-max", q.qwen4_max_model()))
        self.assertIsNone(tier4_routing.current_model())


# ------------------------------------------------------------------------------------------------ 3. errors
class FailSafeTests(Tier4IntegrationCase):
    async def assert_routed_to_qwen4_max(self, report):
        self.assertEqual(report["tier4_routing"]["model"], "qwen4-max")
        self.assertEqual(report["tier4_routing"]["source"], "fallback")
        self.assertEqual((len(self.qwen.calls), self.anthropic.requests), (CALLS, []))  # the cheaper model, and nothing went to Anthropic

    async def test_a_classifier_that_breaks_inside_is_qwen4_max_and_is_still_audited(self):
        with mock.patch.object(t4, "_score", side_effect=RuntimeError(SECRET)), self.assertLogs(t4.logger, level="WARNING") as logs:
            report = await self.consult(COMPLEX_QUERY)  # a query that would otherwise be Opus
        await self.assert_routed_to_qwen4_max(report)
        self.assertNotIn(SECRET, "\n".join(logs.output))  # only the error TYPE is logged
        (row,) = self.audit.of("tier4_inference")
        self.assertEqual((row["model"], row["source"], row["confidence"], row["complexity_score"]), ("qwen4-max", "fallback", 0.0, 0.0))

    async def test_the_classifier_thread_failing_is_qwen4_max(self):
        with mock.patch.object(t4, "classify_tier4_complexity", side_effect=RuntimeError(SECRET)), self.assertLogs(t4.logger, level="WARNING") as logs:
            report = await self.consult(COMPLEX_QUERY)
        await self.assert_routed_to_qwen4_max(report)
        self.assertNotIn(SECRET, "\n".join(logs.output))

    async def test_an_async_classifier_that_raises_is_qwen4_max_in_the_routing_layer_too(self):
        with mock.patch.object(t4, "aclassify_tier4_complexity", mock.AsyncMock(side_effect=RuntimeError(SECRET))), self.assertLogs(tier4_routing.logger, level="WARNING") as logs:
            report = await self.consult(COMPLEX_QUERY)
        await self.assert_routed_to_qwen4_max(report)
        self.assertNotIn(SECRET, "\n".join(logs.output))

    async def test_a_decision_that_is_not_one_of_the_two_models_is_qwen4_max(self):
        for bad in ("garbage", None, {"model": "gpt-9"}, {}):
            with self.subTest(bad=bad), mock.patch.object(t4, "aclassify_tier4_complexity", mock.AsyncMock(return_value=bad)), mock.patch.dict(os.environ, {"ENABLE_TIER4_ROUTING": "true"}):
                decision = await tier4_routing.classify(COMPLEX_QUERY, {"query_type": "strategic"})
                self.assertEqual((decision["model"], decision["source"], decision["confidence"]), ("qwen4-max", "fallback", 0.0))

    async def test_a_query_that_is_not_text_is_qwen4_max_and_never_raises(self):
        with mock.patch.dict(os.environ, {"ENABLE_TIER4_ROUTING": "true"}):
            decision = await tier4_routing.classify(12345, {"query_type": "strategic"})
        self.assertEqual((decision["model"], decision["source"]), ("qwen4-max", "fallback"))

    async def test_a_failed_qwen4_max_call_is_a_gap_and_never_falls_back_to_another_model(self):
        with self.assertLogs("app.governance.qwen_client", level="WARNING"):
            report = await self.consult(SIMPLE_QUERY, configured=False)  # no QWEN key or base URL: every qwen4-max call fails (not_configured)
        self.assertEqual(report["tier4_routing"]["model"], "qwen4-max")
        self.assertEqual((report["status"], report["delivery"]), (consultation.FAILED, "failed"))  # fewer than MIN_COVERED domains answered: reported, not raised
        self.assertEqual((self.anthropic.requests, self.qwen.calls), ([], []))  # NO fallback to Sonnet or Opus, and nothing reached the Qwen service
        self.assertTrue(all(d["status"] == "failed" and "RoutedCallFailed" in d["error"] for d in report["domains"]))
        self.assertEqual(self.tier4_report()["total"], {"spend_today": 0.0, "spend_month": 0.0})  # a call that never happened costs nothing


# ------------------------------------------------------------------------------------------------ 4. audit
class AuditTests(Tier4IntegrationCase):
    async def test_one_routing_row_per_consultation_with_its_model_and_never_the_query(self):
        await self.consult(COMPLEX_QUERY + " " + SECRET)
        (row,) = self.audit.of("tier4_inference")  # one row for the consultation, not one per model call (there were CALLS of those)
        self.assertEqual(set(row), set(ra.TIER4_KEYS))
        self.assertEqual((row["model"], row["source"], row["agent_role"], row["threshold"]), ("claude-opus", "heuristic", "consultation", 0.7))
        self.assertGreaterEqual(row["complexity_score"], 0.7)
        self.assertEqual(row["query_chars"], len(COMPLEX_QUERY + " " + SECRET))
        self.assertEqual(len(row["query_hash"]), 16)
        self.assertNotIn(SECRET, json.dumps(row))
        self.assertNotIn("Design a novel", json.dumps(row))
        self.assertEqual(len(self.anthropic.requests), CALLS)

    async def test_the_row_of_a_simple_query_names_qwen4_max(self):
        await self.consult(SIMPLE_QUERY)
        (row,) = self.audit.of("tier4_inference")
        self.assertEqual((row["model"], row["source"]), ("qwen4-max", "heuristic"))
        self.assertLess(row["complexity_score"], 0.7)

    async def test_each_concurrent_consultation_gets_its_own_row(self):
        await self.consult_many(SIMPLE_QUERY, COMPLEX_QUERY)
        self.assertEqual(sorted(row["model"] for row in self.audit.of("tier4_inference")), ["claude-opus", "qwen4-max"])

    async def test_off_writes_no_routing_row(self):
        await self.consult(COMPLEX_QUERY, flag="false")
        self.assertEqual(self.audit.rows, [])

    async def test_the_session_audit_row_still_has_no_text(self):
        await self.consult(COMPLEX_QUERY + " " + SECRET)
        ((_, details), _) = self.sessions.await_args
        self.assertNotIn(SECRET, json.dumps(details))
        self.assertEqual(details["totals"]["calls"], CALLS)


# ------------------------------------------------------------------------------------------------ 5. cost
class CostTests(Tier4IntegrationCase):
    def models(self):
        return {name: (m["calls_today"], m["spend_today"]) for name, m in self.tier4_report()["models"].items()}

    async def test_qwen4_max_calls_are_metered_under_qwen4_max_only(self):
        await self.consult(SIMPLE_QUERY)
        models = self.models()
        self.assertEqual(models["claude-opus"], (0, 0.0))
        self.assertEqual(models["qwen4-max"][0], CALLS)
        self.assertAlmostEqual(models["qwen4-max"][1], CALLS * QWEN_COST_PER_CALL, places=6)  # 7 calls of (1000 in, 500 out) at $1.50 / $4.50 per million
        self.assertAlmostEqual(self.tier4_report()["total"]["spend_today"], CALLS * QWEN_COST_PER_CALL, places=6)

    async def test_opus_calls_are_metered_under_claude_opus_only(self):
        await self.consult(COMPLEX_QUERY)
        models = self.models()
        self.assertEqual(models["qwen4-max"], (0, 0.0))
        self.assertEqual(models["claude-opus"][0], CALLS)
        self.assertAlmostEqual(OPUS_COST, 0.0130, places=6)  # hand-derived: 950 input and 460 output tokens at $4 / $20 per million
        self.assertAlmostEqual(models["claude-opus"][1], OPUS_COST, places=6)

    async def test_two_consultations_add_up_per_model(self):
        await self.consult_many(SIMPLE_QUERY, COMPLEX_QUERY)
        models = self.models()
        self.assertEqual((models["qwen4-max"][0], models["claude-opus"][0]), (CALLS, CALLS))
        self.assertAlmostEqual(self.tier4_report()["total"]["spend_today"], CALLS * QWEN_COST_PER_CALL + OPUS_COST, places=6)

    async def test_the_security_screens_spend_report_is_never_touched(self):
        await self.consult_many(SIMPLE_QUERY, COMPLEX_QUERY)
        screen = cg.get_cost_governor().get_spend_report()
        self.assertEqual(set(screen["models"]), {"qwen", "claude", "haiku"})
        self.assertEqual((screen["total"]["spend_today"], screen["total"]["spend_month"]), (0.0, 0.0))
        self.assertEqual([m["calls_today"] for m in screen["models"].values()], [0, 0, 0])

    async def test_qwen4_maxs_own_meter_counts_its_calls_and_the_ledger_carries_its_usage(self):
        await self.consult(SIMPLE_QUERY)
        spend = q.qwen4_max_spend()
        self.assertEqual(spend["calls"], CALLS)
        self.assertAlmostEqual(spend["estimated_usd"], CALLS * QWEN_COST_PER_CALL, places=6)
        ((_, details), _) = self.sessions.await_args
        self.assertEqual(details["totals"]["input_tokens"], CALLS * QWEN_TOKENS[0])  # the ledger carries the real usage the qwen4-max reply reported
        self.assertEqual(details["totals"]["output_tokens"], CALLS * QWEN_TOKENS[1])

    async def test_routing_changes_the_model_not_the_flat_cost_basis(self):
        off = await self.consult(COMPLEX_QUERY, flag="false")
        on = await self.consult(COMPLEX_QUERY, flag="true")
        self.assertEqual((off["totals"]["flat_cost_usd"], on["totals"]["flat_cost_usd"]), (0.045, 0.045))  # CAO 0.01 + CMO 0.01 + COO 0.005 + CTO 0.01 + CSO 0.01: the registry's flat prices, as before


if __name__ == "__main__":
    unittest.main()
