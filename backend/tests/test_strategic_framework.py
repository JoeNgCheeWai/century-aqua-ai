"""
Tests for Part 1 of the Strategic Thinking and Effective Communication layer: the corpus (data/strategic_principles.json), its ingestion script (scripts/ingest_strategic_principles.py) and the query
tool (app/governance/strategic_framework.py).

    cd backend; python -m unittest tests.test_strategic_framework

No network, no real OpenAI, no real Pinecone: the embedding functions and the Pinecone INDEX are fakes. Everything between them is the REAL code (app.rag.vector_db's upsert_chunks and query_vectors, the
real metadata conversion, the real filter argument), so what is checked is what would be sent to Pinecone. What is proven:
  1. the corpus: 15 to 20 entries, every field present, all five roles (CTO, COO, CoS, CAO, CMO) mapped with real text in EVERY entry, every communication_rule tells the agent to use plain, friendly language
     with no military metaphors, the eleven required principles are there, and the file is the curated structure, not raw text;
  2. ingestion: the metadata is structured as documented, the adapted text (not the classical wording) is what is embedded, --dry-run touches nothing, and a bad file, a missing setting, an embedding failure
     and a Pinecone failure each end with a clear message, a non-zero exit and nothing half-written;
  3. the query: a valid role and context give the principles with core_wisdom, business_mapping[role] and communication_rule, an unknown role, a blank context, a Pinecone or embedding failure and "nothing
     matched" all give [] with a warning that never holds the context.
NOT proven here: the real services. The ranking test uses a toy word-overlap embedding, so it shows the plumbing (the filter, the order, the cut), NOT how well text-embedding-3-small ranks real questions.
"""

import asyncio
import json
import math
import os
import re
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
for folder in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import ingest_strategic_principles as script  # noqa: E402
from app.governance import strategic_framework as sf  # noqa: E402
from app.rag import embeddings, vector_db  # noqa: E402

CORPUS_PATH = BACKEND_DIR / "data" / "strategic_principles.json"
ROLES = ("CTO", "COO", "CoS", "CAO", "CMO")
DIM = embeddings.EMBEDDING_DIMENSIONS
REQUIRED_IDS = {
    "sun_tzu_ch6_expert_defense", "sun_tzu_ch3_win_without_fighting", "sun_tzu_ch3_know_yourself_and_others", "sun_tzu_ch5_speed_and_timing", "sun_tzu_ch1_positioning_and_discretion",
    "sun_tzu_ch2_resource_allocation", "mohist_fei_gong_active_defense", "mohist_jie_yong_frugality", "mohist_bei_preparedness", "mohist_shang_tong_shared_standards", "mohist_shang_xian_elevate_the_capable",
}
STOP = frozenset("this that with from your into than them their when what have been will would should could also only more most some such each every before after about which while where there these those".split())
SECRET_CONTEXT = "our supplier password hunter2-SECRET and budget"


def load_corpus():
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def words(text):
    out = []
    for word in re.findall(r"[a-z]+", text.lower()):
        word = word[:-1] if word.endswith("s") and len(word) > 4 else word
        if len(word) >= 4 and word not in STOP:
            out.append(word)
    return out


