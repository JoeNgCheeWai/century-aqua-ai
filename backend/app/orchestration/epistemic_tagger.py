"""
The EPISTEMIC TAGGER: works out, from a URL and the domain being filled, WHAT KIND of source a page is and how far that kind of source is trusted (Phase 3 of the
fetcher orchestration). ``tag_url`` is pure: no database, no network, no model, never raises. ``for_ingest`` gives the dict that
``web_ingest.ingest_to_rag(..., epistemic=...)`` stores in every chunk's metadata and on the IngestedSource row.

HOW A URL IS CLASSIFIED, first match wins:
  1. blog      a host that starts with ``blog.``/``blogs.``, or a path segment ``blog``/``blogs``: a post is not a report, even on a trusted site.
  2. curated   the URL belongs to a source in app/orchestration/domain_registry.py: that source's own type and reliability.
  3. publisher a known peer-reviewed publisher or repository host (Elsevier, Springer, Wiley, MDPI, PLOS, PubMed, ...).
  4. body      an intergovernmental or government body (.gov, .int, FAO, WOAH, CGIAR, ...): ``document``.
  5. academic  a university or research institution (.edu, .ac.xx, ...): ``document``, lower than the bodies because a repository holds theses and drafts too.
  6. preprint  arXiv, bioRxiv, ...: ``document`` with a LOW score, because nobody has reviewed it.
  7. trade     a trade magazine or industry association: ``industry_report``.
  8. social    a blogging or social platform, or a wiki-style encyclopaedia: ``blog`` / ``external_api``.
  9. default   anything else: ``document`` at 0.40. An unknown page is never trusted more than the lowest class a person has named.
The source types are the ExecutiveMemory.sourceType vocabulary (app/agents/memory_tools.SOURCE_TYPES), so app/memory/controller.py weighs a fetched page and an
executive memory on one scale.

HOW THE DOMAIN CHANGES THE SCORE. A domain may CAP the reliability of a source type (DomainConfig.reliability_caps): fish_health never gives a trade magazine more
than 0.50, because a wrong health claim costs more than a wrong species fact. The cap only lowers a score, never raises one.

WHAT THIS DOES NOT DO: it classifies the PUBLISHER from the address, not the page. A peer-reviewed journal can print a bad paper and a blog can be right. The score
is a prior for ordering and for how a reader should hedge, never a verification, and it is not shown to anyone as one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.orchestration import domain_registry as registry

DEFAULT_SOURCE_TYPE = "document"
DEFAULT_RELIABILITY = 0.40
BLOG_RELIABILITY = 0.40

# (host or domain suffix, source_type, reliability, label). A URL matches when its host IS the entry or ends with "." + the entry.
_PUBLISHERS = tuple((h, "peer_reviewed", 0.85, "publisher") for h in (
    "sciencedirect.com", "elsevier.com", "springer.com", "springeropen.com", "nature.com", "wiley.com", "tandfonline.com", "mdpi.com", "frontiersin.org",
    "plos.org", "biomedcentral.com", "int-res.com", "oup.com", "sagepub.com", "cell.com", "science.org", "pnas.org", "cambridge.org",
    "pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "europepmc.org"))  # aggregators such as ResearchGate are NOT here: they host unreviewed uploads
_BODIES = tuple((h, "document", 0.85, "body") for h in (
    "fao.org", "un.org", "woah.org", "oie.int", "who.int", "worldbank.org", "cgiar.org", "worldfishcenter.org", "noaa.gov", "usda.gov", "europa.eu", "ices.dk",
    "iucn.org", "oecd.org", "enaca.org"))
_PREPRINTS = tuple((h, "document", 0.45, "preprint") for h in ("arxiv.org", "biorxiv.org", "medrxiv.org", "researchsquare.com", "ssrn.com", "preprints.org"))
_TRADE = tuple((h, "industry_report", 0.60, "trade") for h in (
    "globalseafood.org", "aquaculturealliance.org", "was.org", "thefishsite.com", "seafoodsource.com", "intrafish.com", "undercurrentnews.com",
    "aquaculturemag.com", "fishfarmingexpert.com", "aquafeed.com", "fishfarmermagazine.com", "aquaculturenorthamerica.com", "hatcheryinternational.com"))
_SOCIAL = tuple((h, "blog", 0.30, "social") for h in (
    "medium.com", "blogspot.com", "wordpress.com", "substack.com", "tumblr.com", "reddit.com", "quora.com", "facebook.com", "linkedin.com", "x.com",
    "twitter.com", "youtube.com", "youtu.be", "tiktok.com", "instagram.com", "pinterest.com")) + tuple(
    (h, "external_api", 0.45, "wiki") for h in ("wikipedia.org", "wikimedia.org", "wikihow.com", "fandom.com"))

# Whole-host patterns: government and intergovernmental suffixes, and academic institutions.
_BODY_SUFFIX = re.compile(r"(?:^|\.)(?:gov|int|mil)(?:\.[a-z]{2})?$|(?:^|\.)(?:gob|gouv|go)\.[a-z]{2}$")
_ACADEMIC_SUFFIX = re.compile(r"(?:^|\.)edu(?:\.[a-z]{2})?$|(?:^|\.)ac\.[a-z]{2}$")
_ACADEMIC_HOSTS = ("dtu.dk", "wur.nl", "ku.dk", "ntnu.no", "uib.no", "stir.ac.uk", "ugent.be", "uu.se", "slu.se")
_BLOG_HOST = re.compile(r"^blogs?\.")
_BLOG_PATH = re.compile(r"(?:^|/)blogs?(?:/|$)")


@dataclass(frozen=True)
class EpistemicTag:
    """What the tagger concluded about one URL. ``basis`` says which rule fired, so a log or a test can see WHY a page got its score."""

    domain: str
    source_type: str
    reliability: float
    source_name: str
    basis: str  # blog | curated | publisher | body | academic | preprint | trade | social | wiki | default

    def as_metadata(self) -> dict[str, Any]:
        """The dict web_ingest.ingest_to_rag takes as ``epistemic``: only the four keys it validates and stores."""
        return {"domain": self.domain, "source_type": self.source_type, "reliability": self.reliability, "source_name": self.source_name}


def _host_match(host: str, table: tuple[tuple[str, str, float, str], ...]) -> tuple[str, str, float, str] | None:
    """The table entry whose host the URL's host equals or is a sub-domain of; the longest (most specific) entry wins."""
    hits = [row for row in table if host == row[0] or host.endswith("." + row[0])]
    return max(hits, key=lambda row: len(row[0])) if hits else None


