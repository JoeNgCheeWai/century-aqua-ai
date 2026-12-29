"""
The DOMAIN REGISTRY: which knowledge domains the fetcher orchestration fills, and the curated sources it trusts for each (Phase 1 of the fetcher orchestration).

SEVEN DOMAINS (the keys are the values stored in IngestedSource.domain and in the vector metadata):
  aquaculture_general      species, production systems, water quality, feed, economics, sustainability
  fish_health              disease, biosecurity, vaccination, antimicrobial resistance, welfare, diagnostics
  aquaculture_technology   recirculating systems, biofloc, aquaponics, sensors, automation, offshore engineering
  scholar_academic         reviews, meta-analyses and the research behind the other three (bibliographic and institutional repositories)
  geopolitics              STRATEGIC: trade policy, aquaculture regulation, international supply-chain news (WTO, FAO, trade press)
  climate_change           STRATEGIC: sea-level rise, salinity intrusion, water temperature, extreme weather (IPCC, NOAA, FAO, climate journals)
  aqua_economics           STRATEGIC: fish prices, feed cost trends, market demand, investment (World Bank, FAO GLOBEFISH, trade press)
The three strategic domains use the SAME machinery as the first four: the same tags (domain, source_type, reliability, source_name), the same reliability floor, the same
de-duplication. What differs is the trust ladder: a curated intergovernmental source is 0.85 to 0.95, a trade news site at most 0.60 (0.50 in climate_change) (reliability_caps),
a blog 0.30. So an IPCC or WTO page is always stored with a higher weight than a news article about the same subject.

EVERY SOURCE carries the two pieces of epistemic metadata the rest of the layer uses:
  source_type   one of the ExecutiveMemory.sourceType vocabulary (app/agents/memory_tools.SOURCE_TYPES; a test pins that the two lists are equal), so a fetched
                page and an executive memory are weighed on one scale by app/memory/controller.py
  reliability   0.0 to 1.0, how far this CLASS of source is trusted. It is a prior about the publisher, NOT a check that any one page is true.
``priority`` orders the sources inside a domain (1 is first). It belongs to the SOURCE, so a source listed in several domains has the same rank in each, and two sources of
one domain can tie: the name then breaks the tie, so the order never depends on how the list was written. The first MAX_SEARCH_HOSTS distinct hosts are the sites a fetch for
that domain is limited to.

THE CURATED URLS. Each was opened on 2026-12-05 and answered with a real page (not an error or "page not found"). Two addresses that were guessed first,
fao.org/fishery/en/asfa and fao.org/fishery/asfa/en, answer "page not found": the live ASFA addresses are fao.org/asfa/en (the partnership hub) and
fao.org/fishery/en/openasfa (OpenASFA, the bibliographic database). MDPI and ScienceDirect refused the automated check with HTTP 403, so they are NOT listed as
curated sources (the tagger still recognises them as peer-reviewed publishers by their host name). A site that loads today can move tomorrow: the tests check the
registry's shape, not the live web.

TARGETS (``target_documents``) are PROVISIONAL numbers of ingested pages per domain, chosen to be reachable in weeks, not a measure of "enough". The coverage tracker
compares counts with them to decide which domain to feed next; change them here when real usage says otherwise.

This module is data and pure functions: no database, no network, no model. Importing it validates every entry (a bad source type, a reliability outside 0..1 or a
non-https URL raises ValueError at import), so a typo here fails the first test run, not a 3 a.m. fetch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

DOMAIN_GENERAL = "aquaculture_general"
DOMAIN_FISH_HEALTH = "fish_health"
DOMAIN_TECHNOLOGY = "aquaculture_technology"
DOMAIN_SCHOLAR = "scholar_academic"
DOMAIN_GEOPOLITICS = "geopolitics"
DOMAIN_CLIMATE = "climate_change"
DOMAIN_ECONOMICS = "aqua_economics"
CORE_DOMAINS = (DOMAIN_GENERAL, DOMAIN_FISH_HEALTH, DOMAIN_TECHNOLOGY, DOMAIN_SCHOLAR)
STRATEGIC_DOMAINS = (DOMAIN_GEOPOLITICS, DOMAIN_CLIMATE, DOMAIN_ECONOMICS)
DOMAINS = CORE_DOMAINS + STRATEGIC_DOMAINS

# Mirrors app/agents/memory_tools.SOURCE_TYPES (kept as a literal so this module stays import-light; tests/test_domain_registry.py pins the two together).
SOURCE_TYPES = ("peer_reviewed", "industry_report", "document", "blog", "system_observation", "user_interaction", "external_api")
# Mirrors app/governance/fetch_queue.REQUESTERS (pinned by the same test): a FetchRequest can only be asked for by one of these.
REQUESTERS = ("CAO", "CTO", "CMO")
MAX_SEARCH_HOSTS = 5  # mirrors app/rag/web_search.MAX_DOMAINS (pinned by the same test)
_DOMAIN_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")


def normalise_host(host: str) -> str:
    """Lower-case host without a leading ``www.`` (the same normalisation as web_ingest.url_key)."""
    host = (host or "").strip().lower()
    return host[4:] if host.startswith("www.") else host


def split_url(url: str) -> tuple[str, str]:
    """(normalised host, lower-case path without a trailing slash) of a URL, or ('', '') when it has no usable host. Never raises."""
    try:
        parts = urlsplit(str(url or "").strip())
        host = normalise_host(parts.hostname or "")
    except ValueError:
        return "", ""
    if not host or parts.scheme not in ("http", "https"):
        return "", ""
    return host, re.sub(r"/{2,}", "/", parts.path).rstrip("/").lower()


@dataclass(frozen=True)
class Source:
    """One curated source: where it is, what kind of source it is, and how far that kind is trusted."""

    name: str
    url: str
    source_type: str
    reliability: float
    priority: int = 5
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("a source needs a name")
        if self.source_type not in SOURCE_TYPES:
            raise ValueError(f"{self.name}: source_type {self.source_type!r} is not one of {SOURCE_TYPES}")
        if isinstance(self.reliability, bool) or not isinstance(self.reliability, (int, float)) or not 0.0 <= float(self.reliability) <= 1.0:
            raise ValueError(f"{self.name}: reliability must be a number from 0 to 1")
        if not self.url.startswith("https://") or not split_url(self.url)[0]:
            raise ValueError(f"{self.name}: the URL must be an https address with a host")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int) or self.priority < 1:
            raise ValueError(f"{self.name}: priority must be a whole number from 1")

    @property
    def host(self) -> str:
        return split_url(self.url)[0]

    @property
    def path_prefix(self) -> str:
        return split_url(self.url)[1]


@dataclass(frozen=True)
class DomainConfig:
    """One knowledge domain: its sources, the topics to search for, how many pages count as covered, and which executive the queue says asked."""

    key: str
    label: str
    requester: str
    target_documents: int
    queries: tuple[str, ...]
    sources: tuple[Source, ...]
    # The most reliability a source_type may have IN THIS DOMAIN, whatever the source itself says. Health claims are the costly ones to get wrong, so fish_health
    # never trusts a trade magazine or a blog as much as the general domain does.
    reliability_caps: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _DOMAIN_KEY.fullmatch(self.key):
            raise ValueError(f"bad domain key {self.key!r}")
        if self.requester not in REQUESTERS:
            raise ValueError(f"{self.key}: requester must be one of {REQUESTERS}")
        if isinstance(self.target_documents, bool) or not isinstance(self.target_documents, int) or self.target_documents < 1:
            raise ValueError(f"{self.key}: target_documents must be a whole number from 1")
        if not self.queries or not self.sources:
            raise ValueError(f"{self.key}: a domain needs queries and sources")
        for source_type, cap in self.reliability_caps.items():
            if source_type not in SOURCE_TYPES or not 0.0 <= float(cap) <= 1.0:
                raise ValueError(f"{self.key}: bad reliability cap {source_type!r}={cap!r}")

    def ordered_sources(self) -> list[Source]:
        """The sources, first priority first (name breaks ties so the order never depends on how the list was written)."""
        return sorted(self.sources, key=lambda s: (s.priority, s.name))

    def search_hosts(self, limit: int = MAX_SEARCH_HOSTS) -> list[str]:
        """The distinct hosts of the best sources, in priority order, at most ``limit``: the sites a fetch for this domain is limited to."""
        hosts: list[str] = []
        for source in self.ordered_sources():
            if source.host not in hosts:
                hosts.append(source.host)
        return hosts[: max(0, int(limit))]


# --------------------------------------------------------------------------------------------------------------------------- the curated sources
FAO_AQUACULTURE = Source("FAO Fisheries and Aquaculture", "https://www.fao.org/fishery/en/aquaculture", "document", 0.90, 1,
                         "UN agency: statistics, species fact sheets, sector reviews")
WORLDFISH = Source("WorldFish", "https://worldfishcenter.org/", "document", 0.85, 2, "CGIAR research centre: publications, manuals, breeding programmes")
NOAA_AQUACULTURE = Source("NOAA Fisheries Aquaculture", "https://www.fisheries.noaa.gov/topic/aquaculture", "document", 0.88, 3,
                          "US government: policy, siting, offshore aquaculture opportunity areas")
GSA_ADVOCATE = Source("Global Seafood Alliance Responsible Seafood Advocate", "https://www.globalseafood.org/advocate/", "industry_report", 0.60, 4,
                      "trade magazine: practical articles and literature reviews; not peer reviewed")
WAS = Source("World Aquaculture Society", "https://www.was.org/", "industry_report", 0.65, 5,
             "professional society: magazine, conference abstracts, links to the Journal of the World Aquaculture Society")

WOAH_AQUATIC = Source("WOAH Aquatic Animal Health Code and Manual", "https://www.woah.org/en/what-we-do/standards/codes-and-manuals/", "document", 0.95, 1,
                      "intergovernmental standard-setter for notifiable aquatic animal diseases")
DAO = Source("Diseases of Aquatic Organisms", "https://www.int-res.com/journals/dao/", "peer_reviewed", 0.90, 2, "peer-reviewed journal (Inter-Research)")
PUBMED = Source("PubMed", "https://pubmed.ncbi.nlm.nih.gov/", "peer_reviewed", 0.90, 3,
                "abstract index of biomedical and veterinary literature; a record is an abstract, not the full paper")
DTU_AQUA = Source("DTU Aqua", "https://www.aqua.dtu.dk/", "document", 0.80, 4,
                  "Danish aquatic-resources institute with fish and shellfish disease diagnostics; the front page is Danish, the publications mostly English")
FRONTIERS_AQUACULTURE = Source("Frontiers in Aquaculture", "https://www.frontiersin.org/journals/aquaculture", "peer_reviewed", 0.85, 5,
                               "open-access peer-reviewed journal with Disease and Health Management and Production Biology sections")

AEI = Source("Aquaculture Environment Interactions", "https://www.int-res.com/journals/aei/", "peer_reviewed", 0.88, 1, "peer-reviewed journal (Inter-Research)")

FAO_ASFA = Source("FAO ASFA (Aquatic Sciences and Fisheries Abstracts)", "https://www.fao.org/asfa/en", "document", 0.85, 1,
                  "partnership hub of the ASFA abstracts network; the bibliographic records live in OpenASFA")
FAO_OPENASFA = Source("FAO OpenASFA", "https://www.fao.org/fishery/en/openasfa", "document", 0.85, 2,
                      "bibliographic database of aquatic sciences, fisheries and aquaculture publications and datasets")
PMC = Source("PubMed Central", "https://pmc.ncbi.nlm.nih.gov/", "peer_reviewed", 0.92, 3, "full-text archive of life-sciences journal articles (NIH/NLM)")
DTU_ORBIT = Source("DTU Orbit", "https://orbit.dtu.dk/", "peer_reviewed", 0.85, 4,
                   "research database of the Technical University of Denmark; mostly publications, but it also lists reports and theses, so the score is a class average")
WUR_RESEARCH = Source("Wageningen University & Research Portal", "https://research.wur.nl/", "peer_reviewed", 0.85, 5,
                      "research portal of Wageningen University & Research: articles, books, dissertations; same class-average caveat as DTU Orbit")

# --- the three STRATEGIC domains. Opened on 2026-12-08 unless a note says otherwise.
WTO = Source("World Trade Organization", "https://www.wto.org/", "document", 0.90, 1,
             "intergovernmental trade body: the Agreement on Fisheries Subsidies, the Global Trade Outlook, World Trade Report, dispute settlement")
FAO_GLOBEFISH = Source("FAO GLOBEFISH", "https://www.fao.org/in-action/globefish", "document", 0.88, 2,
                       "FAO market and trade information project: price reports, quarterly species analyses, food-safety import rules for aquatic products")
THE_FISH_SITE = Source("The Fish Site", "https://thefishsite.com/", "industry_report", 0.60, 4,
                       "trade news site with an Aquanomics section (markets, prices, investment); not peer reviewed")
FISHFARMING_EXPERT = Source("Fishfarming Expert", "https://www.fishfarmingexpert.com/", "industry_report", 0.60, 5,
                            "trade news site: salmon prices, company results, regulation and finance; not peer reviewed")

IPCC = Source("IPCC", "https://www.ipcc.ch/", "document", 0.95, 1,
              "UN assessment body for climate science (the AR6 reports). NOT CONFIRMED: an automated check of this site got HTTP 403 on 2026-12-08, as MDPI and ScienceDirect did, "
              "so whether the search backend can read it is untested")
NOAA_CLIMATE = Source("NOAA Fisheries Climate Change", "https://www.fisheries.noaa.gov/topic/climate-change", "document", 0.88, 2,
                      "US government: climate impacts on fisheries and ecosystems, science resources, regional activity")
FAO_CLIMATE = Source("FAO Climate Change", "https://www.fao.org/climate-change", "document", 0.88, 3,
                     "FAO climate work for agrifood systems including fisheries and aquaculture: adaptation, loss and damage, extreme heat")
FRONTIERS_CLIMATE = Source("Frontiers in Climate", "https://www.frontiersin.org/journals/climate", "peer_reviewed", 0.85, 5,
                           "open-access peer-reviewed journal with climate adaptation, risk and economics sections")

WB_COMMODITY = Source("World Bank Commodity Markets", "https://www.worldbank.org/en/research/commodity-markets", "document", 0.90, 1,
                      "Commodity Markets Outlook and monthly price data and forecasts (energy, grains, fertilizer): the input-cost side of feed and farm economics")
WB_OKR = Source("World Bank Open Knowledge Repository", "https://openknowledge.worldbank.org/", "document", 0.85, 2,
                "the World Bank's open-access repository of its research outputs; a class average, as it also holds working papers")


REGISTRY: dict[str, DomainConfig] = {
    DOMAIN_GENERAL: DomainConfig(
        key=DOMAIN_GENERAL, label="Aquaculture (general)", requester="CAO", target_documents=150,
        queries=(
            "sustainable aquaculture production systems overview",
            "aquaculture species selection tilapia carp shrimp production",
            "water quality management in fish ponds dissolved oxygen ammonia",
            "aquafeed formulation and feed conversion ratio in farmed fish",
            "aquaculture economics and farm profitability",
            "aquaculture sustainability certification and best aquaculture practices",
            "hatchery broodstock management and seed production",
            "small-scale aquaculture development in Asia and Africa",
        ),
        sources=(FAO_AQUACULTURE, WORLDFISH, NOAA_AQUACULTURE, GSA_ADVOCATE, WAS),
    ),
    DOMAIN_FISH_HEALTH: DomainConfig(
        key=DOMAIN_FISH_HEALTH, label="Fish health", requester="CAO", target_documents=150,
        queries=(
            "aquatic animal disease surveillance and biosecurity on fish farms",
            "bacterial diseases of farmed fish Aeromonas Vibrio Streptococcus treatment",
            "viral diseases in aquaculture tilapia lake virus white spot syndrome",
            "antimicrobial resistance in aquaculture and alternatives to antibiotics",
            "fish vaccination strategies in aquaculture",
            "parasite control in farmed fish sea lice Ichthyophthirius",
            "fish welfare indicators and stress in aquaculture",
            "diagnostic methods for fish pathogens PCR histopathology",
            "Streptococcus agalactiae infection in farmed tilapia",
            "Vibrio parahaemolyticus acute hepatopancreatic necrosis disease in shrimp",
            "probiotics and immunostimulants for disease prevention in aquaculture",
            "fish gill health and amoebic gill disease",
            "hatchery biosecurity and broodstock pathogen screening",
            "viral nervous necrosis and iridovirus diseases of marine fish",
        ),
        sources=(WOAH_AQUATIC, DAO, PUBMED, DTU_AQUA, FRONTIERS_AQUACULTURE),
        reliability_caps={"industry_report": 0.50, "blog": 0.30, "external_api": 0.40},
    ),
    DOMAIN_TECHNOLOGY: DomainConfig(
        key=DOMAIN_TECHNOLOGY, label="Aquaculture technology", requester="CTO", target_documents=120,
        queries=(
            "recirculating aquaculture system design and performance",
            "biofloc technology in shrimp and tilapia culture",
            "aquaponics system design and nutrient cycling",
            "sensors and IoT monitoring for aquaculture water quality",
            "machine learning and computer vision in fish farming",
            "automatic feeding systems and precision aquaculture",
            "offshore aquaculture engineering cages and siting",
            "aquaculture energy efficiency and renewable energy",
            "digital twin and data-driven decision support for aquaculture farms",
            "underwater imaging and fish biomass estimation",
            "aeration and oxygenation technology for intensive ponds",
            "marine tilapia and brackish water recirculating systems",
            "nitrogen removal and wastewater treatment technology for aquaculture",
            "cybersecurity and remote monitoring for agritech and aquaculture IoT",
            "AI-driven automation and predictive maintenance for aquaculture facilities",
        ),
        sources=(AEI, FRONTIERS_AQUACULTURE, NOAA_AQUACULTURE, GSA_ADVOCATE, WAS),
    ),
    DOMAIN_SCHOLAR: DomainConfig(
        key=DOMAIN_SCHOLAR, label="Scholar and academic materials", requester="CAO", target_documents=200,
        queries=(
            "systematic review aquaculture",
            "meta-analysis fish nutrition growth performance",
            "genetic improvement and selective breeding of farmed fish",
            "aquaculture climate change adaptation review",
            "integrated multi-trophic aquaculture review",
            "aquaculture environmental impact life cycle assessment",
            "fish immunology and disease resistance research",
            "aquaculture policy and governance research",
        ),
        sources=(FAO_ASFA, FAO_OPENASFA, PMC, PUBMED, DTU_ORBIT, WUR_RESEARCH),
    ),
    # ---- STRATEGIC INTELLIGENCE. Targets are provisional, like every number here. ``requester`` is only the queue's label (the queue knows CAO, CTO and CMO).
    DOMAIN_GEOPOLITICS: DomainConfig(
        key=DOMAIN_GEOPOLITICS, label="Geopolitics, trade and regulation", requester="CMO", target_documents=60,
        queries=(
            "WTO agreement on fisheries subsidies implementation",
            "international seafood trade policy tariffs and import restrictions",
            "aquaculture regulation and licensing policy by country",
            "seafood supply chain disruption and trade flows",
            "aquatic food import requirements food safety and traceability regulations",
            "export markets for farmed shrimp and tilapia trade barriers",
            "sanctions and geopolitical shocks to fisheries and aquaculture trade",
            "regional aquaculture policy and subsidies in Asia Africa and Latin America",
        ),
        sources=(WTO, FAO_GLOBEFISH, NOAA_AQUACULTURE, THE_FISH_SITE, FISHFARMING_EXPERT),
        reliability_caps={"industry_report": 0.60, "blog": 0.30, "external_api": 0.40},
    ),
    DOMAIN_CLIMATE: DomainConfig(
        key=DOMAIN_CLIMATE, label="Climate change and aquaculture", requester="CAO", target_documents=60,
        queries=(
            "sea level rise impacts on coastal aquaculture",
            "salinity intrusion in aquaculture ponds and deltas",
            "water temperature trends and heat stress in farmed fish",
            "extreme weather cyclones floods and droughts impacts on aquaculture",
            "ocean warming acidification and deoxygenation effects on aquaculture",
            "climate change adaptation strategies for fish and shrimp farming",
            "El Nino and climate variability effects on aquaculture production",
            "climate risk assessment and vulnerability of aquaculture communities",
        ),
        sources=(AEI, IPCC, NOAA_CLIMATE, FAO_CLIMATE, FRONTIERS_CLIMATE),
        reliability_caps={"industry_report": 0.50, "blog": 0.30, "external_api": 0.40},
    ),
    DOMAIN_ECONOMICS: DomainConfig(
        key=DOMAIN_ECONOMICS, label="Aquaculture economics and markets", requester="CMO", target_documents=60,
        queries=(
            "global fish prices and seafood market outlook",
            "aquafeed cost trends fishmeal soybean and fertilizer prices",
            "market demand forecast for farmed seafood",
            "investment flows and financing in aquaculture",
            "commodity price outlook grains energy and feed ingredients",
            "salmon shrimp and tilapia price trends",
            "aquaculture company results and profitability",
            "blue economy investment and development finance for fisheries and aquaculture",
        ),
        sources=(WB_COMMODITY, WB_OKR, FAO_GLOBEFISH, THE_FISH_SITE, FISHFARMING_EXPERT),
        reliability_caps={"industry_report": 0.60, "blog": 0.30, "external_api": 0.40},
    ),
}


def domain_keys() -> tuple[str, ...]:
    """The domain keys in the order the registry lists them (also the tie-break order everywhere a choice between domains is needed)."""
    return tuple(REGISTRY)


def get_domain(key: str) -> DomainConfig | None:
    """The configuration of a domain, or None for a key that is not one of the four."""
    return REGISTRY.get(key) if isinstance(key, str) else None


def all_sources() -> list[tuple[str, Source]]:
    """Every (domain key, source) pair, domain by domain, in priority order."""
    return [(key, source) for key, config in REGISTRY.items() for source in config.ordered_sources()]


def find_source(url: str) -> tuple[str, Source] | None:
    """
    The curated source a URL belongs to, as (domain key, source), or None. A source matches a URL on its host (the host itself or a sub-domain) AND, when the
    source's address has a path, on that path. The MOST SPECIFIC match wins (the longest path, then the longest host), so fao.org/asfa/... is ASFA and
    fao.org/fishery/en/aquaculture/... is FAO aquaculture. A source listed in several domains (PubMed, Frontiers, NOAA and others) answers with the first
    domain in registry order: its own source_type and reliability are the same either way, and domain caps are applied separately by the tagger.
    """
    host, path = split_url(url)
    if not host:
        return None
    best: tuple[int, int, int] | None = None
    found: tuple[str, Source] | None = None
    for order, (key, source) in enumerate(all_sources()):
        if host != source.host and not host.endswith("." + source.host):
            continue
        prefix = source.path_prefix
        if prefix and path != prefix and not path.startswith(prefix + "/"):
            continue
        rank = (len(prefix), len(source.host), -order)
        if best is None or rank > best:
            best, found = rank, (key, source)
    return found


