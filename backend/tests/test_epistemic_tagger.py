"""
The EPISTEMIC TAGGER (Phase 3) and the epistemic metadata web_ingest now accepts and applies.

    cd backend; python -m unittest tests.test_epistemic_tagger

No network, OpenAI or Pinecone (embeddings and the vector store are fakes) and no real database (the claim step is a fake). It proves how a URL becomes (sourceType,
reliability), that a domain can only LOWER a score, that web_ingest validates and stores the tags in every chunk and in the claim, that an ingest with no tags is what it
was before, and that a database without the new columns falls back. It does NOT prove the scores are RIGHT: they are provisional priors about publishers, never a verdict.
"""

import asyncio
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import memory_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402
from app.orchestration import epistemic_tagger as tagger  # noqa: E402
from app.rag import embeddings, vector_db, web_ingest  # noqa: E402

PAGE = "Aquaculture water quality: nitrite and ammonia must be monitored daily in recirculating systems. " * 6


def run(coro):
    return asyncio.run(coro)


class ClassificationTests(unittest.TestCase):
    def kind(self, url, domain=None):
        tag = tagger.tag_url(url, domain)
        return (tag.source_type, tag.reliability, tag.basis) if tag else None

    def test_a_curated_source_gets_its_own_type_and_reliability(self):
        self.assertEqual(self.kind("https://www.woah.org/en/what-we-do/standards/codes-and-manuals/x"), ("document", 0.95, "curated"))
        self.assertEqual(self.kind("https://pubmed.ncbi.nlm.nih.gov/123/"), ("peer_reviewed", 0.90, "curated"))
        self.assertEqual(self.kind("https://worldfishcenter.org/publications/x"), ("document", 0.85, "curated"))
        self.assertEqual(self.kind("https://orbit.dtu.dk/en/publications/x"), ("peer_reviewed", 0.85, "curated"))

    def test_a_known_publisher_that_is_not_curated_is_peer_reviewed(self):
        for url in ("https://www.mdpi.com/2410-3888/1/1", "https://www.sciencedirect.com/science/article/x", "https://link.springer.com/article/x",
                    "https://onlinelibrary.wiley.com/doi/x", "https://journals.plos.org/plosone/article?id=1"):
            self.assertEqual(self.kind(url), ("peer_reviewed", 0.85, "publisher"), url)

    def test_government_and_intergovernmental_bodies_are_documents(self):
        self.assertEqual(self.kind("https://www.fao.org/something/else"), ("document", 0.85, "body"))
        self.assertEqual(self.kind("https://www.who.int/x"), ("document", 0.85, "body"))
        self.assertEqual(self.kind("https://www.example.gov/x"), ("document", 0.80, "body"))
        self.assertEqual(self.kind("https://agency.gov.au/x"), ("document", 0.80, "body"))

    def test_universities_are_documents_below_the_bodies(self):
        for url in ("https://www.ku.dk/x", "https://x.stir.ac.uk/y", "https://www.somewhere.edu/z", "https://dept.uni.edu.au/z"):
            self.assertEqual(self.kind(url), ("document", 0.70, "academic"), url)

    def test_a_preprint_is_a_document_with_a_low_score(self):
        self.assertEqual(self.kind("https://arxiv.org/abs/1"), ("document", 0.45, "preprint"))
        self.assertEqual(self.kind("https://www.biorxiv.org/content/x"), ("document", 0.45, "preprint"))

    def test_trade_magazines_are_industry_reports(self):
        self.assertEqual(self.kind("https://www.seafoodsource.com/news/x"), ("industry_report", 0.60, "trade"))  # a trade magazine that is not curated
        self.assertEqual(self.kind("https://www.thefishsite.com/articles/x"), ("industry_report", 0.60, "curated"))  # curated for the strategic domains: same type and score
        self.assertEqual(self.kind("https://www.globalseafood.org/advocate/x"), ("industry_report", 0.60, "curated"))

    def test_blogs_social_platforms_and_wikis_score_low(self):
        self.assertEqual(self.kind("https://medium.com/@x/post"), ("blog", 0.30, "social"))
        self.assertEqual(self.kind("https://someone.blogspot.com/2026/01/x"), ("blog", 0.30, "social"))
        self.assertEqual(self.kind("https://en.wikipedia.org/wiki/Tilapia"), ("external_api", 0.45, "wiki"))

    def test_a_blog_path_or_host_beats_a_trusted_site(self):
        for url in ("https://www.fao.org/blog/some-post", "https://www.globalseafood.org/blogs/x", "https://blog.noaa.gov/x", "https://pubmed.ncbi.nlm.nih.gov/blog/x"):
            self.assertEqual(self.kind(url), ("blog", 0.40, "blog"), url)

    def test_the_word_blog_inside_another_word_is_not_a_blog(self):
        self.assertEqual(self.kind("https://www.fao.org/fishery/en/aquaculture/blogger-guide")[2], "curated")

    def test_an_unknown_site_is_a_low_document_never_trusted_more_than_the_floor(self):
        self.assertEqual(self.kind("https://random-site.example.net/p"), ("document", 0.40, "default"))

    def test_an_unusable_url_is_not_tagged_at_all(self):
        for bad in (None, "", "junk", "ftp://x.com/a", "https://", 5, [], "https://[bad"):
            self.assertIsNone(tagger.tag_url(bad, "fish_health"), repr(bad))
            self.assertIsNone(tagger.for_ingest(bad, "fish_health"), repr(bad))

    def test_www_case_and_a_trailing_slash_change_nothing(self):
        a, b = tagger.tag_url("https://www.MDPI.com/x/"), tagger.tag_url("https://mdpi.com/x")
        self.assertEqual((a.source_type, a.reliability), (b.source_type, b.reliability))

    def test_a_lookalike_host_is_not_the_real_publisher(self):
        self.assertEqual(self.kind("https://mdpi.com.evil.example/x")[2], "default")
        self.assertEqual(self.kind("https://notmdpi.com/x")[2], "default")

    def test_every_source_type_it_can_produce_is_in_the_executive_memory_vocabulary(self):
        urls = [s.url for _, s in reg.all_sources()] + ["https://medium.com/x", "https://en.wikipedia.org/x", "https://arxiv.org/x", "https://x.example.net/"]
        for url in urls:
            self.assertIn(tagger.tag_url(url).source_type, memory_tools.SOURCE_TYPES, url)


