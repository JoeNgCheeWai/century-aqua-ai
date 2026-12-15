"""
Tests for the Century Internal RAG (internal_rag_ingestor.py, internal_rag_access.py and the two audit actions in routing_audit.py).

    cd backend; python -m unittest tests.test_internal_rag

No network, no OpenAI, no Pinecone, no database: the embedding is a deterministic fake, Pinecone is an in-memory fake index behind the REAL app.rag.vector_db functions, and the audit write is an in-memory
recorder. Proven: ingestion (namespace, UUID, validation, audit on success only, labels only); access control (Tier 4 roles in; Tier 3/2/1, unknown roles and wrong tiers out); query (Tier 4 gets results,
denied callers get [] with no embedding and no Pinecone call, every attempt audited, only the query's SHA256 is audited); integration (ingest then query; the public namespace is never touched).
NOT proven: real OpenAI, real Pinecone, a live AdminAuditLog (the SQL is checked against a fake cursor).
"""

import asyncio
import hashlib
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.governance import internal_rag_access as access  # noqa: E402
from app.governance import internal_rag_ingestor as rag  # noqa: E402
from app.governance import routing_audit as ra  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402

CONTENT = "Marine tilapia grown out in coastal cages reached 80-85% survival over a 6-month cycle with no muddy taste. PROPRIETARY-FORMULA-X"
QUERY = "What survival rate do we reach for marine tilapia? SECRET-QUERY-TEXT"
REAL_WRITE_SYNC = ra._write_internal_rag_sync  # captured at import, before any test patches it
CLEAN_ENV = {name: "" for name in ("ENABLE_INTERNAL_RAG", "PINECONE_INTERNAL_INDEX")}


def run(coro):
    return asyncio.run(coro)


def sample_metadata(**overrides):
    """A sea tilapia research document's metadata (the sample in the report)."""
    metadata = {"source": "sea_tilapia_research", "classification": "survival_rates", "date_ingested": "2026-12-15T09:30:00+00:00", "proposed_by": "CSO", "approved_by": "COO",
                "sensitivity": "high"}
    metadata.update(overrides)
    return metadata


def fake_vector(text):
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [digest[i % len(digest)] / 255.0 for i in range(embeddings.EMBEDDING_DIMENSIONS)]


class FakeEmbedder:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def __call__(self, text):
        self.calls.append(text)
        if self.fail:
            raise embeddings.EmbeddingError("OpenAI embeddings request failed: RateLimitError")
        return fake_vector(text)


class FakeIndex:
    """An in-memory Pinecone index: namespaces of {id: (values, metadata)}. Query returns the vectors by dot product, best first."""

    def __init__(self, fail=False):
        self.namespaces, self.upserts, self.queries, self.fail = {}, [], [], fail

    def upsert(self, vectors, namespace=""):
        if self.fail:
            raise RuntimeError("SECRET pinecone outage")
        self.upserts.append(namespace)
        store = self.namespaces.setdefault(namespace, {})
        for vector in vectors:
            store[vector["id"]] = (vector["values"], vector["metadata"])

    def query(self, vector, top_k, include_metadata, namespace=""):
        if self.fail:
            raise RuntimeError("SECRET pinecone outage")
        self.queries.append(namespace)
        scored = sorted(((sum(a * b for a, b in zip(vector, values)), id_, metadata) for id_, (values, metadata) in self.namespaces.get(namespace, {}).items()), key=lambda t: -t[0])
        return {"matches": [{"id": id_, "score": score, "metadata": metadata} for score, id_, metadata in scored[:top_k]]}

    @property
    def calls(self):
        return len(self.upserts) + len(self.queries)


class AuditRecorder:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def write(self, action, target_type, details, target_id, now):
        if self.fail:
            raise RuntimeError("SECRET db outage")
        self.rows.append({"action": action, "target_type": target_type, "details": details, "target_id": target_id})
        return str(len(self.rows))

    def of(self, action):
        return [row for row in self.rows if row["action"] == action]