def fake_vector(text):
    """A toy embedding: each word adds to one of DIM buckets, the vector is unit length. Texts that share words are close. Deterministic (crc32, not hash())."""
    vector = [0.0] * DIM
    for word in words(text):
        vector[zlib.crc32(word.encode()) % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


def passes(metadata, flt):
    for key, cond in (flt or {}).items():
        value = metadata.get(key)
        values = value if isinstance(value, list) else [value]
        if "$in" in cond and not any(v in cond["$in"] for v in values):
            return False
    return True


class FakeIndex:
    """The Pinecone index: namespaces of vectors, the $in filter APPLIED, cosine scores (or ``fixed_scores``: id -> score). Every call is recorded."""

    def __init__(self):
        self.vectors, self.upserts, self.queries = {}, [], []
        self.fail_upsert = self.fail_query = self.fixed_scores = None

    def upsert(self, vectors, namespace=""):
        self.upserts.append((namespace, [v["id"] for v in vectors]))
        if self.fail_upsert:
            raise self.fail_upsert
        store = self.vectors.setdefault(namespace, {})
        for v in vectors:
            store[v["id"]] = {"values": list(v["values"]), "metadata": dict(v["metadata"])}

    def query(self, vector, top_k, include_metadata=False, namespace="", filter=None):
        self.queries.append({"namespace": namespace, "filter": filter, "top_k": top_k, "include_metadata": include_metadata})
        if self.fail_query:
            raise self.fail_query
        rows = []
        for vid, rec in self.vectors.get(namespace, {}).items():
            if passes(rec["metadata"], filter):
                score = self.fixed_scores.get(vid, 0.0) if self.fixed_scores is not None else cosine(vector, rec["values"])
                rows.append(SimpleNamespace(id=vid, score=score, metadata=rec["metadata"]))
        rows.sort(key=lambda r: r.score, reverse=True)
        return SimpleNamespace(matches=rows[:top_k])


class Stack:
    """The fake OpenAI and Pinecone, installed on a test case: the index, the embedding calls and the settings. Undone after each test."""

    def __init__(self, case, *, configured=True):
        self.index, self.one_calls, self.batch_calls = FakeIndex(), [], []
        self.embed_error, self.embed_delay, self.pinecone_connects = None, 0.0, 0
        patches = [
            mock.patch.object(embeddings, "is_configured", return_value=configured), mock.patch.object(vector_db, "is_configured", return_value=configured),
            mock.patch.object(vector_db, "init_pinecone", side_effect=self.connect), mock.patch.object(embeddings, "generate_embedding", self.embed_one),
            mock.patch.object(embeddings, "generate_embeddings_batch", self.embed_batch), mock.patch.dict(os.environ, {"STRATEGIC_MIN_SCORE": "0"}),
        ]
        for patcher in patches:
            patcher.start()
            case.addCleanup(patcher.stop)

    def connect(self):
        self.pinecone_connects += 1
        return self.index

    async def embed_one(self, text):
        self.one_calls.append(text)
        if self.embed_delay:
            await asyncio.sleep(self.embed_delay)
        if self.embed_error:
            raise self.embed_error
        return fake_vector(text)

    async def embed_batch(self, texts):
        self.batch_calls.append(list(texts))
        if self.embed_error:
            raise self.embed_error
        return [fake_vector(t) for t in texts]

    def stored(self, namespace=sf.NAMESPACE):
        return self.index.vectors.get(namespace, {})


class CorpusStructureTests(unittest.TestCase):
    def setUp(self):
        self.corpus = load_corpus()

    def test_the_file_is_a_list_of_fifteen_to_twenty_entries_with_unique_ids(self):
        self.assertIsInstance(self.corpus, list)
        self.assertTrue(15 <= len(self.corpus) <= 20, len(self.corpus))
        ids = [e["id"] for e in self.corpus]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_entry_has_every_required_field_with_the_right_type(self):
        for entry in self.corpus:
            with self.subTest(id=entry.get("id")):
                self.assertEqual(sorted(entry), sorted(["id", "principle", "source", "core_wisdom", "business_mapping", "domain", "communication_rule"]))
                for name in ("id", "principle", "source", "core_wisdom", "communication_rule"):
                    self.assertIsInstance(entry[name], str)
                    self.assertTrue(entry[name].strip(), name)
                self.assertIsInstance(entry["business_mapping"], dict)
                self.assertIsInstance(entry["domain"], list)
                self.assertTrue(entry["domain"] and all(isinstance(d, str) and d.strip() for d in entry["domain"]))

    def test_every_entry_maps_all_five_roles_with_real_text(self):
        for entry in self.corpus:
            with self.subTest(id=entry["id"]):
                self.assertEqual(set(entry["business_mapping"]), set(ROLES))
                for role, text in entry["business_mapping"].items():
                    self.assertIsInstance(text, str)
                    self.assertGreaterEqual(len(text.strip()), 60, f"{role} mapping is too thin to be practical")

    def test_the_mappings_of_one_entry_are_different_for_each_role(self):
        for entry in self.corpus:
            texts = list(entry["business_mapping"].values())
            self.assertEqual(len(texts), len(set(texts)), entry["id"])

    def test_every_communication_rule_asks_for_plain_friendly_language_without_military_metaphors(self):
        for entry in self.corpus:
            rule = entry["communication_rule"]
            with self.subTest(id=entry["id"]):
                self.assertTrue(rule.strip())
                self.assertIn("plain, friendly language", rule)
                self.assertRegex(rule, r"Do not use military")

    def test_the_example_sentence_in_every_communication_rule_has_no_military_words(self):
        banned = re.compile(r"\b(battle|war|warfare|enemy|enemies|fight|fighting|attack|troops?|soldiers?|army|weapons?|conquer|defeat|victory|combat|siege)\b", re.I)
        for entry in self.corpus:
            quoted = re.findall(r"'([^']{20,})'", entry["communication_rule"])
            with self.subTest(id=entry["id"]):
                self.assertTrue(quoted, "the rule should give the sentence to say")
                for sentence in quoted:
                    self.assertIsNone(banned.search(sentence), sentence)

    def test_every_communication_rule_also_says_to_stay_truthful(self):
        for entry in self.corpus:
            self.assertRegex(entry["communication_rule"], r"(?i)\b(only (describe|name|mention)|quote real|never (describe|claim|say)|do not (describe|claim|make)|name the|give real|if the evidence)", entry["id"])

    def test_the_eleven_required_principles_are_present(self):
        self.assertTrue(REQUIRED_IDS <= {e["id"] for e in self.corpus}, REQUIRED_IDS - {e["id"] for e in self.corpus})

    def test_both_traditions_are_covered_and_the_chapters_asked_for_are_cited(self):
        sources = {e["id"]: e["source"] for e in self.corpus}
        self.assertGreaterEqual(sum(s.startswith("Sun Tzu") for s in sources.values()), 6)
        self.assertGreaterEqual(sum(s.startswith("Mozi") for s in sources.values()), 5)
        self.assertTrue(all(s.startswith(("Sun Tzu", "Mozi")) for s in sources.values()))
        for entry_id, chapter in (("sun_tzu_ch6_expert_defense", "Chapter 6"), ("sun_tzu_ch3_win_without_fighting", "Chapter 3"), ("sun_tzu_ch3_know_yourself_and_others", "Chapter 3"),
                                  ("sun_tzu_ch5_speed_and_timing", "Chapter 5"), ("sun_tzu_ch1_positioning_and_discretion", "Chapter 1"), ("sun_tzu_ch2_resource_allocation", "Chapter 2")):
            self.assertIn(chapter, sources[entry_id])
        for name in ("Fei Gong", "Jie Yong", "Qi Huan", "Shang Tong", "Shang Xian"):
            self.assertTrue(any(name in s for s in sources.values()), name)

    def test_the_example_entry_matches_the_brief_exactly_where_the_brief_fixed_it(self):
        first = next(e for e in self.corpus if e["id"] == "sun_tzu_ch6_expert_defense")
        self.assertEqual(first["principle"], "善攻者，敌不知其所守；善守者，敌不知其所攻")
        self.assertEqual(first["source"], "Sun Tzu, The Art of War, Chapter 6")
        self.assertEqual(first["core_wisdom"], "True security and advantage come from unpredictability, proactive adaptation, and eliminating predictable vulnerabilities.")
        self.assertEqual(first["domain"], ["cybersecurity", "proactive_strategy", "competitive_advantage"])

    def test_it_is_a_curated_structure_not_a_raw_text_dump(self):
        self.assertLess(CORPUS_PATH.stat().st_size, 60_000)
        cjk = re.compile(r"[\u4e00-\u9fff]")
        for entry in self.corpus:
            with self.subTest(id=entry["id"]):
                self.assertTrue(cjk.search(entry["principle"]), "the classical line is kept as the citation")
                self.assertLessEqual(len(entry["principle"]), 40, "one line, not a passage")
                self.assertLessEqual(len(entry["core_wisdom"]), 300)
                for field in (entry["core_wisdom"], entry["communication_rule"], *entry["business_mapping"].values()):
                    self.assertFalse(cjk.search(field), "the adapted fields are plain English")

    def test_the_file_is_utf8_json_without_a_byte_order_mark(self):
        raw = CORPUS_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        raw.decode("utf-8")

    def test_every_entry_passes_the_ingestion_scripts_own_validation(self):
        for number, entry in enumerate(self.corpus, start=1):
            script.validate_entry(entry, f"entry {number}")
        self.assertEqual(len(script.load_corpus(CORPUS_PATH)), len(self.corpus))

    def test_the_ch6_cto_mapping_does_not_claim_daily_red_teaming(self):
        text = next(e for e in self.corpus if e["id"] == "sun_tzu_ch6_expert_defense")["business_mapping"]["CTO"].lower()
        self.assertNotIn("daily", text)  # the red-team script is run by hand today (SYSTEM_MANUAL.md, Section 7.1): the corpus must not say otherwise


class IngestCase(unittest.TestCase):
    def setUp(self):
        self.stack = Stack(self)
        self.out = []
        self.corpus = load_corpus()

    def run_main(self, *argv):
        return script.main(list(argv), self.out.append)

    def text(self):
        return "\n".join(self.out)

    def write_corpus(self, content, name="corpus.json"):
        folder = Path(tempfile.mkdtemp(prefix="strategic_test_"))
        self.addCleanup(lambda: [p.unlink() for p in folder.iterdir()] and folder.rmdir() if folder.exists() else None)
        path = folder / name
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode("utf-8"))
        return path