class DomainTests(unittest.TestCase):
    TRADE = "https://www.globalseafood.org/advocate/x"

    def test_a_domain_cap_lowers_a_score_and_only_in_that_domain(self):
        self.assertEqual(tagger.tag_url(self.TRADE, "aquaculture_general").reliability, 0.60)
        self.assertEqual(tagger.tag_url(self.TRADE, "fish_health").reliability, 0.50)

    def test_a_cap_never_raises_a_score(self):
        self.assertEqual(tagger.tag_url("https://medium.com/x", "fish_health").reliability, 0.30)  # blog 0.30 under a cap of 0.30
        config = reg.DomainConfig("k", "K", "CAO", 10, ("q",), (reg.PUBMED,), {"peer_reviewed": 0.99})
        self.assertEqual(tagger._cap(config, "peer_reviewed", 0.90), 0.90)  # a cap above the score changes nothing
        self.assertEqual(tagger._cap(config, "peer_reviewed", 1.0), 0.99)
        self.assertEqual(tagger._cap(None, "peer_reviewed", 0.90), 0.90)

    def test_the_tag_carries_the_requested_domain(self):
        self.assertEqual(tagger.tag_url(self.TRADE, "aquaculture_technology").domain, "aquaculture_technology")

    def test_with_no_domain_a_curated_source_brings_its_own_and_an_unknown_host_has_none(self):
        self.assertEqual(tagger.tag_url("https://www.woah.org/en/what-we-do/standards/codes-and-manuals/").domain, "fish_health")
        self.assertEqual(tagger.tag_url("https://random-site.example.net/p").domain, "")
        self.assertEqual(tagger.tag_url("https://random-site.example.net/p", "no_such_domain").domain, "")

    def test_for_ingest_is_exactly_the_four_keys_web_ingest_validates(self):
        meta = tagger.for_ingest(self.TRADE, "fish_health")
        self.assertEqual(set(meta), {"domain", "source_type", "reliability", "source_name"})
        self.assertEqual(web_ingest.clean_epistemic(meta), meta)

    def test_is_trusted_enough(self):
        self.assertTrue(tagger.is_trusted_enough(tagger.tag_url("https://pubmed.ncbi.nlm.nih.gov/1/"), 0.5))
        self.assertFalse(tagger.is_trusted_enough(tagger.tag_url("https://medium.com/x"), 0.45))
        self.assertFalse(tagger.is_trusted_enough(None, 0.0))


