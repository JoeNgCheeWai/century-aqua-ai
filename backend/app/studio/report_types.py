"""
DeepAqua Studio, the four report types (SaaS brief section 7, Phase 3) and their standard structure.

A report type says what the reader wants (its focus), how many chapters the planner may plan (MIN to MAX), and a STANDARD OUTLINE. The standard outline is the Law 4 fallback: if the planning call
fails or returns something unusable, the report is still written from this structure rather than not at all.
"""

from __future__ import annotations

from typing import Any

DEFAULT_WORDS = 2000  # a chapter's target length; the planner may set 800 to 3000
MIN_WORDS, MAX_WORDS = 800, 3000
HARD_MAX_CHAPTERS = 15

REPORT_TYPES: dict[str, dict[str, Any]] = {
    "strategic_brief": {
        "label": "Strategic Brief", "min_chapters": 8, "max_chapters": 12,
        "focus": "a decision brief for an executive: what to do, why, what could go wrong, and what to decide next",
        "chapters": ["Executive Summary", "The Question and Why It Matters", "Situation and Context", "Findings by Domain: Biology, Market, Operations and Technology", "Options and Trade-Offs",
                     "Risks and Mitigations", "Recommendation", "Implementation Roadmap", "Assumptions, Evidence and Limits", "Decisions Needed and Next Steps"],
    },
    "investment": {
        "label": "Investment Report", "min_chapters": 10, "max_chapters": 14,
        "focus": "an investment case for a funder or board: the thesis, the opportunity, the capital needed, the returns that can be supported, the risks and the conditions for going ahead",
        "chapters": ["Executive Summary", "Investment Thesis", "Market Opportunity", "Technical and Biological Feasibility", "Operating Model and Unit Economics", "Capital Requirements and Funding",
                     "Financial Outlook and Scenarios", "Risk Assessment", "Trade-Off Analysis", "Recommendation and Conditions", "Implementation Roadmap", "Assumptions, Evidence and Limits"],
    },
    "feasibility": {
        "label": "Feasibility Study", "min_chapters": 10, "max_chapters": 14,
        "focus": "a feasibility study: whether the project can work, on which conditions, and what is still unknown",
        "chapters": ["Executive Summary", "Objectives and Scope", "Site and Technical Requirements", "Biological Feasibility", "Market Feasibility", "Operational Feasibility",
                     "Technology and Infrastructure", "Regulatory and Compliance Considerations", "Resources and Cost Considerations", "Risk Assessment", "Go or No-Go Assessment", "Next Steps and Evidence Gaps"],
    },
    "market_analysis": {
        "label": "Market Analysis", "min_chapters": 9, "max_chapters": 13,
        "focus": "a market analysis: who buys, who supplies, how prices and channels work, where a new entrant could fit, and what is not yet known",
        "chapters": ["Executive Summary", "Market Definition and Scope", "Demand Drivers", "Supply and Competitive Landscape", "Customer Segments", "Pricing and Channels",
                     "Entry and Positioning Options", "Regulatory and Trade Considerations", "Risks and Uncertainties", "Outlook", "Assumptions, Evidence and Limits"],
    },
}


def spec(report_type: str) -> dict[str, Any]:
    """The spec of a report type; an unknown name is the strategic brief (the callers validate first, this never raises)."""
    return REPORT_TYPES.get(report_type) or REPORT_TYPES["strategic_brief"]


def label(report_type: str) -> str:
    return spec(report_type)["label"]


def max_chapters(report_type: str) -> int:
    return min(HARD_MAX_CHAPTERS, int(spec(report_type)["max_chapters"]))


def standard_outline(report_type: str) -> list[dict[str, Any]]:
    """The fallback chapter plan: titles from the type, the default length and generic key points that tell the writer to stay inside the boardroom report."""
    return [{"title": title, "target_words": DEFAULT_WORDS if index else 1200,
             "key_points": ["What the boardroom report says on this topic", "What it does not establish (say so plainly)", "What the reader should take from it"]}
            for index, title in enumerate(spec(report_type)["chapters"])]