def _cap(config: registry.DomainConfig | None, source_type: str, reliability: float) -> float:
    """The domain's ceiling for this source type, if it has one. It can only LOWER a score."""
    if config is None:
        return reliability
    cap = config.reliability_caps.get(source_type)
    return reliability if cap is None else min(reliability, float(cap))


def _classify(url: str) -> tuple[str, float, str, str] | None:
    """(source_type, reliability, source_name, basis) from the address alone, ignoring any domain cap; None when the URL has no usable host."""
    host, path = registry.split_url(url)
    if not host:
        return None
    if _BLOG_HOST.match(host) or _BLOG_PATH.search(path):
        return "blog", BLOG_RELIABILITY, host, "blog"
    curated = registry.find_source(url)
    if curated is not None:
        source = curated[1]
        return source.source_type, float(source.reliability), source.name, "curated"
    for table in (_PUBLISHERS, _BODIES, _PREPRINTS, _TRADE, _SOCIAL):
        row = _host_match(host, table)
        if row is not None:
            return row[1], row[2], host, row[3]
    if _BODY_SUFFIX.search(host):
        return "document", 0.80, host, "body"
    if _ACADEMIC_SUFFIX.search(host) or any(host == h or host.endswith("." + h) for h in _ACADEMIC_HOSTS):
        return "document", 0.70, host, "academic"
    return DEFAULT_SOURCE_TYPE, DEFAULT_RELIABILITY, host, "default"


def tag_url(url: str, domain: str | None = None) -> EpistemicTag | None:
    """
    The epistemic tag for ``url`` while filling ``domain``, or None when the URL has no usable host (nothing is tagged on a guess). ``domain`` may be omitted or
    unknown: the tag then has no domain cap and the domain of a curated source (or "" for an unknown host). Pure; never raises.
    """
    try:
        found = _classify(url)
        if found is None:
            return None
        source_type, reliability, name, basis = found
        config = registry.get_domain(domain) if domain else None
        curated = registry.find_source(url)
        tag_domain = config.key if config is not None else (curated[0] if curated is not None else "")
        return EpistemicTag(tag_domain, source_type, round(_cap(config, source_type, reliability), 3), name, basis)
    except Exception:  # a classifier must never take a fetch down
        return None


def for_ingest(url: str, domain: str | None = None) -> dict[str, Any] | None:
    """The ``epistemic`` argument for web_ingest.ingest_to_rag, or None when the URL cannot be tagged."""
    tag = tag_url(url, domain)
    return tag.as_metadata() if tag is not None else None


def is_trusted_enough(tag: EpistemicTag | None, floor: float) -> bool:
    """Does the tag clear a reliability floor? An untaggable URL (None) never does."""
    return tag is not None and tag.reliability >= floor

