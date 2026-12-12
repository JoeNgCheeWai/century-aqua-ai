"""
scripts/ingest_documents.py: chunking, metadata, agent tagging, namespace safety, the upsert path and the verification query. No OpenAI, Pinecone or network: both are replaced by fakes.

    cd backend; python -m unittest tests.test_ingest_documents

Proves: chunks stay within 800 estimated tokens and overlap by at most 50; every vector carries the briefed metadata plus a LIST copy of the agents that a Pinecone filter can match; the five
documents get exactly the briefed agent tags; the script can never write to the library's default namespace, the executives' memory or the CTO's curated collection; an upsert goes to the
chosen namespace in batches; and the verification asks Pinecone with the agent_access filter. It does NOT prove a real OpenAI or Pinecone call, nor that any agent reads this namespace.
"""

import asyncio
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
for entry in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

ing = importlib.import_module("ingest_documents")
from app.rag.document_processor import estimate_tokens  # noqa: E402

BRIEFED = {
    "Marine Tilapia_Aquaculture Asia Pacific Nov-Dec 20_241123_155646.pdf": "cao,cmo,cso,dr_aqua",
    "Century Aquaculture Intelligent Platform.docx": "cto,cos,coo",
    "AI Orchestration.docx": "cto,cos",
    "AI Orchestration for Memories.docx": "cto,cos",
    "Century Aqua AI -SaaS Development.docx": "cto,cmo,cos",
}


def sentences(count: int, words: int = 18) -> list:
    return [ing.Unit("Memory", " ".join(f"word{n}x{i}" for i in range(words)) + ".") for n in range(count)]


def make_docx(folder: Path, name: str) -> Path:
    import docx

    document = docx.Document()
    document.add_heading("Memory Architecture", level=1)
    for n in range(60):
        document.add_paragraph(f"The four tier memory system keeps working, episodic, semantic and archival memory apart, number {n}. " * 3)
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Tier 1", "Working memory"
    table.rows[1].cells[0].text, table.rows[1].cells[1].text = "Tier 2", "Episodic memory"
    path = folder / name
    document.save(str(path))
    return path


class ChunkingTests(unittest.TestCase):
    def test_chunks_stay_within_800_tokens_are_about_650_and_overlap_by_at_most_50(self):
        pieces = ing.pack_units(sentences(400))
        self.assertGreater(len(pieces), 3)
        for piece in pieces:
            self.assertLessEqual(estimate_tokens(piece.text()), ing.MAX_TOKENS)
        for piece in pieces[:-1]:
            self.assertTrue(500 <= estimate_tokens(piece.text()) <= ing.TARGET_TOKENS, estimate_tokens(piece.text()))
        for before, after in zip(pieces, pieces[1:]):
            carried = after.sentences[: after.carried]
            self.assertTrue(0 < len(carried) and estimate_tokens(" ".join(carried)) <= ing.OVERLAP_TOKENS)
            self.assertEqual(carried, before.sentences[-len(carried):])  # the overlap is exactly the end of the chunk before

    def test_a_short_last_chunk_is_folded_in_and_one_huge_row_is_cut_to_fit(self):
        pieces = ing.pack_units(sentences(60))
        self.assertTrue(all(estimate_tokens(p.text()) >= 120 for p in pieces))
        huge = [ing.Unit("T", " ".join(f"w{i}" for i in range(3000)))]
        self.assertTrue(all(estimate_tokens(p.text()) <= ing.MAX_TOKENS for p in ing.pack_units(huge)))

    def test_ids_are_stable_and_a_namespace_that_belongs_to_something_else_is_refused(self):
        self.assertEqual(ing.slug("AI Orchestration for Memories.docx"), "ai-orchestration-for-memories")
        self.assertEqual(ing.slug("Century Aqua AI -SaaS Development.docx"), "century-aqua-ai-saas-development")
        self.assertEqual(ing.resolve_namespace(None), "knowledge_base")
        self.assertEqual(ing.resolve_namespace(""), "knowledge_base")  # blank means our default, never the library's namespace
        for bad in ("__default__", "executive_memory", "platform_architecture", "bad name", "-x", "a" * 65):
            with self.assertRaises(ValueError, msg=bad):
                ing.resolve_namespace(bad)