class InternalRagCase(unittest.TestCase):
    """The embedding, Pinecone and the audit write replaced by in-memory fakes; undone after each test."""

    def setUp(self):
        self.embedder, self.index, self.audit = FakeEmbedder(), FakeIndex(), AuditRecorder()
        self.init_pinecone = mock.Mock(return_value=self.index)
        patches = [mock.patch.dict(os.environ, CLEAN_ENV), mock.patch.object(embeddings, "generate_embedding", self.embedder),
                   mock.patch.object(vector_db, "init_pinecone", self.init_pinecone), mock.patch.object(ra, "BACKGROUND", False),
                   mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ra, "_write_internal_rag_sync", self.audit.write)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def ingest(self, content=CONTENT, metadata=None, proposed_by="CSO"):
        return run(rag.ingest_internal_document(content, sample_metadata() if metadata is None else metadata, proposed_by))

    def query(self, role="CTO", tier=4, query=QUERY, **kwargs):
        return run(rag.query_internal_rag(query, role, tier, **kwargs))


class IngestionTests(InternalRagCase):
    def test_a_valid_document_is_stored_and_returns_a_uuid(self):
        result = self.ingest()
        self.assertTrue(result["success"])
        self.assertIsNone(result["error"])
        self.assertEqual(str(uuid.UUID(result["document_id"])), result["document_id"])
        self.assertEqual(self.index.upserts, ["century_internal_rag"])
        values, stored = self.index.namespaces["century_internal_rag"][result["document_id"]]
        self.assertEqual(len(values), embeddings.EMBEDDING_DIMENSIONS)
        for key, value in sample_metadata().items():
            self.assertEqual(stored[key], value)
        self.assertEqual(stored["text"], CONTENT)

    def test_each_document_gets_its_own_id(self):
        self.assertNotEqual(self.ingest()["document_id"], self.ingest()["document_id"])

    def test_it_is_never_written_to_the_public_default_namespace(self):
        self.ingest()
        self.assertEqual(list(self.index.namespaces), ["century_internal_rag"])
        self.assertNotIn("", self.index.namespaces)

    def test_the_namespace_name_can_be_set_but_an_unusable_one_stops_ingestion_and_never_falls_back(self):
        with mock.patch.dict(os.environ, {"PINECONE_INTERNAL_INDEX": "century_internal_staging"}):
            self.assertTrue(self.ingest()["success"])
        self.assertEqual(self.index.upserts, ["century_internal_staging"])
        self.index.upserts.clear()
        with mock.patch.dict(os.environ, {"PINECONE_INTERNAL_INDEX": "__default__"}):
            result = self.ingest()
        self.assertFalse(result["success"])
        self.assertEqual(self.index.upserts, [])

    def test_every_required_field_is_required_and_the_error_names_it(self):
        for field in rag.REQUIRED_METADATA:
            with self.subTest(field=field):
                metadata = sample_metadata()
                del metadata[field]
                result = self.ingest(metadata=metadata)
                self.assertFalse(result["success"])
                self.assertEqual(result["document_id"], "")
                self.assertIn(field, result["error"])
        self.assertEqual(self.index.calls, 0)

    def test_a_blank_required_field_counts_as_missing(self):
        result = self.ingest(metadata=sample_metadata(approved_by="   "))
        self.assertFalse(result["success"])
        self.assertIn("approved_by", result["error"])

    def test_bad_values_are_refused(self):
        cases = {"sensitivity": sample_metadata(sensitivity="secret"), "date_ingested": sample_metadata(date_ingested="last tuesday"), "metadata": None,
                 "reserved": sample_metadata(text="overwrite")}
        for name, metadata in cases.items():
            with self.subTest(case=name):
                self.assertFalse(run(rag.ingest_internal_document(CONTENT, metadata, "CSO"))["success"])
        self.assertEqual(self.index.calls, 0)

    def test_the_proposed_by_argument_must_match_the_metadata(self):
        result = self.ingest(proposed_by="CMO")
        self.assertFalse(result["success"])
        self.assertIn("proposed_by", result["error"])

    def test_blank_or_oversized_content_is_refused(self):
        self.assertFalse(self.ingest(content="  ")["success"])
        self.assertFalse(self.ingest(content="x" * (rag.MAX_CONTENT_CHARS + 1))["success"])
        self.assertEqual(self.embedder.calls, [])

    def test_the_switch_off_refuses_ingestion(self):
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "false"}):
            result = self.ingest()
        self.assertFalse(result["success"])
        self.assertEqual(self.index.calls, 0)

    def test_an_embedding_failure_is_a_clean_error(self):
        self.embedder.fail = True
        with self.assertLogs(rag.logger, level="ERROR") as logs:
            result = self.ingest()
        self.assertEqual((result["success"], result["document_id"]), (False, ""))
        self.assertIn("Embedding failed", result["error"])
        self.assertNotIn("PROPRIETARY-FORMULA-X", "\n".join(logs.output) + result["error"])

    def test_pinecone_being_down_is_a_clean_error_that_leaks_nothing(self):
        self.index.fail = True
        with self.assertLogs(rag.logger, level="ERROR") as logs:
            result = self.ingest()
        self.assertFalse(result["success"])
        self.assertIn("vector store", result["error"])
        everything = result["error"] + "\n".join(logs.output)
        self.assertNotIn("SECRET", everything)
        self.assertNotIn("PROPRIETARY-FORMULA-X", everything)

    def test_pinecone_not_being_configured_is_a_clean_error(self):
        self.init_pinecone.side_effect = vector_db.VectorDBError("PINECONE_API_KEY and PINECONE_INDEX must both be set.")
        self.assertFalse(self.ingest()["success"])



