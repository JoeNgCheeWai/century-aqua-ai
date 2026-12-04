"""
Tests for Anthropic's native prompt cache (app/agents/llm_cache.py and its call sites). NO network: every model is a recording fake.

Run from the backend folder:  venv\\Scripts\\python.exe -m unittest tests.test_prompt_caching -v
"""

from __future__ import annotations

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

from app.agents import cao_agent, council, dr_aqua, exec_tools, llm_cache  # noqa: E402
from app.api.admin import token_ledger  # noqa: E402
from app.governance import audit  # noqa: E402
from app.orchestration import llm_executor as lx  # noqa: E402

BASE = "STATIC constitution and role prompt. " * 20


def run(coro):
    return asyncio.run(coro)


def response(text="ok", tokens_in=15, tokens_out=5, write=None, read=None, stop="end_turn"):
    """A response shaped like the SDK's Message, with the cache fields as the API reports them (None when absent)."""
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out,
                                                 cache_creation_input_tokens=write, cache_read_input_tokens=read))


class FakeClient:
    """Records every messages.create call; answers from a queue (an Exception item is raised) or with ``default``."""

    def __init__(self, *items, default=None):
        self.items, self.default, self.calls = list(items), default or response(), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **params):
        self.calls.append(params)
        item = self.items.pop(0) if self.items else self.default
        if isinstance(item, Exception):
            raise item
        return item