class CleanEpistemicTests(unittest.TestCase):
    GOOD = {"domain": "fish_health", "source_type": "peer_reviewed", "reliability": 0.9, "source_name": "PubMed"}

    def test_good_tags_pass_unchanged(self):
        self.assertEqual(web_ingest.clean_epistemic(self.GOOD), self.GOOD)

    def test_nothing_or_a_non_dict_is_no_tags(self):
        for bad in (None, {}, [], "x", 5):
            self.assertIsNone(web_ingest.clean_epistemic(bad), repr(bad))

    def test_a_bad_value_is_dropped_never_guessed_and_the_good_ones_survive(self):
        out = web_ingest.clean_epistemic({**self.GOOD, "domain": "Fish Health!", "reliability": 1.5, "source_type": "x" * 50})
        self.assertEqual(out, {"source_name": "PubMed"})
        for bad in (True, "0.9", None, -0.1, float("nan")):
            self.assertNotIn("reliability", web_ingest.clean_epistemic({**self.GOOD, "reliability": bad}), repr(bad))

    def test_an_unknown_key_is_never_stored(self):
        out = web_ingest.clean_epistemic({**self.GOOD, "text": "injected", "chunk_id": "x", "document_type": "trial_data"})
        self.assertEqual(set(out), set(self.GOOD))

    def test_the_source_name_is_cleaned_and_cut(self):
        out = web_ingest.clean_epistemic({"source_name": "Pub\x00Med\n  Central " + "x" * 500})
        self.assertNotIn("\x00", out["source_name"])
        self.assertLessEqual(len(out["source_name"]), web_ingest.MAX_TITLE_CHARS)


class FakeStore:
    """Stands in for OpenAI embeddings and Pinecone: records what was stored."""

    def __init__(self):
        self.upserted = []

    async def embed(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]

    async def upsert(self, chunks):
        self.upserted.extend(chunks)
        return len(chunks)


class FakeClaims:
    """
    Stands in for the database steps of an ingest and records the SQL it was given. A urlKey it has seen before is a conflict (no row returned), like the unique index.
    ``missing_columns`` makes any insert that names the new columns fail with SQLSTATE 42703, like a database without the migration.
    """

    def __init__(self, missing_columns=False, broken=False):
        self.missing_columns, self.broken = missing_columns, broken
        self.statements: list[tuple[str, tuple]] = []
        self.seen: set = set()

    @contextmanager
    def transaction(self, *args, **kwargs):
        claims = self

        class Cursor:
            description = [("id",)]
            rows: list = []

            def execute(self, sql, params=()):
                claims.statements.append((sql, tuple(params)))
                if claims.broken:
                    raise Exception({"C": "08006", "M": "connection failure"})
                if claims.missing_columns and '"domain"' in sql:
                    raise Exception({"C": "42703", "M": 'column "domain" of relation "IngestedSource" does not exist'})
                if sql.startswith("INSERT"):
                    self.rows = [(1,)] if params[0] not in claims.seen else []
                    claims.seen.add(params[0])
                else:
                    self.rows = []

            def fetchall(self):
                return self.rows

        yield type("Conn", (), {"cursor": staticmethod(lambda: Cursor())})()