class IngestionAuditTests(InternalRagCase):
    def test_a_successful_ingestion_writes_one_audit_row_of_labels_only(self):
        result = self.ingest()
        rows = self.audit.of("internal_rag_ingestion")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["details"], {"document_id": result["document_id"], "proposed_by": "CSO", "approved_by": "COO", "classification": "survival_rates", "sensitivity": "high"})
        self.assertEqual(set(rows[0]["details"]), set(ra.INTERNAL_RAG_INGESTION_KEYS))
        self.assertEqual(rows[0]["target_id"], result["document_id"])
        self.assertNotIn("PROPRIETARY-FORMULA-X", repr(self.audit.rows))
        self.assertNotIn("muddy", repr(self.audit.rows))

    def test_a_failed_ingestion_writes_no_audit_row(self):
        self.assertFalse(self.ingest(metadata=sample_metadata(sensitivity="nope"))["success"])
        missing = sample_metadata()
        del missing["approved_by"]
        self.assertFalse(self.ingest(metadata=missing)["success"])
        self.embedder.fail = True
        self.assertFalse(self.ingest()["success"])
        self.embedder.fail = False
        self.index.fail = True
        self.assertFalse(self.ingest()["success"])
        self.assertEqual(self.audit.rows, [])

    def test_a_failing_audit_write_never_undoes_or_breaks_the_ingestion(self):
        self.audit.fail = True
        with self.assertLogs(ra.logger, level="ERROR") as logs:
            result = self.ingest()
        self.assertTrue(result["success"])
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_without_a_database_the_audit_is_a_no_op(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertTrue(self.ingest()["success"])
        self.assertEqual(self.audit.rows, [])


class AccessControlTests(unittest.TestCase):
    def test_every_tier_4_internal_role_is_allowed(self):
        for role in ("CTO", "COO", "CAO", "CSO", "CMO", "COS"):
            with self.subTest(role=role):
                self.assertTrue(access.can_access_internal_rag(role, 4))
                self.assertTrue(access.get_internal_rag_access_summary(role, 4)["allowed"])

    def test_the_role_list_is_exactly_the_six_internal_executives(self):
        self.assertEqual(access.INTERNAL_RAG_ROLES, frozenset({"CTO", "COO", "CAO", "CSO", "CMO", "COS"}))

    def test_a_role_is_matched_without_regard_to_case(self):
        self.assertTrue(access.can_access_internal_rag("cao", 4))
        self.assertTrue(access.can_access_internal_rag(" CoS ", 4))

    def test_tier_3_2_and_1_are_denied_even_for_an_internal_role_name(self):
        for tier in (3, 2, 1):
            for role in ("CTO", "CAO", "enterprise_agent", "user"):
                with self.subTest(tier=tier, role=role):
                    self.assertFalse(access.can_access_internal_rag(role, tier))
                    self.assertFalse(access.get_internal_rag_access_summary(role, tier)["allowed"])

    def test_an_unknown_role_at_tier_4_is_denied(self):
        for role in ("CEO", "intern", "ADMIN", "", None, 7, "CTO2", "C T O"):
            with self.subTest(role=role):
                self.assertFalse(access.can_access_internal_rag(role, 4))

    def test_a_known_role_at_the_wrong_tier_is_denied(self):
        for tier in (0, 1, 2, 3, 5, -4, 40, None, "4", 4.0, True):
            with self.subTest(tier=tier):
                self.assertFalse(access.can_access_internal_rag("CTO", tier))

    def test_the_summary_gives_a_fixed_reason_and_never_echoes_the_caller(self):
        for role, tier in (("CTO", 4), ("CTO", 3), ("CTO", 2), ("CTO", 1), ("EVIL-<script>", 4), ("", 4), ("CTO", "4"), ("CTO", 9)):
            summary = access.get_internal_rag_access_summary(role, tier)
            self.assertEqual(set(summary), {"allowed", "reason"})
            self.assertIsInstance(summary["allowed"], bool)
            self.assertTrue(summary["reason"])
            self.assertNotIn("EVIL", summary["reason"])
            self.assertEqual(summary["allowed"], access.can_access_internal_rag(role, tier))
        self.assertIn("COO approval", access.get_internal_rag_access_summary("CTO", 3)["reason"])



class QueryTests(InternalRagCase):
    def setUp(self):
        super().setUp()
        self.ingested = self.ingest()
        self.index.upserts.clear()
        self.audit.rows.clear()
        self.embedder.calls.clear()

    def assert_untouched_since_ingestion(self):
        self.assertEqual(self.index.queries, [])
        self.assertEqual(self.embedder.calls, [])
        self.init_pinecone.assert_called_once()  # only the ingestion in setUp ever connected

    def test_a_tier_4_agent_gets_results_with_full_metadata(self):
        results = self.query()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["document_id"], self.ingested["document_id"])
        self.assertEqual(results[0]["content"], CONTENT)
        for key, value in sample_metadata().items():
            self.assertEqual(results[0]["metadata"][key], value)
        self.assertNotIn("text", results[0]["metadata"])
        self.assertEqual(self.index.queries, ["century_internal_rag"])

    def test_max_results_is_passed_on_and_bounded(self):
        for i in range(3):
            self.ingest(content=f"{CONTENT} {i}")
        self.assertEqual(len(self.query(max_results=2)), 2)
        self.assertEqual(len(self.query(max_results=0)), 1)  # at least one is asked for
        self.assertEqual(len(self.query(max_results=1000)), 4)

    def test_tier_3_gets_an_empty_list_and_pinecone_is_never_called(self):
        self.assertEqual(self.query(role="CTO", tier=3), [])
        self.assert_untouched_since_ingestion()

    def test_tier_1_and_2_users_get_an_empty_list_and_pinecone_is_never_called(self):
        self.assertEqual(self.query(role="user", tier=1), [])
        self.assertEqual(self.query(role="user", tier=2), [])
        self.assert_untouched_since_ingestion()

    def test_an_unknown_role_at_tier_4_gets_an_empty_list_and_pinecone_is_never_called(self):
        self.assertEqual(self.query(role="CEO", tier=4), [])
        self.assert_untouched_since_ingestion()

    def test_every_attempt_granted_or_denied_is_audited(self):
        self.query(role="CAO", tier=4)
        self.query(role="CTO", tier=3)
        self.query(role="user", tier=1)
        self.query(role="CEO", tier=4)
        rows = self.audit.of("internal_rag_access")
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["details"]["access_granted"] for r in rows], [True, False, False, False])
        self.assertEqual([(r["details"]["agent_role"], r["details"]["tier"]) for r in rows], [("CAO", 4), ("CTO", 3), ("user", 1), ("CEO", 4)])
        self.assertEqual([r["details"]["results_count"] for r in rows], [1, 0, 0, 0])
        for row in rows:
            self.assertEqual(set(row["details"]), set(ra.INTERNAL_RAG_ACCESS_KEYS))

    def test_the_raw_query_never_appears_in_the_audit_only_its_hash(self):
        self.query()
        self.query(role="user", tier=1)
        expected = hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
        self.assertEqual([r["details"]["query_hash"] for r in self.audit.rows], [expected, expected])
        dump = repr(self.audit.rows)
        self.assertNotIn("SECRET-QUERY-TEXT", dump)
        self.assertNotIn("survival rate do we reach", dump)
        self.assertEqual(rag.query_hash(QUERY), expected)

    def test_the_raw_query_and_the_content_never_reach_the_log(self):
        self.index.fail = True
        with self.assertLogs(rag.logger, level="ERROR") as logs:
            self.assertEqual(self.query(), [])
        text = "\n".join(logs.output)
        for secret in ("SECRET", "survival rate do we reach", "PROPRIETARY-FORMULA-X"):
            self.assertNotIn(secret, text)

    def test_a_failure_while_querying_is_an_empty_list_and_is_still_audited(self):
        self.embedder.fail = True
        self.assertEqual(self.query(), [])
        self.embedder.fail = False
        self.index.fail = True
        self.assertEqual(self.query(), [])
        rows = self.audit.of("internal_rag_access")
        self.assertEqual([(r["details"]["access_granted"], r["details"]["results_count"]) for r in rows], [(True, 0), (True, 0)])

    def test_a_blank_query_makes_no_call_and_returns_nothing(self):
        self.assertEqual(self.query(query="   "), [])
        self.assert_untouched_since_ingestion()

    def test_the_switch_off_returns_nothing_without_a_call_and_audits_it_as_not_granted(self):
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "off"}):
            self.assertEqual(self.query(), [])
        self.assert_untouched_since_ingestion()
        self.assertFalse(self.audit.rows[-1]["details"]["access_granted"])

    def test_a_typo_in_the_switch_is_off_and_the_default_is_on(self):
        self.assertTrue(rag.enabled())
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "tru"}), self.assertLogs(rag.logger, level="WARNING"):
            self.assertFalse(rag.enabled())

    def test_a_failing_audit_write_never_breaks_a_query(self):
        self.audit.fail = True
        with self.assertLogs(ra.logger, level="ERROR"):
            self.assertEqual(len(self.query()), 1)



