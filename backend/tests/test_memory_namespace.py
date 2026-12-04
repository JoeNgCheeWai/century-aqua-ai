"""
The Pinecone namespace of the executives' memories is a setting: PINECONE_NAMESPACE (app/rag/vector_db.memory_namespace), default "executive_memory".

    cd backend; python -m unittest tests.test_memory_namespace

Why it exists: a staging deployment that shares production's Pinecone index must not write into production's memory namespace. Three groups:
  1. The reader: default, override, trimming, every refusal. A bad value RAISES, it never falls back (a misspelt staging value must not write into production's namespace).
  2. END TO END through the real save and search, over the fake index from test_executive_memory (no network): memories land in, and are found in, the configured namespace and
     ONLY there; a namespace nobody wrote to is empty; two namespaces on one index never see each other; the controller's paths follow the setting too.
  3. The library is untouched: its calls still use the index's default namespace, whatever PINECONE_NAMESPACE says.

What these tests cannot show: Pinecone's own rules for namespace names (the pages read for this change give none; the pattern here is conservative and ours), or that a real index
behaves as the fake does.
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

from app.agents import memory_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402
from tests.test_executive_memory import DIMENSIONS, DO_INSIGHT, DO_TITLE, FakeIndex, FakeOpenAI, embed_text, fake_world  # noqa: E402

ENV = "PINECONE_NAMESPACE"


def run(coro):
    return asyncio.run(coro)


def with_ns(value):
    return mock.patch.dict(os.environ, {ENV: value})


def without_ns():
    env = {k: v for k, v in os.environ.items() if k != ENV}
    return mock.patch.dict(os.environ, env, clear=True)


class ReaderTests(unittest.TestCase):
    def test_unset_gives_the_default(self):
        with without_ns():
            self.assertEqual(vector_db.memory_namespace(), "executive_memory")

    def test_the_default_is_the_documented_one_and_memory_tools_agrees(self):
        self.assertEqual(vector_db.DEFAULT_MEMORY_NAMESPACE, "executive_memory")
        self.assertEqual(memory_tools.NAMESPACE, vector_db.DEFAULT_MEMORY_NAMESPACE)
        self.assertEqual(vector_db.MEMORY_NAMESPACE_ENV, "PINECONE_NAMESPACE")

    def test_blank_or_spaces_only_gives_the_default(self):
        for blank in ("", " ", "   ", "\t", "\n"):
            with with_ns(blank):
                self.assertEqual(vector_db.memory_namespace(), "executive_memory", repr(blank))

    def test_a_value_overrides_the_default(self):
        with with_ns("executive_memory_staging"):
            self.assertEqual(vector_db.memory_namespace(), "executive_memory_staging")

    def test_the_value_is_read_at_call_time_not_at_import(self):
        with with_ns("one"):
            self.assertEqual(vector_db.memory_namespace(), "one")
        with with_ns("two"):
            self.assertEqual(vector_db.memory_namespace(), "two")
        with without_ns():
            self.assertEqual(vector_db.memory_namespace(), "executive_memory")

    def test_surrounding_spaces_are_removed(self):
        with with_ns("  staging_memory \n"):
            self.assertEqual(vector_db.memory_namespace(), "staging_memory")

    def test_names_that_are_accepted(self):
        for ok in ("a", "A1", "executive_memory", "exec-memory", "exec.memory", "Staging_2026-12", "0abc", "x" * 64):
            with with_ns(ok):
                self.assertEqual(vector_db.memory_namespace(), ok, ok)

    def test_names_that_are_refused_with_an_error_never_a_fallback(self):
        bad = ("__default__", "__x", "_leading", "-leading", ".leading", "has space", "a b", "a/b", "a\\b", "a:b", "a;b", "a'b", 'a"b', "a%b", "ünïcode", "a\nb",
               "x" * 65, "x" * 500)  # (a NUL byte cannot be put in an environment variable on Windows, so it is not in this list)
        for value in bad:
            with with_ns(value), self.assertRaises(vector_db.VectorDBError, msg=repr(value)):
                vector_db.memory_namespace()

    def test_the_librarys_default_namespace_can_never_be_chosen(self):
        for value in ("__default__", "__DEFAULT__"):
            with with_ns(value), self.assertRaises(vector_db.VectorDBError):
                vector_db.memory_namespace()

    def test_the_error_names_the_setting_and_a_long_value_is_cut_in_it(self):
        with with_ns("x" * 500), self.assertRaises(vector_db.VectorDBError) as caught:
            vector_db.memory_namespace()
        message = str(caught.exception)
        self.assertIn("PINECONE_NAMESPACE", message)
        self.assertLess(len(message), 400)
        self.assertNotIn("x" * 100, message)

    def test_a_value_the_environment_returns_with_a_nul_byte_is_refused(self):
        with mock.patch.object(os, "getenv", lambda name, default=None: "ab\x00c" if name == ENV else default), self.assertRaises(vector_db.VectorDBError):
            vector_db.memory_namespace()

    def test_it_makes_no_network_call(self):
        with with_ns("staging"), mock.patch("requests.sessions.Session.request", side_effect=AssertionError("network")):
            self.assertEqual(vector_db.memory_namespace(), "staging")


# ================================================================================================ 2. END TO END (real save and search, fake index)
NOTE = {"title": f"nstest {DO_TITLE}", "insight": DO_INSIGHT, "context": "The CEO set this rule after the pond 3 incident."}


class EndToEndBase(unittest.TestCase):
    """The REAL memory_tools and vector_db over a fake index. The database is stubbed with an in-memory claim so no Postgres is needed."""

    def setUp(self):
        self.index, self.openai = FakeIndex(), FakeOpenAI()
        self.claimed = {}
        for patcher in (*fake_world(self.index, self.openai), mock.patch.object(memory_tools, "_claim_sync", self._claim), mock.patch.object(memory_tools, "_release_sync", lambda mid: None),
                        mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(memory_tools, "_log_sync", lambda *a: None),
                        mock.patch("builtins.print")):  # "configured" so save() will run; every database function it then reaches is stubbed above, so no connection is made
            patcher.start()
            self.addCleanup(patcher.stop)
        memory_tools._reset_log_breaker()
        self.addCleanup(memory_tools._reset_log_breaker)

    def _claim(self, memory_id, vid, role, title, insight, context, chat, source_type=None, source_id=None):  # the two optional arguments are epistemic memory's
        if vid in self.claimed:
            return False
        self.claimed[vid] = role
        return True

    def save(self, role="CAO", note=NOTE):
        return run(memory_tools.save(role, note["title"], note["insight"], note["context"]))

    def search(self, query="oxygen below feed increase rule", role=None):
        return run(memory_tools.search(query, role))


class NamespaceEndToEndTests(EndToEndBase):
    def test_with_the_setting_unset_a_memory_lands_in_and_is_found_in_executive_memory(self):
        with without_ns():
            self.assertEqual(self.save().status, "saved")
            self.assertEqual(list(self.index.data), ["executive_memory"])
            self.assertEqual(self.index.upserts[0]["namespace"], "executive_memory")
            self.assertEqual(len(self.search().hits), 1)
            self.assertEqual(self.index.queries[-1]["namespace"], "executive_memory")

    def test_with_the_setting_a_memory_lands_in_and_is_found_in_that_namespace_only(self):
        with with_ns("executive_memory_staging"):
            self.assertEqual(self.save().status, "saved")
            self.assertEqual(list(self.index.data), ["executive_memory_staging"])  # NOT executive_memory
            self.assertEqual(self.index.upserts[0]["namespace"], "executive_memory_staging")
            self.assertEqual(len(self.search().hits), 1)
            self.assertEqual(self.index.queries[-1]["namespace"], "executive_memory_staging")

    def test_two_namespaces_on_one_index_never_see_each_others_memories(self):
        with with_ns("executive_memory"):
            self.save("CAO", NOTE)
        with with_ns("executive_memory_staging"):
            self.save("CTO", {**NOTE, "title": NOTE["title"] + " staging only", "insight": NOTE["insight"].replace("4.0", "5.0")})
        self.assertEqual(sorted(self.index.data), ["executive_memory", "executive_memory_staging"])
        with with_ns("executive_memory"):
            roles = {h["role"] for h in self.search().hits}
        self.assertEqual(roles, {"CAO"})
        with with_ns("executive_memory_staging"):
            roles = {h["role"] for h in self.search().hits}
        self.assertEqual(roles, {"CTO"})

    def test_a_namespace_nobody_wrote_to_is_empty_so_a_fresh_staging_starts_blank(self):
        with without_ns():
            self.save()
        with with_ns("executive_memory_staging"):
            result = self.search()
        self.assertEqual((result.ok, result.hits), (True, []))

    def test_changing_the_setting_between_calls_is_honoured_at_once(self):
        with with_ns("first"):
            self.save()
        with with_ns("second"):
            self.save("COO", {**NOTE, "insight": NOTE["insight"].replace("4.0", "6.0")})
        self.assertEqual(sorted(self.index.data), ["first", "second"])

    def test_the_metadata_type_is_unchanged_whatever_the_namespace(self):
        with with_ns("executive_memory_staging"):
            self.save()
        meta = self.index.upserts[0]["vectors"][0]["metadata"]
        self.assertEqual((meta["type"], meta["role"]), ("executive_memory", "CAO"))

    def test_the_filter_sent_with_a_search_is_unchanged_whatever_the_namespace(self):
        with with_ns("executive_memory_staging"):
            self.search(role="CTO")
        self.assertEqual(self.index.queries[-1]["filter"], {"type": {"$eq": "executive_memory"}, "role": {"$eq": "CTO"}})

    def test_the_same_lesson_has_the_same_vector_id_in_both_namespaces(self):
        with without_ns():
            first = self.save().vector_id
        self.claimed.clear()
        with with_ns("executive_memory_staging"):
            second = self.save().vector_id
        self.assertEqual(first, second)  # the id is a hash of the content: the namespace is what keeps them apart
        self.assertEqual({ns: list(v) for ns, v in self.index.data.items()}, {"executive_memory": [first], "executive_memory_staging": [first]})


class BadSettingTests(EndToEndBase):
    """A bad PINECONE_NAMESPACE stops memory, with a plain message, BEFORE the database is claimed, anything is embedded, or a vector is written."""

    def test_a_bad_value_makes_a_save_fail_at_the_environment_step_and_writes_nothing(self):
        for bad in ("__default__", "has space", "x" * 65):
            with with_ns(bad):
                result = self.save()
            self.assertEqual((result.status, result.step), ("failed", "environment"), bad)
            self.assertIn("PINECONE_NAMESPACE", result.message)
        self.assertEqual((self.index.upserts, self.claimed, self.openai.inputs), ([], {}, []))

    def test_a_bad_value_makes_a_search_fail_at_the_environment_step_and_searches_nothing(self):
        with with_ns("__default__"):
            result = self.search()
        self.assertEqual((result.ok, result.step), (False, "environment"))
        self.assertIn("PINECONE_NAMESPACE", result.message)
        self.assertEqual((self.index.queries, self.openai.inputs), ([], []))

    def test_there_is_no_silent_fallback_to_the_production_namespace(self):
        with with_ns("bad value!"):
            self.save()
            self.search()
        self.assertEqual(self.index.data, {})  # nothing in executive_memory, nothing anywhere
        self.assertNotIn("executive_memory", [u["namespace"] for u in self.index.upserts])

    def test_the_model_facing_handler_reports_the_failure_and_does_not_raise(self):
        out = SimpleNamespace(memory_saves=0, memory_searches=0)
        with with_ns("bad value!"), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)):
            text, ok, target, _ = run(memory_tools.handle("cao", "save_memory", dict(NOTE), out))
        self.assertEqual((ok, target), (False, "memory:save"))
        self.assertTrue(text.startswith("Failed to save memory:"), text)
        self.assertIn("PINECONE_NAMESPACE", text)

    def test_the_failure_message_does_not_leak_an_over_long_value(self):
        with with_ns("x" * 400):
            result = self.save()
        self.assertLess(len(result.message), 700)
        self.assertNotIn("x" * 100, result.message)

    def test_fixing_the_setting_restores_memory_without_a_restart(self):
        with with_ns("bad value!"):
            self.assertEqual(self.save().status, "failed")
        with with_ns("good_value"):
            self.assertEqual(self.save().status, "saved")


class ControllerFollowsTheSettingTests(EndToEndBase):
    """The memory controller reaches Pinecone only through memory_tools, so the setting applies to it too. Proved, not assumed."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)), mock.patch.object(ctl, "_log", mock.AsyncMock()),
                        mock.patch.object(ctl, "_recent_sync", return_value=[]), mock.patch.object(ctl, "_statuses_sync", lambda ids: {i: "active" for i in ids})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def through_controller(self, name, **args):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "shadow"}):
            return run(ctl.handle("cao", name, args, SimpleNamespace(memory_saves=0, memory_searches=0)))

    def test_a_save_through_the_controller_lands_in_the_configured_namespace(self):
        with with_ns("executive_memory_staging"):
            text, ok, _, _ = self.through_controller("save_memory", **NOTE)
        self.assertTrue(ok, text)
        self.assertEqual(list(self.index.data), ["executive_memory_staging"])

    def test_a_search_through_the_controller_reads_the_configured_namespace(self):
        with with_ns("executive_memory_staging"):
            self.through_controller("save_memory", **NOTE)
            text, ok, _, rows = self.through_controller("search_memory", query="oxygen below feed increase rule")
        self.assertEqual((ok, rows), (True, 1), text)
        self.assertEqual(self.index.queries[-1]["namespace"], "executive_memory_staging")

    def test_the_controller_source_has_no_hard_coded_namespace_of_its_own(self):
        source = (BACKEND_DIR / "app" / "memory" / "controller.py").read_text(encoding="utf-8")
        self.assertNotIn("namespace=", source)
        self.assertNotIn("upsert_chunks", source)
        self.assertNotIn("query_vectors", source)