class IngestMetadataTests(IngestCase):
    def test_a_live_run_upserts_every_entry_into_the_strategic_principles_namespace(self):
        self.assertEqual(self.run_main(), 0, self.text())
        self.assertEqual(sorted(self.stack.stored()), sorted(e["id"] for e in self.corpus))
        self.assertEqual({ns for ns, _ in self.stack.index.upserts}, {"strategic_principles"})
        self.assertEqual(list(self.stack.index.vectors), ["strategic_principles"])  # not the default namespace, not the library, not memory

    def test_each_vector_carries_the_metadata_the_brief_asks_for(self):
        self.run_main()
        for entry in self.corpus:
            meta = self.stack.stored()[entry["id"]]["metadata"]
            with self.subTest(id=entry["id"]):
                for field in ("principle", "core_wisdom", "business_mapping", "domain", "communication_rule"):
                    self.assertIn(field, meta)
                self.assertEqual((meta["principle"], meta["source"], meta["core_wisdom"], meta["communication_rule"]), (entry["principle"], entry["source"], entry["core_wisdom"], entry["communication_rule"]))
                self.assertEqual(meta["domain"], entry["domain"])
                self.assertEqual(meta["type"], "strategic_principle")

    def test_business_mapping_is_stored_as_json_text_that_round_trips(self):
        self.run_main()
        for entry in self.corpus:
            meta = self.stack.stored()[entry["id"]]["metadata"]
            self.assertIsInstance(meta["business_mapping"], str)  # Pinecone metadata cannot hold an object
            self.assertEqual(json.loads(meta["business_mapping"]), entry["business_mapping"])

    def test_every_metadata_value_is_a_type_pinecone_accepts(self):
        self.run_main()
        for entry in self.corpus:
            for key, value in self.stack.stored()[entry["id"]]["metadata"].items():
                ok = isinstance(value, (str, int, float, bool)) or (isinstance(value, list) and all(isinstance(v, str) for v in value))
                self.assertTrue(ok, f"{entry['id']}.{key}: {type(value).__name__}")

    def test_the_roles_list_is_there_for_the_role_filter(self):
        self.run_main()
        for entry in self.corpus:
            self.assertEqual(self.stack.stored()[entry["id"]]["metadata"]["roles"], list(entry["business_mapping"]))

    def test_the_embedding_is_the_right_size_and_the_id_is_the_entry_id(self):
        self.run_main()
        for entry in self.corpus:
            self.assertEqual(len(self.stack.stored()[entry["id"]]["values"]), DIM)
        self.assertEqual(sorted(self.stack.index.upserts[0][1]), sorted(e["id"] for e in self.corpus))

    def test_the_adapted_text_is_embedded_not_the_classical_wording(self):
        self.run_main()
        (texts,) = self.stack.batch_calls
        self.assertEqual(len(texts), len(self.corpus))
        cjk = re.compile(r"[\u4e00-\u9fff]")
        for entry, text in zip(self.corpus, texts):
            self.assertFalse(cjk.search(text), entry["id"])
            self.assertIn(entry["core_wisdom"], text)
            for role in ROLES:
                self.assertIn(f"For the {role}: ", text)
            self.assertNotIn(entry["communication_rule"], text)

    def test_all_entries_are_embedded_in_one_batch_before_anything_is_upserted(self):
        self.run_main()
        self.assertEqual((len(self.stack.batch_calls), len(self.stack.index.upserts)), (1, 1))

    def test_running_it_twice_overwrites_and_never_duplicates(self):
        self.run_main()
        first = {k: dict(v["metadata"]) for k, v in self.stack.stored().items()}
        self.run_main()
        self.assertEqual(len(self.stack.stored()), len(self.corpus))
        self.assertEqual({k: v["metadata"] for k, v in self.stack.stored().items()}, first)

    def test_a_custom_file_and_namespace_are_honoured(self):
        path = self.write_corpus(self.corpus[:2])
        self.assertEqual(self.run_main("--file", str(path), "--namespace", "strategic_test"), 0, self.text())
        self.assertEqual(sorted(self.stack.stored("strategic_test")), sorted(e["id"] for e in self.corpus[:2]))
        self.assertEqual(self.stack.stored(), {})

    def test_a_namespace_that_belongs_to_something_else_is_refused(self):
        for name in ("executive_memory", "knowledge_base", "tech_literature", "platform_architecture", "__default__", "", "has space", "x" * 80):
            with self.subTest(name=name):
                self.out.clear()
                code = self.run_main("--namespace", name) if name else 0
                if name:
                    self.assertEqual(code, 2, self.text())
        self.assertEqual(self.stack.index.upserts, [])

    def test_progress_is_logged_per_principle(self):
        self.run_main()
        text = self.text()
        for entry in self.corpus:
            self.assertIn(f"+ {entry['id']}", text)
        self.assertIn("embedding 16 principle(s)", text)
        self.assertIn("done: 16 principle(s) stored", text)