@contextmanager
def world(claims, store):
    """Fake keys, a fake database and a fake embedder/vector store, all removed on exit."""
    patchers = [mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k", "PINECONE_API_KEY": "k", "PINECONE_INDEX": "i", "GOVERNANCE_DATABASE_URL": "postgresql://x/y"}),
                mock.patch.object(db, "transaction", claims.transaction),
                mock.patch.object(embeddings, "generate_embeddings_batch", store.embed),
                mock.patch.object(vector_db, "upsert_chunks", store.upsert)]
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()


class IngestAppliesTagsTests(unittest.TestCase):
    URL = "https://www.woah.org/en/what-we-do/standards/codes-and-manuals/page"
    TAGS = {"domain": "fish_health", "source_type": "document", "reliability": 0.95, "source_name": "WOAH"}

    def ingest(self, claims, epistemic, url=None):
        store = FakeStore()
        with world(claims, store):
            outcome = run(web_ingest.ingest_to_rag("A page", PAGE, url or self.URL, fetch_request_id=7, epistemic=epistemic))
        return outcome, store

    def test_every_chunk_carries_the_tags_and_is_still_labelled_public_literature(self):
        outcome, store = self.ingest(FakeClaims(), self.TAGS)
        self.assertEqual(outcome.status, "ingested")
        self.assertTrue(store.upserted)
        for chunk in store.upserted:
            self.assertEqual((chunk["domain"], chunk["source_type"], chunk["reliability"], chunk["source_name"]), ("fish_health", "document", 0.95, "WOAH"))
            self.assertEqual((chunk["document_type"], chunk["source_api"]), ("auto_sourced_literature", "web_search"))

    def test_the_claim_stores_domain_source_type_and_reliability_on_the_row(self):
        claims = FakeClaims()
        self.ingest(claims, self.TAGS)
        sql, params = claims.statements[0]
        self.assertIn('"domain","sourceType","reliability"', sql)
        self.assertEqual(params[-3:], ("fish_health", "document", 0.95))
        self.assertIn('ON CONFLICT ("urlKey") DO NOTHING', sql)  # still the atomic claim on the unique urlKey

    def test_without_tags_the_ingest_is_exactly_what_it_was(self):
        claims = FakeClaims()
        outcome, store = self.ingest(claims, None)
        self.assertEqual(outcome.status, "ingested")
        self.assertNotIn('"domain"', claims.statements[0][0])
        for chunk in store.upserted:
            for key in ("domain", "source_type", "reliability", "source_name"):
                self.assertNotIn(key, chunk)

    def test_the_same_url_twice_is_one_document_and_the_second_is_a_duplicate(self):
        claims = FakeClaims()
        first, _ = self.ingest(claims, self.TAGS)
        second, store2 = self.ingest(claims, self.TAGS, self.URL + "?utm_source=x#frag")  # another spelling of the same page
        self.assertEqual((first.status, second.status), ("ingested", "duplicate"))
        self.assertEqual(store2.upserted, [])  # nothing was embedded or stored the second time
        self.assertEqual(first.url_key, second.url_key)

    def test_a_database_without_the_new_columns_falls_back_to_the_original_insert(self):
        claims = FakeClaims(missing_columns=True)
        outcome, store = self.ingest(claims, self.TAGS)
        self.assertEqual(outcome.status, "ingested")
        self.assertIn('"domain"', claims.statements[0][0])  # tried the tagged insert first
        self.assertNotIn('"domain"', claims.statements[1][0])  # then the original one
        self.assertTrue(store.upserted and all(c["domain"] == "fish_health" for c in store.upserted))  # the vector metadata still carries the tags

    def test_any_other_database_error_is_not_mistaken_for_a_missing_column(self):
        claims = FakeClaims(broken=True)
        outcome, store = self.ingest(claims, self.TAGS)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(store.upserted, [])  # nothing was embedded: the claim never succeeded
        self.assertEqual(len(claims.statements), 1)  # and there was no retry with the plain insert


if __name__ == "__main__":
    unittest.main()