class IntegrationTests(InternalRagCase):
    def test_ingest_then_query_returns_the_document(self):
        ingested = self.ingest()
        results = self.query(role="COO", tier=4, query=CONTENT)
        self.assertEqual([r["document_id"] for r in results], [ingested["document_id"]])
        self.assertEqual(results[0]["metadata"]["classification"], "survival_rates")
        self.assertEqual(results[0]["metadata"]["sensitivity"], "high")
        self.assertEqual(results[0]["metadata"]["proposed_by"], "CSO")
        self.assertAlmostEqual(results[0]["score"], sum(v * v for v in fake_vector(CONTENT)), places=3)
        self.assertEqual(len(self.audit.of("internal_rag_ingestion")), 1)
        self.assertEqual(len(self.audit.of("internal_rag_access")), 1)

    def test_access_denied_returns_empty_without_hitting_pinecone(self):
        self.ingest()
        self.index.queries.clear()
        self.init_pinecone.reset_mock()
        before = len(self.embedder.calls)
        self.assertEqual(self.query(role="CTO", tier=3, query=CONTENT), [])
        self.assertEqual(self.index.queries, [])
        self.init_pinecone.assert_not_called()
        self.assertEqual(len(self.embedder.calls), before)

    def test_the_public_namespace_never_sees_internal_documents_and_vice_versa(self):
        self.ingest()
        public = self.index.namespaces.setdefault("", {})
        public["public-doc"] = (fake_vector("public paper"), {"text": "public paper", "source": "journal"})
        results = self.query(query="public paper")
        self.assertEqual([r["metadata"].get("source") for r in results], ["sea_tilapia_research"])
        public_hits = run(vector_db.query_vectors(fake_vector(CONTENT), top_k=10))
        self.assertEqual([hit["id"] for hit in public_hits], ["public-doc"])


