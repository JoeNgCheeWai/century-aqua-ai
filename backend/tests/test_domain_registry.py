"""
The fetcher orchestration's DOMAIN REGISTRY (Phase 1): the four domains, their curated sources, and the metadata every source carries.

    cd backend; python -m unittest tests.test_domain_registry

No database, no network, no model. What it proves: the registry's SHAPE (four domains, every source has a valid sourceType and a 0..1 reliability, https URLs, the named
sources are present), that its vocabularies are pinned to the ones the rest of the code uses, and that a URL maps to the most specific source. What it does NOT prove: that a
curated URL still loads today (that was checked by hand when the registry was written, and the registry's docstring says when).
"""

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import memory_tools  # noqa: E402
from app.governance import fetch_queue  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402
from app.rag import web_search  # noqa: E402

ALL_URLS = [s.url for _, s in reg.all_sources()]


class ShapeTests(unittest.TestCase):
    def test_there_are_exactly_the_seven_domains_in_a_fixed_order(self):
        self.assertEqual(reg.domain_keys(), ("aquaculture_general", "fish_health", "aquaculture_technology", "scholar_academic", "geopolitics", "climate_change", "aqua_economics"))
        self.assertEqual(reg.DOMAINS, reg.domain_keys())
        self.assertEqual(reg.CORE_DOMAINS + reg.STRATEGIC_DOMAINS, reg.DOMAINS)
        self.assertEqual(reg.CORE_DOMAINS, ("aquaculture_general", "fish_health", "aquaculture_technology", "scholar_academic"))  # the first four are exactly what they were
        self.assertEqual(reg.STRATEGIC_DOMAINS, ("geopolitics", "climate_change", "aqua_economics"))

    def test_every_domain_has_queries_sources_a_target_and_a_known_requester(self):
        for key, config in reg.REGISTRY.items():
            self.assertEqual(config.key, key)
            self.assertGreaterEqual(len(config.queries), 5, key)
            self.assertEqual(len(set(config.queries)), len(config.queries), key)  # no duplicate topic
            self.assertGreaterEqual(len(config.sources), 4, key)
            self.assertGreater(config.target_documents, 0, key)
            self.assertIn(config.requester, fetch_queue.REQUESTERS, key)

    def test_every_source_has_a_valid_source_type_and_reliability_and_an_https_url(self):
        for key, source in reg.all_sources():
            self.assertIn(source.source_type, reg.SOURCE_TYPES, source.name)
            self.assertIsInstance(source.reliability, float, source.name)
            self.assertTrue(0.0 <= source.reliability <= 1.0, source.name)
            self.assertTrue(source.url.startswith("https://"), source.name)
            self.assertTrue(source.host, source.name)
            self.assertTrue(source.notes, f"{source.name} has no note on what it is")

    def test_the_named_curated_sources_are_all_present(self):
        names = " | ".join(s.name for _, s in reg.all_sources()).lower()
        for needle in ("asfa", "worldfish", "pubmed", "dtu orbit", "dtu aqua", "woah", "diseases of aquatic organisms", "frontiers in aquaculture", "noaa"):
            self.assertIn(needle, names)

    def test_the_two_dead_asfa_addresses_are_not_used(self):
        for dead in ("https://www.fao.org/fishery/en/asfa", "https://www.fao.org/fishery/asfa/en"):
            self.assertNotIn(dead, ALL_URLS)
        self.assertIn("https://www.fao.org/asfa/en", ALL_URLS)

    def test_sources_are_ordered_by_priority_then_name_so_a_tie_is_still_deterministic(self):
        # Priority belongs to the SOURCE and is shared by every domain that lists it, so two sources of one domain can tie (Frontiers and WAS both rank 5 in
        # aquaculture_technology). The order must not depend on how the tuple was written: name breaks the tie.
        for key, config in reg.REGISTRY.items():
            ordered = config.ordered_sources()
            self.assertEqual([(s.priority, s.name) for s in ordered], sorted((s.priority, s.name) for s in config.sources), key)
            self.assertEqual(ordered, config.__class__(**{**config.__dict__, "sources": tuple(reversed(config.sources))}).ordered_sources(), key)

    def test_search_hosts_are_distinct_best_first_and_bounded(self):
        for key, config in reg.REGISTRY.items():
            hosts = config.search_hosts()
            self.assertEqual(len(set(hosts)), len(hosts), key)
            self.assertLessEqual(len(hosts), reg.MAX_SEARCH_HOSTS)
            self.assertEqual(hosts[0], config.ordered_sources()[0].host)
        self.assertEqual(reg.REGISTRY["fish_health"].search_hosts(2), ["woah.org", "int-res.com"])
        self.assertEqual(reg.REGISTRY["fish_health"].search_hosts(0), [])

    def test_fish_health_trusts_trade_and_blog_sources_less_than_the_other_domains(self):
        caps = reg.REGISTRY["fish_health"].reliability_caps
        self.assertLess(caps["industry_report"], 0.60)
        self.assertEqual(reg.REGISTRY["aquaculture_general"].reliability_caps, {})


