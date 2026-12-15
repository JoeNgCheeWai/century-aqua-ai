"""
The Tech Literature store (app/governance/tech_literature_store.py): Pinecone storage for the tech literature research capability (Step 1 of 3).

    cd backend; python -m unittest tests.test_tech_literature_store

Every test runs over a fake Pinecone index in memory (namespaces, ``$eq`` metadata filters, similarity ranking, stats, delete; every call recorded), through the REAL
vector_db.init_pinecone with a fake client, so the existing configuration path is the one exercised. No network. Groups:
  1. The record: the dataclass has the agreed fields.
  2. Namespace creation: created when missing, left alone when present, not repeated, never fatal when the SDK cannot.
  3. Upsert, query (with and without the domain filter), count and delete, and their refusals.
  4. Isolation: literature never lands in, or is read from, the library's default namespace or the executive-memory namespace.

What these tests cannot show: that a real index behaves as the fake does.
"""

import dataclasses
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import tech_literature_store as store  # noqa: E402
from app.models.tech_literature import DOMAINS, TechLiteratureVector  # noqa: E402
from app.rag import vector_db  # noqa: E402
from app.rag.embeddings import EMBEDDING_DIMENSIONS  # noqa: E402
from app.rag.vector_db import VectorDBError  # noqa: E402


def unit(position: int) -> list[float]:
    """A full-size embedding that is 1.0 at one position and 0.0 elsewhere, so the similarity of two of them is exact."""
    values = [0.0] * EMBEDDING_DIMENSIONS
    values[position] = 1.0
    return values


def make_vector(vector_id="arxiv-1", domain="rag", position=0, **overrides) -> TechLiteratureVector:
    fields = dict(
        id=vector_id, source="arXiv", url=f"https://arxiv.org/abs/{vector_id}", title=f"Paper {vector_id}", authors=["A. Author", "B. Author"],
        published_date="2026-01-15", domain=domain, relevance_tags=["retrieval", "agents"], ingested_date="2026-12-13T00:00:00+00:00",
        summary="A short summary.", embedding=unit(position),
    )
    fields.update(overrides)
    return TechLiteratureVector(**fields)


class FakeIndex:
    """A Pinecone index in memory. ``create_namespace`` is optional (``can_create``), as it is in the SDK."""

    def __init__(self, can_create=True):
        self.data: dict[str, dict[str, tuple[list[float], dict]]] = {}
        self.upserts: list[dict] = []
        self.queries: list[dict] = []
        self.deletes: list[dict] = []
        self.created: list[str] = []
        self.stats_calls = 0
        self.fail: dict[str, Exception] = {}
        if can_create:
            self.create_namespace = self._create_namespace

    def _create_namespace(self, name, **kwargs):
        if "create" in self.fail:
            raise self.fail["create"]
        self.created.append(name)
        self.data.setdefault(name, {})

    def describe_index_stats(self):
        self.stats_calls += 1
        if "stats" in self.fail:
            raise self.fail["stats"]
        return SimpleNamespace(namespaces={ns: SimpleNamespace(vector_count=len(rows)) for ns, rows in self.data.items()})

    def upsert(self, *, vectors, namespace=""):
        if "upsert" in self.fail:
            raise self.fail["upsert"]
        self.upserts.append({"namespace": namespace, "vectors": vectors})
        for v in vectors:
            self.data.setdefault(namespace, {})[v["id"]] = (v["values"], dict(v["metadata"]))

    def query(self, *, vector, top_k, include_metadata=False, namespace="", filter=None):
        if "query" in self.fail:
            raise self.fail["query"]
        self.queries.append({"namespace": namespace, "filter": filter, "top_k": top_k, "include_metadata": include_metadata})
        rows = []
        for vid, (values, meta) in self.data.get(namespace, {}).items():
            if filter and any(meta.get(k) != cond["$eq"] for k, cond in filter.items()):
                continue
            rows.append(SimpleNamespace(id=vid, score=sum(a * b for a, b in zip(vector, values)), metadata=meta))
        return SimpleNamespace(matches=sorted(rows, key=lambda r: -r.score)[:top_k])

    def delete(self, *, ids, namespace=""):
        if "delete" in self.fail:
            raise self.fail["delete"]
        self.deletes.append({"namespace": namespace, "ids": ids})
        for vid in ids:
            self.data.get(namespace, {}).pop(vid, None)