class TaggingTests(unittest.TestCase):
    def test_the_five_documents_have_exactly_the_briefed_agents_and_content_types(self):
        self.assertEqual({s.name: ",".join(s.agents) for s in ing.DOCUMENTS}, BRIEFED)
        self.assertEqual({s.name: s.content_type for s in ing.DOCUMENTS if s.name.endswith(".pdf")}, {next(n for n in BRIEFED if n.endswith(".pdf")): "market_analysis"})
        self.assertTrue(all(s.content_type == "architecture_doc" for s in ing.DOCUMENTS if s.name.endswith(".docx")))

    def test_a_word_file_becomes_chunks_with_the_briefed_metadata(self):
        spec = next(s for s in ing.DOCUMENTS if s.name == "AI Orchestration.docx")
        with tempfile.TemporaryDirectory() as folder:
            chunks = ing.build_chunks(spec, make_docx(Path(folder), spec.name))
        self.assertGreater(len(chunks), 1)
        for number, chunk in enumerate(chunks, start=1):
            m = chunk.metadata
            self.assertEqual((m["document_name"], m["chunk_index"], m["content_type"], m["agent_access"]), (spec.name, number, "architecture_doc", "cto,cos"))
            self.assertEqual(m["text_preview"], chunk.text[:100])
            self.assertLessEqual(len(m["text_preview"]), 100)
            self.assertEqual((m["agent_access_list"], m["chunk_count"], m["text"]), (["cto", "cos"], len(chunks), chunk.text))
            self.assertEqual(chunk.id, f"kb-ai-orchestration-{number:05d}")
            self.assertNotIn("page_number", m)  # a Word file has no fixed pages
        self.assertTrue(any("Tier 1 | Working memory" in c.text for c in chunks))  # the table row was read
        self.assertTrue(any(c.metadata["section_heading"] == "Memory Architecture" for c in chunks))

    def test_the_real_five_files_parse_when_they_are_on_this_machine(self):
        folders = ing.search_folders()
        found = {s.name: ing.locate(s, folders) for s in ing.DOCUMENTS}
        if not all(found.values()):
            self.skipTest("the five source documents are not on this machine")
        for spec in ing.DOCUMENTS:
            chunks = ing.build_chunks(spec, found[spec.name])
            self.assertGreater(len(chunks), 0, spec.name)
            self.assertTrue(all(estimate_tokens(c.text) <= ing.MAX_TOKENS for c in chunks), spec.name)
            self.assertTrue(all(c.metadata["agent_access"] == BRIEFED[spec.name] for c in chunks), spec.name)
            self.assertEqual([c.metadata["chunk_index"] for c in chunks], list(range(1, len(chunks) + 1)), spec.name)
        pdf = ing.build_chunks(ing.DOCUMENTS[0], found[ing.DOCUMENTS[0].name])
        self.assertTrue(all(isinstance(c.metadata.get("page_number"), int) for c in pdf))  # a PDF keeps its page numbers



class FakePinecone:
    """Stands in for embeddings and vector_db: records every call and keeps the upserted vectors so a query can find them."""

    def __init__(self):
        self.embedded, self.upserts, self.queries = [], [], []

    async def embed_batch(self, texts):
        self.embedded.append(len(texts))
        return [[0.1] * 4 for _ in texts]

    async def embed_one(self, text):
        return [0.1] * 4

    async def upsert(self, chunks, namespace=""):
        self.upserts.append((namespace, [c["chunk_id"] for c in chunks], chunks))
        return len(chunks)

    async def query(self, embedding, top_k=5, *, namespace="", metadata_filter=None):
        self.queries.append((namespace, metadata_filter))
        wanted = ((metadata_filter or {}).get("agent_access_list") or {}).get("$in") or []
        hits = [c for _, _, chunks in self.upserts for c in chunks if set(wanted) & set(c["agent_access_list"])]
        return [{"id": c["chunk_id"], "score": 0.9, "metadata": {k: v for k, v in c.items() if k != "embedding"}} for c in hits[:top_k]]