class StrategicDomainTests(unittest.TestCase):
    """geopolitics, climate_change and aqua_economics: what each reads, and that the trust ladder puts an IPCC or WTO page above a news article."""

    def source_names(self, key):
        return {s.name for s in reg.REGISTRY[key].sources}

    def test_each_strategic_domain_lists_the_sources_the_brief_names(self):
        self.assertTrue({"World Trade Organization", "FAO GLOBEFISH"} <= self.source_names("geopolitics"))
        self.assertTrue({"IPCC", "NOAA Fisheries Climate Change"} <= self.source_names("climate_change"))
        self.assertTrue({"World Bank Commodity Markets", "World Bank Open Knowledge Repository"} <= self.source_names("aqua_economics"))
        for key in ("geopolitics", "aqua_economics"):  # the brief names news outlets for these two; climate_change is agencies and journals only
            self.assertTrue(any(s.source_type == "industry_report" for s in reg.REGISTRY[key].sources), f"{key} has no trade news source")

    def test_each_strategic_domain_covers_the_topics_the_brief_names(self):
        text = {key: " ".join(reg.REGISTRY[key].queries).lower() for key in reg.STRATEGIC_DOMAINS}
        for word in ("trade", "regulation", "supply chain"):
            self.assertIn(word, text["geopolitics"])
        for word in ("sea level", "salinity", "temperature", "extreme weather"):
            self.assertIn(word, text["climate_change"])
        for word in ("fish prices", "feed", "demand", "investment"):
            self.assertIn(word, text["aqua_economics"])

    def test_intergovernmental_sources_outrank_trade_news_in_every_strategic_domain(self):
        for key in reg.STRATEGIC_DOMAINS:
            config = reg.REGISTRY[key]
            official = [s.reliability for s in config.sources if s.source_type in ("document", "peer_reviewed")]
            trade = [s.reliability for s in config.sources if s.source_type == "industry_report"]
            if trade:  # climate_change has none: its ceiling is still checked below
                self.assertGreater(min(official), max(trade), key)
            self.assertLessEqual(config.reliability_caps["industry_report"], 0.60, key)
            self.assertLessEqual(config.reliability_caps["blog"], 0.30, key)

    def test_ipcc_is_the_most_trusted_source_in_climate_change_and_says_it_is_unconfirmed(self):
        best = max(reg.REGISTRY["climate_change"].sources, key=lambda s: s.reliability)
        self.assertEqual(best.name, "IPCC")
        self.assertIn("NOT CONFIRMED", reg.IPCC.notes)  # the site refused an automated check: the registry says so rather than claiming it was verified

    def test_the_strategic_domains_are_asked_for_with_a_requester_the_queue_knows(self):
        for key in reg.STRATEGIC_DOMAINS:
            self.assertIn(reg.REGISTRY[key].requester, fetch_queue.REQUESTERS)

    def test_a_curated_strategic_page_finds_its_source(self):
        self.assertEqual(reg.find_source("https://www.wto.org/english/tratop_e/rulesneg_e/fish_e/fish_e.htm")[1].name, "World Trade Organization")
        self.assertEqual(reg.find_source("https://www.fao.org/in-action/globefish/news/x")[1].name, "FAO GLOBEFISH")
        self.assertEqual(reg.find_source("https://www.fao.org/climate-change/en/news")[1].name, "FAO Climate Change")
        self.assertEqual(reg.find_source("https://www.ipcc.ch/report/ar6/wg2/")[1].name, "IPCC")
        self.assertEqual(reg.find_source("https://www.worldbank.org/en/research/commodity-markets/x")[1].name, "World Bank Commodity Markets")


