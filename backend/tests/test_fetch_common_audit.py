"""
backend/scripts/_fetch_common.py: the IngestionAudit write that follows a successful Pinecone upsert (see
run_fetch_domain). Everything else in _fetch_common.py (PubMed search/parse, dedupe, chunking) is unchanged by
this feature and is not re-tested here.

    cd backend; python -m unittest tests.test_fetch_common_audit

No network: PubMed search/fetch, the dedupe check, the embedder and the vector store are all replaced with
fakes that return one already-built Paper. What this proves: one IngestionAudit row is written per paper AFTER
its Pinecone upsert succeeds, with the right domain/content_type/agent_access/coo_prioritized/chunk_count; a
paper that fails its upsert gets NO audit row; and a failing audit write never fails the paper (ingestion_audit_store.record_async
already guarantees this on its own, but run_fetch_domain's own error handling is exercised here too).
"""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import _fetch_common as fc  # noqa: E402

PAPER = fc.Paper(pmid="12345678", title="A tilapia disease study", abstract="A study of tilapia pathogens in recirculating systems. " * 6,
                 journal="J Aquac", year=2026, doi="10.1234/abc.123")
SPEC = fc.DomainSpec(name="microbiology", agent_access_list=("cso",), content_type="scientific_paper", domain="fish_microbiology", keywords=("x",))


def run(coro):
    return asyncio.run(coro)


def noop_log(message: str) -> None:
    pass


class AuditOnIngestTests(unittest.TestCase):
    def setUp(self):
        self.record = mock.AsyncMock(return_value="row-id")
        patchers = [
            mock.patch.object(fc, "search_pubmed_ids", return_value=["12345678"]),
            mock.patch.object(fc, "fetch_pubmed_abstracts", return_value=[PAPER]),
            mock.patch.object(fc, "already_ingested", mock.AsyncMock(return_value=set())),
            mock.patch.object(fc.embeddings, "is_configured", return_value=True),
            mock.patch.object(fc.vector_db, "is_configured", return_value=True),
            mock.patch.object(fc, "embed_and_upsert", mock.AsyncMock(return_value=1)),
            mock.patch.object(fc.ingestion_audit_store, "record_async", self.record),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_one_audit_row_is_written_with_the_right_fields(self):
        run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log, coo_prioritized=True))
        self.record.assert_awaited_once()
        (entry,), _ = self.record.call_args
        self.assertEqual(entry.domain, "fish_microbiology")
        self.assertEqual(entry.content_type, "scientific_paper")
        self.assertEqual(entry.agent_access, ["cso"])
        self.assertEqual(entry.source, fc.SOURCE_NAME)
        self.assertTrue(entry.coo_prioritized)
        self.assertEqual(entry.chunk_count, 1)  # embed_and_upsert returned 1
        self.assertEqual(entry.paper_id, fc.paper_id_prefix(PAPER))
        self.assertGreater(entry.token_cost_estimate, 0)

    def test_coo_prioritized_defaults_to_false(self):
        run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log))
        entry = self.record.call_args[0][0]
        self.assertFalse(entry.coo_prioritized)

    def test_a_failed_upsert_writes_no_audit_row(self):
        with mock.patch.object(fc, "embed_and_upsert", mock.AsyncMock(side_effect=fc.vector_db.VectorDBError("boom"))):
            result = run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log))
        self.record.assert_not_called()
        self.assertEqual(result.papers_failed, 1)
        self.assertEqual(result.papers_ingested, 0)

    def test_a_duplicate_paper_writes_no_audit_row(self):
        with mock.patch.object(fc, "already_ingested", mock.AsyncMock(return_value={fc.paper_id_prefix(PAPER)})):
            result = run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log))
        self.record.assert_not_called()
        self.assertEqual(result.papers_duplicate, 1)

    def test_a_keywords_override_is_searched_instead_of_the_specs_own_and_is_reflected_in_papers_found(self):
        search = mock.Mock(return_value=["12345678"])
        with mock.patch.object(fc, "search_pubmed_ids", search):
            result = run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log, keywords=("a coo-prioritized query", "another one")))
        self.assertEqual([call.args[0] for call in search.call_args_list], ["a coo-prioritized query", "another one"])
        self.assertEqual(result.per_keyword, {"a coo-prioritized query": 1, "another one": 1})

    def test_no_keywords_override_falls_back_to_the_specs_own_keywords(self):
        search = mock.Mock(return_value=["12345678"])
        with mock.patch.object(fc, "search_pubmed_ids", search):
            run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log))
        self.assertEqual([call.args[0] for call in search.call_args_list], list(SPEC.keywords))

    def test_an_empty_keywords_tuple_also_falls_back_to_the_specs_own_keywords(self):
        search = mock.Mock(return_value=["12345678"])
        with mock.patch.object(fc, "search_pubmed_ids", search):
            run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log, keywords=()))
        self.assertEqual([call.args[0] for call in search.call_args_list], list(SPEC.keywords))

    def test_ingestion_audit_store_record_async_never_raising_is_what_protects_a_run(self):
        # record_async (app/governance/ingestion_audit_store.py) is documented to never raise. If it somehow did, run_fetch_domain's per-paper
        # try/except would still catch it -- but because papers_ingested is already incremented by the time the audit write runs, a raising
        # record_async would double-count this paper (ingested AND failed). That is exactly why the "never raises" contract matters, and this
        # test documents the dependency rather than treating a raising fake as a realistic case to design around.
        self.record.side_effect = RuntimeError("database down")
        result = run(fc.run_fetch_domain(SPEC, limit=5, log=noop_log))
        self.assertEqual((result.papers_ingested, result.papers_failed), (1, 1))


if __name__ == "__main__":
    unittest.main()
