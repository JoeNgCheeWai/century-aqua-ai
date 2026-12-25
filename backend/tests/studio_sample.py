"""Sample data for the studio tests: a boardroom report (with a demand table, a trade-off table and a capital list, the three things an asset can be drawn from) and a scripted outline."""

import json

QUESTION = "Assess the viability of entering the Vietnamese biofloc shrimp market over the next 5 years"
CHAPTER_TITLES = ["Executive Summary", "Market Demand", "Capital Needs", "Trade-Offs", "Risks", "Recommendation", "Roadmap", "Evidence and Limits"]
SOURCE = """Bottom line: enter the Vietnamese biofloc shrimp market in two stages.

## Market demand by year
| Year | Demand (tonnes) |
|---|---|
| 2027 | 1,200 |
| 2028 | 1,900 |
| 2029 | 2,600 |

## Trade-Off Analysis
| Factor | Biological Risk | Market Reward | Operational Cost |
|---|---|---|---|
| Water source | Medium: salinity swings | not stated | Medium |
| Cold chain | Low | High: premium export price | High |
| Feed supply | Medium | not stated | High |

Capital needs:
- Hatchery build: 1.2 million USD
- Grow-out ponds: 2.5 million USD
- Working capital: 0.8 million USD

## Confidence & Evidence
The CMO is the weakest link at 55%.

Recommendation for human review: approve stage one.
"""


def outline_json(chapters=CHAPTER_TITLES, assets=None):
    assets = assets if assets is not None else [
        {"id": "demand", "kind": "bar_chart", "chapter": 2, "title": "Demand by year", "description": "market demand tonnes per year"},
        {"id": "capital", "kind": "pie_chart", "chapter": 3, "title": "Capital needs", "description": "hatchery ponds working capital"},
        {"id": "tradeoffs", "kind": "table", "chapter": 4, "title": "Trade-off analysis", "description": "factor biological risk market reward operational cost"}]
    return json.dumps({"title": "Biofloc shrimp in Vietnam", "subtitle": "Strategic Brief",
                       "chapters": [{"title": t, "target_words": 900, "key_points": [f"point for {t}"]} for t in chapters], "assets": assets})


def chapter_text(title):
    return f"### What the boardroom says about {title}\n\nThe boardroom analysis supports a staged entry. " + "This sentence is scripted filler for the word count. " * 30 + "\n\n- one finding\n- another finding\n"