class VocabularyPinTests(unittest.TestCase):
    """The registry copies three vocabularies so it can stay import-light. These tests are what stops the copies drifting."""

    def test_source_types_equal_the_executive_memory_source_types(self):
        self.assertEqual(reg.SOURCE_TYPES, memory_tools.SOURCE_TYPES)

    def test_requesters_equal_the_fetch_queues(self):
        self.assertEqual(reg.REQUESTERS, fetch_queue.REQUESTERS)

    def test_the_search_host_limit_equals_the_search_wrappers(self):
        self.assertEqual(reg.MAX_SEARCH_HOSTS, web_search.MAX_DOMAINS)

    def test_every_search_host_passes_the_search_wrappers_host_check(self):
        for config in reg.REGISTRY.values():
            hosts = config.search_hosts()
            self.assertEqual(web_search._domains(hosts), hosts)


class ValidationTests(unittest.TestCase):
    def test_a_bad_source_is_refused_at_construction(self):
        good = dict(name="X", url="https://example.org/", source_type="document", reliability=0.5)
        reg.Source(**good)
        for change in ({"source_type": "gospel"}, {"reliability": 1.5}, {"reliability": -0.1}, {"reliability": True}, {"reliability": "high"},
                       {"url": "http://example.org/"}, {"url": "example.org"}, {"url": "https://"}, {"priority": 0}, {"name": "  "}):
            with self.assertRaises(ValueError, msg=str(change)):
                reg.Source(**{**good, **change})

    def test_a_bad_domain_is_refused_at_construction(self):
        source = reg.Source("X", "https://example.org/", "document", 0.5)
        good = dict(key="k", label="K", requester="CAO", target_documents=10, queries=("q",), sources=(source,))
        reg.DomainConfig(**good)
        for change in ({"key": "Bad Key"}, {"requester": "COO"}, {"target_documents": 0}, {"target_documents": True}, {"queries": ()}, {"sources": ()},
                       {"reliability_caps": {"gospel": 0.5}}, {"reliability_caps": {"blog": 2.0}}):
            with self.assertRaises(ValueError, msg=str(change)):
                reg.DomainConfig(**{**good, **change})


class FindSourceTests(unittest.TestCase):
    def test_every_curated_address_finds_a_source_with_its_own_type_and_reliability(self):
        for key, source in reg.all_sources():
            found = reg.find_source(source.url)
            self.assertIsNotNone(found, source.url)
            self.assertEqual((found[1].source_type, found[1].reliability), (source.source_type, source.reliability), source.url)

    def test_the_most_specific_source_wins_on_a_shared_host(self):
        self.assertEqual(reg.find_source("https://www.fao.org/asfa/en/news")[1].name, reg.FAO_ASFA.name)
        self.assertEqual(reg.find_source("https://www.fao.org/fishery/en/openasfa/records")[1].name, reg.FAO_OPENASFA.name)
        self.assertEqual(reg.find_source("https://www.fao.org/fishery/en/aquaculture/x")[1].name, reg.FAO_AQUACULTURE.name)
        self.assertEqual(reg.find_source("https://pmc.ncbi.nlm.nih.gov/articles/1/")[1].name, reg.PMC.name)
        self.assertEqual(reg.find_source("https://pubmed.ncbi.nlm.nih.gov/123/")[1].name, reg.PUBMED.name)

    def test_a_path_must_match_on_a_segment_boundary(self):
        self.assertIsNone(reg.find_source("https://www.fao.org/asfa-lookalike/en"))
        self.assertIsNone(reg.find_source("https://www.fao.org/fishery/en/aquaculture-news"))

    def test_a_subdomain_matches_and_a_lookalike_host_does_not(self):
        self.assertEqual(reg.find_source("https://something.worldfishcenter.org/p")[1].name, reg.WORLDFISH.name)
        self.assertIsNone(reg.find_source("https://notworldfishcenter.org/p"))
        self.assertIsNone(reg.find_source("https://worldfishcenter.org.evil.example/p"))

    def test_www_and_case_do_not_matter(self):
        self.assertEqual(reg.find_source("HTTPS://WWW.WorldFishCenter.org/Publications")[1].name, reg.WORLDFISH.name)

    def test_unusable_input_finds_nothing_and_never_raises(self):
        for bad in (None, "", "   ", "junk", "ftp://worldfishcenter.org/", "https://", 5, [], "https://[bad"):
            self.assertIsNone(reg.find_source(bad), repr(bad))

    def test_get_domain(self):
        self.assertIs(reg.get_domain("fish_health"), reg.REGISTRY["fish_health"])
        for bad in ("nope", "", None, 5):
            self.assertIsNone(reg.get_domain(bad))


if __name__ == "__main__":
    unittest.main()

