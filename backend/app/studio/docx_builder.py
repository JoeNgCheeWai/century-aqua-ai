"""
DeepAqua Studio, PHASE 4a: the Word (.docx) builder, python-docx only.

Cover page, a table of contents (a Word field: Word fills it when the file is opened and the reader presses F9 or accepts the prompt; a plain "Contents" list is written under it so the page is never empty),
a header and a footer with page numbers, one section per chapter (the chapter title is a Heading 1), the chapter's markdown as headings, paragraphs, lists and tables, and each asset where its marker is.
A placeholder chapter is shown as such. A marker whose asset was skipped is dropped, and the skip is listed in an Appendix so the reader can see what is missing and why.
"""

from __future__ import annotations

import io
from typing import Any

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from app.studio import markdown_blocks as md
from app.studio import template

IMAGE_WIDTH_CM = 15.0


def _colour(name: str) -> RGBColor:
    return RGBColor(*template.rgb(template.styles()["brand"][name]))


def _field(paragraph: Any, instruction: str) -> None:
    """A Word field (PAGE, NUMPAGES, TOC) in a paragraph."""
    run = paragraph.add_run()
    for kind, text in (("begin", None), (None, instruction), ("separate", None), (None, "1"), ("end", None)):
        if kind:
            element = OxmlElement("w:fldChar")
            element.set(qn("w:fldCharType"), kind)
        elif text == instruction:
            element = OxmlElement("w:instrText")
            element.set(qn("xml:space"), "preserve")
            element.text = instruction
        else:
            element = OxmlElement("w:t")
            element.text = text
        run._r.append(element)


def _shade(cell: Any, hex_colour: str) -> None:
    props = cell._tc.get_or_add_tcPr()
    shade = OxmlElement("w:shd")
    shade.set(qn("w:val"), "clear")
    shade.set(qn("w:color"), "auto")
    shade.set(qn("w:fill"), hex_colour)
    props.append(shade)


def _add_runs(paragraph: Any, runs: list[md.Run], size: float | None = None) -> None:
    for text, bold, italic in runs:
        run = paragraph.add_run(text)
        run.bold, run.italic = bold or None, italic or None
        if size:
            run.font.size = Pt(size)


def _table(doc: Any, header: list[str], rows: list[list[str]]) -> None:
    table = doc.add_table(rows=1, cols=len(header))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for cell, text in zip(table.rows[0].cells, header):
        cell.text = ""
        run = cell.paragraphs[0].add_run(text)
        run.bold, run.font.size, run.font.color.rgb = True, Pt(9), RGBColor(255, 255, 255)
        _shade(cell, template.styles()["brand"]["navy"])
    for index, row in enumerate(rows):
        cells = table.add_row().cells
        for cell, text in zip(cells, row):
            cell.text = ""
            cell.paragraphs[0].add_run(text).font.size = Pt(9)
            if index % 2:
                _shade(cell, template.styles()["brand"]["light"])
    doc.add_paragraph()


def _setup(doc: Any) -> None:
    s = template.styles()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21.0), Cm(29.7)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, side, Cm(s["page"]["margin_cm"]))
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = s["fonts"]["docx_body"], Pt(s["sizes"]["body_pt"])
    for name, size, colour in (("Heading 1", s["sizes"]["h1_pt"], "navy"), ("Heading 2", s["sizes"]["h2_pt"], "teal"), ("Heading 3", s["sizes"]["h3_pt"], "slate")):
        style = doc.styles[name]
        style.font.name, style.font.size, style.font.bold, style.font.color.rgb = s["fonts"]["docx_heading"], Pt(size), True, _colour(colour)
    section.different_first_page_header_footer = True  # no header or footer on the cover
    header = section.header.paragraphs[0]
    header.text = f"{s['brand']['name']}  \u00b7  {s['brand']['product']}"
    header.runs[0].font.size, header.runs[0].font.color.rgb = Pt(8), _colour("slate")
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = footer.add_run(s["footer"] + "   Page ")
    run.font.size = Pt(7.5)
    _field(footer, "PAGE")
    for r in footer.runs:
        r.font.size = Pt(7.5)