class AuditWriterTests(unittest.TestCase):
    def test_the_real_writer_inserts_one_admin_audit_log_row_with_the_action(self):
        captured = []
        cursor = mock.Mock()
        cursor.execute.side_effect = lambda sql, params: captured.append((sql, params))
        transaction = mock.MagicMock()
        transaction.__enter__.return_value.cursor.return_value = cursor
        with mock.patch.object(db, "transaction", return_value=transaction), mock.patch.object(db, "fetch_all", return_value=[{"id": 5}]), \
                mock.patch.object(db, "naive_utc", side_effect=lambda x: x), mock.patch.object(db, "json_param", side_effect=lambda d: d):
            self.assertEqual(REAL_WRITE_SYNC("internal_rag_access", "InternalRagQuery", {"query_hash": "ab"}, "ab", None), "5")
        (sql, params), = captured
        self.assertIn('INSERT INTO "AdminAuditLog"', sql)
        self.assertEqual(params[:4], ("internal_rag", "internal_rag_access", "InternalRagQuery", "ab"))

    def test_the_two_actions_are_new_and_distinct_from_the_existing_ones(self):
        self.assertEqual((ra.INTERNAL_RAG_INGESTION_ACTION, ra.INTERNAL_RAG_ACCESS_ACTION), ("internal_rag_ingestion", "internal_rag_access"))
        existing = {ra.AUDIT_ACTION, ra.THRESHOLD_ACTION, ra.TIER4_ACTION}
        self.assertFalse(existing & {ra.INTERNAL_RAG_INGESTION_ACTION, ra.INTERNAL_RAG_ACCESS_ACTION})

    def test_the_details_builders_keep_labels_only(self):
        ingestion = ra.build_internal_rag_ingestion_details("id-1", "CSO", "CEO", "water_treatment", "high")
        self.assertEqual(ingestion, {"document_id": "id-1", "proposed_by": "CSO", "approved_by": "CEO", "classification": "water_treatment", "sensitivity": "high"})
        sneaky = ra.build_internal_rag_ingestion_details("id 1; DROP TABLE", "CSO says: the formula is 3 parts X", None, 5, "high")
        for value in sneaky.values():
            self.assertNotIn(" ", value)
        access_row = ra.build_internal_rag_access_details("CTO", 4, "A" * 70, -3, "yes")
        self.assertEqual(access_row, {"agent_role": "CTO", "tier": 4, "query_hash": "A" * 64, "results_count": 0, "access_granted": False})
        self.assertEqual(ra.build_internal_rag_access_details("CTO", "4", "zz-12 ab!", True, True)["query_hash"], "12ab")  # only hex digits survive

    def test_the_audit_functions_never_raise(self):
        with mock.patch.object(db, "is_configured", side_effect=RuntimeError("SECRET")), self.assertLogs(ra.logger, level="ERROR") as logs:
            ra.record_internal_rag_ingestion("id", "CSO", "COO", "x", "high")
            ra.record_internal_rag_access("CTO", 4, "ab", 1, True)
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_the_background_thread_is_used_when_enabled(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ra, "BACKGROUND", True), mock.patch.object(ra.threading, "Thread") as thread:
            ra.record_internal_rag_access("CTO", 4, "ab", 1, True)
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()


class IsolationTests(unittest.TestCase):
    def test_the_internal_namespace_is_not_the_public_or_the_memory_namespace(self):
        self.assertEqual(rag.DEFAULT_NAMESPACE, "century_internal_rag")
        self.assertNotIn(rag.DEFAULT_NAMESPACE, ("", vector_db.DEFAULT_MEMORY_NAMESPACE, "tech_literature", "knowledge_base"))

    def test_the_env_example_documents_both_settings(self):
        text = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        self.assertIn("PINECONE_INTERNAL_INDEX=century_internal_rag", text)
        self.assertIn("ENABLE_INTERNAL_RAG=true", text)


if __name__ == "__main__":
    unittest.main()