class IngestDryRunTests(IngestCase):
    def test_dry_run_makes_no_embedding_call_no_pinecone_call_and_writes_nothing(self):
        code = self.run_main("--dry-run")
        self.assertEqual(code, 0, self.text())
        self.assertEqual((self.stack.batch_calls, self.stack.one_calls), ([], []))
        self.assertEqual((self.stack.index.upserts, self.stack.index.vectors, self.stack.pinecone_connects), ([], {}, 0))

    def test_dry_run_does_not_even_need_the_keys(self):
        with mock.patch.object(embeddings, "is_configured", return_value=False), mock.patch.object(vector_db, "is_configured", return_value=False):
            self.assertEqual(self.run_main("--dry-run"), 0, self.text())

    def test_dry_run_calls_upsert_chunks_never(self):
        with mock.patch.object(vector_db, "upsert_chunks") as upsert, mock.patch.object(embeddings, "generate_embeddings_batch") as embed:
            self.run_main("--dry-run")
        upsert.assert_not_called()
        embed.assert_not_called()

    def test_dry_run_previews_every_principle_and_says_it_is_a_dry_run(self):
        self.run_main("--dry-run")
        text = self.text()
        self.assertIn("DRY RUN", text)
        self.assertIn("16 principle(s) would be upserted", text)
        for entry in self.corpus:
            self.assertIn(f"would upsert {entry['id']}", text)
        self.assertNotIn("stored in", text)

    def test_dry_run_still_validates_the_file(self):
        path = self.write_corpus([{"id": "bad_entry_one"}])
        self.assertEqual(self.run_main("--dry-run", "--file", str(path)), 2)
        self.assertIn("'principle' must be a non-empty string", self.text())