# ================================================================================================ 3. THE LIBRARY IS UNTOUCHED
class LibraryUntouchedTests(EndToEndBase):
    def test_a_library_call_uses_the_default_namespace_whatever_the_setting_says(self):
        with with_ns("executive_memory_staging"):
            run(vector_db.upsert_chunks([{"chunk_id": "doc-1", "embedding": [0.1] * DIMENSIONS, "text": "x"}]))
            run(vector_db.query_vectors([0.1] * DIMENSIONS, top_k=2))
        self.assertEqual(self.index.upserts[0]["namespace"], "")
        self.assertEqual(self.index.queries[-1], {"namespace": "", "filter": None, "top_k": 2})

    def test_a_library_search_never_returns_a_memory_in_either_namespace(self):
        for ns in ("executive_memory", "executive_memory_staging"):
            with with_ns(ns):
                self.save("CAO", {**NOTE, "insight": NOTE["insight"] + ns})
        self.assertEqual(run(vector_db.query_vectors(embed_text(DO_INSIGHT), top_k=5)), [])

    def test_the_library_functions_take_no_part_in_the_setting(self):
        import inspect

        source = inspect.getsource(vector_db.upsert_chunks) + inspect.getsource(vector_db.query_vectors) + inspect.getsource(vector_db.init_pinecone)
        self.assertNotIn("memory_namespace", source)
        self.assertNotIn("PINECONE_NAMESPACE", source)

    def test_pinecone_is_still_configured_by_the_key_and_the_index_only(self):
        with without_ns(), mock.patch.dict(os.environ, {"PINECONE_API_KEY": "k", "PINECONE_INDEX": "i"}):
            self.assertTrue(vector_db.is_configured())
        self.assertEqual(memory_tools.REQUIRED_ENV, ("OPENAI_API_KEY", "PINECONE_API_KEY", "PINECONE_INDEX"))  # the namespace is optional: it has a default


if __name__ == "__main__":
    unittest.main()