class WithFakeIndex(unittest.TestCase):
    """The existing Pinecone path (vector_db.init_pinecone) over a fake client and index, for every test."""

    can_create = True

    def setUp(self):
        self.index = FakeIndex(can_create=self.can_create)
        client = SimpleNamespace(describe_index=lambda name: SimpleNamespace(dimension=EMBEDDING_DIMENSIONS), Index=lambda name: self.index)
        patchers = [
            mock.patch.dict(os.environ, {"PINECONE_API_KEY": "k", "PINECONE_INDEX": "i", "PINECONE_NAMESPACE": ""}),
            mock.patch.object(vector_db, "_create_client", return_value=client),
            mock.patch.object(vector_db, "_index", None),
            mock.patch.object(store, "_ready_index", None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)


class RecordTests(unittest.TestCase):
    def test_the_record_has_the_agreed_fields_in_order(self):
        names = [f.name for f in dataclasses.fields(TechLiteratureVector)]
        self.assertEqual(names, ["id", "source", "url", "title", "authors", "published_date", "domain", "relevance_tags", "ingested_date", "summary", "embedding"])

    def test_the_domains_are_the_agreed_six(self):
        self.assertEqual(set(DOMAINS), {"multi_agent_systems", "cyber_defense", "rag", "llm_orchestration", "ai_safety", "aquaculture_tech"})

    def test_the_namespace_is_tech_literature(self):
        self.assertEqual(store.NAMESPACE, "tech_literature")


class NamespaceCreationTests(WithFakeIndex):
    def test_a_missing_namespace_is_created(self):
        self.assertTrue(store.ensure_namespace())
        self.assertEqual(self.index.created, ["tech_literature"])

    def test_an_existing_namespace_is_left_alone(self):
        self.index.data["tech_literature"] = {}
        self.assertFalse(store.ensure_namespace())
        self.assertEqual(self.index.created, [])

    def test_it_is_not_repeated_once_ensured(self):
        store.ensure_namespace()
        calls = self.index.stats_calls
        self.assertFalse(store.ensure_namespace())
        self.assertEqual(self.index.stats_calls, calls)
        self.assertEqual(self.index.created, ["tech_literature"])

    def test_a_failed_creation_is_not_fatal_because_the_first_upsert_creates_it(self):
        self.index.fail["create"] = RuntimeError("no")
        self.assertFalse(store.ensure_namespace())
        store.upsert_vector(make_vector())
        self.assertEqual(store.count_vectors(), 1)

    def test_a_failed_stats_read_is_a_vector_db_error_carrying_only_the_type(self):
        self.index.fail["stats"] = RuntimeError("secret detail")
        with self.assertRaises(VectorDBError) as caught:
            store.ensure_namespace()
        self.assertIn("RuntimeError", str(caught.exception))
        self.assertNotIn("secret detail", str(caught.exception))

    def test_an_unconfigured_pinecone_is_a_vector_db_error(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PINECONE_API_KEY", "PINECONE_INDEX")}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(VectorDBError):
                store.count_vectors()


class NamespaceCreationWithoutSdkSupportTests(WithFakeIndex):
    can_create = False

    def test_without_a_create_call_the_first_upsert_creates_the_namespace(self):
        self.assertFalse(store.ensure_namespace())
        self.assertEqual(self.index.created, [])
        store.upsert_vector(make_vector())
        self.assertIn("tech_literature", self.index.data)


class UpsertTests(WithFakeIndex):
    def test_upsert_writes_one_vector_to_the_namespace(self):
        store.upsert_vector(make_vector("arxiv-1"))
        self.assertEqual(len(self.index.upserts), 1)
        self.assertEqual(self.index.upserts[0]["namespace"], "tech_literature")
        sent = self.index.upserts[0]["vectors"]
        self.assertEqual([v["id"] for v in sent], ["arxiv-1"])
        self.assertEqual(sent[0]["values"], unit(0))

    def test_the_metadata_carries_the_fields_but_not_the_id_or_the_embedding(self):
        store.upsert_vector(make_vector("arxiv-1", domain="ai_safety"))
        meta = self.index.upserts[0]["vectors"][0]["metadata"]
        self.assertEqual(meta["source"], "arXiv")
        self.assertEqual(meta["domain"], "ai_safety")
        self.assertEqual(meta["authors"], ["A. Author", "B. Author"])
        self.assertEqual(meta["relevance_tags"], ["retrieval", "agents"])
        self.assertEqual(meta["summary"], "A short summary.")
        self.assertEqual(meta["published_date"], "2026-01-15")
        self.assertNotIn("embedding", meta)
        self.assertNotIn("id", meta)

    def test_upserting_the_same_id_overwrites(self):
        store.upsert_vector(make_vector("arxiv-1", title="Old"))
        store.upsert_vector(make_vector("arxiv-1", title="New"))
        self.assertEqual(store.count_vectors(), 1)
        self.assertEqual(self.index.data["tech_literature"]["arxiv-1"][1]["title"], "New")

    def test_refusals_never_reach_pinecone(self):
        bad = (make_vector(vector_id=""), make_vector(embedding=[]), make_vector(embedding=[0.1, 0.2]), make_vector(domain="astrology"))
        for vector in bad:
            with self.subTest(id=vector.id, domain=vector.domain, size=len(vector.embedding)):
                with self.assertRaises(VectorDBError):
                    store.upsert_vector(vector)
        self.assertEqual(self.index.upserts, [])

    def test_a_pinecone_failure_is_a_vector_db_error_carrying_only_the_type(self):
        self.index.fail["upsert"] = ConnectionError("host=secret")
        with self.assertRaises(VectorDBError) as caught:
            store.upsert_vector(make_vector())
        self.assertIn("ConnectionError", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))


class QueryTests(WithFakeIndex):
    def setUp(self):
        super().setUp()
        store.upsert_vector(make_vector("rag-1", domain="rag", position=0))
        store.upsert_vector(make_vector("rag-2", domain="rag", position=1))
        store.upsert_vector(make_vector("safety-1", domain="ai_safety", position=2))
        store.upsert_vector(make_vector("cyber-1", domain="cyber_defense", position=3))

    def test_query_without_a_filter_searches_the_whole_namespace_best_first(self):
        results = store.query_vectors(unit(2))
        self.assertEqual(results[0]["id"], "safety-1")
        self.assertEqual(results[0]["score"], 1.0)
        self.assertEqual(len(results), 4)
        self.assertEqual(self.index.queries[-1]["namespace"], "tech_literature")
        self.assertIsNone(self.index.queries[-1]["filter"])

    def test_query_with_a_domain_filter_returns_only_that_domain(self):
        results = store.query_vectors(unit(2), domain_filter="rag")
        self.assertEqual({r["id"] for r in results}, {"rag-1", "rag-2"})
        self.assertTrue(all(r["metadata"]["domain"] == "rag" for r in results))
        self.assertEqual(self.index.queries[-1]["filter"], {"domain": {"$eq": "rag"}})

    def test_a_domain_with_nothing_stored_gives_an_empty_list(self):
        self.assertEqual(store.query_vectors(unit(0), domain_filter="aquaculture_tech"), [])

    def test_results_have_id_score_and_metadata(self):
        result = store.query_vectors(unit(0), domain_filter="rag", top_k=1)[0]
        self.assertEqual(set(result), {"id", "score", "metadata"})
        self.assertEqual(result["id"], "rag-1")
        self.assertEqual(result["metadata"]["title"], "Paper rag-1")
        self.assertIsInstance(result["score"], float)

    def test_top_k_defaults_to_five_limits_results_and_is_bounded(self):
        store.query_vectors(unit(0))
        self.assertEqual(self.index.queries[-1]["top_k"], 5)
        self.assertEqual(len(store.query_vectors(unit(0), top_k=2)), 2)
        store.query_vectors(unit(0), top_k=0)
        self.assertEqual(self.index.queries[-1]["top_k"], 1)
        store.query_vectors(unit(0), top_k=10_000)
        self.assertEqual(self.index.queries[-1]["top_k"], store.MAX_TOP_K)

    def test_metadata_is_requested(self):
        store.query_vectors(unit(0))
        self.assertTrue(self.index.queries[-1]["include_metadata"])

    def test_an_empty_embedding_is_refused(self):
        before = len(self.index.queries)
        with self.assertRaises(VectorDBError):
            store.query_vectors([])
        self.assertEqual(len(self.index.queries), before)

    def test_a_pinecone_failure_is_a_vector_db_error(self):
        self.index.fail["query"] = TimeoutError()
        with self.assertRaises(VectorDBError) as caught:
            store.query_vectors(unit(0))
        self.assertIn("TimeoutError", str(caught.exception))


class CountTests(WithFakeIndex):
    def test_an_empty_namespace_counts_zero(self):
        self.assertEqual(store.count_vectors(), 0)

    def test_count_follows_upserts_and_deletes(self):
        for n in range(3):
            store.upsert_vector(make_vector(f"v{n}", position=n))
        self.assertEqual(store.count_vectors(), 3)
        store.delete_vector("v1")
        self.assertEqual(store.count_vectors(), 2)

    def test_count_is_this_namespace_only(self):
        self.index.data[""] = {f"page{n}": ([0.0], {}) for n in range(7)}
        self.index.data["executive_memory"] = {"m1": ([0.0], {})}
        store.upsert_vector(make_vector("v1"))
        self.assertEqual(store.count_vectors(), 1)

    def test_a_pinecone_failure_is_a_vector_db_error(self):
        store.ensure_namespace()
        self.index.fail["stats"] = RuntimeError()
        with self.assertRaises(VectorDBError):
            store.count_vectors()


class DeleteTests(WithFakeIndex):
    def test_delete_removes_that_vector_only(self):
        store.upsert_vector(make_vector("keep", position=0))
        store.upsert_vector(make_vector("drop", position=1))
        store.delete_vector("drop")
        self.assertEqual(self.index.deletes, [{"namespace": "tech_literature", "ids": ["drop"]}])
        self.assertEqual(list(self.index.data["tech_literature"]), ["keep"])

    def test_deleting_an_unknown_id_is_not_an_error(self):
        store.delete_vector("never-stored")
        self.assertEqual(store.count_vectors(), 0)

    def test_a_blank_id_is_refused_and_never_reaches_pinecone(self):
        for blank in ("", None):
            with self.assertRaises(VectorDBError):
                store.delete_vector(blank)
        self.assertEqual(self.index.deletes, [])

    def test_a_pinecone_failure_is_a_vector_db_error(self):
        self.index.fail["delete"] = RuntimeError()
        with self.assertRaises(VectorDBError):
            store.delete_vector("x")


class IsolationTests(WithFakeIndex):
    def test_literature_never_lands_in_the_library_or_memory_namespaces(self):
        store.upsert_vector(make_vector("v1"))
        self.assertEqual(set(self.index.data), {"tech_literature"})
        self.assertTrue(all(u["namespace"] == "tech_literature" for u in self.index.upserts))

    def test_a_literature_query_never_sees_the_library_or_memory(self):
        self.index.data[""] = {"page": (unit(0), {"domain": "rag"})}
        self.index.data["executive_memory"] = {"mem": (unit(0), {"domain": "rag"})}
        store.upsert_vector(make_vector("lit", position=0))
        self.assertEqual([r["id"] for r in store.query_vectors(unit(0))], ["lit"])
        self.assertEqual([r["id"] for r in store.query_vectors(unit(0), domain_filter="rag")], ["lit"])

    def test_the_namespace_is_not_the_one_the_memory_uses(self):
        self.assertNotEqual(store.NAMESPACE, vector_db.memory_namespace())
        self.assertNotIn(store.NAMESPACE, ("", "__default__"))


if __name__ == "__main__":
    unittest.main()
