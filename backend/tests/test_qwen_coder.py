"""
Tests for qwen_generate_code, the Qwen-Coder call behind the CTO's code-writing capability (app/governance/qwen_client.py).

    cd backend; python -m unittest tests.test_qwen_coder

NO network, NO real model, NO database: the Qwen client is a scripted fake. What is proven:
  * a good reply is returned as the code string; a reply that is one markdown fence is returned without it; the request carries the brief's prompt template, the requirements, the context only when given,
    the coder model, temperature 0 and the output limit;
  * every failure (timeout, API error, empty reply, a reply cut off by max_tokens, nothing to write, no key or base URL) returns "" and never raises, and the log holds the error TYPE, never the prompt or the code;
  * cost: the spend records the real usage tokens at the model's price (or an estimate from the text when the reply has no usage), and a failed call before any reply costs nothing;
  * circuit breaker: it trips after FAILURE_THRESHOLD failures in a row, then no call is made; an HTTP 400 or a cut-off reply does not count; a success resets the count; it recovers after the cooldown;
  * spend cap: calls stop once QWEN_CODER_SPEND_CAP_USD is reached; a value that is not a number above zero is the DEFAULT cap of 10.0, never no cap;
  * separation: the coder's breaker, cap and totals are NOT the routing screen's, in both directions, and ENABLE_QWEN_ROUTING does not gate code generation.
NOT proven here: the real Qwen service (no key was available): its URL, the model id and the reply shape are untested. See the module docstring of qwen_client.py.
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import qwen_client as q  # noqa: E402

ENV = {"QWEN_API_KEY": "test-key", "QWEN_BASE_URL": "https://example.invalid/v1"}
CODE = "def add(a: int, b: int) -> int:\n    return a + b"
PROMPT = "Write a function add(a, b) that returns the sum of two integers."
SECRET_PROMPT = "write code that uses the password hunter2-SECRET"
PLAIN_MESSAGE = "What is the survival rate in pond 3?"
SAFE_VERDICT = '{"category": "SAFE", "confidence": 0.95, "reasoning": "ok"}'


class FakeApiError(Exception):
    def __init__(self, status_code):
        super().__init__("SECRET api failure")
        self.status_code = status_code


class FakeQwen:
    """The OpenAI-style client: ``reply`` is the text (or an Exception to raise); every request is recorded."""

    def __init__(self, reply=CODE, prompt_tokens=200, completion_tokens=100, finish_reason="stop"):
        self.reply, self.calls, self.tokens, self.finish_reason = reply, [], (prompt_tokens, completion_tokens), finish_reason
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.reply, Exception):
            raise self.reply
        usage = SimpleNamespace(prompt_tokens=self.tokens[0], completion_tokens=self.tokens[1]) if self.tokens else None
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply), finish_reason=self.finish_reason)], usage=usage)


class CoderCase(unittest.TestCase):
    """A key and base URL, a fake client and clean meters; undone after each test."""

    env = ENV

    def setUp(self):
        self.qwen = FakeQwen()
        # clear=True: whatever QWEN_* the developer's shell has set must not leak into a test
        patches = [mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(q, "_client", self.qwen)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        q.reset_coder_spend()
        q.reset_spend()
        self.addCleanup(q.reset_coder_spend)
        self.addCleanup(q.reset_spend)

    def fail(self, times):
        self.qwen.reply = TimeoutError("SECRET timeout")
        for _ in range(times):
            q.qwen_generate_code(PROMPT)

    def expected_cost(self, prompt_tokens=200, completion_tokens=100):
        return (prompt_tokens * 0.30 + completion_tokens * 1.50) / 1_000_000

    def sent(self):
        """The text of the one user message of the last request."""
        return self.qwen.calls[-1]["messages"][0]["content"]


class ReturnsCodeTests(CoderCase):
    def test_a_good_reply_is_returned_as_the_code(self):
        self.assertEqual(q.qwen_generate_code(PROMPT), CODE)

    def test_the_default_model_is_the_one_on_the_current_price_list(self):
        self.assertEqual(q.CODER_DEFAULT_MODEL, "qwen3-coder-flash")
        q.qwen_generate_code(PROMPT)
        self.assertEqual(self.qwen.calls[0]["model"], "qwen3-coder-flash")

    def test_the_model_comes_from_the_environment_only(self):
        with mock.patch.dict(os.environ, {"QWEN_CODER_MODEL": "qwen-test-coder"}):
            q.qwen_generate_code(PROMPT)
        self.assertEqual(self.qwen.calls[0]["model"], "qwen-test-coder")

    def test_the_routing_model_setting_does_not_choose_the_coder_model(self):
        with mock.patch.dict(os.environ, {"QWEN_MODEL": "qwen-routing-model"}):
            q.qwen_generate_code(PROMPT)
        self.assertEqual(self.qwen.calls[0]["model"], q.CODER_DEFAULT_MODEL)

    def test_the_request_carries_the_brief_template_zero_temperature_and_the_default_limit(self):
        q.qwen_generate_code(PROMPT)
        (call,) = self.qwen.calls
        self.assertEqual((call["temperature"], call["max_tokens"], call["timeout"]), (0, 4000, q.CODER_TIMEOUT_SECONDS))
        self.assertEqual([m["role"] for m in call["messages"]], ["user"])
        text = self.sent()
        self.assertIn("You are an expert Python developer. Write clean, production-ready code based on the following requirements.", text)
        self.assertIn("Requirements:\n" + PROMPT, text)
        self.assertTrue(text.endswith("Return ONLY the code, no explanations. Use proper Python conventions, type hints, and error handling."))

    def test_without_context_the_request_has_no_context_section(self):
        for value in (None, "", "   "):
            q.qwen_generate_code(PROMPT, value)
            self.assertNotIn("Context:", self.sent(), repr(value))

    def test_with_context_the_request_carries_it_between_the_requirements_and_the_instruction(self):
        q.qwen_generate_code(PROMPT, "class Pond:\n    depth: float")
        text = self.sent()
        self.assertIn("Context:\nclass Pond:\n    depth: float", text)
        self.assertLess(text.index(PROMPT), text.index("class Pond"))
        self.assertLess(text.index("class Pond"), text.index("Return ONLY the code"))

    def test_the_prompt_and_the_context_are_clipped(self):
        q.qwen_generate_code("\u00a7" * (q.CODER_MAX_PROMPT_CHARS + 500), "\u00a4" * (q.CODER_MAX_CONTEXT_CHARS + 500))
        text = self.sent()  # the template holds neither character
        self.assertEqual((text.count("\u00a7"), text.count("\u00a4")), (q.CODER_MAX_PROMPT_CHARS, q.CODER_MAX_CONTEXT_CHARS))

    def test_a_reply_that_is_one_markdown_fence_is_returned_without_it(self):
        for reply in (f"```python\n{CODE}\n```", f"```\n{CODE}\n```", f"  ```python\n{CODE}```  "):
            self.qwen.reply = reply
            self.assertEqual(q.qwen_generate_code(PROMPT), CODE, reply)

    def test_a_fence_inside_the_code_is_left_alone(self):
        inside = 'DOC = """\n```python\nx = 1\n```\n"""\nprint(DOC)'
        self.qwen.reply = inside
        self.assertEqual(q.qwen_generate_code(PROMPT), inside)

    def test_the_output_limit_is_the_callers_within_bounds(self):
        for given, sent in ((1500, 1500), (999999, q.CODER_MAX_TOKENS_CEILING), (0, 4000), (-5, 4000), (True, 4000), ("100", 4000), (None, 4000), (2.5, 4000)):
            q.qwen_generate_code(PROMPT, max_tokens=given)
            self.assertEqual(self.qwen.calls[-1]["max_tokens"], sent, repr(given))


class ErrorHandlingTests(CoderCase):
    def test_a_timeout_returns_an_empty_string(self):
        self.qwen.reply = TimeoutError("SECRET timeout")
        self.assertEqual(q.qwen_generate_code(PROMPT), "")

    def test_an_api_failure_returns_an_empty_string(self):
        for status in (401, 429, 500, 503):
            self.qwen.reply = FakeApiError(status)
            self.assertEqual(q.qwen_generate_code(PROMPT), "", status)
            q.reset_coder_spend()

    def test_a_connection_error_and_an_odd_exception_return_an_empty_string(self):
        for error in (ConnectionError("down"), RuntimeError("boom"), ValueError("bad")):
            self.qwen.reply = error
            self.assertEqual(q.qwen_generate_code(PROMPT), "", repr(error))
            q.reset_coder_spend()

    def test_a_reply_with_no_choices_returns_an_empty_string(self):
        self.qwen.chat.completions.create = lambda **kw: SimpleNamespace(choices=[], usage=None)
        self.assertEqual(q.qwen_generate_code(PROMPT), "")

    def test_an_empty_or_blank_reply_returns_an_empty_string(self):
        for reply in ("", "   \n  ", None):
            self.qwen.reply = reply
            self.assertEqual(q.qwen_generate_code(PROMPT), "", repr(reply))
            q.reset_coder_spend()

    def test_a_reply_cut_off_by_max_tokens_returns_an_empty_string(self):
        self.qwen.finish_reason = "length"
        self.assertEqual(q.qwen_generate_code(PROMPT), "")

    def test_nothing_to_write_makes_no_call(self):
        for value in ("", "   ", None, 7, ["a"], b"bytes"):
            self.assertEqual(q.qwen_generate_code(value), "", repr(value))
        self.assertEqual(self.qwen.calls, [])

    def test_a_bad_context_type_is_ignored_not_a_crash(self):
        self.assertEqual(q.qwen_generate_code(PROMPT, 123), CODE)
        self.assertNotIn("Context:", self.sent())

    def test_it_never_raises_even_when_the_client_cannot_be_built(self):
        with mock.patch.object(q, "_client", None), mock.patch.object(q, "_get_client", side_effect=ImportError("no openai")):
            self.assertEqual(q.qwen_generate_code(PROMPT), "")

    def test_the_log_holds_the_error_type_never_the_prompt_the_code_or_the_error_text(self):
        self.qwen.reply = FakeApiError(500)
        with self.assertLogs(q.logger, level="WARNING") as logged:
            q.qwen_generate_code(SECRET_PROMPT, "context with hunter2-SECRET")
        output = "\n".join(logged.output)
        self.assertIn("FakeApiError", output)
        for secret in ("hunter2", "SECRET", "test-key"):
            self.assertNotIn(secret, output)

    def test_a_cut_off_reply_does_not_log_the_code(self):
        self.qwen.reply, self.qwen.finish_reason = "SECRET_PARTIAL_CODE = 1", "length"
        with self.assertLogs(q.logger, level="WARNING") as logged:
            q.qwen_generate_code(PROMPT)
        self.assertNotIn("SECRET", "\n".join(logged.output))


class NotConfiguredTests(CoderCase):
    env = {}

    def test_without_a_key_nothing_is_called(self):
        with mock.patch.dict(os.environ, {"QWEN_BASE_URL": "https://example.invalid/v1"}, clear=True):
            self.assertEqual(q.qwen_generate_code(PROMPT), "")
        self.assertEqual(self.qwen.calls, [])

    def test_without_a_base_url_nothing_is_called(self):
        with mock.patch.dict(os.environ, {"QWEN_API_KEY": "test-key"}, clear=True):
            self.assertEqual(q.qwen_generate_code(PROMPT), "")
        self.assertEqual(self.qwen.calls, [])

    def test_the_dashscope_key_name_also_works(self):
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k", "QWEN_BASE_URL": "https://example.invalid/v1"}, clear=True):
            self.assertEqual(q.qwen_generate_code(PROMPT), CODE)

    def test_the_routing_switch_does_not_gate_code_generation(self):
        for value in ("false", "true", ""):
            with mock.patch.dict(os.environ, {**ENV, "ENABLE_QWEN_ROUTING": value}, clear=True):
                self.assertEqual(q.qwen_generate_code(PROMPT), CODE, value)
                self.assertTrue(q.coder_enabled())


class CostTrackingTests(CoderCase):
    def test_a_call_is_recorded_with_its_real_tokens_and_the_models_price(self):
        q.qwen_generate_code(PROMPT)
        got = q.coder_spend()
        self.assertEqual((got["calls"], got["failures"], got["input_tokens"], got["output_tokens"]), (1, 0, 200, 100))
        self.assertAlmostEqual(got["estimated_usd"], self.expected_cost())
        self.assertAlmostEqual(got["estimated_usd"], 0.00021)

    def test_the_spend_adds_up_over_calls(self):
        for _ in range(3):
            q.qwen_generate_code(PROMPT)
        got = q.coder_spend()
        self.assertEqual((got["calls"], got["input_tokens"], got["output_tokens"]), (3, 600, 300))
        self.assertAlmostEqual(got["estimated_usd"], 3 * self.expected_cost())

    def test_a_full_default_answer_costs_about_six_tenths_of_a_cent_not_the_briefs_flat_figure(self):
        self.qwen.tokens = (500, 4000)
        q.qwen_generate_code(PROMPT)
        self.assertAlmostEqual(q.coder_spend()["estimated_usd"], (500 * 0.30 + 4000 * 1.50) / 1_000_000)
        self.assertGreater(q.coder_spend()["estimated_usd"], 0.005)

    def test_without_usage_in_the_reply_the_cost_is_estimated_from_the_text(self):
        self.qwen.tokens = None
        q.qwen_generate_code(PROMPT)
        got = q.coder_spend()
        self.assertEqual((got["input_tokens"], got["output_tokens"]), (len(q._coder_request(PROMPT, None)) // 4, len(CODE) // 4))
        self.assertGreater(got["estimated_usd"], 0)

    def test_an_unlisted_model_is_priced_high_so_the_cap_errs_towards_stopping(self):
        with mock.patch.dict(os.environ, {"QWEN_CODER_MODEL": "some-other-model"}):
            q.qwen_generate_code(PROMPT)
        self.assertAlmostEqual(q.coder_spend()["estimated_usd"], (200 * 1.60 + 100 * 9.60) / 1_000_000)
        self.assertGreater(q.coder_spend()["estimated_usd"], self.expected_cost())

    def test_a_call_that_failed_before_a_reply_costs_nothing_but_is_counted(self):
        self.qwen.reply = TimeoutError("x")
        q.qwen_generate_code(PROMPT)
        got = q.coder_spend()
        self.assertEqual((got["calls"], got["failures"], got["estimated_usd"]), (1, 1, 0.0))

    def test_a_cut_off_reply_is_a_failure_but_its_tokens_are_still_billed(self):
        self.qwen.finish_reason = "length"
        q.qwen_generate_code(PROMPT)
        got = q.coder_spend()
        self.assertEqual((got["calls"], got["failures"]), (1, 1))
        self.assertAlmostEqual(got["estimated_usd"], self.expected_cost())

    def test_a_refused_call_is_not_counted_because_nothing_was_sent(self):
        q.qwen_generate_code("")
        with mock.patch.dict(os.environ, {}, clear=True):
            q.qwen_generate_code(PROMPT)
        self.assertEqual(q.coder_spend()["calls"], 0)

    def test_reset_zeroes_the_totals(self):
        q.qwen_generate_code(PROMPT)
        q.reset_coder_spend()
        self.assertEqual(q.coder_spend(), {"calls": 0, "failures": 0, "input_tokens": 0, "output_tokens": 0, "estimated_usd": 0.0})

    def test_the_snapshot_is_a_copy(self):
        q.qwen_generate_code(PROMPT)
        q.coder_spend()["calls"] = 99
        self.assertEqual(q.coder_spend()["calls"], 1)


class CircuitBreakerTests(CoderCase):
    def test_it_trips_after_the_failure_threshold_and_then_no_call_is_made(self):
        self.fail(q.FAILURE_THRESHOLD)
        self.assertTrue(q._CODER.breaker_open())
        before = len(self.qwen.calls)
        self.qwen.reply = CODE  # the service is back, but the breaker has not cooled down
        self.assertEqual(q.qwen_generate_code(PROMPT), "")
        self.assertEqual(len(self.qwen.calls), before)

    def test_it_stays_closed_below_the_threshold(self):
        self.fail(q.FAILURE_THRESHOLD - 1)
        self.assertFalse(q._CODER.breaker_open())
        self.qwen.reply = CODE
        self.assertEqual(q.qwen_generate_code(PROMPT), CODE)

    def test_a_success_resets_the_count(self):
        self.fail(q.FAILURE_THRESHOLD - 1)
        self.qwen.reply = CODE
        q.qwen_generate_code(PROMPT)
        self.fail(q.FAILURE_THRESHOLD - 1)
        self.assertFalse(q._CODER.breaker_open())

    def test_after_the_cooldown_it_tries_again(self):
        self.fail(q.FAILURE_THRESHOLD)
        self.qwen.reply = CODE
        with mock.patch.object(q.time, "monotonic", return_value=time.monotonic() + q.COOLDOWN_SECONDS + 1):
            self.assertFalse(q._CODER.breaker_open())
            self.assertEqual(q.qwen_generate_code(PROMPT), CODE)

    def test_an_http_400_is_an_answer_about_the_request_not_an_outage(self):
        self.qwen.reply = FakeApiError(400)
        for _ in range(q.FAILURE_THRESHOLD + 2):
            q.qwen_generate_code(PROMPT)
        self.assertFalse(q._CODER.breaker_open())
        self.assertEqual(len(self.qwen.calls), q.FAILURE_THRESHOLD + 2)

    def test_cut_off_replies_do_not_trip_the_breaker(self):
        self.qwen.finish_reason = "length"
        for _ in range(q.FAILURE_THRESHOLD + 2):
            q.qwen_generate_code(PROMPT)
        self.assertFalse(q._CODER.breaker_open())

    def test_reset_closes_an_open_breaker(self):
        self.fail(q.FAILURE_THRESHOLD)
        q.reset_coder_spend()
        self.qwen.reply = CODE
        self.assertEqual(q.qwen_generate_code(PROMPT), CODE)


class SpendCapTests(CoderCase):
    def test_calls_stop_once_the_cap_is_reached(self):
        with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": str(self.expected_cost() * 1.5)}):
            first = q.qwen_generate_code(PROMPT)  # under the cap
            second = q.qwen_generate_code(PROMPT)  # reaches it
            third = q.qwen_generate_code(PROMPT)  # refused
        self.assertEqual((first, second, third), (CODE, CODE, ""))
        self.assertEqual(len(self.qwen.calls), 2)
        self.assertEqual(q.coder_spend()["calls"], 2)

    def test_a_cap_that_is_already_met_stops_the_next_call(self):
        q.qwen_generate_code(PROMPT)
        with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": str(self.expected_cost())}):
            self.assertTrue(q._CODER.over_cap())
            self.assertEqual(q.qwen_generate_code(PROMPT), "")
        self.assertEqual(len(self.qwen.calls), 1)

    def test_the_cap_is_read_on_every_call(self):
        q.qwen_generate_code(PROMPT)
        with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": "0.0000001"}):
            self.assertEqual(q.qwen_generate_code(PROMPT), "")
        self.assertEqual(q.qwen_generate_code(PROMPT), CODE)  # back to the default cap

    def test_the_default_cap_is_ten_dollars(self):
        self.assertEqual(q.CODER_DEFAULT_CAP_USD, 10.0)
        self.assertEqual(q._coder_cap(), 10.0)

    def test_the_default_cap_applies_when_unset(self):
        q._CODER.add(True, 0, 0, 9.99)
        self.assertFalse(q._CODER.over_cap())
        q._CODER.add(True, 0, 0, 0.02)
        self.assertTrue(q._CODER.over_cap())
        self.assertEqual(q.qwen_generate_code(PROMPT), "")

    def test_a_cap_that_is_not_a_positive_number_is_the_default_never_no_cap(self):
        for value in ("", "abc", "0", "-1", "nan", "inf", "-inf"):
            with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": value}):
                self.assertEqual(q._coder_cap(), 10.0, value)
        q._CODER.add(True, 0, 0, 10.5)
        with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": "abc"}):
            self.assertTrue(q._CODER.over_cap())

    def test_a_larger_cap_allows_more_calls(self):
        q._CODER.add(True, 0, 0, 10.5)
        with mock.patch.dict(os.environ, {"QWEN_CODER_SPEND_CAP_USD": "50"}):
            self.assertEqual(q.qwen_generate_code(PROMPT), CODE)


class SeparationFromRoutingTests(CoderCase):
    def test_coder_failures_do_not_trip_the_routing_breaker(self):
        self.fail(q.FAILURE_THRESHOLD)
        self.assertTrue(q._CODER.breaker_open())
        self.assertFalse(q.breaker_open())

    def test_routing_failures_do_not_trip_the_coder_breaker(self):
        self.qwen.reply = TimeoutError("x")
        for _ in range(q.FAILURE_THRESHOLD):
            q.qwen_classify_message(PLAIN_MESSAGE)
        self.assertTrue(q.breaker_open())
        self.qwen.reply = CODE
        self.assertFalse(q._CODER.breaker_open())
        self.assertEqual(q.qwen_generate_code(PROMPT), CODE)

    def test_the_two_sets_of_totals_are_apart(self):
        q.qwen_generate_code(PROMPT)
        self.assertEqual((q.coder_spend()["calls"], q.spend()["calls"]), (1, 0))
        self.qwen.reply = SAFE_VERDICT
        q.qwen_classify_message(PLAIN_MESSAGE)
        self.assertEqual((q.coder_spend()["calls"], q.spend()["calls"]), (1, 1))

    def test_resetting_one_leaves_the_other(self):
        q.qwen_generate_code(PROMPT)
        self.qwen.reply = SAFE_VERDICT
        q.qwen_classify_message(PLAIN_MESSAGE)
        q.reset_coder_spend()
        self.assertEqual((q.coder_spend()["calls"], q.spend()["calls"]), (0, 1))
        q.qwen_generate_code(PROMPT)
        q.reset_spend()
        self.assertEqual((q.coder_spend()["calls"], q.spend()["calls"]), (1, 0))

    def test_the_coder_cap_does_not_stop_the_routing_tier(self):
        q._CODER.add(True, 0, 0, 11.0)  # the coder is over its own cap
        self.assertTrue(q._CODER.over_cap())
        self.assertFalse(q.over_cap())

    def test_the_routing_cap_does_not_stop_the_coder(self):
        with mock.patch.dict(os.environ, {"QWEN_SPEND_CAP_USD": "0.0000001"}):
            q._ROUTING.add(True, 0, 0, 1.0)
            self.assertTrue(q.over_cap())
            self.assertFalse(q._CODER.over_cap())
            self.assertEqual(q.qwen_generate_code(PROMPT), CODE)


if __name__ == "__main__":
    unittest.main()