class IngestFileErrorTests(IngestCase):
    def test_a_missing_file_is_reported_and_nothing_is_written(self):
        self.assertEqual(self.run_main("--file", str(BACKEND_DIR / "data" / "no_such_file.json")), 2)
        self.assertIn("does not exist", self.text())
        self.assertEqual((self.stack.batch_calls, self.stack.index.upserts), ([], []))

    def test_invalid_json_is_reported_with_where_and_nothing_is_written(self):
        for content in (b"{not json", b"[{\"id\": ", b"", b"\xff\xfe\x00bad"):
            with self.subTest(content=content[:10]):
                self.out.clear()
                path = self.write_corpus(content)
                self.assertEqual(self.run_main("--file", str(path)), 2)
                self.assertRegex(self.text(), r"not valid JSON|cannot be read|non-empty JSON list")
        self.assertEqual((self.stack.batch_calls, self.stack.index.upserts), ([], []))

    def test_the_wrong_shape_is_refused(self):
        for content in ({"id": "x"}, [], "text", 5, [5], [[]], None):
            with self.subTest(content=str(content)[:20]):
                path = self.write_corpus(content)
                self.assertEqual(self.run_main("--file", str(path)), 2)
        self.assertEqual(self.stack.index.upserts, [])

    def test_an_entry_with_a_missing_or_empty_field_names_the_entry_and_the_field(self):
        base = self.corpus[0]
        for field in ("id", "principle", "source", "core_wisdom", "communication_rule", "business_mapping", "domain"):
            for bad in ("drop", "", "   ", None, 5):
                entry = {k: v for k, v in base.items() if not (field == k and bad == "drop")}
                if bad != "drop":
                    entry[field] = bad
                with self.subTest(field=field, bad=repr(bad)):
                    self.out.clear()
                    path = self.write_corpus([entry])
                    self.assertEqual(self.run_main("--file", str(path)), 2, self.text())
                    self.assertIn(f"'{field}'", self.text())
        self.assertEqual(self.stack.index.upserts, [])

    def test_a_business_mapping_with_an_unknown_role_or_empty_text_is_refused(self):
        for mapping in ({"CSO": "text of some length here"}, {"CTO": ""}, {"CTO": 5}, {}, []):
            entry = {**self.corpus[0], "business_mapping": mapping}
            self.out.clear()
            self.assertEqual(self.run_main("--file", str(self.write_corpus([entry]))), 2, str(mapping))
        self.assertEqual(self.stack.index.upserts, [])

    def test_one_bad_entry_means_no_entry_is_ingested(self):
        entries = [*self.corpus[:3], {**self.corpus[3], "core_wisdom": ""}]
        self.assertEqual(self.run_main("--file", str(self.write_corpus(entries))), 2)
        self.assertIn("entry 4", self.text())
        self.assertEqual((self.stack.batch_calls, self.stack.index.upserts, self.stack.index.vectors), ([], [], {}))

    def test_a_duplicate_id_is_refused(self):
        self.assertEqual(self.run_main("--file", str(self.write_corpus([self.corpus[0], self.corpus[0]]))), 2)
        self.assertIn("used twice", self.text())

    def test_an_unusable_id_is_refused(self):
        for bad in ("Has Space", "UPPER", "../escape", "a", "x" * 100):
            self.out.clear()
            self.assertEqual(self.run_main("--file", str(self.write_corpus([{**self.corpus[0], "id": bad}]))), 2, bad)