class UpsertAndVerifyTests(unittest.TestCase):
    def run_ingest(self, fake, spec, path, *, dry_run=False):
        with mock.patch.object(ing.embeddings, "generate_embeddings_batch", fake.embed_batch), mock.patch.object(ing.embeddings, "generate_embedding", fake.embed_one), \
             mock.patch.object(ing.vector_db, "upsert_chunks", fake.upsert), mock.patch.object(ing.vector_db, "query_vectors", fake.query), \
             mock.patch.object(ing, "delete_stale", mock.AsyncMock(return_value=0)):
            return asyncio.run(ing.ingest_one(spec, path, "knowledge_base", dry_run=dry_run, number=1, total=1, log=lambda *_: None))

    def test_an_ingest_embeds_in_batches_and_upserts_to_the_chosen_namespace_with_the_metadata(self):
        fake = FakePinecone()
        spec = next(s for s in ing.DOCUMENTS if s.name == "AI Orchestration for Memories.docx")
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_ingest(fake, spec, make_docx(Path(folder), spec.name))
        self.assertEqual(result["chunks"], result["upserted"])
        self.assertEqual(sum(fake.embedded), result["chunks"])
        self.assertTrue(all(n <= ing.EMBED_BATCH for n in fake.embedded))
        self.assertEqual({namespace for namespace, _, _ in fake.upserts}, {"knowledge_base"})
        sent = [c for _, _, chunks in fake.upserts for c in chunks]
        self.assertTrue(all(c["agent_access"] == "cto,cos" and c["agent_access_list"] == ["cto", "cos"] and c["embedding"] and c["chunk_id"].startswith("kb-") for c in sent))

    def test_a_dry_run_sends_nothing(self):
        fake = FakePinecone()
        spec = ing.DOCUMENTS[2]
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_ingest(fake, spec, make_docx(Path(folder), spec.name), dry_run=True)
        self.assertEqual((result["upserted"], fake.embedded, fake.upserts), (0, [], []))
        self.assertGreater(result["chunks"], 0)

    def test_the_verification_filters_by_agent_returns_the_top_chunk_and_proves_the_filter_blocks_others(self):
        fake = FakePinecone()
        spec = ing.DOCUMENTS[2]  # cto,cos
        lines = []
        with tempfile.TemporaryDirectory() as folder:
            self.run_ingest(fake, spec, make_docx(Path(folder), spec.name))
        with mock.patch.object(ing.embeddings, "generate_embedding", fake.embed_one), mock.patch.object(ing.vector_db, "query_vectors", fake.query):
            ok = asyncio.run(ing.verify("knowledge_base", lines.append))
        self.assertTrue(ok)
        self.assertEqual(fake.queries[0], ("knowledge_base", {"agent_access_list": {"$in": ["cto"]}}))
        self.assertTrue(any("top chunk text" in line for line in lines))
        self.assertTrue(any("returns 0 chunks" in line for line in lines))

    def test_the_verification_fails_when_nothing_comes_back(self):
        fake = FakePinecone()
        with mock.patch.object(ing.embeddings, "generate_embedding", fake.embed_one), mock.patch.object(ing.vector_db, "query_vectors", fake.query), \
             mock.patch.object(ing.asyncio, "sleep", mock.AsyncMock()):
            self.assertFalse(asyncio.run(ing.verify("knowledge_base", lambda *_: None)))


class FindingFilesTests(unittest.TestCase):
    def test_a_file_is_taken_from_the_first_folder_that_has_it_and_a_missing_one_is_none(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            (Path(b) / ing.DOCUMENTS[2].name).write_bytes(b"x")
            self.assertEqual(ing.locate(ing.DOCUMENTS[2], [Path(a), Path(b)]), Path(b) / ing.DOCUMENTS[2].name)
            self.assertIsNone(ing.locate(ing.DOCUMENTS[3], [Path(a), Path(b)]))

    def test_an_explicit_folder_is_searched_first_and_the_known_folder_is_a_default(self):
        folders = ing.search_folders([Path("C:/explicit")])
        self.assertEqual(folders[0], Path("C:/explicit"))
        self.assertIn(ing.KNOWN_DOCS_FOLDER, folders)


if __name__ == "__main__":
    unittest.main()

