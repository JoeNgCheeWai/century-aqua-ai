"""
FETCHER SPRINT 2: the manual fetchers carry REGISTERED domain keys, and the new targets are well formed.

    cd backend; python -m unittest tests.test_fetcher_sprint2_targets

No network, no database, no model. PROVEN: every manual PubMed fetcher's ``domain`` is a key of domain_registry (so what it ingests is attributed to a domain the rest of the system counts) and
no two of them share one; the new scholar_academic fetcher is one more DomainSpec on the unchanged pipeline; the registry's added search topics are unique, keep the original topic first
(pick_topics orders by the registry's order, so the old topics are still asked first) and fit the queue's length limit; the tech-literature arXiv targets cover exactly the six
tech-literature domains. NOT PROVEN: that a query returns useful papers (only a live run shows that), or that any row reaches the production database.
"""

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
for _path in (BACKEND_DIR, BACKEND_DIR / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import fetch_microbiology as micro  # noqa: E402
import fetch_operations_hydrology as ops  # noqa: E402
import fetch_scholar_academic as scholar  # noqa: E402
import fetch_sustainability_climate as sustain  # noqa: E402
import ingest_tech_literature as tech  # noqa: E402
from app.models.tech_literature import DOMAINS as TECH_DOMAINS  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402

MANUAL = (micro.MICROBIOLOGY, ops.OPERATIONS_HYDROLOGY, sustain.SUSTAINABILITY_CLIMATE, scholar.SCHOLAR_ACADEMIC)
OLD_LABELS = ("fish_microbiology", "aquaculture_operations", "sustainability_climate")


class ManualFetchersUseRegisteredDomainsTests(unittest.TestCase):
    def test_every_manual_fetchers_domain_is_a_registered_key(self):
        for spec in MANUAL:
            self.assertIn(spec.domain, reg.REGISTRY, spec.name)

    def test_the_mapping_is_the_documented_one(self):
        self.assertEqual((micro.MICROBIOLOGY.domain, ops.OPERATIONS_HYDROLOGY.domain, sustain.SUSTAINABILITY_CLIMATE.domain, scholar.SCHOLAR_ACADEMIC.domain),
                         ("fish_health", "aquaculture_technology", "climate_change", "scholar_academic"))

    def test_no_private_label_is_left(self):
        for spec in MANUAL:
            self.assertNotIn(spec.domain, OLD_LABELS, spec.name)

    def test_no_two_manual_fetchers_share_a_domain(self):
        domains = [spec.domain for spec in MANUAL]
        self.assertEqual(len(set(domains)), len(domains))

    def test_the_older_three_are_otherwise_unchanged(self):
        self.assertEqual((micro.MICROBIOLOGY.agent_access_list, micro.MICROBIOLOGY.content_type, len(micro.MICROBIOLOGY.keywords)), (("cso",), "scientific_paper", 5))
        self.assertEqual((ops.OPERATIONS_HYDROLOGY.agent_access_list, ops.OPERATIONS_HYDROLOGY.content_type, len(ops.OPERATIONS_HYDROLOGY.keywords)), (("coo",), "technical_paper", 4))
        self.assertEqual((sustain.SUSTAINABILITY_CLIMATE.agent_access_list, sustain.SUSTAINABILITY_CLIMATE.content_type, len(sustain.SUSTAINABILITY_CLIMATE.keywords)), (("cos", "cao"), "policy_paper", 4))

    def test_the_schedulers_still_run_exactly_the_older_three(self):
        import scheduled_10day_fetch as ten
        import sustainable_fetcher as twice

        self.assertEqual(ten.DOMAINS, (micro.MICROBIOLOGY, ops.OPERATIONS_HYDROLOGY, sustain.SUSTAINABILITY_CLIMATE))
        self.assertEqual(twice.DOMAINS, ten.DOMAINS)  # the scholar fetcher is a manual run: adding it to a schedule changes the time split and is the owner's call


class ScholarFetcherTests(unittest.TestCase):
    def test_it_is_a_scientific_paper_fetcher_readable_by_the_science_agents(self):
        spec = scholar.SCHOLAR_ACADEMIC
        self.assertEqual((spec.content_type, spec.agent_access_list), ("scientific_paper", ("cao", "cso", "cos")))

    def test_its_queries_are_unique_and_aimed_at_reviews_and_syntheses(self):
        keywords = scholar.SCHOLAR_ACADEMIC.keywords
        self.assertEqual(len(set(keywords)), len(keywords))
        self.assertGreaterEqual(len(keywords), 8)
        self.assertGreaterEqual(sum(1 for k in keywords if "review[pt]" in k or "meta-analysis[pt]" in k), 6)


class RegistryTopicsTests(unittest.TestCase):
    ORIGINAL_FIRST = {
        "fish_health": "aquatic animal disease surveillance and biosecurity on fish farms",
        "aquaculture_technology": "recirculating aquaculture system design and performance",
    }

    def test_the_original_topic_is_still_first_so_the_order_pick_topics_uses_is_unchanged(self):
        for key, first in self.ORIGINAL_FIRST.items():
            self.assertEqual(reg.REGISTRY[key].queries[0], first, key)

    def test_the_two_thin_domains_gained_topics_and_every_topic_is_unique(self):
        self.assertGreaterEqual(len(reg.REGISTRY["fish_health"].queries), 14)
        self.assertGreaterEqual(len(reg.REGISTRY["aquaculture_technology"].queries), 15)
        for key, config in reg.REGISTRY.items():
            self.assertEqual(len(set(config.queries)), len(config.queries), key)

    def test_a_topic_fits_the_queues_length_limit_with_its_prefix(self):
        from app.governance import fetch_queue
        from app.orchestration import fetch_orchestrator as orch

        for key, config in reg.REGISTRY.items():
            for topic in config.queries:
                self.assertEqual(orch.parse_request(orch.request_query(key, topic)), (key, " ".join(topic.split())), (key, topic))
                self.assertLessEqual(len(orch.request_query(key, topic)), fetch_queue.MAX_QUERY_CHARS)


class TechLiteratureTargetsTests(unittest.TestCase):
    def test_the_arxiv_targets_cover_exactly_the_six_tech_literature_domains(self):
        self.assertEqual(set(tech.DOMAIN_ARXIV_QUERIES), set(TECH_DOMAINS))

    def test_each_target_is_in_arxiv_field_syntax_so_it_is_used_as_written(self):
        for domain, query in tech.DOMAIN_ARXIV_QUERIES.items():
            self.assertTrue(query.startswith("abs:"), domain)
            self.assertNotIn("\n", query)

    def test_the_sprint_2_topics_are_named(self):
        text = " ".join(tech.DOMAIN_ARXIV_QUERIES.values()).lower()
        for needle in ("multi-agent", "retrieval-augmented", "orchestration", "iot security", "prompt injection"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
