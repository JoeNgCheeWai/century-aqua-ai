"""
DeepAqua Studio, drawing an asset: a chart as a PNG (matplotlib) and a table as markdown (pandas). NO VIM.

Charts use matplotlib's object API (Figure and the Agg canvas), not pyplot, so they are safe to draw from a worker thread and keep no global state.
"""

from __future__ import annotations

import io
from typing import Any

import pandas as pd

NAVY, TEAL, GOLD, SLATE, LIGHT = "#0B3C5D", "#1B7F8C", "#D9A94E", "#7C8C9C", "#F1F6FA"
PALETTE = (TEAL, NAVY, GOLD, SLATE, "#5FA8B3", "#B4C3D1")
DPI, WIDTH_IN, HEIGHT_IN = 150, 6.4, 3.6


def markdown_table(frame: pd.DataFrame) -> str:
    """A pandas DataFrame as a markdown table (pandas' own to_markdown needs a package this app does not ship). Cells have pipes and newlines removed."""
    def cell(v: Any) -> str:
        return " ".join(str(v).replace("|", "/").split())

    head = "| " + " | ".join(cell(c) for c in frame.columns) + " |"
    rule = "| " + " | ".join("---" for _ in frame.columns) + " |"
    rows = ["| " + " | ".join(cell(v) for v in row) + " |" for row in frame.itertuples(index=False, name=None)]
    return "\n".join([head, rule, *rows]) + "\n"


def _style_axes(ax: Any, labels: list[str], many_series: bool) -> None:
    long_labels = max((len(label) for label in labels), default=0) > 8
    ax.set_facecolor(LIGHT)
    ax.grid(axis="y", color="white", linewidth=1)
    ax.spines[["top", "right"]].set_visible(False)
    ax.tick_params(labelsize=7)
    for tick in ax.get_xticklabels():
        tick.set_rotation(20 if long_labels else 0)
        tick.set_ha("right" if long_labels else "center")
    if many_series:
        ax.legend(fontsize=7, frameon=False)


def draw_chart(kind: str, title: str, labels: list[str], series: dict[str, list[float]]) -> bytes:
    """A PNG of the chart (bar_chart, line_chart or pie_chart; anything else is a bar chart)."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    names = list(series)
    if kind == "pie_chart":
        values = [abs(v) for v in series[names[0]]]
        ax.pie(values, labels=labels, colors=PALETTE[:len(values)] if len(values) <= len(PALETTE) else None, autopct="%1.0f%%", startangle=90, textprops={"fontsize": 7})
        ax.axis("equal")
    elif kind == "line_chart":
        for i, name in enumerate(names):
            ax.plot(labels, series[name], marker="o", color=PALETTE[i % len(PALETTE)], label=name, linewidth=2)
        _style_axes(ax, labels, len(names) > 1)
    else:
        width = 0.8 / len(names)
        for i, name in enumerate(names):
            ax.bar([x + i * width for x in range(len(labels))], series[name], width=width, color=PALETTE[i % len(PALETTE)], label=name)
        ax.set_xticks([x + width * (len(names) - 1) / 2 for x in range(len(labels))], labels)
        _style_axes(ax, labels, len(names) > 1)
    ax.set_title(title[:90], fontsize=10, color=NAVY, loc="left")
    fig.tight_layout()
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=DPI)
    return buffer.getvalue()
