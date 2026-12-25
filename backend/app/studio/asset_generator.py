"""
DeepAqua Studio, PHASE 3: the basic asset generator. Charts with matplotlib (PNG) and tables with pandas (markdown). NO VIM: no image model, no video (Track 2B).

For each asset the planner described, ``generate_assets`` looks in the BOARDROOM REPORT for the data (asset_data): a table asset is the matching source table itself; a chart is drawn from a source table or a
"label: number" list that has real numbers. If no data matches, the asset is SKIPPED with a plain reason and the assembler leaves its marker out (Law 4: the report still delivers). Nothing is estimated or
invented. NEVER RAISES: one bad asset is one skipped asset.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import pandas as pd

from app.studio import asset_data, asset_render

logger = logging.getLogger(__name__)

BUILT, SKIPPED = "built", "skipped"


@dataclass
class Asset:
    id: str
    kind: str
    title: str
    status: str  # built | skipped
    chapter: int
    filename: str | None = None  # relative to the report folder: assets/<id>.png or assets/<id>.md
    data: bytes | None = None
    markdown: str | None = None
    caption: str = ""
    reason: str | None = None


def _skip(spec: dict[str, Any], reason: str) -> Asset:
    return Asset(spec["id"], spec["kind"], spec["title"], SKIPPED, spec["chapter"], reason=reason)


def _chart_frame(tables: list[pd.DataFrame], pairs: list[pd.DataFrame], title: str, description: str) -> pd.DataFrame | None:
    """The best source frame that has real numbers to draw: a matching table first, then a matching 'label: number' list (its Unit column dropped)."""
    for pool in (tables, pairs):
        frame = asset_data.best_match(pool, title, description)
        if frame is not None and list(frame.columns) == ["Item", "Value", "Unit"]:
            frame = frame[["Item", "Value"]]
        if frame is not None and asset_data.numeric_view(frame):
            return frame
    return None


def build_asset(spec: dict[str, Any], tables: list[pd.DataFrame], pairs: list[pd.DataFrame]) -> Asset:
    """One asset from the source's own data, or a skipped Asset with the reason. Never raises."""
    try:
        title, description = spec["title"], spec.get("description", "")
        if spec["kind"] == "table":
            frame = asset_data.best_match(tables, title, description)
            if frame is None:
                return _skip(spec, "the boardroom report has no table that matches this one")
            return Asset(spec["id"], "table", title, BUILT, spec["chapter"], f"assets/{spec['id']}.md", markdown=asset_render.markdown_table(frame), caption=title)
        frame = _chart_frame(tables, pairs, title, description)
        view = asset_data.numeric_view(frame) if frame is not None else None
        if view is None:
            return _skip(spec, "the boardroom report has no figures that match this chart, so none was drawn")
        labels, series = view
        if spec["kind"] == "pie_chart":
            first = next(iter(series))
            series = {first: series[first]}
        return Asset(spec["id"], spec["kind"], title, BUILT, spec["chapter"], f"assets/{spec['id']}.png", data=asset_render.draw_chart(spec["kind"], title, labels, series), caption=title)
    except Exception as exc:  # only the type: a bad asset must never fail the report
        logger.warning("studio: asset %s could not be built (%s)", spec.get("id"), type(exc).__name__)
        return _skip(spec, f"it could not be built ({type(exc).__name__})")


def generate_assets(outline: dict[str, Any], source: str) -> list[Asset]:
    """Every planned asset, built or skipped, in outline order. Synchronous and CPU-bound (callers run it in a worker thread). NEVER RAISES."""
    specs = outline.get("assets") or []
    if not specs:
        return []
    try:
        tables, pairs = asset_data.extract_tables(source), asset_data.extract_pairs(source)
    except Exception as exc:
        logger.warning("studio: the source could not be read for assets (%s)", type(exc).__name__)
        return [_skip(spec, "the boardroom report could not be read for data") for spec in specs]
    return [build_asset(spec, tables, pairs) for spec in specs]
