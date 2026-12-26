"""
DeepAqua Studio, where an asset's numbers come from: the boardroom report, and only the boardroom report.

``extract_tables`` finds the markdown tables in the source (the synthesizer's Trade-Off Analysis is one) and ``extract_pairs`` finds "label: number" lines ("- Year 3 revenue: 1.2 million USD"). Both give
pandas DataFrames. ``best_match`` picks the one whose words overlap an asset's title and description most. A chart is drawn only from a table or a list that has a label column and at least one NUMERIC
column; a table asset is the matching source table itself. Nothing is generated or estimated here: no match, no asset (the caller records why). Pure apart from pandas.
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd

MIN_TABLE_ROWS, MAX_ROWS = 2, 14
_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_NUMBER = re.compile(r"-?\d[\d,]*\.?\d*")
_PAIR = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])?\s*\**([A-Za-z][^:|\n]{2,60}?)\**\s*:\s*\**([-+]?\$?\s?\d[\d,]*\.?\d*\s?%?)\**(?:\s+([A-Za-z%$/][A-Za-z %$/]{0,24}))?\s*[.;]?\s*$", re.M)
_WORD = re.compile(r"[a-z0-9]{3,}")
STOP = frozenset("the and for with that this from chart table graph over per into are was were has have their its not but can may will".split())


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def to_number(value: Any) -> float | None:
    """A number from a cell like '$1,200', '12.5%' or '3 million': the FIRST number in it (scaled by thousand, million or billion when the word follows), else None."""
    match = _NUMBER.search(str(value or "").replace("\u2212", "-"))
    if not match:
        return None
    try:
        number = float(match.group(0).replace(",", ""))
    except ValueError:
        return None
    tail = str(value).lower()[match.end():match.end() + 12]
    for word, factor in (("billion", 1e9), ("million", 1e6), ("thousand", 1e3)):
        if tail.strip().startswith(word):
            return number * factor
    return number


def extract_tables(source: str) -> list[pd.DataFrame]:
    """Every markdown table in ``source`` (a header row, a separator row, at least MIN_TABLE_ROWS data rows) as a DataFrame of text cells, in order. A table's ``attrs['caption']`` is the line above it."""
    lines, tables, i = (source or "").splitlines(), [], 0
    while i < len(lines) - 2:
        if lines[i].strip().startswith("|") and _SEPARATOR.match(lines[i + 1].strip()):
            header, rows, j = _cells(lines[i]), [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                cells = _cells(lines[j])
                if len(cells) == len(header):
                    rows.append(cells)
                j += 1
            if len(rows) >= MIN_TABLE_ROWS and all(header):
                frame = pd.DataFrame(rows[:MAX_ROWS], columns=header)
                frame.attrs["caption"] = next((lines[k].strip("# *:") for k in range(i - 1, max(-1, i - 4), -1) if lines[k].strip()), "")
                tables.append(frame)
            i = j
        else:
            i += 1
    return tables


def extract_pairs(source: str) -> list[pd.DataFrame]:
    """The "label: number" lines of the source, grouped into runs of 3 or more consecutive lines, as 2-column DataFrames (Item, Value) with the unit text kept in a Unit column."""
    runs: list[list[tuple[str, str, str]]] = []
    current: list[tuple[str, str, str]] = []
    for line in (source or "").splitlines():
        match = _PAIR.match(line)
        if match:
            current.append((match.group(1).strip(), match.group(2).strip(), (match.group(3) or "").strip()))
            continue
        if len(current) >= 3:
            runs.append(current)
        current = []
    if len(current) >= 3:
        runs.append(current)
    return [pd.DataFrame(run[:MAX_ROWS], columns=["Item", "Value", "Unit"]) for run in runs]


def words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in STOP}


def best_match(frames: list[pd.DataFrame], title: str, description: str) -> pd.DataFrame | None:
    """The frame whose column names, caption and first column share the most words with the asset's title and description; None when nothing overlaps at all. Pure."""
    wanted = words(f"{title} {description}")
    scored = []
    for frame in frames:
        have = words(" ".join(map(str, frame.columns)) + " " + str(frame.attrs.get("caption", "")) + " " + " ".join(map(str, frame.iloc[:, 0])))
        scored.append((len(wanted & have), frame))
    scored = [s for s in scored if s[0] > 0]
    return max(scored, key=lambda s: s[0])[1] if scored else None


def numeric_view(frame: pd.DataFrame) -> tuple[list[str], dict[str, list[float]]] | None:
    """(labels, {series name: values}) for a chart, or None when the frame has no label column with at least two rows and a column whose every non-empty cell is a number. Pure."""
    if frame is None or frame.shape[1] < 2 or len(frame) < 2:
        return None
    labels = [str(v)[:40] for v in frame.iloc[:, 0]]
    series: dict[str, list[float]] = {}
    for name in frame.columns[1:]:
        numbers = [to_number(v) for v in frame[name]]
        if all(n is not None for n in numbers) and len(set(numbers)) >= 1:
            series[str(name)] = [float(n) for n in numbers]
    return (labels, series) if series else None