class BadRequest(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


class CacheableBlocksTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"PROMPT_CACHING": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        llm_cache._rejected = False
        self.addCleanup(setattr, llm_cache, "_rejected", False)

    def test_the_sdk_in_use_supports_caching(self):
        self.assertTrue(llm_cache.sdk_supports_caching())

    def test_the_whole_prompt_is_one_marked_block_when_nothing_is_dynamic(self):
        blocks = llm_cache.cacheable("A" * 50)
        self.assertEqual(blocks, [{"type": "text", "text": "A" * 50, "cache_control": {"type": "ephemeral"}}])

    def test_a_prompt_with_a_dynamic_tail_is_split_and_only_the_static_block_is_marked(self):
        blocks = llm_cache.cacheable(BASE + "\n\nKNOWLEDGE BASE EXCERPTS\n[1] a.pdf", BASE)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["text"], BASE)
        self.assertEqual(blocks[0]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", blocks[1])
        self.assertIn("KNOWLEDGE BASE EXCERPTS", blocks[1]["text"])

    def test_no_dynamic_tail_means_one_block(self):
        self.assertEqual(len(llm_cache.cacheable(BASE, BASE)), 1)

    def test_not_one_word_of_the_prompt_is_lost_or_changed(self):
        tail = "recalled memory\n\nOPERATIONS FACTS"
        blocks = llm_cache.cacheable(BASE + "\n\n" + tail, BASE)
        self.assertEqual(llm_cache.text_of(blocks), BASE + "\n\n" + tail)

    def test_a_prompt_that_does_not_start_with_the_static_prefix_is_left_a_plain_string(self):
        self.assertEqual(llm_cache.cacheable("something else entirely", BASE), "something else entirely")

    def test_non_strings_and_empty_prompts_pass_through(self):
        existing = [{"type": "text", "text": "x"}]
        self.assertIs(llm_cache.cacheable(existing), existing)
        self.assertEqual(llm_cache.cacheable(""), "")
        self.assertIsNone(llm_cache.cacheable(None))

    def test_the_static_block_is_identical_across_two_different_queries(self):
        a = llm_cache.cacheable(BASE + "\n\nexcerpts about ammonia", BASE)
        b = llm_cache.cacheable(BASE + "\n\nmemory about shrimp", BASE)
        self.assertEqual(a[0], b[0])  # the cached prefix repeats, so a second call can read it
        self.assertNotEqual(a[1], b[1])

    def test_text_of_reads_a_string_a_list_and_none(self):
        self.assertEqual(llm_cache.text_of("plain"), "plain")
        self.assertEqual(llm_cache.text_of([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]), "a\n\nb")
        self.assertEqual(llm_cache.text_of(None), "")


class SwitchAndFallbackTests(unittest.TestCase):
    def setUp(self):
        llm_cache._rejected = False
        self.addCleanup(setattr, llm_cache, "_rejected", False)

    def test_caching_off_returns_the_original_string_untouched(self):
        for value in ("off", "OFF", "0", "false", "disabled"):
            with mock.patch.dict(os.environ, {"PROMPT_CACHING": value}):
                self.assertEqual(llm_cache.cacheable(BASE + " tail", BASE), BASE + " tail", value)

    def test_it_is_on_by_default(self):
        env = {k: v for k, v in os.environ.items() if k != "PROMPT_CACHING"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsInstance(llm_cache.cacheable(BASE, BASE), list)

    def test_an_sdk_older_than_the_minimum_gets_a_plain_string(self):
        with mock.patch.dict(os.environ, {"PROMPT_CACHING": "on"}):
            with mock.patch.object(llm_cache, "_sdk_version", return_value=(0, 38, 9)):
                self.assertFalse(llm_cache.sdk_supports_caching())
                self.assertEqual(llm_cache.cacheable(BASE, BASE), BASE)
            with mock.patch.object(llm_cache, "_sdk_version", return_value=()):  # an unreadable version is "unsupported", never a guess
                self.assertEqual(llm_cache.cacheable(BASE, BASE), BASE)
            with mock.patch.object(llm_cache, "_sdk_version", return_value=(0, 39, 0)):
                self.assertIsInstance(llm_cache.cacheable(BASE, BASE), list)

    def test_a_400_naming_cache_control_is_retried_once_without_markers_and_turns_caching_off(self):
        client = FakeClient(BadRequest("system.0.cache_control: not supported"), response("fine"))
        with mock.patch.dict(os.environ, {"PROMPT_CACHING": "on"}):
            system = llm_cache.cacheable(BASE + " tail", BASE)
            with self.assertLogs("app.agents.llm_cache", level="WARNING"):
                result = run(llm_cache.create(client, model="m", max_tokens=5, system=system, messages=[]))
            self.assertEqual(result.content[0].text, "fine")
            self.assertEqual(len(client.calls), 2)
            self.assertIsInstance(client.calls[0]["system"], list)
            self.assertEqual(client.calls[1]["system"], BASE + "\n\n" + "tail")  # back to one plain string, the same words
            self.assertFalse(llm_cache.enabled())
            self.assertEqual(llm_cache.cacheable(BASE, BASE), BASE)

    def test_any_other_error_is_raised_unchanged_and_not_retried(self):
        with mock.patch.dict(os.environ, {"PROMPT_CACHING": "on"}):
            system = llm_cache.cacheable(BASE, BASE)
            for exc in (BadRequest("max_tokens too large"), BadRequest("overloaded", status_code=529), RuntimeError("boom")):
                client = FakeClient(exc)
                with self.assertRaises(type(exc)):
                    run(llm_cache.create(client, model="m", system=system, messages=[]))
                self.assertEqual(len(client.calls), 1)
            self.assertTrue(llm_cache.enabled())  # none of those turned caching off

    def test_a_400_about_cache_control_on_a_call_that_sent_none_is_not_swallowed(self):
        client = FakeClient(BadRequest("cache_control mentioned"))
        with self.assertRaises(BadRequest):
            run(llm_cache.create(client, model="m", system="plain", messages=[]))
        self.assertEqual(len(client.calls), 1)

    def test_strip_removes_markers_from_system_and_tools_without_touching_the_callers_dicts(self):
        params = {"system": llm_cache.cacheable(BASE, BASE) if llm_cache.enabled() else [{"type": "text", "text": BASE, "cache_control": {"type": "ephemeral"}}],
                  "tools": [{"name": "t", "cache_control": {"type": "ephemeral"}}], "model": "m"}
        clean = llm_cache.strip_cache_control(params)
        self.assertEqual(clean["system"], BASE)
        self.assertEqual(clean["tools"], [{"name": "t"}])
        self.assertIn("cache_control", params["tools"][0])


class UsageMathTests(unittest.TestCase):
    def test_cache_fields_are_read_and_a_missing_or_none_field_is_zero(self):
        self.assertEqual(llm_cache.cache_usage_of(response(write=900, read=0)), (900, 0))
        self.assertEqual(llm_cache.cache_usage_of(response(write=None, read=None)), (0, 0))
        self.assertEqual(llm_cache.cache_usage_of(SimpleNamespace(usage=SimpleNamespace(input_tokens=5))), (0, 0))
        self.assertEqual(llm_cache.cache_usage_of(SimpleNamespace()), (0, 0))

    def test_nonsense_cache_values_count_as_zero(self):
        for value in ("900", -5, 3.5, True, [1]):
            self.assertEqual(llm_cache.cache_usage_of(SimpleNamespace(usage=SimpleNamespace(cache_read_input_tokens=value))), (0, 0), value)

    def test_a_real_sdk_usage_object_is_read(self):
        from anthropic.types import Usage
        real = Usage(input_tokens=15, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=1979)
        self.assertEqual(llm_cache.cache_usage_of(SimpleNamespace(usage=real)), (0, 1979))

    def test_total_input_is_uncached_plus_writes_plus_reads(self):
        self.assertEqual(llm_cache.total_input(15, 0, 1979), 1994)
        self.assertEqual(llm_cache.total_input(15), 15)

    def test_effective_tokens_weight_a_write_at_1_25_and_a_read_by_the_models_rate(self):
        self.assertEqual(llm_cache.effective_input_tokens(100, 1000, 0), 100 + 1250)
        self.assertAlmostEqual(llm_cache.effective_input_tokens(15, 0, 1000, "claude-sonnet-5-5"), 15 + 50)
        self.assertAlmostEqual(llm_cache.effective_input_tokens(15, 0, 1000, "claude-haiku-5-5"), 15 + 100)
        self.assertAlmostEqual(llm_cache.effective_input_tokens(15, 0, 1000, "unlisted-model"), 15 + 100)

    def test_hit_rate(self):
        self.assertEqual(llm_cache.hit_rate(900, 1000), 0.9)
        self.assertEqual(llm_cache.hit_rate(0, 0), 0.0)



# ------------------------------------------------------------------------------------------------ the executor
class ExecutorCacheTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"PROMPT_CACHING": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        llm_cache._rejected = False
        self.addCleanup(setattr, llm_cache, "_rejected", False)

    def run_agent(self, client, agent="dr_aqua", retries=2):
        return run(lx.run_agent(agent, "q", model="m", enforce_json=False, max_retries=retries, client=client, model_tier="haiku"))

    def test_the_executor_sends_one_marked_system_block(self):
        client = FakeClient()
        self.run_agent(client)
        system = client.calls[0]["system"]
        self.assertIsInstance(system, list)
        self.assertEqual(len(system), 1)
        self.assertEqual(system[0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(system[0]["text"], lx.system_prompt_for("dr_aqua"))

    def test_caching_off_sends_the_plain_string_exactly_as_before(self):
        client = FakeClient()
        with mock.patch.dict(os.environ, {"PROMPT_CACHING": "off"}):
            self.run_agent(client)
        self.assertEqual(client.calls[0]["system"], lx.system_prompt_for("dr_aqua"))

    def test_a_miss_then_a_hit_is_tracked_per_attempt_and_input_tokens_is_the_total(self):
        client = FakeClient(response("cut", stop="max_tokens", tokens_in=15, write=1979, read=0), response("done", tokens_in=15, write=0, read=1979))
        entry = self.run_agent(client)
        self.assertEqual(entry["status"], "completed")
        first, second = entry["attempts"]
        self.assertEqual((first["cache_creation_input_tokens"], first["cache_read_input_tokens"], first["input_tokens"]), (1979, 0, 1994))  # a miss: wrote the cache
        self.assertEqual((second["cache_creation_input_tokens"], second["cache_read_input_tokens"], second["input_tokens"]), (0, 1979, 1994))  # a hit
        self.assertEqual((entry["cache_creation_input_tokens"], entry["cache_read_input_tokens"], entry["input_tokens"]), (1979, 1979, 3988))
        self.assertEqual(client.calls[0]["system"], client.calls[1]["system"])  # the retry resends the same marked block, which is what lets it hit

    def test_a_response_without_cache_fields_counts_as_zero_and_input_is_unchanged(self):
        client = FakeClient(SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], stop_reason="end_turn",
                                            usage=SimpleNamespace(input_tokens=100, output_tokens=50)))
        entry = self.run_agent(client)
        self.assertEqual((entry["input_tokens"], entry["cache_creation_input_tokens"], entry["cache_read_input_tokens"]), (100, 0, 0))

    def test_the_cost_stays_the_registrys_flat_price_whatever_the_cache_did(self):
        hit = self.run_agent(FakeClient(response(tokens_in=15, write=0, read=1979)))
        miss = self.run_agent(FakeClient(response(tokens_in=1994)))
        self.assertEqual(hit["cost_usd"], miss["cost_usd"])

    def test_every_executor_prompt_is_cached_and_the_sdk_accepts_the_parameters(self):
        import inspect
        from anthropic.resources.messages import AsyncMessages
        accepted = set(inspect.signature(AsyncMessages.create).parameters)
        for agent in ("cao", "coo", "cto", "cmo", "dr_aqua"):
            client = FakeClient()
            self.run_agent(client, agent=agent)
            self.assertLessEqual(set(client.calls[0]), accepted, agent)
            self.assertEqual(client.calls[0]["system"][0]["cache_control"], {"type": "ephemeral"}, agent)


class AuditMetaTests(unittest.TestCase):
    BASE = dict(orchestration_id="o", status="success", input_tokens=1994, output_tokens=5, cost_usd=0.01, attempts=1, error=None, user_tier="free", query_preview="q")

    def test_a_hit_is_recorded_with_the_breakdown(self):
        meta = audit.execution_meta(**self.BASE, cache_creation_input_tokens=0, cache_read_input_tokens=1979)
        self.assertEqual((meta["cache_creation_input_tokens"], meta["cache_read_input_tokens"], meta["cache_hit"]), (0, 1979, True))

    def test_a_miss_is_recorded_as_not_a_hit(self):
        meta = audit.execution_meta(**self.BASE, cache_creation_input_tokens=1979, cache_read_input_tokens=0)
        self.assertEqual((meta["cache_creation_input_tokens"], meta["cache_read_input_tokens"], meta["cache_hit"]), (1979, 0, False))

    def test_older_callers_get_zero_and_nonsense_is_clamped(self):
        meta = audit.execution_meta(**self.BASE)
        self.assertEqual((meta["cache_creation_input_tokens"], meta["cache_read_input_tokens"], meta["cache_hit"]), (0, 0, False))
        meta = audit.execution_meta(**self.BASE, cache_creation_input_tokens=None, cache_read_input_tokens=-5)
        self.assertEqual((meta["cache_creation_input_tokens"], meta["cache_read_input_tokens"], meta["cache_hit"]), (0, 0, False))

