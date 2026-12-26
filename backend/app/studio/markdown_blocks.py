"""
DeepAqua Studio, a small markdown reader shared by the Word and the PDF builders, so both render the SAME structure.

It reads only what the chapter writer is allowed to produce: headings, paragraphs, bullet and numbered lists, pipe tables, **bold**, *italic*, and an ``[[asset:<id>]]`` marker on a line of its own. Anything else
is plain text. Pure: no model, no file, no library beyond ``re``. Block kinds:
  ("heading", level, text)        level 2 or 3 (the document supplies level 1, the chapter title)
  ("paragraph", runs)             runs = [(text, bold, italic), ...]
  ("bullets", [runs, ...])        ("numbers", [runs, ...])
  ("table", header, rows)         cells are plain text
  ("asset", asset_id)
"""

from __future__ import annotations

import re
from typing import Any

Run = tuple[str, bool, bool]
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_ASSET = re.compile(r"^\s*\[\[asset:([a-z0-9_]+)\]\]\s*$")
_BULLET = re.compile(r"^\s*[-*\u2022]\s+(.*)$")
_NUMBER = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_INLINE = re.compile(r"(\*\*[^*]+\*\*|__[^_]+__|\*[^*\s][^*]*\*|_[^_\s][^_]*_|`[^`]+`)")


def runs(text: str) -> list[Run]:
    """Inline markdown to (text, bold, italic) runs. Code spans become plain text; an unmatched marker stays as typed."""
    out: list[Run] = []
    for part in _INLINE.split(text or ""):
        if not part:
            continue
        if part.startswith(("**", "__")) and part.endswith(("**", "__")) and len(part) > 4:
            out.append((part[2:-2], True, False))
        elif part.startswith(("*", "_")) and part.endswith(("*", "_")) and len(part) > 2:
            out.append((part[1:-1], False, True))
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append((part[1:-1], False, False))
        else:
            out.append((part, False, False))
    return out


def plain(text: str) -> str:
    return "".join(t for t, _, _ in runs(text))


def _cells(line: str) -> list[str]:
    return [plain(c.strip()) for c in line.strip().strip("|").split("|")]


def parse(markdown: str) -> list[tuple[Any, ...]]:
    """The blocks of a chapter, in order. Never raises."""
    lines = (markdown or "").replace("\r\n", "\n").split("\n")
    blocks: list[tuple[Any, ...]] = []
    paragraph: list[str] = []
    i = 0

    def flush() -> None:
        if paragraph:
            blocks.append(("paragraph", runs(" ".join(s.strip() for s in paragraph))))
            paragraph.clear()

    while i < len(lines):
        line = lines[i]
        if not line.strip():
            flush()
            i += 1
        elif _ASSET.match(line):
            flush()
            blocks.append(("asset", _ASSET.match(line).group(1)))
            i += 1
        elif _HEADING.match(line):
            flush()
            level, title = _HEADING.match(line).groups()
            blocks.append(("heading", 2 if len(level) <= 2 else 3, plain(title)))
            i += 1
        elif line.strip().startswith("|") and i + 1 < len(lines) and _SEPARATOR.match(lines[i + 1].strip()):
            flush()
            header, rows, i = _cells(line), [], i + 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                row = _cells(lines[i])
                rows.append((row + [""] * len(header))[:len(header)])
                i += 1
            blocks.append(("table", header, rows))
        elif _BULLET.match(line) or _NUMBER.match(line):
            flush()
            pattern, kind, items = (_BULLET, "bullets", []) if _BULLET.match(line) else (_NUMBER, "numbers", [])
            while i < len(lines) and pattern.match(lines[i]):
                items.append(runs(pattern.match(lines[i]).group(1)))
                i += 1
            blocks.append((kind, items))
        else:
            paragraph.append(line)
            i += 1
    flush()
    return blocks