class IngestFailureTests(IngestCase):
    def test_missing_settings_are_reported_before_anything_is_spent(self):
        with mock.patch.object(embeddings, "is_configured", return_value=False), mock.patch.object(vector_db, "is_configured", return_value=False):
            self.assertEqual(self.run_main(), 2)
        self.assertIn("OPENAI_API_KEY", self.text())
        self.assertIn("PINECONE_API_KEY", self.text())
        self.assertEqual((self.stack.batch_calls, self.stack.index.upserts), ([], []))

    def test_an_embedding_failure_is_reported_and_nothing_is_upserted(self):
        self.stack.embed_error = embeddings.EmbeddingError("OpenAI embeddings request failed: RateLimitError")
        self.assertEqual(self.run_main(), 1)
        self.assertIn("FAILED", self.text())
        self.assertIn("RateLimitError", self.text())
        self.assertEqual((self.stack.index.upserts, self.stack.index.vectors), ([], {}))

    def test_a_pinecone_failure_is_reported_with_a_non_zero_exit_and_no_traceback(self):
        self.stack.index.fail_upsert = RuntimeError("SECRET pinecone detail")
        self.assertEqual(self.run_main(), 1)
        self.assertIn("FAILED", self.text())
        self.assertIn("VectorDBError", self.text())
        self.assertIn("run it again", self.text())
        self.assertNotIn("SECRET", self.text())  # vector_db reports only the exception type
        self.assertNotIn("Traceback", self.text())

    def test_an_unreachable_pinecone_index_is_reported(self):
        with mock.patch.object(vector_db, "init_pinecone", side_effect=vector_db.VectorDBError("Could not connect to Pinecone index 'x': ConnectionError")):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("ConnectionError", self.text())

    def test_an_unexpected_error_is_caught_not_raised(self):
        with mock.patch.object(script, "build_chunks", side_effect=RuntimeError("SECRET boom")):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("unexpectedly", self.text())
        self.assertNotIn("SECRET", self.text())

    def test_the_namespace_that_belongs_to_something_else_is_refused(self):
        for name in ("executive_memory", "knowledge_base", "tech_literature", "platform_architecture", "__default__", "has space", "x" * 80):
            with self.subTest(name=name):
                self.out.clear()
                self.assertEqual(self.run_main("--namespace", name), 2, self.text())
        self.assertEqual(self.stack.index.upserts, [])

    def test_the_script_runs_as_a_real_process_and_the_dry_run_exits_zero(self):
        import subprocess

        env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "PINECONE_API_KEY", "PINECONE_INDEX")}
        done = subprocess.run([sys.executable, str(BACKEND_DIR / "scripts" / "ingest_strategic_principles.py"), "--dry-run"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=60, env={**env, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("16 principle(s) would be upserted", done.stdout)


class QueryCase(unittest.TestCase):
    """The REAL ingestion fills the fake index, then the REAL query reads it back: what is stored is what is searched."""

    def setUp(self):
        self.stack = Stack(self)
        self.corpus = load_corpus()
        self.by_id = {e["id"]: e for e in self.corpus}
        self.assertEqual(script.main([], lambda _: None), 0)

    def ask(self, context, role, top_k=sf.DEFAULT_TOP_K):
        return asyncio.run(sf.get_strategic_framework(context, role, top_k))

    def warnings(self, context, role, top_k=sf.DEFAULT_TOP_K):
        with self.assertLogs(sf.logger, level="WARNING") as logged:
            result = self.ask(context, role, top_k)
        return result, "\n".join(logged.output)


class QueryResultTests(QueryCase):
    def test_a_valid_role_and_context_return_the_most_relevant_principles(self):
        result = self.ask("how to spend less and keep costs low, avoiding waste and extra spending", "COO")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["id"], "mohist_jie_yong_frugality")
        self.assertGreaterEqual(result[0]["score"], result[1]["score"])

    def test_different_contexts_return_different_principles(self):
        cost = {r["id"] for r in self.ask("reduce operational cost and waste, spend only what is needed", "CTO", 3)}
        prep = {r["id"] for r in self.ask("prepare backups and contingency plans before a crisis or failure", "CTO", 3)}
        self.assertIn("mohist_jie_yong_frugality", cost)
        self.assertIn("mohist_bei_preparedness", prep)
        self.assertNotEqual(cost, prep)

    def test_each_result_has_the_documented_structure(self):
        for item in self.ask("preventing system failures with preparedness", "CTO", 3):
            self.assertEqual(sorted(item), sorted(["id", "principle", "source", "core_wisdom", "business_mapping", "communication_rule", "domain", "score"]))
            entry = self.by_id[item["id"]]
            self.assertEqual((item["principle"], item["source"], item["core_wisdom"], item["communication_rule"], item["domain"]),
                             (entry["principle"], entry["source"], entry["core_wisdom"], entry["communication_rule"], entry["domain"]))
            self.assertIsInstance(item["score"], float)

    def test_the_result_holds_core_wisdom_the_roles_mapping_and_the_communication_rule(self):
        for role in ROLES:
            for item in self.ask("preparing for emergencies and keeping backups", role):
                with self.subTest(role=role, id=item["id"]):
                    self.assertTrue(item["core_wisdom"])
                    self.assertTrue(item["communication_rule"])
                    self.assertEqual(list(item["business_mapping"]), [role])  # only the asker's own mapping
                    self.assertEqual(item["business_mapping"][role], self.by_id[item["id"]]["business_mapping"][role])

    def test_other_roles_mappings_are_never_included(self):
        item = self.ask("reduce costs", "CAO")[0]
        self.assertEqual(set(item["business_mapping"]), {"CAO"})
        dumped = json.dumps(item, ensure_ascii=False)
        for other in ("CTO", "COO", "CMO"):
            self.assertNotIn(self.by_id[item["id"]]["business_mapping"][other], dumped)

    def test_top_k_limits_the_number_and_the_default_is_two(self):
        self.assertEqual(len(self.ask("spend wisely", "CMO")), 2)
        self.assertEqual(sf.DEFAULT_TOP_K, 2)
        self.assertEqual([len(self.ask("spend wisely", "CMO", k)) for k in (1, 3, 5)], [1, 3, 5])

    def test_top_k_that_is_not_usable_falls_back_and_a_huge_one_is_capped(self):
        for bad in (0, -3, None, "5", 2.5, True):
            self.assertEqual(len(self.ask("spend wisely", "CMO", bad)), 2, repr(bad))
        self.assertEqual(len(self.ask("spend wisely", "CMO", 500)), sf.MAX_TOP_K)

    def test_the_role_is_matched_without_regard_to_case_or_spaces(self):
        expected = [r["id"] for r in self.ask("launching a new campaign", "CMO")]
        for form in ("cmo", "Cmo", "  CMO  "):
            self.assertEqual([r["id"] for r in self.ask("launching a new campaign", form)], expected, form)
        self.assertEqual(list(self.ask("allocate resources across the plan", "cos")[0]["business_mapping"]), ["CoS"])

    def test_all_five_roles_get_results_for_the_example_contexts(self):
        for role in ROLES:
            for context in ("reducing operational costs", "launching a new campaign", "preventing system failures"):
                with self.subTest(role=role, context=context):
                    self.assertTrue(self.ask(context, role), "a corpus that maps every role must answer every role")

    def test_the_query_asks_pinecone_for_the_strategic_namespace_and_filters_by_role(self):
        self.ask("reduce costs", "COO")
        (query,) = self.stack.index.queries
        self.assertEqual(query["namespace"], "strategic_principles")
        self.assertEqual(query["filter"], {"roles": {"$in": ["COO"]}})
        self.assertTrue(query["include_metadata"])

    def test_the_context_is_embedded_once_with_the_existing_client_and_clipped(self):
        self.stack.one_calls.clear()
        self.ask("x " * 5000, "CTO")
        self.assertEqual(len(self.stack.one_calls), 1)
        self.assertLessEqual(len(self.stack.one_calls[0]), sf.MAX_CONTEXT_CHARS)

    def test_a_match_that_has_no_text_for_the_role_is_dropped_even_if_the_filter_let_it_through(self):
        meta = self.stack.stored()["mohist_jie_yong_frugality"]["metadata"]
        meta["business_mapping"] = json.dumps({k: v for k, v in json.loads(meta["business_mapping"]).items() if k != "CAO"})
        self.stack.index.fixed_scores = {"mohist_jie_yong_frugality": 0.99}
        ids = [r["id"] for r in self.ask("reduce costs and waste", "CAO", 5)]
        self.assertNotIn("mohist_jie_yong_frugality", ids)

    def test_a_principle_with_no_core_wisdom_or_no_communication_rule_is_never_half_returned(self):
        for field in ("core_wisdom", "communication_rule"):
            self.stack.stored()["mohist_jie_yong_frugality"]["metadata"][field] = ""
            self.stack.index.fixed_scores = {"mohist_jie_yong_frugality": 0.99}
            ids = [r["id"] for r in self.ask("reduce costs", "CTO", 5)]
            self.assertNotIn("mohist_jie_yong_frugality", ids, field)

    def test_a_business_mapping_that_is_a_real_dict_or_broken_json_is_handled(self):
        meta = self.stack.stored()["mohist_jie_yong_frugality"]["metadata"]
        self.stack.index.fixed_scores = {"mohist_jie_yong_frugality": 0.99}
        meta["business_mapping"] = json.loads(meta["business_mapping"])  # an object, not text
        self.assertEqual(self.ask("reduce costs", "CTO", 1)[0]["id"], "mohist_jie_yong_frugality")
        meta["business_mapping"] = "{broken"
        self.assertNotEqual(self.ask("reduce costs", "CTO", 1)[0]["id"], "mohist_jie_yong_frugality")


class QueryFailureTests(QueryCase):
    def test_an_invalid_agent_role_returns_an_empty_list_with_a_warning_and_no_model_call(self):
        for role in ("CSO", "dr_aqua", "ceo", "janitor", "", "   ", None, 5, ["cto"], "CTO COO"):
            with self.subTest(role=repr(role)):
                self.stack.one_calls.clear()
                self.stack.index.queries.clear()
                result, log = self.warnings("reduce costs", role)
                self.assertEqual(result, [])
                self.assertIn("not a role the corpus maps", log)
                self.assertEqual((self.stack.one_calls, self.stack.index.queries), ([], []))

    def test_a_blank_or_non_text_context_returns_an_empty_list_with_a_warning(self):
        for context in ("", "   \n ", None, 5, ["costs"]):
            with self.subTest(context=repr(context)):
                result, log = self.warnings(context, "CTO")
                self.assertEqual(result, [])
                self.assertIn("context is empty", log)
        self.assertEqual(self.stack.one_calls, [])

    def test_a_pinecone_error_returns_an_empty_list_with_a_warning_that_holds_only_the_error_type(self):
        self.stack.index.fail_query = RuntimeError("SECRET pinecone detail")
        result, log = self.warnings(SECRET_CONTEXT, "CTO")
        self.assertEqual(result, [])
        self.assertIn("VectorDBError", log)
        self.assertIn("lookup failed", log)
        for secret in ("SECRET", "hunter2", "password"):
            self.assertNotIn(secret, log)

    def test_pinecone_being_unreachable_returns_an_empty_list_with_a_warning(self):
        with mock.patch.object(vector_db, "init_pinecone", side_effect=vector_db.VectorDBError("Could not connect: ConnectionError")):
            result, log = self.warnings("reduce costs", "COO")
        self.assertEqual(result, [])
        self.assertIn("lookup failed", log)

    def test_an_embedding_error_returns_an_empty_list_with_a_warning_and_never_the_context(self):
        self.stack.embed_error = embeddings.EmbeddingError("OpenAI embeddings request failed: RateLimitError")
        result, log = self.warnings(SECRET_CONTEXT, "CAO")
        self.assertEqual(result, [])
        self.assertIn("EmbeddingError", log)
        self.assertNotIn("hunter2", log)
        self.assertEqual(self.stack.index.queries, [])

    def test_a_slow_service_times_out_to_an_empty_list(self):
        self.stack.embed_delay = 0.5
        with mock.patch.object(sf, "TIMEOUT_SECONDS", 0.05):
            result, log = self.warnings("reduce costs", "CTO")
        self.assertEqual(result, [])
        self.assertIn("TimeoutError", log)

    def test_an_unconfigured_stack_returns_an_empty_list_with_a_warning_and_calls_nothing(self):
        for patch in (mock.patch.object(embeddings, "is_configured", return_value=False), mock.patch.object(vector_db, "is_configured", return_value=False)):
            with patch:
                self.stack.one_calls.clear()
                result, log = self.warnings("reduce costs", "CTO")
            self.assertEqual(result, [])
            self.assertIn("not configured", log)
            self.assertEqual(self.stack.one_calls, [])

    def test_no_match_returns_an_empty_list_with_a_warning(self):
        self.stack.index.vectors.clear()  # an empty namespace: the corpus was never ingested
        result, log = self.warnings("reduce costs", "CTO")
        self.assertEqual(result, [])
        self.assertIn("no principle matched", log)

    def test_a_weak_match_is_cut_by_the_minimum_score(self):
        with mock.patch.dict(os.environ, {"STRATEGIC_MIN_SCORE": "0.99"}):
            result, log = self.warnings("completely unrelated astronomy gibberish zzz", "CTO")
        self.assertEqual(result, [])
        self.assertIn("no principle matched", log)

    def test_the_minimum_score_setting_has_a_default_and_ignores_nonsense(self):
        self.assertEqual(sf.DEFAULT_MIN_SCORE, 0.2)
        for value in ("", "abc", "-1", "2", "nan", "inf"):
            with mock.patch.dict(os.environ, {"STRATEGIC_MIN_SCORE": value}):
                self.assertEqual(sf._min_score(), sf.DEFAULT_MIN_SCORE, value)
        with mock.patch.dict(os.environ, {"STRATEGIC_MIN_SCORE": "0.4"}):
            self.assertEqual(sf._min_score(), 0.4)

    def test_the_function_never_raises_even_when_a_match_has_an_unexpected_shape(self):
        with mock.patch.object(sf, "_shape", side_effect=RuntimeError("SECRET boom")):
            result, log = self.warnings(SECRET_CONTEXT, "CTO")
        self.assertEqual(result, [])
        self.assertIn("RuntimeError", log)
        self.assertNotIn("SECRET", log)
        self.assertNotIn("hunter2", log)

    def test_a_match_with_a_bad_score_or_no_metadata_is_skipped_not_raised(self):
        odd = [{"id": "a", "score": "not a number", "metadata": {}}, {"id": "b", "score": 0.9, "metadata": None}, {"id": "c", "score": None, "metadata": {}}]
        with mock.patch.object(sf.vector_db, "query_vectors", mock.AsyncMock(return_value=odd)):
            result, log = self.warnings("reduce costs", "CTO")
        self.assertEqual(result, [])
        self.assertIn("strategic_framework", log)


class WiringTests(unittest.TestCase):
    def test_the_query_is_async_and_takes_context_role_and_top_k_with_a_default_of_two(self):
        import inspect

        self.assertTrue(inspect.iscoroutinefunction(sf.get_strategic_framework))
        params = inspect.signature(sf.get_strategic_framework).parameters
        self.assertEqual(list(params), ["context", "agent_role", "top_k"])
        self.assertEqual(params["top_k"].default, 2)

    def test_the_namespace_is_its_own(self):
        self.assertEqual(sf.NAMESPACE, "strategic_principles")
        self.assertEqual(script.NAMESPACE, sf.NAMESPACE)
        self.assertNotIn(sf.NAMESPACE, {vector_db.DEFAULT_MEMORY_NAMESPACE, "knowledge_base", "tech_literature", "platform_architecture"})

    def test_the_roles_the_query_accepts_are_exactly_the_roles_the_corpus_maps(self):
        self.assertEqual(set(sf.CANONICAL_ROLES), set(ROLES))
        for entry in load_corpus():
            self.assertEqual(set(entry["business_mapping"]), set(sf.CANONICAL_ROLES))

    def test_the_query_module_makes_no_model_call_of_its_own_and_writes_nothing(self):
        code = (BACKEND_DIR / "app" / "governance" / "strategic_framework.py").read_text(encoding="utf-8").split('"""', 2)[2]
        for banned in ("anthropic", "openai", "upsert", "delete(", "open(", "write_", "subprocess", "requests"):
            self.assertNotIn(banned, code, banned)

    IMPORTS = re.compile(r"(?m)^\s*(?:from\s+app\.governance\s+import\s+[^\n#]*\bstrategic_framework\b|from\s+app\.governance\.strategic_framework\s+import|import\s+app\.governance\.strategic_framework)")

    def test_only_the_strategic_layer_imports_the_query_no_agent_does_directly(self):
        # an IMPORT of the module, not the bare word: a docstring may name the function (tone_polisher.py does) without calling it
        importers = sorted(p.name for p in (BACKEND_DIR / "app").rglob("*.py") if p.name != "strategic_framework.py" and self.IMPORTS.search(p.read_text(encoding="utf-8", errors="ignore")))
        self.assertEqual(importers, ["strategic_layer.py"])  # wired in the agent-integration step, and only through the one layer module

    def test_that_check_would_catch_a_real_import(self):
        for line in ("from app.governance import strategic_framework", "from app.governance import db, strategic_framework as sf", "from app.governance.strategic_framework import get_strategic_framework", "import app.governance.strategic_framework"):
            self.assertIsNotNone(self.IMPORTS.search(line), line)
        self.assertIsNone(self.IMPORTS.search("# see get_strategic_framework() in strategic_framework.py"))


if __name__ == "__main__":
    unittest.main()