def _cover(doc: Any, fields: dict[str, str]) -> None:
    s = template.styles()
    for _ in range(4):
        doc.add_paragraph()
    for text, size, colour, bold in ((fields["brand"].upper(), 12, "teal", True), (fields["product"], 11, "slate", False)):
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.font.size, run.font.color.rgb, run.bold = Pt(size), _colour(colour), bold
    doc.add_paragraph()
    p = doc.add_paragraph()
    run = p.add_run(fields["title"])
    run.font.size, run.font.color.rgb, run.bold = Pt(s["sizes"]["cover_title_pt"]), _colour("navy"), True
    p = doc.add_paragraph()
    run = p.add_run(fields["subtitle"])
    run.font.size, run.font.color.rgb = Pt(s["sizes"]["cover_subtitle_pt"]), _colour("teal")
    for _ in range(5):
        doc.add_paragraph()
    for line in (f"Report type: {fields['report_type']}", f"Prepared on {fields['date']}", f"Prepared by {fields['author']}", f"Report reference {fields['report_id']}"):
        doc.add_paragraph().add_run(line).font.size = Pt(10)
    doc.add_paragraph()
    note = doc.add_paragraph().add_run(fields["disclaimer"])
    note.italic, note.font.size, note.font.color.rgb = True, Pt(8.5), _colour("slate")
    doc.add_page_break()


def _contents(doc: Any, titles: list[str]) -> None:
    doc.add_heading("Contents", level=1)
    _field(doc.add_paragraph(), 'TOC \\o "1-2" \\h \\z \\u')  # Word builds the real table on open; the plain list below is what is shown until then
    for number, title in enumerate(titles, 1):
        doc.add_paragraph(f"{number}.  {title}")
    doc.add_page_break()


def _chapter(doc: Any, number: int, chapter: Any, assets: dict[str, Any]) -> None:
    doc.add_heading(f"{number}. {chapter.title}", level=1)
    for block in md.parse(chapter.markdown):
        kind = block[0]
        if kind == "heading":
            doc.add_heading(block[2], level=block[1])
        elif kind == "paragraph":
            _add_runs(doc.add_paragraph(), block[1])
        elif kind in ("bullets", "numbers"):
            for item in block[1]:
                _add_runs(doc.add_paragraph(style="List Bullet" if kind == "bullets" else "List Number"), item)
        elif kind == "table":
            _table(doc, block[1], block[2])
        elif kind == "asset":
            _asset(doc, assets.get(block[1]))
    doc.add_page_break()


def _asset(doc: Any, asset: Any) -> None:
    if asset is None or asset.status != "built":
        return  # a skipped asset's marker is dropped; the Appendix lists what is missing and why
    if asset.data:
        doc.add_picture(io.BytesIO(asset.data), width=Cm(IMAGE_WIDTH_CM))
        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif asset.markdown:
        header, rows = _read_table(asset.markdown)
        _table(doc, header, rows)
    caption = doc.add_paragraph()
    caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = caption.add_run(f"{asset.caption or asset.title}  (source: the boardroom analysis)")
    run.italic, run.font.size, run.font.color.rgb = True, Pt(8.5), _colour("slate")


def _read_table(markdown: str) -> tuple[list[str], list[list[str]]]:
    for block in md.parse(markdown):
        if block[0] == "table":
            return block[1], block[2]
    return [], []


def _appendix(doc: Any, chapters: list[Any], assets: list[Any], notes: list[str]) -> None:
    gaps = [f"Chapter {c.number}, {c.title}: {c.reason}" for c in chapters if c.status != "written"]
    gaps += [f"{a.kind.replace('_', ' ').title()} \"{a.title}\": {a.reason}" for a in assets if a.status != "built"]
    gaps += notes
    doc.add_heading("Appendix: what this report does not contain", level=1)
    if not gaps:
        doc.add_paragraph("Every planned chapter and asset was produced.")
        return
    for line in gaps:
        doc.add_paragraph(line, style="List Bullet")


def build_docx(outline: dict[str, Any], chapters: list[Any], assets: list[Any], fields: dict[str, str], notes: list[str] | None = None) -> bytes:
    """The Word file as bytes. ``chapters`` are chapter_prompt.Chapter, ``assets`` asset_generator.Asset, ``fields`` template.cover_fields. Raises only on a library fault: the assembler handles it."""
    doc = Document()
    _setup(doc)
    _cover(doc, fields)
    _contents(doc, [c.title for c in chapters])
    by_id = {a.id: a for a in assets}
    for chapter in chapters:
        _chapter(doc, chapter.number, chapter, by_id)
    _appendix(doc, chapters, assets, notes or [])
    props = doc.core_properties
    props.title, props.author, props.subject = fields["title"], fields["author"], fields["report_type"]
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
